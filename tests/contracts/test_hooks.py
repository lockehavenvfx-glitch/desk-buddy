"""Contract: HookInstaller. Mixin only; work package C applies it to the real installer."""
from __future__ import annotations

import http.server
import json
import re
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from deskbuddy.config import AppConfig
from deskbuddy.contracts import HookInstaller
from deskbuddy.errors import HookInstallError
from tests.contracts.support import small_config

# Upstream's eleven events, the two its bridge handles but its installer never registered, and
# the two subagent events the herd reporter uses to know a session still has agents running.
EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest", "PermissionDenied",
          "PostToolUse", "PostToolUseFailure", "Notification", "Elicitation", "ElicitationResult",
          "Stop", "StopFailure", "SessionEnd", "SubagentStart", "SubagentStop")
NO_MATCHER = ("Stop", "UserPromptSubmit", "SubagentStart", "SubagentStop")
UPSTREAM_SHELL_HOOK = ("curl -s -m 1 -o /dev/null -H 'Content-Type: application/json' "
                       "--data-binary @- http://127.0.0.1:{port}/hook || true")
BACKUP_NAME = re.compile(r"^settings\.json\.bak-\d{8}-\d{6}$")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class _Recorder(http.server.BaseHTTPRequestHandler):
    bodies: list[tuple[str, bytes]] = []

    def do_POST(self) -> None:  # noqa: N802 (http.server's naming)
        length = int(self.headers.get("Content-Length", 0) or 0)
        type(self).bodies.append((self.path, self.rfile.read(length)))
        self.send_response(204)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


