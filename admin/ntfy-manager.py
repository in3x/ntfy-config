#!/usr/bin/env python3
"""Install, configure, and manage system or isolated test ntfy instances."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_PATH = REPO_ROOT / "conf" / "server.yml.example"
RELEASE_API = "https://api.github.com/repos/binwiederhier/ntfy/releases/latest"
TEST_USER = "eric@in3x.io"
TEST_PASSWORD = "test-password-123"
TEST_TOKEN_LABEL = "test-token"
DEFAULT_TEST_PORT = 2586
DEFAULT_SYSTEM_PORT = 80
SYSTEM_OVERRIDE = Path("/etc/systemd/system/ntfy.service.d/override.conf")


class ManagerError(RuntimeError):
    """An operational error that can be shown without a traceback."""


def test_state_dir() -> Path:
    return Path.home() / ".local" / "share" / "ntfy-config" / "test-instance"


def install_binary_path(mode: str) -> Path:
    if mode == "test":
        return Path.home() / ".local" / "bin" / "ntfy"
    return Path("/usr/local/bin/ntfy")


def binary_path(mode: str) -> Path:
    if mode == "test":
        return install_binary_path(mode)
    local_binary = install_binary_path(mode)
    return local_binary if local_binary.exists() else Path("/usr/bin/ntfy")


def path_is_within(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
    except ValueError:
        return False
    return True


def resolve_config(mode: str, override: str | None = None) -> Path:
    if override:
        config = Path(override).expanduser().resolve()
    elif mode == "test":
        config = test_state_dir() / "server.yml"
    else:
        config = Path("/etc/ntfy/server.yml")

    if mode == "test":
        protected_dirs = (
            Path("/etc/ntfy"),
            Path("/var/lib/ntfy"),
            Path("/var/cache/ntfy"),
        )
        if any(path_is_within(config, path) for path in protected_dirs):
            raise ManagerError(
                "test mode refuses to modify production ntfy paths; "
                "choose a user-writable --config path"
            )
    return config


def snapshot_path(config: Path) -> Path:
    return config.parent / "server.yml.upstream"


def atomic_write(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def atomic_copy(source: Path, destination: Path, mode: int) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=str(destination.parent), prefix=f".{destination.name}.", suffix=".tmp"
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        shutil.copyfile(source, temporary)
        os.chmod(temporary, mode)
        os.replace(temporary, destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def top_level_key(line: str) -> str | None:
    if not line or line[0].isspace() or line.lstrip().startswith("#"):
        return None
    match = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):(?:\s|(?:$))", line)
    return match.group(1) if match else None


def yaml_keys(path: Path) -> set:
    if not path.is_file():
        return set()
    keys = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        key = top_level_key(line)
        if key:
            keys.add(key)
    return keys


def yaml_value(text: str, key: str) -> str | None:
    for line in text.splitlines():
        if top_level_key(line) != key:
            continue
        value = line.split(":", 1)[1].strip()
        value = value.split(" #", 1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        return value
    return None


def set_yaml_values(text: str, values: dict[str, str]) -> str:
    remaining = dict(values)
    output = []
    for line in text.splitlines():
        key = top_level_key(line)
        if key in remaining:
            output.append(f"{key}: {json.dumps(remaining.pop(key))}")
        else:
            output.append(line)
    if remaining:
        if output and output[-1].strip():
            output.append("")
        output.extend(f"{key}: {json.dumps(value)}" for key, value in remaining.items())
    return "\n".join(output) + "\n"


def ensure_config(config: Path, mode: str, port: int | None = None) -> None:
    exists = config.is_file()
    if mode == "system" and exists and port is None:
        return

    base_path = config if exists else TEMPLATE_PATH
    text = base_path.read_text(encoding="utf-8")
    if mode == "test":
        state_dir = test_state_dir()
        listen_port = port or DEFAULT_TEST_PORT
        values = {
            "base-url": f"http://127.0.0.1:{listen_port}",
            "listen-http": f"127.0.0.1:{listen_port}",
            "cache-file": str(state_dir / "cache.db"),
            "auth-file": str(state_dir / "user.db"),
            "attachment-cache-dir": str(state_dir / "attachments"),
            "auth-default-access": "deny-all",
        }
    else:
        values = {}
        if not exists:
            values.update(
                {
                    "listen-http": f":{port or DEFAULT_SYSTEM_PORT}",
                    "cache-file": "/var/cache/ntfy/cache.db",
                    "auth-file": "/var/lib/ntfy/user.db",
                    "attachment-cache-dir": "/var/cache/ntfy/attachments",
                }
            )
        elif port is not None:
            values["listen-http"] = f":{port}"

    atomic_write(config, set_yaml_values(text, values), 0o600)


def save_upstream_snapshot(config: Path) -> None:
    atomic_copy(TEMPLATE_PATH, snapshot_path(config), 0o644)


def configured_port(config: Path, default: int) -> int:
    if not config.is_file():
        return default
    value = yaml_value(config.read_text(encoding="utf-8"), "listen-http")
    if not value or ":" not in value:
        return default
    try:
        port = int(value.rsplit(":", 1)[1])
    except ValueError:
        return default
    return port if 1 <= port <= 65535 else default


def effective_system_port(config: Path) -> int:
    if SYSTEM_OVERRIDE.is_file():
        override = SYSTEM_OVERRIDE.read_text(encoding="utf-8")
        match = re.search(r"--listen-http\s+['\"]?[^\s'\"]*:(\d+)", override)
        if match:
            return int(match.group(1))
    return configured_port(config, DEFAULT_SYSTEM_PORT)


def health_status(port: int, timeout: float = 1.0) -> tuple[bool, str]:
    url = f"http://127.0.0.1:{port}/v1/health"
    request = urllib.request.Request(url, headers={"User-Agent": "ntfy-config"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
    except urllib.error.HTTPError as error:
        return False, f"HTTP {error.code} ({url})"
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return False, f"unresponsive: {error} ({url})"
    if status == 200:
        return True, f"HTTP 200 ({url})"
    return False, f"HTTP {status} ({url})"


def wait_for_health(
    port: int, timeout: float = 20.0, process: subprocess.Popen | None = None
) -> None:
    deadline = time.monotonic() + timeout
    last_status = "not checked"
    while time.monotonic() < deadline:
        healthy, last_status = health_status(port)
        if healthy:
            return
        if process is not None and process.poll() is not None:
            raise ManagerError(
                f"ntfy exited with status {process.returncode} before becoming healthy"
            )
        time.sleep(0.2)
    raise ManagerError(
        f"ntfy did not become healthy within {timeout:g}s: {last_status}"
    )


def fetch_url(url: str, timeout: float = 30.0) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "ntfy-config"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def architecture() -> str:
    machine = platform.machine().lower()
    architectures = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }
    if machine not in architectures:
        raise ManagerError(f"unsupported ntfy architecture: {platform.machine()}")
    return architectures[machine]


def installed_version(binary: Path) -> str | None:
    if not binary.is_file():
        return None
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"\bv?(\d+\.\d+\.\d+(?:[.-][0-9A-Za-z.-]+)?)", result.stdout)
    return match.group(1) if match else None


def release_asset(release: dict, name: str) -> dict:
    for asset in release.get("assets", []):
        if asset.get("name") == name:
            return asset
    raise ManagerError(f"latest ntfy release does not contain {name}")


def checksum_for(checksums: str, archive_name: str) -> str:
    for line in checksums.splitlines():
        match = re.match(r"^\s*([a-fA-F0-9]{64})\s+\*?(.+?)\s*$", line)
        if match and Path(match.group(2)).name == archive_name:
            return match.group(1).lower()
    raise ManagerError(f"checksums.txt has no SHA-256 entry for {archive_name}")


def extract_archive(archive: Path, destination: Path) -> None:
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ManagerError(f"unsafe path in ntfy archive: {member.name}")
            if member.issym() or member.islnk() or member.isdev():
                raise ManagerError(
                    f"unsupported link/device in ntfy archive: {member.name}"
                )
        if sys.version_info >= (3, 12):
            tar.extractall(destination, filter="data")
        else:
            # Members were validated above because filter= is unavailable on 3.9.
            tar.extractall(destination)


def extracted_binary(destination: Path) -> Path:
    candidates = [path for path in destination.rglob("ntfy") if path.is_file()]
    if not candidates:
        raise ManagerError("the ntfy release archive did not contain an ntfy binary")
    return min(candidates, key=lambda path: len(path.parts))


def ensure_system_privileges() -> None:
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        raise ManagerError("system mode requires root; rerun with sudo")


def install_release(
    mode: str, config: Path, force: bool = False, quiet: bool = False
) -> Path:
    if mode == "system":
        ensure_system_privileges()
    binary = install_binary_path(mode)

    try:
        release = json.loads(fetch_url(RELEASE_API).decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ManagerError(f"invalid GitHub release metadata: {error}") from error

    tag = release.get("tag_name", "")
    version = tag.lstrip("v")
    if not version:
        raise ManagerError("latest ntfy release has no tag_name")
    archive_name = f"ntfy_{version}_linux_{architecture()}.tar.gz"
    archive_asset = release_asset(release, archive_name)

    if not force and installed_version(binary) == version:
        ensure_config(config, mode)
        save_upstream_snapshot(config)
        if not quiet:
            print(f"[i] ntfy {version} is already installed at {binary}")
        return binary

    checksum_asset = None
    for asset in release.get("assets", []):
        if asset.get("name", "").endswith("checksums.txt"):
            checksum_asset = asset
            break
    if checksum_asset is None:
        raise ManagerError("latest ntfy release does not contain checksums.txt")

    archive_bytes = fetch_url(archive_asset["browser_download_url"])
    checksums = fetch_url(checksum_asset["browser_download_url"]).decode("utf-8")
    expected = checksum_for(checksums, archive_name)
    actual = hashlib.sha256(archive_bytes).hexdigest()
    if actual != expected:
        raise ManagerError(
            f"SHA-256 mismatch for {archive_name}: expected {expected}, got {actual}"
        )

    with tempfile.TemporaryDirectory(prefix="ntfy-config-install-") as temporary:
        work = Path(temporary)
        archive = work / archive_name
        archive.write_bytes(archive_bytes)
        extracted = work / "extracted"
        extracted.mkdir()
        extract_archive(archive, extracted)
        atomic_copy(extracted_binary(extracted), binary, 0o755)

    ensure_config(config, mode)
    save_upstream_snapshot(config)
    if not quiet:
        print(f"[+] Installed ntfy {version} at {binary}")
        print(f"[+] Saved upstream config snapshot at {snapshot_path(config)}")
    return binary


def ensure_binary(mode: str, config: Path, quiet: bool = False) -> Path:
    binary = binary_path(mode)
    if binary.is_file() and os.access(binary, os.X_OK):
        return binary
    return install_release(mode, config, quiet=quiet)


def ntfy_environment(config: Path) -> dict[str, str]:
    environment = os.environ.copy()
    environment["NTFY_CONFIG_FILE"] = str(config)
    return environment


def ntfy_command(
    binary: Path,
    config: Path,
    command: Sequence[str],
    options: Sequence[str] = (),
) -> list:
    if not command:
        raise ValueError("ntfy command must not be empty")
    # Config belongs to the top-level command: serve -c, user -c ... add, etc.
    return [
        str(binary),
        command[0],
        "-c",
        str(config),
        *command[1:],
        *options,
    ]


def run_ntfy(
    binary: Path,
    config: Path,
    command: Sequence[str],
    options: Sequence[str] = (),
    extra_environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    environment = ntfy_environment(config)
    if extra_environment:
        environment.update(extra_environment)
    result = subprocess.run(
        ntfy_command(binary, config, command, options),
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise ManagerError(f"ntfy {' '.join(command)} failed: {detail}")
    return result


def provision_test_identity(binary: Path, config: Path) -> str:
    run_ntfy(
        binary,
        config,
        ("user", "add"),
        ("--role=admin", "--ignore-exists", TEST_USER),
        {"NTFY_PASSWORD": TEST_PASSWORD},
    )
    result = run_ntfy(
        binary,
        config,
        ("token", "add"),
        (f"--label={TEST_TOKEN_LABEL}", TEST_USER),
    )
    output = f"{result.stdout}\n{result.stderr}"
    match = re.search(r"\btk_[A-Za-z0-9_-]+\b", output)
    if not match:
        raise ManagerError("ntfy token add did not return a recognizable token")
    return match.group(0)


def read_pid() -> int | None:
    pid_file = test_state_dir() / "ntfy.pid"
    if not pid_file.is_file():
        return None
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return None
    return pid if pid > 0 else None


def process_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        if stat.rsplit(") ", 1)[1].split()[0] == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


def terminate_test_process(pid: int) -> bool:
    if not process_running(pid):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not process_running(pid):
            return True
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and process_running(pid):
        time.sleep(0.05)
    return not process_running(pid)


def shutdown_test() -> bool:
    pid_file = test_state_dir() / "ntfy.pid"
    pid = read_pid()
    if pid is None:
        pid_file.unlink(missing_ok=True)
        return False
    running = process_running(pid)
    if running:
        terminate_test_process(pid)
    pid_file.unlink(missing_ok=True)
    return running


def write_test_environment(port: int, pid: int, token: str) -> Path:
    env_file = test_state_dir() / "test.env"
    values = {
        "NTFY_TEST_URL": f"http://127.0.0.1:{port}",
        "NTFY_TEST_PORT": str(port),
        "NTFY_TEST_USER": TEST_USER,
        "NTFY_TEST_TOKEN": token,
        "NTFY_TEST_PID": str(pid),
    }
    content = "".join(f'export {key}="{value}"\n' for key, value in values.items())
    atomic_write(env_file, content, 0o600)
    return env_file


def setup_test(binary: Path, config: Path, port: int, json_output: bool) -> int:
    state_dir = test_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    pid_file = state_dir / "ntfy.pid"
    pid = read_pid()

    if pid is not None and process_running(pid):
        if configured_port(config, port) != port:
            raise ManagerError(
                f"test ntfy is already running as PID {pid}; shut it down before "
                "changing the port"
            )
        healthy, detail = health_status(port)
        if not healthy:
            raise ManagerError(f"managed test ntfy PID {pid} is unhealthy: {detail}")
    else:
        pid_file.unlink(missing_ok=True)
        healthy, _ = health_status(port)
        if healthy:
            raise ManagerError(
                f"127.0.0.1:{port} is already serving a healthy HTTP endpoint"
            )
        ensure_config(config, "test", port)
        log_file = state_dir / "ntfy.log"
        with log_file.open("ab") as log_handle:
            process = subprocess.Popen(
                ntfy_command(binary, config, ("serve",)),
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                env=ntfy_environment(config),
                start_new_session=True,
            )
        pid = process.pid
        atomic_write(pid_file, f"{pid}\n", 0o600)
        try:
            wait_for_health(port, process=process)
        except BaseException:
            terminate_test_process(pid)
            pid_file.unlink(missing_ok=True)
            raise

    token = provision_test_identity(binary, config)
    env_file = write_test_environment(port, pid, token)
    result = {
        "base_url": f"http://127.0.0.1:{port}",
        "port": port,
        "pid": pid,
        "state_dir": str(state_dir),
        "user": TEST_USER,
        "token": token,
        "env_file": str(env_file),
    }
    if json_output:
        print(json.dumps(result))
    else:
        print("[+] Test ntfy is healthy")
        for key, value in result.items():
            print(f"  {key}: {value}")
    return 0


def run_systemctl(
    arguments: Sequence[str], check: bool = True
) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["systemctl", *arguments], capture_output=True, text=True, check=False
    )
    if check and result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise ManagerError(f"systemctl {' '.join(arguments)} failed: {detail}")
    return result


def setup_system(binary: Path, config: Path, port: int | None) -> int:
    ensure_system_privileges()
    ensure_config(config, "system", port)
    run_systemctl(("restart", "ntfy"))
    health_port = effective_system_port(config)
    wait_for_health(health_port)
    print(f"[+] System ntfy is active and healthy on 127.0.0.1:{health_port}")
    print("[i] System mode uses existing users/tokens; no test identity was created.")
    return 0


def setup_command(args: argparse.Namespace, config: Path) -> int:
    binary = ensure_binary(args.mode, config, quiet=args.json_output)
    if args.mode == "test":
        return setup_test(
            binary, config, args.port or DEFAULT_TEST_PORT, args.json_output
        )
    return setup_system(binary, config, args.port)


def shutdown_command(args: argparse.Namespace, config: Path) -> int:
    del config
    if args.mode == "test":
        running = shutdown_test()
        print("[+] Test ntfy stopped" if running else "[i] Test ntfy is not running")
    else:
        ensure_system_privileges()
        run_systemctl(("stop", "ntfy"))
        print("[+] System ntfy stopped")
    return 0


def status_command(args: argparse.Namespace, config: Path) -> int:
    binary = binary_path(args.mode)
    binary_ok = binary.is_file() and os.access(binary, os.X_OK)
    if args.mode == "test":
        pid = read_pid()
        running = pid is not None and process_running(pid)
        port = configured_port(config, DEFAULT_TEST_PORT)
        healthy, health_detail = health_status(port)
        print("Mode:   test")
        print(f"Binary: {binary} ({'present' if binary_ok else 'missing'})")
        print(f"PID:    {pid or '-'} ({'running' if running else 'stopped'})")
    else:
        active_result = run_systemctl(("is-active", "ntfy"), check=False)
        running = (
            active_result.returncode == 0 and active_result.stdout.strip() == "active"
        )
        port = effective_system_port(config)
        healthy, health_detail = health_status(port)
        print("Mode:   system")
        print(f"Binary: {binary} ({'present' if binary_ok else 'missing'})")
        print(f"Service: ntfy ({'active' if running else 'inactive'})")
    print(f"Config: {config}")
    print(f"Health: {health_detail}")
    return 0 if binary_ok and running and healthy else 1


def config_command(args: argparse.Namespace, config: Path) -> int:
    if not config.is_file():
        print(f"[-] Active config does not exist: {config}", file=sys.stderr)
        return 1
    upstream = snapshot_path(config)
    active_keys = yaml_keys(config)
    template_keys = yaml_keys(TEMPLATE_PATH)
    upstream_keys = yaml_keys(upstream)
    deprecated = sorted(active_keys - template_keys)
    new_keys = sorted(template_keys - active_keys)
    upstream_new = sorted(upstream_keys - active_keys - template_keys)

    print(f"Active config: {config}")
    print(f"Template:      {TEMPLATE_PATH}")
    print(f"Upstream:      {upstream if upstream.is_file() else '(missing)'}")
    for key in deprecated:
        print(
            f"[!] Key is absent from the canonical template (removed or custom): {key}"
        )
    for key in new_keys:
        print(f"[i] New canonical key not present in active config: {key}")
    for key in upstream_new:
        print(f"[i] New upstream snapshot key not present in active config: {key}")
    if not deprecated and not new_keys and not upstream_new:
        print("[+] No top-level key differences found")
    return 0


def destroy_test(config: Path, purge: bool, custom_config: bool) -> None:
    shutdown_test()
    state_dir = test_state_dir()
    binary = install_binary_path("test")
    if purge:
        shutil.rmtree(state_dir, ignore_errors=True)
        binary.unlink(missing_ok=True)
        if custom_config and config.is_file():
            config.unlink()
            snapshot_path(config).unlink(missing_ok=True)
        return

    binary.unlink(missing_ok=True)
    if state_dir.is_dir():
        for pattern in ("cache.db*", "user.db*"):
            for path in state_dir.glob(pattern):
                if path.is_file() or path.is_symlink():
                    path.unlink()
        for name in ("ntfy.pid", "ntfy.log", "test.env"):
            (state_dir / name).unlink(missing_ok=True)


def destroy_command(args: argparse.Namespace, config: Path) -> int:
    if args.mode == "test":
        destroy_test(config, args.purge, args.config is not None)
        print(
            "[+] Purged test ntfy state"
            if args.purge
            else "[+] Removed test runtime state; preserved server.yml"
        )
        return 0

    ensure_system_privileges()
    try:
        confirmation = input("Type 'destroy' to stop ntfy and remove /etc/ntfy: ")
    except EOFError as error:
        raise ManagerError(
            "system destroy requires interactive confirmation"
        ) from error
    if confirmation != "destroy":
        print("[i] System destroy cancelled")
        return 1
    run_systemctl(("stop", "ntfy"), check=False)
    shutil.rmtree(Path("/etc/ntfy"), ignore_errors=True)
    print("[+] Stopped system ntfy and removed /etc/ntfy")
    print("[i] The OS package and its /var/lib/ntfy data were not removed")
    return 0


def port_number(value: str) -> int:
    try:
        port = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("port must be an integer") from error
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    mode_group = common.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--test",
        "--user",
        dest="mode",
        action="store_const",
        const="test",
        help="operate in unprivileged user/test mode (~/.local)",
    )
    mode_group.add_argument(
        "--system",
        dest="mode",
        action="store_const",
        const="system",
        help="operate in production system mode (/etc/ntfy, /usr/local)",
    )
    common.add_argument(
        "-c", "--config", help="override the mode's default config path"
    )

    install = subparsers.add_parser(
        "install", parents=[common], help="install latest ntfy"
    )
    install.add_argument(
        "-f", "--force", action="store_true", help="reinstall even if current"
    )
    install.set_defaults(handler=install_command)

    setup = subparsers.add_parser(
        "setup", parents=[common], aliases=["start"], help="configure and start ntfy"
    )
    setup.add_argument(
        "--port", type=port_number, help="HTTP port (test default: 2586)"
    )
    setup.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="emit one JSON object (test mode only)",
    )
    setup.set_defaults(handler=setup_command)

    shutdown = subparsers.add_parser(
        "shutdown", parents=[common], aliases=["stop"], help="stop ntfy"
    )
    shutdown.set_defaults(handler=shutdown_command)

    status = subparsers.add_parser("status", parents=[common], help="show ntfy health")
    status.set_defaults(handler=status_command)

    config = subparsers.add_parser(
        "config", parents=[common], help="compare active and upstream config keys"
    )
    config.set_defaults(handler=config_command)

    destroy = subparsers.add_parser(
        "destroy",
        parents=[common],
        aliases=["clean", "cleanup"],
        help="remove ntfy runtime state",
    )
    destroy.add_argument(
        "--all",
        "--purge",
        dest="purge",
        action="store_true",
        help="also remove test configuration and its entire state directory",
    )
    destroy.set_defaults(handler=destroy_command)
    return parser


def install_command(args: argparse.Namespace, config: Path) -> int:
    install_release(args.mode, config, force=args.force)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "json_output", False) and args.mode != "test":
        parser.error("--json is only available with --test")
    try:
        config = resolve_config(args.mode, args.config)
        return args.handler(args, config)
    except ManagerError as error:
        print(f"[-] Error: {error}", file=sys.stderr)
        return 1
    except (OSError, urllib.error.URLError) as error:
        print(f"[-] Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("[-] Interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
