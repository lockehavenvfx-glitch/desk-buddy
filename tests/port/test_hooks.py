"""Work package C: SettingsHookInstaller, hook_client and statusline."""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional

from deskbuddy.config import AppConfig, repo_root
from deskbuddy.contracts import HookInstaller
from deskbuddy.hooks import EVENTS, SettingsHookInstaller, windows_short_path
from tests.contracts.support import small_config
from tests.contracts.test_hooks import HookInstallerContract, free_port

PYTHON = Path(sys.executable)
REPO = repo_root()
SAMPLE_STATUS: dict[str, Any] = {
    "model": {"id": "claude-opus-4-7", "display_name": "Opus 4.7"},
    "transcript_path": "C:/Users/someone/.claude/projects/x/abc.jsonl",
    "rate_limits": {
        "five_hour": {"used_percentage": 42.9, "resets_at": 1767225600},
        "seven_day": {"used_percentage": 7, "resets_at": 1767225600},
    },
}
EXPECTED_LINE = "Opus 4.7 \u00b7 5h 42% \u00b7 week 7%\n".encode("utf-8")


class _Recorder(http.server.BaseHTTPRequestHandler):
    requests: list[tuple[str, str, bytes]] = []

    def do_POST(self) -> None:  # noqa: N802 (http.server's naming)
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length)
        type(self).requests.append((self.path, self.headers.get("Content-Type", ""), body))
        self.send_response(204)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


def _start_recorder(test: unittest.TestCase, port: int) -> None:
    _Recorder.requests = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), _Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)


def _git_bash() -> Optional[Path]:
    """Git for Windows' bash.exe (never the WSL launcher that may be first on PATH)."""
    git = shutil.which("git")
    if git is None:
        return None
    for parent in Path(git).resolve().parents:
        candidate = parent / "bin" / "bash.exe"
        if candidate.is_file() and (parent / "cmd").is_dir():
            return candidate
    return None


def _powershell() -> Optional[Path]:
    found = shutil.which("powershell") or shutil.which("pwsh")
    return Path(found) if found else None


class SettingsHookInstallerContractTest(HookInstallerContract, unittest.TestCase):
    def make_installer(self, config: AppConfig) -> HookInstaller:
        return SettingsHookInstaller(config.bridge, PYTHON)


class _TempCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="db port hooks ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.port = free_port()
        self.config = small_config(self.root / "cfg", {"bridge.http_port": self.port})
        self.claude = self.root / "claude config"
        self.claude.mkdir()
        self.settings = self.claude / "settings.json"

    def run_module(
        self, module: str, args: list[str], stdin: bytes, env: Optional[dict[str, str]] = None
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [str(PYTHON), "-m", module, *args], input=stdin, capture_output=True, timeout=20,
            cwd=str(self.claude), env=env,
        )

    def read(self) -> Any:
        return json.loads(self.settings.read_text(encoding="utf-8"))

    def backups(self) -> list[Path]:
        return sorted(p for p in self.claude.iterdir() if p.name.startswith("settings.json.bak-"))


