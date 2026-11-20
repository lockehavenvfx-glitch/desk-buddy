"""The herd end to end: the launcher stack, several Claude Code sessions driven with the real
installed hook command, FakeBoard with four herd slots answering through the board link."""
from __future__ import annotations

import dataclasses
import tempfile
import time
import unittest
from pathlib import Path
from typing import Optional

from tests.contracts.support import FIXTURE_HERD_YAML
from deskbuddy.config import HerdConfig, load_herd
from deskbuddy.dry_run import DryRunStack, Herd
from tests.contracts.support import wait_until

SLOTS = 4
SESSION_A = "aaaa0001-0000-4000-8000-00000000000a"
SESSION_B = "bbbb0002-0000-4000-8000-00000000000b"
SESSION_C = "cccc0003-0000-4000-8000-00000000000c"
WAIT = 5.0
SETTLE = 0.3


def four_slot_herd() -> HerdConfig:
    herd = load_herd(FIXTURE_HERD_YAML)
    slots = (herd.slots * SLOTS)[:SLOTS]
    return dataclasses.replace(herd, enabled=True, slots=slots, min_deer=min(herd.min_deer, SLOTS))


class HerdEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="db herd e2e ", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.stack = DryRunStack(Path(tmp.name) / "with space", herd=four_slot_herd())
        self.stack.start()
        self.addCleanup(self.stack.stop)

    def hook(self, session: str, event: str, **fields: object) -> None:
        done = self.stack.run_session_hook(session, event, **fields)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""), event)

    def expect(self, *states: Optional[str]) -> None:
        """The board's herd becomes `states` (rest empty) and stays so for SETTLE seconds."""
        want: Herd = tuple(states) + (None,) * (SLOTS - len(states))
        board = self.stack.board
        deadline = time.monotonic() + WAIT
        held_since: Optional[float] = None
        while True:
            now = time.monotonic()
            if board.herd == want:
                held_since = now if held_since is None else held_since
                if now - held_since >= SETTLE:
                    return
            else:
                held_since = None
            if now >= deadline:
                self.fail(f"board herd {board.herd}, expected {want}; sent {self.stack.transport.sent}")
            time.sleep(0.02)

    def herd_status(self) -> list[object]:
        herd = self.stack.status()["herd"]
        self.assertIsInstance(herd, list)
        return list(herd)

    def test_sessions_each_get_a_deer(self) -> None:
        stack = self.stack
        self.assertEqual(len(stack.board.herd), SLOTS)
        self.assertTrue(stack.wait_connected(1))
        self.expect()
        self.assertIn("g - - - -", stack.transport.sent)

        self.hook(SESSION_A, "UserPromptSubmit", prompt="first")
        self.expect("working")
        self.hook(SESSION_B, "UserPromptSubmit", prompt="second")
        self.expect("working", "working")

        write: dict[str, object] = {"tool_name": "Write", "tool_input": {"file_path": "C:/a b/c.txt"}}
        self.hook(SESSION_B, "PermissionRequest", **write)
        self.expect("working", "alert")
        self.assertEqual(stack.board.overlay, (1, 1, 0))

        stack.transport.feed(stack.board.tap())          # snoozed: the deer stops asking
        self.expect("working", "idle")
        self.hook(SESSION_B, "PostToolUse", **write)     # answered
        self.expect("working", "working")

        self.hook(SESSION_A, "Stop", stop_hook_active=False)
        self.expect("done", "working")
        stack.clock.advance(stack.done_seconds + 1)
        self.expect("idle", "working")

        self.hook(SESSION_A, "SessionEnd", reason="exit")
        self.expect(None, "working")
        self.hook(SESSION_C, "UserPromptSubmit", prompt="third")
        self.expect("working", "working")                # C took A's freed slot, B kept its place
        self.assertEqual(
            self.herd_status(),
            [
                {"session": SESSION_C[:8], "state": "working"},
                {"session": SESSION_B[:8], "state": "working"},
                None,
                None,
            ],
        )

        mark = stack.mark()
        stack.transport.feed("resync")
        self.assertTrue(
            wait_until(lambda: "g working working - -" in stack.herd_lines_since(mark), timeout=WAIT),
            stack.transport.sent[mark:],
        )

    def test_status_has_one_herd_entry_per_slot(self) -> None:
        self.assertTrue(self.stack.wait_connected(1))
        self.assertEqual(self.herd_status(), [None] * SLOTS)
        status = self.stack.status()
        self.assertEqual(list(status)[-1], "herd")       # added last; upstream's keys unchanged
        self.assertIn("sessions", status)

    def test_server_close_stops_the_herd_thread(self) -> None:
        server = getattr(self.stack, "_server")
        reporter = server.herd
        self.assertTrue(reporter.running)
        self.stack.stop()
        self.assertFalse(reporter.running)


class HerdDisabledEndToEnd(unittest.TestCase):
    def test_no_g_line_when_disabled(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db herd off ", ignore_cleanup_errors=True) as folder:
            herd = dataclasses.replace(four_slot_herd(), enabled=False)
            stack = DryRunStack(Path(folder) / "with space", herd=herd)
            stack.start()
            try:
                self.assertTrue(stack.wait_connected(1))
                done = stack.run_session_hook(SESSION_A, "UserPromptSubmit", prompt="x")
                self.assertEqual(done.returncode, 0)
                self.assertTrue(wait_until(lambda: "s working" in stack.transport.sent))
                time.sleep(SETTLE * 2)
                self.assertEqual(stack.herd_lines_since(0), ())
                self.assertEqual(stack.status()["herd"], [])
                self.assertEqual(stack.board.herd, (None,) * SLOTS)
            finally:
                stack.stop()


if __name__ == "__main__":
    unittest.main()