class HookInstallerContract:
    """Subclass (also a unittest.TestCase) provides:

      make_installer(config) -> HookInstaller   built so that the hook and status line
                                                commands it writes can run in the test
                                                environment (for example on sys.executable).

    `config.bridge.http_port` is a free port chosen per test; nothing else listens on it
    unless the test starts a listener.
    """

    def make_installer(self, config: AppConfig) -> HookInstaller:
        raise NotImplementedError

    def setUp(self: Any) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db hooks ")
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.port = free_port()
        self.config = small_config(root / "cfg", {"bridge.http_port": self.port})
        self.claude = root / "claude config dir"
        self.claude.mkdir()
        self.settings = self.claude / "settings.json"
        self.installer = self.make_installer(self.config)
        self.url = self.config.bridge.url("/hook")

    def write_settings(self: Any, data: object) -> None:
        self.settings.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def read_settings(self: Any) -> Any:
        return json.loads(self.settings.read_text(encoding="utf-8"))

    def backups(self: Any) -> list[Path]:
        return sorted(path for path in self.claude.iterdir() if path.name.startswith("settings.json.bak-"))

    def our_hooks(self: Any, event: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        found = []
        for group in self.read_settings().get("hooks", {}).get(event, []):
            for hook in group.get("hooks", []):
                if self.url in hook.get("args", []) or self.url in hook.get("command", ""):
                    found.append((group, hook))
        return found

    # ---- install

    def test_is_a_hook_installer(self: Any) -> None:
        self.assertIsInstance(self.installer, HookInstaller)

    def test_fresh_install_creates_settings(self: Any) -> None:
        change = self.installer.install(self.claude)
        self.assertEqual(change.settings_path, self.settings)
        self.assertIsNone(change.backup_path)
        self.assertEqual(self.backups(), [])
        for event in EVENTS:
            self.assertIn(event, change.changed)
            self.assertEqual(len(self.our_hooks(event)), 1, event)
        self.assertIn("statusLine", change.changed)

    def test_hooks_use_exec_form(self: Any) -> None:
        self.installer.install(self.claude)
        for event in EVENTS:
            group, hook = self.our_hooks(event)[0]
            self.assertEqual(hook["type"], "command", event)
            self.assertIs(hook["async"], True, event)
            program = hook["command"]
            self.assertTrue(Path(program).is_absolute(), program)
            self.assertNotIn("\\", program)
            self.assertNotIn(" -", program, "arguments belong in args, not in command")
            self.assertIsInstance(hook["args"], list)
            self.assertTrue(all(isinstance(arg, str) for arg in hook["args"]))
            self.assertIn(self.url, hook["args"])
            if event in NO_MATCHER:
                self.assertNotIn("matcher", group, event)
            else:
                self.assertEqual(group.get("matcher"), "*", event)

    def test_file_format(self: Any) -> None:
        self.installer.install(self.claude)
        text = self.settings.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("}\n"))
        self.assertIn('\n  "hooks": {', text)
        self.assertNotIn("\r", text)

    def test_existing_content_is_preserved_and_backed_up(self: Any) -> None:
        original = {
            "model": "opus",
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]}]},
            "voice": {"enabled": True},
        }
        self.write_settings(original)
        before = self.settings.read_bytes()
        change = self.installer.install(self.claude)
        self.assertIsNotNone(change.backup_path)
        self.assertRegex(change.backup_path.name, BACKUP_NAME)
        self.assertEqual(change.backup_path.read_bytes(), before)
        after = self.read_settings()
        self.assertEqual(after["model"], "opus")
        self.assertEqual(after["voice"], {"enabled": True})
        self.assertEqual(after["hooks"]["PreToolUse"][0], original["hooks"]["PreToolUse"][0])
        self.assertEqual(len(after["hooks"]["PreToolUse"]), 2)
        self.assertEqual(list(after)[:3], ["model", "hooks", "voice"])

    def test_second_install_changes_nothing(self: Any) -> None:
        self.write_settings({"model": "opus"})
        self.installer.install(self.claude)
        first = self.settings.read_bytes()
        backups = self.backups()
        change = self.installer.install(self.claude)
        self.assertEqual(change.changed, ())
        self.assertEqual(self.settings.read_bytes(), first)
        self.assertEqual(self.backups(), backups)

    def test_invalid_json_is_never_overwritten(self: Any) -> None:
        self.settings.write_text("{ not json", encoding="utf-8")
        for action in (self.installer.install, self.installer.uninstall):
            with self.assertRaises(HookInstallError):
                action(self.claude)
            self.assertEqual(self.settings.read_text(encoding="utf-8"), "{ not json")

    def test_someone_elses_status_line_is_kept(self: Any) -> None:
        mine = {"type": "command", "command": "my-statusline"}
        self.write_settings({"statusLine": mine})
        change = self.installer.install(self.claude)
        self.assertEqual(self.read_settings()["statusLine"], mine)
        self.assertNotIn("statusLine", change.changed)
        self.assertTrue(change.notes)
        self.installer.uninstall(self.claude)
        self.assertEqual(self.read_settings()["statusLine"], mine)

    # ---- uninstall / restore

    def test_install_then_uninstall_round_trips(self: Any) -> None:
        original = {"model": "opus", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo bye"}]}]}}
        self.write_settings(original)
        self.installer.install(self.claude)
        change = self.installer.uninstall(self.claude)
        self.assertEqual(self.read_settings(), original)
        self.assertEqual(set(change.changed), set(EVENTS) | {"statusLine"})

    def test_uninstall_on_a_fresh_install_leaves_no_trace(self: Any) -> None:
        self.installer.install(self.claude)
        self.installer.uninstall(self.claude)
        self.assertEqual(self.read_settings(), {})

    def test_uninstall_with_nothing_installed(self: Any) -> None:
        self.write_settings({"model": "opus"})
        change = self.installer.uninstall(self.claude)
        self.assertEqual(change.changed, ())
        self.assertEqual(self.read_settings(), {"model": "opus"})
        self.assertEqual(self.backups(), [])

    def test_uninstall_also_removes_upstream_shell_hooks(self: Any) -> None:
        shell = {"hooks": [{"type": "command", "command": UPSTREAM_SHELL_HOOK.format(port=self.port),
                            "async": True, "timeout": 5}]}
        self.write_settings({"hooks": {"Stop": [shell], "PreToolUse": [dict(shell, matcher="*")]}})
        change = self.installer.uninstall(self.claude)
        self.assertEqual(self.read_settings(), {})
        self.assertEqual(set(change.changed), {"Stop", "PreToolUse"})

    def test_restore_puts_a_backup_back(self: Any) -> None:
        self.write_settings({"model": "opus"})
        original = self.settings.read_bytes()
        backup = self.installer.install(self.claude).backup_path
        time.sleep(1.1)                                   # backups are named to the second
        change = self.installer.restore(self.claude, backup)
        self.assertEqual(self.settings.read_bytes(), original)
        self.assertIsNotNone(change.backup_path)
        self.assertNotEqual(change.backup_path, backup)
        self.assertEqual(len(self.backups()), 2)

    # ---- the installed command really runs

    def run_hook(self: Any, event: str, payload: dict[str, Any]) -> subprocess.CompletedProcess[bytes]:
        _, hook = self.our_hooks(event)[0]
        return subprocess.run([hook["command"], *hook["args"]], input=json.dumps(payload).encode(),
                              capture_output=True, timeout=10, cwd=str(self.claude))

    def test_hook_posts_its_stdin_to_the_bridge(self: Any) -> None:
        _Recorder.bodies = []
        server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), _Recorder)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.installer.install(self.claude)
        payload = {"hook_event_name": "Stop", "session_id": "abc", "cwd": "C:/Some Folder/x"}
        result = self.run_hook("Stop", payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(len(_Recorder.bodies), 1)
        path, body = _Recorder.bodies[0]
        self.assertEqual(path, "/hook")
        self.assertEqual(json.loads(body), payload)

    def test_hook_is_silent_and_quick_when_the_bridge_is_down(self: Any) -> None:
        self.installer.install(self.claude)
        started = time.monotonic()
        result = self.run_hook("PreToolUse", {"hook_event_name": "PreToolUse", "session_id": "abc"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"")
        self.assertLess(time.monotonic() - started, 5.0)

    def test_status_line_is_one_shell_neutral_string(self: Any) -> None:
        self.installer.install(self.claude)
        line = self.read_settings()["statusLine"]
        self.assertEqual(line["type"], "command")
        for forbidden in ("\\", "'", "||", "&&", "$", "`", "/dev/null", ">"):
            self.assertNotIn(forbidden, line["command"], forbidden)
        self.assertNotIn("bash", line["command"].lower())
        self.assertNotIn("jq", line["command"].lower().split())
