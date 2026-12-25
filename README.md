# ntfy-config

Standalone installation, configuration, and lifecycle management for an ntfy server. This repository owns the server; `updates-notify` remains an independent client and consumes only the isolated test instance.

## Operating modes

| Role | System mode | Test / user mode |
| :--- | :--- | :--- |
| Recommended installer | [`deploy.sh`](#deploysh) (official APT package) | [`admin/ntfy-manager.py`](#adminntfy-managerpy) `install --test` |
| Executable | `/usr/bin/ntfy` from the package; explicit manager installs use `/usr/local/bin/ntfy` | `~/.local/bin/ntfy` |
| Configuration | `/etc/ntfy/server.yml` | `~/.local/share/ntfy-config/test-instance/server.yml` |
| Data | `/var/lib/ntfy` | `~/.local/share/ntfy-config/test-instance` |
| Cache | `/var/cache/ntfy` | `~/.local/share/ntfy-config/test-instance` |
| Service | Package-managed `ntfy.service` | Unprivileged background process and PID file |
| Network | Site-dependent | `127.0.0.1:<port>` only |

Every manager command requires exactly one of `--test` (alias `--user`) or `--system`. There is no implicit mode. Test mode refuses production config paths and never runs `systemctl`.

## Quick start: isolated test instance

Use [`admin/ntfy-manager.py`](#adminntfy-managerpy) to download the latest release, verify its SHA-256 checksum, and install it for the current user:

```bash
./admin/ntfy-manager.py install --test
./admin/ntfy-manager.py setup --test --json
```

`setup` auto-installs a missing binary. It writes a loopback-only config, starts the daemon, waits for `/v1/health`, and only then provisions the local test identity and token. The resulting `test.env` is mode `0600`:

```bash
source ~/.local/share/ntfy-config/test-instance/test.env
./admin/ntfy-manager.py status --test
./admin/ntfy-manager.py shutdown --test
./admin/ntfy-manager.py destroy --test       # Preserves server.yml
./admin/ntfy-manager.py destroy --test --all # Also purges configuration and state
```

The JSON output contains `base_url`, `port`, `pid`, `state_dir`, `user`, `token`, and `env_file`. Treat the token and environment file as secrets.

## Site profiles and production deployment

[`admin/site-profile.sh`](#adminsite-profilesh) implements stage 1, from `conf/` to `site-conf/<site>/`. New profiles start from [`conf/server.yml.example`](conf/server.yml.example). Subsequent runs add missing top-level upstream keys without replacing site values, and create a timestamped backup.

```bash
./admin/site-profile.sh <site>
# Edit site-conf/<site>/server.yml, then deploy stage 2:
sudo ./deploy.sh <site>
```

[`deploy.sh`](#deploysh) configures the official `archive.ntfy.sh` APT repository, installs the package, handles a port-80 collision with [`units/ntfy.service.d/override.conf.example`](units/ntfy.service.d/override.conf.example), atomically activates the site profile as mode `0600`, restarts `ntfy`, and verifies loopback health. It backs up an existing active config first.

Install and configure the production server before installing `updates-notify`.

## Command / CLI reference

### [`admin/ntfy-manager.py`](#adminntfy-managerpy)

Purpose: manage binary installation, configuration, users/tokens, and daemon lifecycle. The runtime uses only the Python 3.9+ standard library.

```text
./admin/ntfy-manager.py <command> (--test | --user | --system) [-c <path>] [options]
```

The mode flags and `-c`/`--config` follow the subcommand. `-c` overrides the mode default; it is never required for standard paths. All internal `ntfy serve`, `user`, and `token` invocations receive `-c <resolved-config>` and `NTFY_CONFIG_FILE=<resolved-config>`.

| Command | Options | Privileges and side effects |
| :--- | :--- | :--- |
| `install` | `-f`, `--force` | Downloads latest release metadata, archive, and checksums; verifies SHA-256; safely extracts the binary; writes the active config if missing and `server.yml.upstream`. Test mode writes to `~/.local`; system mode requires root and writes to `/usr/local/bin` and `/etc/ntfy`. Skips a matching installed version unless forced. |
| `setup` / `start` | `--port <1-65535>`, `--json` | Auto-installs if needed. Test default port is `2586`; writes config, PID/log/environment files, starts an unprivileged process, waits for health, then creates the test user/token. `--json` emits one stdout object and is test-only. System mode requires root, preserves an existing config unless `--port` is explicit, restarts `ntfy.service`, and does not create test credentials. |
| `shutdown` / `stop` | None | Test mode sends `SIGTERM`, waits five seconds, escalates to `SIGKILL` if needed, and removes the PID file. System mode requires root and runs `systemctl stop ntfy`. |
| `status` | None | Reports binary, process/service, config, and health. Returns `0` only when all are healthy; returns `1` otherwise. No root requirement for read-only status. |
| `config` | None | Compares top-level keys in the active config with the canonical template and upstream snapshot. Warns about absent/custom keys and reports new keys. Returns `1` if the active config is missing. |
| `destroy` / `clean` / `cleanup` | `--all`, `--purge` | Test default removes the user binary, SQLite databases and sidecars, PID/log, and `test.env`, while preserving `server.yml`. `--all` removes the entire test state directory and config. System mode requires root and interactive confirmation, stops the service, and removes `/etc/ntfy`; it does not purge the OS package or `/var/lib/ntfy`. |

Examples:

```bash
# Explicit user-mode alias and custom config
./admin/ntfy-manager.py setup --user -c ~/.local/share/ntfy-config/test-instance/server.yml

# Reinstall the current release
./admin/ntfy-manager.py install --test --force

# Inspect production health without changing it
./admin/ntfy-manager.py status --system
```

### [`admin/site-profile.sh`](#adminsite-profilesh)

```text
./admin/site-profile.sh [<site>]
```

Requires write access to the repository, not root. `<site>` may contain letters, numbers, and hyphens. If omitted, an interactive numbered menu lists existing profiles; when none exist, the script prompts for a new name. Run 1 creates `site-conf/<site>/server.yml` with mode `0600`. Run N preserves site values, appends missing top-level template blocks, and writes a unique timestamped backup before atomic replacement.

### [`deploy.sh`](#deploysh)

```text
sudo ./deploy.sh [<site>]
```

Requires root on Debian/Ubuntu with `apt-get`, `curl`, `gpg`, `systemd`, and `iproute2`. If `<site>` is omitted, an interactive menu lists existing profiles. Side effects include:

- Writing `/etc/apt/keyrings/ntfy.gpg` and `/etc/apt/sources.list.d/ntfy.list`.
- Running `apt-get update` and installing `ntfy`.
- Creating `/etc/systemd/system/ntfy.service.d/override.conf` only when port 80 is occupied and the package service is inactive.
- Backing up and replacing `/etc/ntfy/server.yml` with the concrete site profile, owned by `root:ntfy` when that group exists, otherwise `root:root`.
- Restarting the package service and requiring `systemctl is-active ntfy` plus HTTP 200 from the loopback health endpoint.

The port-8080 drop-in does not configure public ingress. Configure a reverse proxy or gateway separately when required.

## Validation

```bash
/home/eric/.local/bin/ruff check admin tests
/home/eric/.local/bin/ruff format --check admin tests
python3 -m unittest discover -s tests -v
bash -n deploy.sh admin/site-profile.sh
```

Tests use temporary home directories and a fake loopback daemon. They cover mandatory mode selection, config isolation, checksum and archive guards, explicit internal config passing, secret-file permissions, site-profile merges, and setup/status/shutdown/destroy lifecycle behavior. No test touches the system service or `/etc/ntfy`.
