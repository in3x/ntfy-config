import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "admin" / "ntfy-manager.py"
SPEC = importlib.util.spec_from_file_location("ntfy_manager", SCRIPT)
manager = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manager)


def run_cli(home, *arguments, timeout=30):
    environment = os.environ.copy()
    environment["HOME"] = str(home)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, str(SCRIPT), *arguments],
        capture_output=True,
        text=True,
        env=environment,
        timeout=timeout,
        check=False,
    )


class CommandLineTests(unittest.TestCase):
    def test_mode_is_required(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = run_cli(temporary, "setup")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--test", result.stderr)
        self.assertIn("--system", result.stderr)

    def test_modes_are_mutually_exclusive(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = run_cli(temporary, "status", "--test", "--system")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not allowed with argument", result.stderr)

    def test_default_config_resolution(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            with mock.patch.object(manager.Path, "home", return_value=home):
                test_config = manager.resolve_config("test")
                self.assertEqual(
                    test_config,
                    home
                    / ".local"
                    / "share"
                    / "ntfy-config"
                    / "test-instance"
                    / "server.yml",
                )
            self.assertEqual(
                manager.resolve_config("system"), Path("/etc/ntfy/server.yml")
            )

    def test_test_mode_rejects_production_config_paths(self):
        with self.assertRaises(manager.ManagerError):
            manager.resolve_config("test", "/etc/ntfy/server.yml")


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name)
        self.home_patch = mock.patch.object(
            manager.Path, "home", return_value=self.home
        )
        self.home_patch.start()

    def tearDown(self):
        self.home_patch.stop()
        self.temporary.cleanup()

    def test_test_config_is_isolated_and_preserves_custom_keys(self):
        config = manager.test_state_dir() / "server.yml"
        config.parent.mkdir(parents=True)
        config.write_text(
            textwrap.dedent(
                """\
                listen-http: ":80"
                cache-file: "/var/cache/ntfy/cache.db"
                auth-file: "/var/lib/ntfy/user.db"
                custom-key: "preserve-me"
                """
            ),
            encoding="utf-8",
        )

        manager.ensure_config(config, "test", 12345)
        text = config.read_text(encoding="utf-8")

        self.assertEqual(manager.yaml_value(text, "listen-http"), "127.0.0.1:12345")
        self.assertEqual(manager.yaml_value(text, "base-url"), "http://127.0.0.1:12345")
        self.assertEqual(manager.yaml_value(text, "custom-key"), "preserve-me")
        self.assertNotIn("/var/cache/ntfy", text)
        self.assertNotIn("/var/lib/ntfy", text)
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)

    def test_environment_file_contains_connection_values_and_is_private(self):
        manager.test_state_dir().mkdir(parents=True)
        env_file = manager.write_test_environment(2586, 1234, "tk_secret")
        content = env_file.read_text(encoding="utf-8")
        self.assertIn('export NTFY_TEST_URL="http://127.0.0.1:2586"', content)
        self.assertIn('export NTFY_TEST_TOKEN="tk_secret"', content)
        self.assertIn('export NTFY_TEST_PID="1234"', content)
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)

    def test_destroy_preserves_config_unless_purged(self):
        state = manager.test_state_dir()
        state.mkdir(parents=True)
        config = state / "server.yml"
        config.write_text('listen-http: "127.0.0.1:2586"\n', encoding="utf-8")
        for name in ("cache.db", "cache.db-wal", "user.db", "ntfy.log", "test.env"):
            (state / name).write_text("runtime", encoding="utf-8")
        binary = manager.install_binary_path("test")
        binary.parent.mkdir(parents=True)
        binary.write_text("binary", encoding="utf-8")

        manager.destroy_test(config, purge=False, custom_config=False)
        self.assertTrue(config.is_file())
        self.assertFalse(binary.exists())
        self.assertFalse((state / "cache.db").exists())
        self.assertFalse((state / "cache.db-wal").exists())
        self.assertFalse((state / "user.db").exists())

        manager.destroy_test(config, purge=True, custom_config=False)
        self.assertFalse(state.exists())


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name)
        self.home_patch = mock.patch.object(
            manager.Path, "home", return_value=self.home
        )
        self.home_patch.start()

    def tearDown(self):
        self.home_patch.stop()
        self.temporary.cleanup()

    def make_archive(self):
        content = b"#!/bin/sh\necho 'ntfy version 1.2.3'\n"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            member = tarfile.TarInfo("ntfy")
            member.size = len(content)
            member.mode = 0o755
            archive.addfile(member, io.BytesIO(content))
        return buffer.getvalue(), content

    def test_install_verifies_checksum_and_extracts_binary(self):
        archive_bytes, binary_content = self.make_archive()
        archive_name = "ntfy_1.2.3_linux_amd64.tar.gz"
        digest = hashlib.sha256(archive_bytes).hexdigest()
        release = {
            "tag_name": "v1.2.3",
            "assets": [
                {
                    "name": archive_name,
                    "browser_download_url": "https://example.invalid/archive",
                },
                {
                    "name": "checksums.txt",
                    "browser_download_url": "https://example.invalid/checksums",
                },
            ],
        }

        def fake_fetch(url):
            if url == manager.RELEASE_API:
                return json.dumps(release).encode("utf-8")
            if url.endswith("/archive"):
                return archive_bytes
            if url.endswith("/checksums"):
                return f"{digest}  {archive_name}\n".encode()
            raise AssertionError(url)

        config = manager.test_state_dir() / "server.yml"
        with (
            mock.patch.object(manager, "fetch_url", side_effect=fake_fetch),
            mock.patch.object(manager, "architecture", return_value="amd64"),
        ):
            binary = manager.install_release("test", config, quiet=True)

        self.assertEqual(binary.read_bytes(), binary_content)
        self.assertTrue(os.access(binary, os.X_OK))
        self.assertTrue(config.is_file())
        self.assertTrue(manager.snapshot_path(config).is_file())

    def test_checksum_rejects_missing_archive_entry(self):
        with self.assertRaises(manager.ManagerError):
            manager.checksum_for(
                "0" * 64 + "  ntfy_1.2.3_linux_amd64.tar.gz\n",
                "ntfy_1.2.3_linux_arm64.tar.gz",
            )

    def test_archive_path_traversal_is_rejected(self):
        archive_path = self.home / "malicious.tar.gz"
        with tarfile.open(archive_path, "w:gz") as archive:
            content = b"bad"
            member = tarfile.TarInfo("../escape")
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
        with self.assertRaises(manager.ManagerError):
            manager.extract_archive(archive_path, self.home / "extracted")
        self.assertFalse((self.home / "escape").exists())