class HookClientTest(_TempCase):
    def hook(self, stdin: bytes, url: Optional[str] = None) -> subprocess.CompletedProcess[bytes]:
        args = [] if url == "" else [url or self.config.bridge.url("/hook")]
        return self.run_module("deskbuddy.hook_client", args, stdin)

    def assert_silent(self, result: subprocess.CompletedProcess[bytes]) -> None:
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"")

    def test_bridge_up_gets_the_exact_bytes_as_json(self) -> None:
        _start_recorder(self, self.port)
        payload = json.dumps({"hook_event_name": "Stop", "session_id": "s", "cwd": "C:/Ünï cödé"})
        result = self.hook(payload.encode("utf-8"))
        self.assert_silent(result)
        self.assertEqual(_Recorder.requests, [("/hook", "application/json", payload.encode("utf-8"))])

    def test_bridge_down_is_silent_and_quick(self) -> None:
        started = time.monotonic()
        result = self.hook(b'{"hook_event_name": "Stop", "session_id": "s"}')
        elapsed = time.monotonic() - started
        self.assert_silent(result)
        self.assertLess(elapsed, 1.0)       # docs/PORT_PLAN.md 5.3 item 3

    def test_empty_stdin_posts_nothing(self) -> None:
        _start_recorder(self, self.port)
        self.assert_silent(self.hook(b""))
        self.assertEqual(_Recorder.requests, [])

    def test_garbage_stdin_is_forwarded_and_silent(self) -> None:
        _start_recorder(self, self.port)
        self.assert_silent(self.hook(b"\xff\xfe not json"))
        self.assertEqual(len(_Recorder.requests), 1)

    def test_bad_or_missing_url_is_silent(self) -> None:
        for url in ("", "nonsense", "https://127.0.0.1:1/hook", "http://127.0.0.1:notaport/hook",
                    "http://127.0.0.1:99999/hook"):
            with self.subTest(url=url):
                self.assert_silent(self.hook(b"{}", url))


class StatusLineTest(_TempCase):
    def statusline(
        self, status: object, env: Optional[dict[str, str]] = None
    ) -> subprocess.CompletedProcess[bytes]:
        stdin = status if isinstance(status, bytes) else json.dumps(status).encode("utf-8")
        return self.run_module(
            "deskbuddy.statusline", [self.config.bridge.url("/usage")], stdin, env
        )

    def test_full_line_is_utf8_whatever_the_console_encoding(self) -> None:
        env = dict(os.environ, PYTHONIOENCODING="ascii", PYTHONUTF8="0")
        result = self.statusline(SAMPLE_STATUS, env)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, EXPECTED_LINE)
        self.assertEqual(result.stderr, b"")

    def test_without_rate_limits_only_the_model(self) -> None:
        status = {"model": {"display_name": "Sonnet"}}
        self.assertEqual(self.statusline(status).stdout, b"Sonnet\n")

    def test_missing_parts_are_omitted(self) -> None:
        status = {"rate_limits": {"seven_day": {"used_percentage": 99.99}, "five_hour": {}}}
        self.assertEqual(self.statusline(status).stdout, b"week 99%\n")
        self.assertEqual(self.statusline({}).stdout, b"\n")

    def test_bridge_up_receives_the_status_json(self) -> None:
        _start_recorder(self, self.port)
        result = self.statusline(SAMPLE_STATUS)
        self.assertEqual(result.stdout, EXPECTED_LINE)
        self.assertEqual(len(_Recorder.requests), 1)
        path, content_type, body = _Recorder.requests[0]
        self.assertEqual((path, content_type), ("/usage", "application/json"))
        self.assertEqual(json.loads(body), SAMPLE_STATUS)

    def test_bridge_down_is_quick_and_silent(self) -> None:
        started = time.monotonic()
        result = self.statusline(SAMPLE_STATUS)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, EXPECTED_LINE, b""))

    def test_empty_and_garbage_stdin_print_nothing(self) -> None:
        for stdin in (b"", b"{ nope", b"\xff\xfe", b"[1, 2]"):
            with self.subTest(stdin=stdin):
                result = self.statusline(stdin)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))


