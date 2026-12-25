#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TEMPLATE="$REPO_ROOT/conf/server.yml.example"
SITE_CONF_DIR="$REPO_ROOT/site-conf"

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
        echo "$target_site"
        return
    fi

    local -a sites=()
    mapfile -t sites < <(find "$SITE_CONF_DIR" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort)
    if [[ ${#sites[@]} -eq 0 ]]; then
        local new_site=""
        if ! read -rp "New site profile name: " new_site; then
            echo "[-] Error: Site argument required in non-interactive environment." >&2
            exit 1
        fi
        validate_site "$new_site"
        echo "$new_site"
        return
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

create_profile() {
    local site="$1"
    local destination="$SITE_CONF_DIR/$site"
    mkdir -p "$destination"
    install -m 0600 "$TEMPLATE" "$destination/server.yml"
    echo "[+] Initialized $destination/server.yml from conf/server.yml.example"
}

merge_profile() {
    local site="$1"
    python3 - "$TEMPLATE" "$SITE_CONF_DIR/$site/server.yml" <<'PYEOF'
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

template_path = Path(sys.argv[1])
site_path = Path(sys.argv[2])
template_lines = template_path.read_text(encoding="utf-8").splitlines()
site_text = site_path.read_text(encoding="utf-8")
site_lines = site_text.splitlines()


def key_of(line):
    if not line or line[0].isspace() or line.lstrip().startswith("#"):
        return None
    match = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):(?:\s|$)", line)
    return match.group(1) if match else None


def key_indexes(lines):
    return [(index, key_of(line)) for index, line in enumerate(lines) if key_of(line)]


site_keys = {key for _, key in key_indexes(site_lines)}
template_indexes = key_indexes(template_lines)
result = list(site_lines)
added = []

# Site values and comments always win. Add only complete, missing top-level
# blocks from the canonical template; never interpolate site input into code.
for position, (line_index, key) in enumerate(template_indexes):
    if key in site_keys:
        continue
    end = (
        template_indexes[position + 1][0]
        if position + 1 < len(template_indexes)
        else len(template_lines)
    )
    if result and result[-1].strip():
        result.append("")
    result.extend(template_lines[line_index:end])
    site_keys.add(key)
    added.append(key)

if not added:
    print(f"[i] {site_path} is already up to date with the canonical template.")
    sys.exit(0)

timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
descriptor, backup_name = tempfile.mkstemp(
    dir=str(site_path.parent), prefix=f"{site_path.name}.bak.{timestamp}."
)
with os.fdopen(descriptor, "w", encoding="utf-8") as backup:
    backup.write(site_text)

descriptor, temporary_name = tempfile.mkstemp(
    dir=str(site_path.parent), prefix=f".{site_path.name}.", suffix=".tmp"
)
temporary = Path(temporary_name)
try:
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write("\n".join(result) + "\n")
    os.chmod(temporary, os.stat(site_path).st_mode & 0o777)
    os.replace(temporary, site_path)
except BaseException:
    temporary.unlink(missing_ok=True)
    raise

print(f"[+] Added {len(added)} upstream keys to {site_path}: {', '.join(added)}")
print(f"[+] Backup: {backup_name}")
PYEOF
}

site="$(resolve_site "${1:-}")"
if [[ -f "$SITE_CONF_DIR/$site/server.yml" ]]; then
    merge_profile "$site"
else
    create_profile "$site"
fi