class CommandIsolationTests(unittest.TestCase):
    def test_serve_command_places_config_after_top_level_command(self):
        self.assertEqual(
            manager.ntfy_command(
                Path("/bin/ntfy"), Path("/tmp/server.yml"), ("serve",)
            ),
            ["/bin/ntfy", "serve", "-c", "/tmp/server.yml"],
        )

    def test_user_and_token_commands_receive_explicit_config(self):
        config = Path("/tmp/isolated-server.yml")
        binary = Path("/tmp/isolated-ntfy")
        results = [
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),
            subprocess.CompletedProcess([], 0, stdout="tk_abc123\n", stderr=""),
        ]
        with mock.patch.object(manager.subprocess, "run", side_effect=results) as run:
            token = manager.provision_test_identity(binary, config)

        self.assertEqual(token, "tk_abc123")
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            command = call.args[0]
            self.assertEqual(command[2:4], ["-c", str(config)])
            self.assertEqual(call.kwargs["env"]["NTFY_CONFIG_FILE"], str(config))
        user_command = run.call_args_list[0].args[0]
        token_command = run.call_args_list[1].args[0]
        self.assertEqual((user_command[1], user_command[4]), ("user", "add"))
        self.assertEqual((token_command[1], token_command[4]), ("token", "add"))
        self.assertEqual(
            run.call_args_list[0].kwargs["env"]["NTFY_PASSWORD"],
            manager.TEST_PASSWORD,
        )


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name)
        self.binary = self.home / ".local" / "bin" / "ntfy"
        self.binary.parent.mkdir(parents=True)
        self.port = self.free_port()
        self.binary.write_text(self.fake_daemon(), encoding="utf-8")
        self.binary.chmod(0o755)

    def tearDown(self):
        run_cli(self.home, "destroy", "--test", "--all", timeout=15)
        self.temporary.cleanup()

    @staticmethod
    def free_port():
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            return listener.getsockname()[1]

    @staticmethod
    def fake_daemon():
        return textwrap.dedent(
            f"""\
            #!{sys.executable}
            import sys
            from http.server import BaseHTTPRequestHandler, HTTPServer
            from pathlib import Path

            arguments = sys.argv[1:]
            config = None
            if "-c" in arguments:
                config_index = arguments.index("-c")
                config = Path(arguments[config_index + 1])
                arguments = arguments[:config_index] + arguments[config_index + 2:]
            if arguments and arguments[0] == "serve":
                port = 2586
                for line in config.read_text(encoding="utf-8").splitlines():
                    if line.startswith("listen-http:"):
                        value = line.split(":", 1)[1].strip().strip("'\\\"")
                        port = int(value.rsplit(":", 1)[1])
                class Handler(BaseHTTPRequestHandler):
                    def do_GET(self):
                        if self.path == "/v1/health":
                            self.send_response(200)
                            self.end_headers()
                            self.wfile.write(b'{{"status":"ok"}}')
                        else:
                            self.send_response(404)
                            self.end_headers()
                    def log_message(self, *args):
                        pass
                HTTPServer(("127.0.0.1", port), Handler).serve_forever()
            elif arguments and arguments[0] == "user":
                sys.exit(0)
            elif arguments and arguments[0] == "token":
                print("tk_integration_token")
            elif arguments and arguments[0] == "--version":
                print("ntfy version 1.2.3")
            else:
                sys.exit(2)
            """
        )

    def test_setup_status_shutdown_and_destroy_lifecycle(self):
        setup = run_cli(
            self.home,
            "setup",
            "--test",
            "--port",
            str(self.port),
            "--json",
        )
        self.assertEqual(setup.returncode, 0, setup.stderr)
        connection = json.loads(setup.stdout)
        self.assertEqual(connection["base_url"], f"http://127.0.0.1:{self.port}")
        self.assertEqual(connection["token"], "tk_integration_token")
        env_file = Path(connection["env_file"])
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)

        status = run_cli(self.home, "status", "--test")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertIn("HTTP 200", status.stdout)

        shutdown = run_cli(self.home, "shutdown", "--test")
        self.assertEqual(shutdown.returncode, 0, shutdown.stderr)
        stopped = run_cli(self.home, "status", "--test")
        self.assertEqual(stopped.returncode, 1)

        config = (
            self.home
            / ".local"
            / "share"
            / "ntfy-config"
            / "test-instance"
            / "server.yml"
        )
        destroy = run_cli(self.home, "destroy", "--test")
        self.assertEqual(destroy.returncode, 0, destroy.stderr)
        self.assertTrue(config.is_file())
        self.assertFalse(self.binary.exists())

        purge = run_cli(self.home, "destroy", "--test", "--all")
        self.assertEqual(purge.returncode, 0, purge.stderr)
        self.assertFalse(config.parent.exists())


