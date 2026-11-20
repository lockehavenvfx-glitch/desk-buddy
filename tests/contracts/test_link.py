"""Contract: BoardLink, the drop-in for upstream's Device. Mixin only; work package D applies it."""
from __future__ import annotations

from typing import Any

from deskbuddy.contracts import LINK_FAKE, BoardLink
from deskbuddy.fakes import FakeBoard, FakeTransport
from tests.contracts.support import wait_until


class BoardLinkContract:
    """Subclass (also a unittest.TestCase) provides:

      make_link(transport) -> BoardLink   a link whose only transport is `transport`, with
                                          a retry delay of 50 ms or less, already started.

    The mixin drives the link through a FakeTransport, so no hardware is involved.
    """

    def make_link(self, transport: FakeTransport) -> BoardLink:
        raise NotImplementedError

    def setUp(self: Any) -> None:
        self.board = FakeBoard()
        self.transport = FakeTransport(responder=self.board.handle)
        self.ready = 0
        self.lines = []
        self.link = None

    def start(self: Any) -> BoardLink:
        self.link = self.make_link(self.transport)
        self.addCleanup(self.link.close)
        self.link.on_ready = self._on_ready
        self.link.on_line = self.lines.append
        return self.link

    def _on_ready(self: Any) -> None:
        self.ready += 1

    def connect(self: Any) -> BoardLink:
        link = self.start()
        self.assertTrue(wait_until(lambda: link.connected), "the link never connected")
        return link

    def test_is_a_board_link(self: Any) -> None:
        self.assertIsInstance(self.connect(), BoardLink)

    def test_connects_in_the_background(self: Any) -> None:
        link = self.connect()
        self.assertEqual(link.link, LINK_FAKE)

    def test_on_ready_fires_when_the_link_comes_up(self: Any) -> None:
        link = self.make_link(self.transport)
        self.addCleanup(link.close)
        link.on_ready = self._on_ready
        self.transport.feed(self.board.boot_banner())
        self.assertTrue(wait_until(lambda: self.ready >= 1))

    def test_send_writes_one_line(self: Any) -> None:
        link = self.connect()
        self.assertTrue(link.send("s working"))
        self.assertTrue(link.send("h 43200", quiet=True))
        self.assertEqual(self.transport.sent[-2:], ["s working", "h 43200"])
        self.assertTrue(wait_until(lambda: self.board.mood == "working"))

    def test_boot_banner_and_resync_fire_on_ready(self: Any) -> None:
        self.connect()
        self.assertTrue(wait_until(lambda: self.ready >= 1))
        before = self.ready
        self.transport.feed(self.board.boot_banner())
        self.assertTrue(wait_until(lambda: self.ready == before + 1))
        self.transport.feed("resync")
        self.assertTrue(wait_until(lambda: self.ready == before + 2))

    def test_only_taps_and_gags_reach_on_line(self: Any) -> None:
        self.connect()
        self.transport.feed("ok mode=direct target=idle playing=idle(loop) fps=24.0 frames=1 seqs=10")
        self.transport.feed("tap")
        self.transport.feed("err unknown event")
        self.transport.feed("gag tap_shock_idle")
        self.transport.feed("tapestry")
        self.assertTrue(wait_until(lambda: len(self.lines) >= 2))
        wait_until(lambda: len(self.lines) > 2, timeout=0.2)
        self.assertEqual(self.lines, ["tap", "gag tap_shock_idle"])

    def test_a_failing_callback_does_not_stop_the_reader(self: Any) -> None:
        link = self.connect()
        seen: list[str] = []

        def explode(line: str) -> None:
            seen.append(line)
            raise RuntimeError("bug in the bridge")

        link.on_line = explode
        self.transport.feed("tap")
        self.assertTrue(wait_until(lambda: len(seen) == 1))
        self.transport.feed("tap")
        self.assertTrue(wait_until(lambda: len(seen) == 2))
        self.assertTrue(link.connected)

    def test_reconnects_after_the_board_is_unplugged(self: Any) -> None:
        link = self.connect()
        self.assertTrue(wait_until(lambda: self.ready >= 1))
        before = self.ready
        self.transport.fail_io = "device removed"
        self.assertTrue(wait_until(lambda: self.transport.open_count >= 2), "the link did not reopen")
        self.assertTrue(wait_until(lambda: link.connected))
        self.assertTrue(wait_until(lambda: self.ready > before), "on_ready must fire again after a reconnect")
        self.assertTrue(link.send("?"))

    def test_keeps_trying_while_the_board_is_absent(self: Any) -> None:
        self.transport.fail_open = "no board"
        link = self.start()
        self.assertTrue(wait_until(lambda: link.connected), "the link gave up after one failed open")
        self.assertEqual(self.transport.open_count, 1)

    def test_absent_board_then_plugged_in(self: Any) -> None:
        self.transport.absent = True
        link = self.start()
        wait_until(lambda: link.connected, timeout=0.3)
        self.assertFalse(link.connected)
        self.assertIsNone(link.link)
        self.assertFalse(link.send("s idle"))
        self.assertEqual(self.transport.sent, [])
        self.transport.absent = False
        self.assertTrue(wait_until(lambda: link.connected), "the link did not notice the board arriving")
        self.assertTrue(wait_until(lambda: self.ready >= 1))
        self.assertTrue(link.send("s idle"))

    def test_close(self: Any) -> None:
        link = self.connect()
        link.close()
        self.assertFalse(link.connected)
        self.assertIsNone(link.link)
        self.assertFalse(link.send("s idle"))
        self.assertFalse(self.transport.is_open)
        link.close()

    def test_unwired_callbacks_are_tolerated(self: Any) -> None:
        link = self.make_link(self.transport)
        self.addCleanup(link.close)
        self.assertTrue(wait_until(lambda: link.connected))
        self.transport.feed("tap")
        self.transport.feed("resync")
        self.assertTrue(wait_until(lambda: link.send("?")))
        self.assertTrue(link.connected)
