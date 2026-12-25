#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SITE_CONF_DIR="$REPO_ROOT/site-conf"
OVERRIDE_TEMPLATE="$REPO_ROOT/units/ntfy.service.d/override.conf.example"
ACTIVE_CONFIG="/etc/ntfy/server.yml"
OVERRIDE_DIR="/etc/systemd/system/ntfy.service.d"
OVERRIDE_FILE="$OVERRIDE_DIR/override.conf"

if ((EUID != 0)); then
    echo "[-] Error: deploy.sh requires root; rerun with sudo." >&2
    exit 1
fi

for command in apt-get curl dpkg getent gpg install python3 ss systemctl; do
    if ! command -v "$command" >/dev/null 2>&1; then
        echo "[-] Error: Required command is missing: $command" >&2
        exit 1
    fi
done

validate_site() {
    local site="$1"
    if [[ ! "$site" =~ ^[a-zA-Z0-9-]+$ ]]; then
        echo "[-] Error: Invalid site ID '$site'. Use only letters, numbers, and hyphens." >&2
        exit 1
    fi
}

resolve_site() {
    local target_site="${1:-}"
    if [[ -n "$target_site" ]]; then
        validate_site "$target_site"
        if [[ ! -f "$SITE_CONF_DIR/$target_site/server.yml" ]]; then
            echo "[-] Error: Site profile 'site-conf/$target_site/server.yml' does not exist." >&2
            echo "    Create it first with admin/site-profile.sh $target_site" >&2
            exit 1
        fi
        echo "$target_site"
        return
    fi

    local -a sites=()
    mapfile -t sites < <(find "$SITE_CONF_DIR" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort)
    if [[ ${#sites[@]} -eq 0 ]]; then
        echo "[-] Error: No site profiles found. Run admin/site-profile.sh first." >&2
        exit 1
    fi
    echo "Select a site profile:" >&2
    local index
    for index in "${!sites[@]}"; do
        echo "  $((index + 1))) ${sites[$index]}" >&2
    done
    local choice=""
    if ! read -rp "Selection [1-${#sites[@]}]: " choice; then
        echo "[-] Error: Site argument required in non-interactive environment." >&2
        exit 1
    fi
    if [[ ! "$choice" =~ ^[0-9]+$ ]] || ((choice < 1 || choice > ${#sites[@]})); then
        echo "[-] Error: Invalid selection." >&2
        exit 1
    fi
    echo "${sites[$((choice - 1))]}"
}

site="$(resolve_site "${1:-}")"
site_config="$SITE_CONF_DIR/$site/server.yml"
ARCH="$(dpkg --print-architecture)"

cat <<EOF
[+] Deployment targets (system mode)
    Package:       APT ntfy .deb from archive.ntfy.sh
    Executable:    /usr/bin/ntfy (package managed)
    Configuration: $ACTIVE_CONFIG
    Data:          /var/lib/ntfy
    Cache:         /var/cache/ntfy
    Service:       ntfy.service
    Site profile:  $site_config
    Architecture:  $ARCH
EOF

KEYRING_TMP="$(mktemp)"
trap 'rm -f "$KEYRING_TMP"' EXIT
install -d -m 0755 /etc/apt/keyrings /etc/apt/sources.list.d
curl -fsSL https://archive.ntfy.sh/apt/pubkey.gpg | gpg --dearmor --yes -o "$KEYRING_TMP"
install -m 0644 "$KEYRING_TMP" /etc/apt/keyrings/ntfy.gpg
printf 'deb [arch=%s signed-by=/etc/apt/keyrings/ntfy.gpg] https://archive.ntfy.sh/apt/ * *\n' "$ARCH" > /etc/apt/sources.list.d/ntfy.list

echo "[+] Installing the official ntfy package"
apt-get update
apt-get install -y ntfy

# Give the package unit its normal port-80 startup attempt before diagnosing it.
systemctl restart ntfy || true
if ! systemctl is-active --quiet ntfy; then
    if ss -ltnH 'sport = :80' | grep -q .; then
        echo "[!] Warning: Port 80 was occupied. Applying systemd override to port 8080 ($OVERRIDE_FILE)."
        echo "    Configure a reverse proxy / gateway filter if public port 80/443 ingress is desired."
        install -d -m 0755 "$OVERRIDE_DIR"
        install -m 0644 "$OVERRIDE_TEMPLATE" "$OVERRIDE_FILE"
        systemctl daemon-reload
        if ! systemctl restart ntfy; then
            journalctl -u ntfy -n 50 --no-pager >&2 || true
            exit 1
        fi
    else
        echo "[-] Error: ntfy is inactive, but no port-80 listener was detected." >&2
        journalctl -u ntfy -n 50 --no-pager >&2 || true
        exit 1
    fi
fi

# Stage 2: atomically activate the concrete profile produced by stage 1.
NTFY_GROUP="root"
if getent group ntfy >/dev/null; then
    NTFY_GROUP="ntfy"
fi
install -d -m 0755 /etc/ntfy
if [[ -f "$ACTIVE_CONFIG" ]]; then
    backup="$ACTIVE_CONFIG.bak.$(date -u +%Y%m%dT%H%M%SZ).$$"
    cp -a "$ACTIVE_CONFIG" "$backup"
    echo "[+] Backed up $ACTIVE_CONFIG to $backup"
fi
CONFIG_TMP="$(mktemp /etc/ntfy/.server.yml.XXXXXX)"
trap 'rm -f "$KEYRING_TMP" "$CONFIG_TMP"' EXIT
install -m 0600 -o root -g "$NTFY_GROUP" "$site_config" "$CONFIG_TMP"
mv "$CONFIG_TMP" "$ACTIVE_CONFIG"

systemctl daemon-reload
if ! systemctl restart ntfy; then
    journalctl -u ntfy -n 50 --no-pager >&2 || true
    exit 1
fi

if [[ -f "$OVERRIDE_FILE" ]] && grep -q -- '--listen-http :8080' "$OVERRIDE_FILE"; then
    HEALTH_PORT=8080
else
    HEALTH_PORT="$(python3 - "$ACTIVE_CONFIG" <<'PYEOF'
import re
import sys
from pathlib import Path

port = 80
for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    if re.match(r"^listen-http:\s*", line):
        value = line.split(":", 1)[1].strip().split(" #", 1)[0].strip("'\"")
        if ":" in value:
            try:
                port = int(value.rsplit(":", 1)[1])
            except ValueError:
                pass
        break
print(port)
PYEOF
)"
fi

systemctl is-active --quiet ntfy
healthy=0
for _ in {1..30}; do
    if curl -fsS --max-time 2 "http://127.0.0.1:${HEALTH_PORT}/v1/health" >/dev/null; then
        healthy=1
        break
    fi
    sleep 0.2
done
if ((healthy == 0)); then
    echo "[-] Error: ntfy is active but failed its loopback health check on port $HEALTH_PORT." >&2
    journalctl -u ntfy -n 50 --no-pager >&2 || true
    exit 1
fi

echo "[+] Deployment healthy: site='$site', loopback health port=$HEALTH_PORT"
