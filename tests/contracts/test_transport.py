"""Contract: DeviceTransport. Applied here to FakeTransport; serial and Wi-Fi subclass the mixin."""
from __future__ import annotations

import threading
import time
import unittest
from typing import Any

from deskbuddy.contracts import LINK_FAKE, LINK_USB, LINK_WIFI, DeviceTransport
from deskbuddy.errors import TransportError
from deskbuddy.fakes import FakeBoard, FakeTransport


class TransportContract:
    """Checks every DeviceTransport must pass.

    A subclass (also deriving unittest.TestCase) provides:
      make_transport()        a new, closed transport wired to a far side the test controls
      make_unopenable()       a transport whose open() must fail
      board_prints(text)      raw text arrives from the far side (may hold several lines)
      lines_written()         the complete lines the far side has received so far
      break_link()            the next read or write on the transport must fail
    Set supports_partial = False only if the far side cannot deliver half a line.
    """

    supports_partial = True
    transport: DeviceTransport

    def make_transport(self) -> DeviceTransport:
        raise NotImplementedError

    def make_unopenable(self) -> DeviceTransport:
        raise NotImplementedError

    def board_prints(self, text: str) -> None:
        raise NotImplementedError

    def lines_written(self) -> list[str]:
        raise NotImplementedError

    def break_link(self) -> None:
        raise NotImplementedError

    def setUp(self: Any) -> None:
        self.transport = self.make_transport()
        self.addCleanup(self.transport.close)

    def test_starts_closed_with_a_fixed_kind(self: Any) -> None:
        self.assertFalse(self.transport.is_open)
        self.assertIn(self.transport.kind, (LINK_USB, LINK_WIFI, LINK_FAKE))
        kind = self.transport.kind
        self.transport.open()
        self.assertTrue(self.transport.is_open)
        self.assertEqual(self.transport.kind, kind)

    def test_open_twice_is_a_no_op(self: Any) -> None:
        self.transport.open()
        self.transport.open()
        self.assertTrue(self.transport.is_open)

    def test_description_is_text(self: Any) -> None:
        self.assertIsInstance(self.transport.description, str)
        self.assertTrue(self.transport.description)

    def test_closed_transport_refuses_io(self: Any) -> None:
        with self.assertRaises(TransportError):
            self.transport.write_line("?")
        with self.assertRaises(TransportError):
            self.transport.read_lines(0.01)

    def test_close_never_raises(self: Any) -> None:
        self.transport.close()
        self.transport.open()
        self.transport.close()
        self.transport.close()
        self.assertFalse(self.transport.is_open)

    def test_reopen_after_close(self: Any) -> None:
        self.transport.open()
        self.transport.close()
        self.transport.open()
        self.transport.write_line("s idle")
        self.assertIn("s idle", self.lines_written())

    def test_unopenable_raises_and_stays_closed(self: Any) -> None:
        transport = self.make_unopenable()
        with self.assertRaises(TransportError):
            transport.open()
        self.assertFalse(transport.is_open)
        transport.close()

    def test_write_sends_one_line(self: Any) -> None:
        self.transport.open()
        before = len(self.lines_written())
        self.transport.write_line("o 1 2 3")
        self.transport.write_line("c FF7A45")
        self.assertEqual(self.lines_written()[before:], ["o 1 2 3", "c FF7A45"])

    def test_write_rejects_line_breaks(self: Any) -> None:
        self.transport.open()
        for text in ("s idle\ns done", "s idle\r", "\n"):
            with self.assertRaises(ValueError):
                self.transport.write_line(text)

    def test_read_returns_clean_lines_in_order(self: Any) -> None:
        self.transport.open()
        self.board_prints("ok colour FF7A45\r\n\r\n   tap  \ngag tap_shock_idle\n")
        lines: list[str] = []
        deadline = time.monotonic() + 2
        while len(lines) < 3 and time.monotonic() < deadline:
            lines.extend(self.transport.read_lines(0.2))
        self.assertEqual(lines, ["ok colour FF7A45", "tap", "gag tap_shock_idle"])

    def test_read_times_out_empty(self: Any) -> None:
        self.transport.open()
        started = time.monotonic()
        self.assertEqual(self.transport.read_lines(0.1), ())
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.05)
        self.assertLess(elapsed, 1.0)

    def test_partial_line_waits_for_its_end(self: Any) -> None:
        if not self.supports_partial:
            self.skipTest("far side delivers whole lines only")
        self.transport.open()
        self.board_prints("ok mode=dir")
        self.assertEqual(self.transport.read_lines(0.1), ())
        self.board_prints("ect\n")
        lines: list[str] = []
        deadline = time.monotonic() + 2
        while not lines and time.monotonic() < deadline:
            lines.extend(self.transport.read_lines(0.2))
        self.assertEqual(lines, ["ok mode=direct"])

    def test_read_wakes_for_a_line_from_another_thread(self: Any) -> None:
        self.transport.open()
        timer = threading.Timer(0.1, self.board_prints, ("resync\n",))
        timer.start()
        self.addCleanup(timer.cancel)
        lines: list[str] = []
        deadline = time.monotonic() + 3
        while not lines and time.monotonic() < deadline:
            lines.extend(self.transport.read_lines(1.0))
        self.assertEqual(lines, ["resync"])

    def test_write_while_another_thread_reads(self: Any) -> None:
        self.transport.open()
        results: list[tuple[str, ...]] = []
        reader = threading.Thread(target=lambda: results.append(self.transport.read_lines(0.5)))
        reader.start()
        time.sleep(0.05)
        self.transport.write_line("h 43200")
        reader.join(3)
        self.assertFalse(reader.is_alive())
        self.assertIn("h 43200", self.lines_written())

    def test_io_failure_closes_the_transport(self: Any) -> None:
        self.transport.open()
        self.break_link()
        with self.assertRaises(TransportError):
            self.transport.write_line("?")
            self.transport.read_lines(0.2)
        self.assertFalse(self.transport.is_open)