class SiteProfileTests(unittest.TestCase):
    def test_create_and_merge_profile_preserves_site_values(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            (repo / "admin").mkdir()
            (repo / "conf").mkdir()
            (repo / "site-conf").mkdir()
            script = repo / "admin" / "site-profile.sh"
            shutil.copyfile(REPO_ROOT / "admin" / "site-profile.sh", script)
            template = repo / "conf" / "server.yml.example"
            shutil.copyfile(REPO_ROOT / "conf" / "server.yml.example", template)

            created = subprocess.run(
                ["bash", str(script), "site-a"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(created.returncode, 0, created.stderr)
            profile = repo / "site-conf" / "site-a" / "server.yml"
            customized = profile.read_text(encoding="utf-8").replace(
                'base-url: ""', 'base-url: "https://ntfy.example.invalid"'
            )
            profile.write_text(customized, encoding="utf-8")
            with template.open("a", encoding="utf-8") as handle:
                handle.write('new-upstream-key: "new-value"\n')

            merged = subprocess.run(
                ["bash", str(script), "site-a"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(merged.returncode, 0, merged.stderr)
            result = profile.read_text(encoding="utf-8")
            self.assertIn('base-url: "https://ntfy.example.invalid"', result)
            self.assertIn('new-upstream-key: "new-value"', result)
            self.assertEqual(len(list(profile.parent.glob("server.yml.bak.*"))), 1)


if __name__ == "__main__":
    unittest.main()