class StatusLineCommandTest(_TempCase):
    """The installed status line string, run the way Claude Code runs it on Windows."""

    def run_in_shells(self, command: str, env: Optional[dict[str, str]] = None) -> int:
        shells: list[list[str]] = []
        bash = _git_bash()
        if bash is not None:
            shells.append([str(bash), "-c", command])
        powershell = _powershell()
        if powershell is not None:
            shells.append([str(powershell), "-NoProfile", "-NonInteractive", "-Command", command])
        if not shells:
            self.skipTest("neither Git Bash nor PowerShell is installed")
        for shell in shells:
            with self.subTest(shell=shell[0]):
                result = subprocess.run(
                    shell, input=json.dumps(SAMPLE_STATUS).encode("utf-8"), capture_output=True,
                    timeout=60, cwd=str(self.claude), env=env,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.replace(b"\r\n", b"\n"), EXPECTED_LINE)
        return len(shells)

    @unittest.skipUnless(sys.platform == "win32", "Windows shells")
    def test_installed_command_runs_under_git_bash_and_powershell(self) -> None:
        _start_recorder(self, self.port)
        SettingsHookInstaller(self.config.bridge, PYTHON).install(self.claude)
        shells = self.run_in_shells(self.read()["statusLine"]["command"])
        self.assertEqual([r[0] for r in _Recorder.requests], ["/usage"] * shells)

    def test_interpreter_with_a_space_and_no_short_name_skips_the_status_line(self) -> None:
        interpreter = Path("C:/Program Files/Some Python/pythonw.exe")
        installer = SettingsHookInstaller(self.config.bridge, interpreter, short_path=lambda p: None)
        change = installer.install(self.claude)
        settings = self.read()
        self.assertNotIn("statusLine", settings)
        self.assertNotIn("statusLine", change.changed)
        self.assertTrue(any("status line was not installed" in note for note in change.notes))
        hook = settings["hooks"]["Stop"][0]["hooks"][0]
        self.assertEqual(hook["command"], "C:/Program Files/Some Python/pythonw.exe")
        self.assertEqual(installer.install(self.claude).changed, ())

    def test_interpreter_with_a_space_uses_the_short_name(self) -> None:
        interpreter = Path("C:/Program Files/Some Python/pythonw.exe")
        short = Path("C:/PROGRA~1/SOMEPY~1/pythonw.exe")
        installer = SettingsHookInstaller(self.config.bridge, interpreter, short_path=lambda p: short)
        change = installer.install(self.claude)
        self.assertIn("statusLine", change.changed)
        command = self.read()["statusLine"]["command"]
        self.assertEqual(
            command, f"C:/PROGRA~1/SOMEPY~1/pythonw.exe -m deskbuddy.statusline "
            f"{self.config.bridge.url('/usage')}",
        )

    def test_other_shell_characters_are_refused_too(self) -> None:
        for name in ("O'Brien", "a&b", "x$y", "p(1)"):
            with self.subTest(name=name):
                interpreter = Path("C:/") / name / "python.exe"
                installer = SettingsHookInstaller(
                    self.config.bridge, interpreter, short_path=lambda p: None
                )
                command, problem = installer.status_line_command()
                self.assertIsNone(command)
                self.assertIsNotNone(problem)

    @unittest.skipUnless(sys.platform == "win32", "8.3 names and Windows shells")
    def test_real_interpreter_in_a_folder_with_a_space(self) -> None:
        folder = self.root / "py with space"
        folder.mkdir()
        venv_cfg = PYTHON.parent.parent / "pyvenv.cfg"
        if not venv_cfg.is_file():
            self.skipTest("tests are not running from a venv")
        shutil.copy2(PYTHON, folder / PYTHON.name)
        shutil.copy2(venv_cfg, folder / "pyvenv.cfg")
        interpreter = folder / PYTHON.name
        if windows_short_path(interpreter) is None:
            self.skipTest("this volume has no 8.3 names")
        installer = SettingsHookInstaller(self.config.bridge, interpreter)
        change = installer.install(self.claude)
        self.assertIn("statusLine", change.changed)
        settings = self.read()
        command = settings["statusLine"]["command"]
        self.assertNotIn(" ", command.split(" -m ")[0])
        env = dict(os.environ, PYTHONPATH=str(REPO))
        _start_recorder(self, self.port)
        self.run_in_shells(command, env)
        hook = settings["hooks"]["Stop"][0]["hooks"][0]
        self.assertIn(" ", hook["command"])
        result = subprocess.run(
            [hook["command"], *hook["args"]], input=b'{"hook_event_name": "Stop"}',
            capture_output=True, timeout=20, cwd=str(self.claude), env=env,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))
        self.assertIn("/hook", [r[0] for r in _Recorder.requests])


