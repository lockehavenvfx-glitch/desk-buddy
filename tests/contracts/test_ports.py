"""Contract: which serial port is the board (deskbuddy.device.ports), with no hardware."""
from __future__ import annotations

import dataclasses
import unittest
from typing import Optional

from deskbuddy.contracts import PortInfo
from deskbuddy.device.ports import describe_ports, natural_key, select_board_port, wait_for_board
from deskbuddy.errors import BoardNotFound, TransportError
from deskbuddy.fakes import FakePortScanner
from tests.contracts.support import real_config


def port(device: str, vid: Optional[int] = None, pid: Optional[int] = None, description: str = "") -> PortInfo:
    return PortInfo(device=device, description=description or f"Serial ({device})", vid=vid, pid=pid,
                    serial_number=None, hwid="TEST")


COM1 = port("COM1", description="Communications Port (COM1)")
CH343 = port("COM5", 0x1A86, 0x55D3, "USB-Enhanced-SERIAL CH343 (COM5)")
NATIVE = port("COM9", 0x303A, 0x1001, "USB Serial Device (COM9)")
ARDUINO = port("COM3", 0x2341, 0x0043, "Arduino Uno (COM3)")


class Selection(unittest.TestCase):
    def setUp(self) -> None:
        self.serial = real_config().device.serial
        self.assertIsNone(self.serial.port, "the repo's display.yaml must not force a port")

    def test_picks_the_board_among_other_ports(self) -> None:
        self.assertEqual(select_board_port([COM1, ARDUINO, CH343], self.serial), CH343)

    def test_native_usb_board_is_recognised(self) -> None:
        self.assertEqual(select_board_port([COM1, NATIVE], self.serial), NATIVE)

    def test_earlier_usb_id_wins(self) -> None:
        self.assertEqual(select_board_port([NATIVE, CH343], self.serial), CH343)

    def test_no_match_lists_what_was_seen(self) -> None:
        with self.assertRaises(BoardNotFound) as caught:
            select_board_port([COM1, ARDUINO], self.serial)
        self.assertIsInstance(caught.exception, TransportError)
        self.assertEqual(len(caught.exception.ports), 2)
        self.assertIn("COM1", str(caught.exception))
        self.assertIn("2341:0043", str(caught.exception))

    def test_no_ports_at_all(self) -> None:
        with self.assertRaises(BoardNotFound) as caught:
            select_board_port([], self.serial)
        self.assertIn("no serial ports found", str(caught.exception))

    def test_two_candidates_is_refused(self) -> None:
        twin = dataclasses.replace(CH343, device="COM6")
        with self.assertRaises(BoardNotFound) as caught:
            select_board_port([CH343, twin], self.serial)
        self.assertIn("device.serial.port", str(caught.exception))

    def test_override_wins_and_ignores_case(self) -> None:
        forced = dataclasses.replace(self.serial, port="com3")
        self.assertEqual(select_board_port([CH343, ARDUINO], forced), ARDUINO)

    def test_override_that_is_absent_fails(self) -> None:
        forced = dataclasses.replace(self.serial, port="COM7")
        with self.assertRaises(BoardNotFound) as caught:
            select_board_port([CH343], forced)
        self.assertIn("COM7", str(caught.exception))

    def test_natural_order(self) -> None:
        names = sorted(["COM10", "COM9", "COM1"], key=natural_key)
        self.assertEqual(names, ["COM1", "COM9", "COM10"])

    def test_describe_ports_shows_usb_ids(self) -> None:
        text = describe_ports([CH343, COM1])
        self.assertLess(text.index("COM1"), text.index("COM5"))
        self.assertIn("1A86:55D3", text)
        self.assertIn("CH343", text)


class Rescan(unittest.TestCase):
    """After a reset the board may come back on a different COM number."""

    def setUp(self) -> None:
        self.serial = real_config().device.serial
        self.now = 0.0
        self.scanner = FakePortScanner([COM1])

    def clock(self) -> float:
        return self.now

    def test_finds_the_board_when_it_reappears_elsewhere(self) -> None:
        moved = dataclasses.replace(CH343, device="COM8")

        def sleep(seconds: float) -> None:
            self.now += seconds
            if self.scanner.scans == 3:
                self.scanner.ports.append(moved)

        found = wait_for_board(self.scanner, self.serial, timeout=10, poll_seconds=0.5, clock=self.clock, sleep=sleep)
        self.assertEqual(found.device, "COM8")
        self.assertEqual(self.scanner.scans, 4)

    def test_gives_up_after_the_timeout(self) -> None:
        def sleep(seconds: float) -> None:
            self.now += seconds

        with self.assertRaises(BoardNotFound):
            wait_for_board(self.scanner, self.serial, timeout=2, poll_seconds=0.5, clock=self.clock, sleep=sleep)
        self.assertGreaterEqual(self.scanner.scans, 4)
        self.assertLessEqual(self.scanner.scans, 6)

    def test_scans_once_even_with_zero_timeout(self) -> None:
        self.scanner.ports.append(CH343)
        found = wait_for_board(self.scanner, self.serial, timeout=0, clock=self.clock, sleep=lambda s: None)
        self.assertEqual(found, CH343)


if __name__ == "__main__":
    unittest.main()