class FakeTransportContract(TransportContract, unittest.TestCase):
    supports_partial = False

    def make_transport(self) -> DeviceTransport:
        self.fake = FakeTransport()
        return self.fake

    def make_unopenable(self) -> DeviceTransport:
        transport = FakeTransport()
        transport.fail_open = "no board"
        return transport

    def board_prints(self, text: str) -> None:
        self.fake.feed(text)

    def lines_written(self) -> list[str]:
        return list(self.fake.sent)

    def break_link(self) -> None:
        self.fake.fail_io = "unplugged"


class FakeBoardBehaviour(unittest.TestCase):
    """FakeBoard answers with the firmware's own reply strings (firmware/src/main.cpp)."""

    def setUp(self) -> None:
        self.board = FakeBoard()
        self.transport = FakeTransport(responder=self.board.handle)
        self.transport.open()

    def ask(self, line: str) -> tuple[str, ...]:
        self.transport.write_line(line)
        return self.transport.read_lines(0.05)

    def test_first_word_from_the_bridge_triggers_resync(self) -> None:
        self.assertEqual(self.ask("s working")[0], "resync")
        self.assertNotIn("resync", self.ask("s idle"))

    def test_mood_commands(self) -> None:
        self.ask("?")
        self.assertTrue(self.ask("s working")[0].startswith("ok mode=direct target=working "))
        self.assertEqual(self.ask("s sideways"), ("err unknown mood",))
        self.assertEqual(self.board.mood, "working")

    def test_deer_art_has_no_events(self) -> None:
        self.ask("?")
        self.assertEqual(self.ask("e hello"), ("err unknown event",))
        self.assertEqual(self.ask("e tap"), ("err unknown event",))

    def test_overlay_colour_prep_heartbeat(self) -> None:
        self.ask("?")
        self.assertEqual(self.ask("o 2 1 0"), ("ok overlay working=2 waiting=1 unseen=0",))
        self.assertEqual(self.ask("c ff4b2b"), ("ok colour FF4B2B",))
        self.assertEqual(self.ask("c red"), ("err bad colour",))
        self.assertEqual(self.ask("p 1"), ("ok prep=1",))
        self.assertEqual(self.ask("h 43200"), ())
        self.assertEqual(self.board.clock, 43200)
        self.assertEqual(self.ask("z"), ("err unknown command",))


if __name__ == "__main__":
    unittest.main()