class InstallerBehaviourTest(_TempCase):
    def installer(self, interpreter: Path = PYTHON) -> SettingsHookInstaller:
        return SettingsHookInstaller(self.config.bridge, interpreter)

    def test_uninstall_keeps_other_hooks_sharing_our_group(self) -> None:
        self.installer().install(self.claude)
        settings = self.read()
        settings["hooks"]["Stop"][0]["hooks"].append({"type": "command", "command": "echo mine"})
        self.settings.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        self.installer().uninstall(self.claude)
        self.assertEqual(
            self.read(), {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}
        )

    def test_install_replaces_a_stale_interpreter_and_upstream_shell_hooks(self) -> None:
        self.installer(Path("C:/old/venv/Scripts/pythonw.exe")).install(self.claude)
        change = self.installer().install(self.claude)
        self.assertEqual(set(change.changed), set(EVENTS) | {"statusLine"})
        for event in EVENTS:
            groups = self.read()["hooks"][event]
            self.assertEqual(len(groups), 1, event)
            self.assertEqual(groups[0]["hooks"][0]["command"], PYTHON.as_posix())

    def test_restore_works_when_settings_is_broken(self) -> None:
        self.settings.write_text('{"model": "opus"}\n', encoding="utf-8")
        backup = self.installer().install(self.claude).backup_path
        assert backup is not None
        self.settings.write_text("{ broken", encoding="utf-8")
        time.sleep(1.1)
        change = self.installer().restore(self.claude, backup)
        self.assertEqual(self.read(), {"model": "opus"})
        assert change.backup_path is not None
        self.assertEqual(change.backup_path.read_text(encoding="utf-8"), "{ broken")

    def test_dry_run_changes_nothing(self) -> None:
        self.settings.write_text('{"model": "opus"}\n', encoding="utf-8")
        before = self.settings.read_bytes()
        change = SettingsHookInstaller(self.config.bridge, PYTHON, dry_run=True).install(self.claude)
        self.assertIn("Stop", change.changed)
        self.assertIsNone(change.backup_path)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(self.backups(), [])


class CommandLineTest(_TempCase):
    def cli(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        home = self.root / "runtime home"
        scripts = home / "venv" / "Scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        (scripts / "pythonw.exe").write_bytes(b"")          # only has to exist
        env = dict(os.environ, DESKBUDDY_HOME=str(home), DESKBUDDY_CONFIG_DIR=str(self.root / "cfg"))
        return self.run_module(
            "deskbuddy.hooks", ["--config-dir", str(self.claude), *args], b"", env
        )

    def test_dry_run_changes_nothing(self) -> None:
        self.settings.write_text('{"model": "opus"}\n', encoding="utf-8")
        before = self.settings.read_bytes()
        result = self.cli("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"Would change: SessionStart", result.stdout)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.claude.iterdir()), ["settings.json"])

    def test_install_uninstall_restore(self) -> None:
        self.settings.write_text('{"model": "opus"}\n', encoding="utf-8")
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        hook = self.read()["hooks"]["Stop"][0]["hooks"][0]
        self.assertTrue(hook["command"].endswith("/runtime home/venv/Scripts/pythonw.exe"))
        self.assertIn(self.config.bridge.url("/hook"), hook["args"])
        dry = self.cli("--uninstall", "--dry-run")
        self.assertIn(b"Would change:", dry.stdout)
        self.assertIn("hooks", self.read())
        self.assertEqual(self.cli("--uninstall").returncode, 0)
        self.assertEqual(self.read(), {"model": "opus"})
        backup = self.backups()[0]
        time.sleep(1.1)
        self.assertEqual(self.cli("--restore", str(backup)).returncode, 0)
        self.assertEqual(self.read(), {"model": "opus"})

    def test_invalid_json_fails_with_one_line(self) -> None:
        self.settings.write_text("{ nope", encoding="utf-8")
        result = self.cli()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(result.stderr.strip().splitlines()), 1)
        self.assertEqual(self.settings.read_text(encoding="utf-8"), "{ nope")


if __name__ == "__main__":
    unittest.main()
