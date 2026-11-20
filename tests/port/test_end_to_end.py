"""End to end with no board: the launcher stack, the installed hooks run as real subprocesses,
the ReconnectingBoardLink over a FakeTransport answered by FakeBoard."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from deskbuddy.contracts import LINK_FAKE
from deskbuddy.dry_run import SESSION_ID, DryRunStack
from deskbuddy.hooks import EVENTS, HOOK_MODULE, SETTINGS_NAME
from tests.contracts.support import wait_until


class EndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="db e2e ", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.stack = DryRunStack(Path(tmp.name) / "with space")
        self.stack.start()
        self.addCleanup(self.stack.stop)
        self.colour = self.stack.default_colour

    # ---------------------------------------------------------------- helpers

    def expect(self, mark: int, mood: str, lines: Sequence[str]) -> None:
        held, seen_mood, seen = self.stack.wait_for(mark, mood, lines)
        self.assertTrue(
            held,
            f"expected board mood {mood} and sent {list(lines)}; got {seen_mood} and {list(seen)}"
            f" (all sent: {self.stack.transport.sent};"
            f" requests the bridge failed on: {self.stack.request_errors})",
        )

    def step(self, action: Callable[[], None], mood: str, lines: Sequence[str]) -> None:
        mark = self.stack.mark()
        errors = self.stack.request_error_mark()
        action()
        self.expect(mark, mood, lines)
        self.assertEqual(self.stack.request_errors_since(errors), ())

    def hook(self, event: str, **fields: object) -> Callable[[], None]:
        def run() -> None:
            done = self.stack.run_hook(event, **fields)
            self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""), event)

        return run

    def post(self, path: str, body: bytes) -> tuple[int, bytes]:
        return self.stack.request("POST", path, body)

    def session(self, status: dict[str, Any]) -> Optional[dict[str, Any]]:
        return status["sessions"].get(SESSION_ID[:8])

    # ---------------------------------------------------------------- the test

    def test_a_claude_code_session_drives_the_fake_board(self) -> None:
        stack = self.stack
        board = stack.board
        colour = self.colour

        # Hooks are installed in exec form, pointing at this interpreter and the ephemeral port.
        settings = json.loads((stack.config_dir / SETTINGS_NAME).read_text(encoding="utf-8"))
        self.assertEqual(sorted(settings["hooks"]), sorted(EVENTS))
        url = f"http://{stack.config.bridge.http_host}:{stack.port}/hook"
        interpreter = Path(sys.executable).as_posix()
        self.assertEqual(stack.hooks["Stop"], (interpreter, "-m", HOOK_MODULE, url))

        # Plugged in: the link comes up, the board answers "resync", the bridge sends everything.
        self.assertTrue(stack.wait_connected(1))
        self.expect(0, "idle", ["s idle", f"c {colour}", "o 0 0 0", "p 0"])
        def heartbeat() -> bool:
            return any(line.startswith("h ") for line in stack.transport.sent)

        self.assertTrue(wait_until(heartbeat), "no heartbeat from the bridge's 1 s tick")

        # SessionStart after a long quiet: "hello", which deer art does not have.
        mark = stack.reply_mark()
        self.step(self.hook("SessionStart", source="startup"), "idle", ["e hello"])
        self.assertIn("err unknown event", stack.board_said_since(mark))
        self.assertEqual(board.played, [])

        self.step(self.hook("UserPromptSubmit", prompt="go"), "working", ["s working", "o 1 0 0"])
        status = stack.status()
        self.assertEqual(status["mood"], "working")
        self.assertEqual(status["sent"], "working")
        self.assertEqual(status["counts"], {"alert": 0, "working": 1, "unseen": 0})
        self.assertEqual((status["device"], status["link"]), (True, LINK_FAKE))
        self.assertEqual(status["app_watcher"], None)
        self.assertEqual(status["focus"]["claude_in_front"], False)
        session = self.session(status)
        assert session is not None
        self.assertEqual((session["state"], session["cwd"]), ("working", str(stack.project)))
        self.assertEqual(session["account"], "personal")

        bash: dict[str, object] = {"tool_name": "Bash", "tool_input": {"command": "dir"}}
        self.step(self.hook("PreToolUse", **bash), "working", [])
        self.step(self.hook("PostToolUse", **bash), "working", [])

        target = {"file_path": "C:/a b/c.txt"}
        write: dict[str, object] = {"tool_name": "Write", "tool_input": target}
        self.step(self.hook("PermissionRequest", **write), "alert", ["s alert", "o 0 1 0"])
        self.assertEqual(stack.status()["counts"], {"alert": 1, "working": 0, "unseen": 0})

        # A tap while a session needs you snoozes it: awake, the amber count stays.
        self.step(lambda: stack.transport.feed(board.tap()), "awake", ["s awake"])
        self.assertEqual(board.overlay, (0, 1, 0))

        self.step(self.hook("PostToolUse", **write), "working", ["s working", "o 1 0 0"])

        # /play: an unknown name is 404 and sends nothing; a gag is sent, the board refuses it
        # (deer art has no events), and the bridge still answers 200.
        def play_unknown() -> None:
            no_such = (404, b"no such animation (GET /play lists them)")
            self.assertEqual(self.post("/play", b"nope"), no_such)

        self.step(play_unknown, "working", [])
        mark = stack.reply_mark()
        def play_disco() -> None:
            self.assertEqual(self.post("/play", b"disco"), (200, b"ok"))

        self.step(play_disco, "working", ["e tap_disco"])
        self.assertIn(("e tap_disco", ("err unknown event",)), stack.replies[mark:])

        # The board says resync: everything is sent again.
        resend_working = ["s working", f"c {colour}", "o 1 0 0", "p 0"]
        self.step(lambda: stack.transport.feed("resync"), "working", resend_working)

        # Unplug and replug: the link reopens the transport and the bridge resends.
        opens = stack.transport.open_count

        def unplug() -> None:
            stack.transport.fail_io = "cable pulled"
            self.assertTrue(stack.wait_connected(opens + 1))

        self.step(unplug, "working", resend_working)
        self.assertEqual(stack.transport.open_count, opens + 1)

        # /cmd goes straight to the board.
        def command() -> None:
            self.assertEqual(self.post("/cmd", b"s done"), (200, b"ok"))

        self.step(command, "done", ["s done"])

        # Stop: done, then after the celebration "awake" (finished, not yet seen).
        self.step(self.hook("Stop", stop_hook_active=False), "done", ["s done", "o 0 0 1"])
        self.assertEqual(stack.status()["mood"], "done")
        # The jump also passes the bridge's re-send 8 s after an event, so all of it goes out.
        self.step(
            lambda: stack.clock.advance(stack.done_seconds + 1),
            "awake",
            ["s awake", f"c {colour}", "o 0 0 1", "p 0"],
        )
        status = stack.status()
        self.assertEqual((status["mood"], status["sent"]), ("awake", "awake"))
        self.assertEqual(status["counts"], {"alert": 0, "working": 0, "unseen": 1})
        session = self.session(status)
        assert session is not None
        self.assertEqual(session["state"], "done")

        self.step(self.hook("SessionEnd", reason="exit"), "idle", ["s idle", "o 0 0 0"])
        status = stack.status()
        self.assertIsNone(self.session(status))
        self.assertEqual(status["counts"], {"alert": 0, "working": 0, "unseen": 0})

        # Link closed: /cmd and /play answer 503, /status says no device.
        stack.link.close()
        self.assertEqual(self.post("/cmd", b"s working"), (503, b"board not connected"))
        self.assertEqual(self.post("/play", b"tap"), (503, b"board not connected"))
        status = stack.status()
        self.assertEqual((status["device"], status["link"]), (False, None))
        self.assertEqual(board.mood, "idle")

    def test_hook_with_the_bridge_gone_is_silent(self) -> None:
        self.stack.stop()
        done = self.stack.run_hook("UserPromptSubmit", prompt="anyone there?")
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""))


if __name__ == "__main__":
    unittest.main()
