"""ReconnectingBoardLink against the BoardLink contract, plus switch-back and make_board_link."""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from deskbuddy.contracts import BoardLink
from deskbuddy.device.link import ReconnectingBoardLink, make_board_link
from deskbuddy.device.transport import SerialTransport, WifiTransport
from deskbuddy.fakes import FakeTransport
from deskbuddy.paths import RuntimePaths
from tests.contracts.support import real_config, wait_until
from tests.contracts.test_link import BoardLinkContract
from tests.port.test_transport import TOKEN, BoardServer

RETRY = 0.02


class ReconnectingBoardLinkContract(BoardLinkContract, unittest.TestCase):
    def make_link(self, transport: FakeTransport) -> BoardLink:
        return ReconnectingBoardLink([transport], retry_delay=RETRY)


class PreferredTransport(unittest.TestCase):
    def setUp(self) -> None:
        self.usb = FakeTransport(description="usb board")
        self.wifi = FakeTransport(description="wifi board")
        self.ready = 0

    def make(self, usb_check_seconds: float = 0.1) -> ReconnectingBoardLink:
        link = ReconnectingBoardLink([self.usb, self.wifi], retry_delay=RETRY, usb_check_seconds=usb_check_seconds)
        self.addCleanup(link.close)
        link.on_ready = self._on_ready
        return link

    def _on_ready(self) -> None:
        self.ready += 1

    def test_falls_back_then_switches_to_the_preferred_transport(self) -> None:
        self.usb.absent = True
        link = self.make()
        self.assertTrue(wait_until(lambda: self.wifi.is_open and link.connected))
        self.assertTrue(link.send("s idle"))
        self.assertEqual(self.wifi.sent, ["s idle"])
        before = self.ready
        self.usb.absent = False
        self.assertTrue(wait_until(lambda: self.usb.is_open and not self.wifi.is_open), "no switch back")
        self.assertTrue(wait_until(lambda: self.ready > before), "on_ready must fire after switching")
        self.assertTrue(link.send("s done"))
        self.assertEqual(self.usb.sent, ["s done"])
        self.assertEqual(self.wifi.sent, ["s idle"])

    def test_stays_on_the_fallback_while_the_preferred_is_absent(self) -> None:
        self.usb.absent = True
        link = self.make()
        self.assertTrue(wait_until(lambda: link.connected))
        time.sleep(0.35)
        self.assertTrue(self.wifi.is_open)
        self.assertEqual(self.wifi.open_count, 1)

    def test_never_touches_the_fallback_while_on_the_preferred(self) -> None:
        link = self.make()
        self.assertTrue(wait_until(lambda: link.connected))
        time.sleep(0.35)
        self.assertTrue(self.usb.is_open)
        self.assertEqual(self.usb.open_count, 1)
        self.assertEqual(self.wifi.open_count, 0)

    def test_repeated_open_failures_are_logged_once(self) -> None:
        self.usb.absent = True
        self.wifi.absent = True
        with self.assertLogs("deskbuddy.device.link", logging.INFO) as logs:
            link = self.make()
            time.sleep(0.4)
            link.close()
        usb_lines = [line for line in logs.output if "usb board" in line]
        wifi_lines = [line for line in logs.output if "wifi board" in line]
        self.assertEqual(len(usb_lines), 1, logs.output)
        self.assertEqual(len(wifi_lines), 1, logs.output)

    def test_send_never_raises(self) -> None:
        link = self.make()
        self.assertTrue(wait_until(lambda: link.connected))
        self.assertFalse(link.send("s idle\ns done"))
        self.assertEqual(self.usb.sent, [])

    def test_not_started_until_asked(self) -> None:
        link = ReconnectingBoardLink([self.usb], retry_delay=RETRY, start=False)
        self.addCleanup(link.close)
        time.sleep(0.1)
        self.assertEqual(self.usb.open_count, 0)
        link.start()
        self.assertTrue(wait_until(lambda: link.connected))

    def test_callable_candidates_are_rebuilt_each_attempt(self) -> None:
        calls: list[int] = []
        self.usb.absent = True

        def build() -> tuple[FakeTransport, ...]:
            calls.append(1)
            return (self.usb,)

        link = ReconnectingBoardLink(build, retry_delay=RETRY)
        self.addCleanup(link.close)
        self.assertTrue(wait_until(lambda: len(calls) >= 3))
        self.usb.absent = False
        self.assertTrue(wait_until(lambda: link.connected))


class MakeBoardLink(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="desk buddy home ")
        self.addCleanup(folder.cleanup)
        self.paths = RuntimePaths(home=Path(folder.name) / "my home")
        self.paths.ensure()
        self.config = real_config()
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop("DESKBUDDY_PORT", None)

    def write_settings(self, settings: dict[str, str]) -> None:
        self.paths.config_json.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8", newline="\n")

    def make(self) -> ReconnectingBoardLink:
        link = make_board_link(self.config, self.paths, start=False)
        self.addCleanup(link.close)
        return link

    def test_usb_only_without_a_token(self) -> None:
        link = self.make()
        candidates = link.current_candidates()
        self.assertEqual(len(candidates), 1)
        self.assertIsInstance(candidates[0], SerialTransport)

    def test_wifi_added_when_config_json_has_a_token(self) -> None:
        link = self.make()
        self.write_settings({"lump_token": TOKEN})
        candidates = link.current_candidates()
        self.assertEqual([type(c) for c in candidates], [SerialTransport, WifiTransport])
        wifi = self.config.device.wifi
        self.assertEqual(candidates[1].description, f"{wifi.host}:{wifi.command_port}")
        self.assertNotIn(TOKEN, candidates[1].description)

    def test_lump_host_overrides_the_yaml_host(self) -> None:
        self.write_settings({"lump_token": TOKEN, "lump_host": "192.168.1.50"})
        candidates = self.make().current_candidates()
        self.assertEqual(candidates[1].description, f"192.168.1.50:{self.config.device.wifi.command_port}")

    def test_serial_transport_is_kept_while_wifi_is_rebuilt(self) -> None:
        self.write_settings({"lump_token": TOKEN})
        link = self.make()
        first, second = link.current_candidates(), link.current_candidates()
        self.assertIs(first[0], second[0])

    def test_unreadable_config_json_means_usb_only(self) -> None:
        self.paths.config_json.write_text("{not json", encoding="utf-8")
        self.assertEqual(len(self.make().current_candidates()), 1)

    def test_deskbuddy_port_forces_one_com_port(self) -> None:
        self.write_settings({"lump_token": TOKEN})
        os.environ["DESKBUDDY_PORT"] = "COM7"
        candidates = self.make().current_candidates()
        self.assertEqual(len(candidates), 1)
        self.assertIsInstance(candidates[0], SerialTransport)
        self.assertEqual(candidates[0].description, "COM7")

    def test_deskbuddy_port_forces_a_socket_url(self) -> None:
        os.environ["DESKBUDDY_PORT"] = "socket://10.0.0.9:5555"
        candidates = self.make().current_candidates()
        self.assertEqual(len(candidates), 1)
        self.assertIsInstance(candidates[0], WifiTransport)
        self.assertEqual(candidates[0].description, "10.0.0.9:5555")

    def test_forced_socket_connects_and_pairs(self) -> None:
        server = BoardServer()
        self.addCleanup(server.close)
        self.write_settings({"lump_token": TOKEN})
        os.environ["DESKBUDDY_PORT"] = f"socket://127.0.0.1:{server.port}"
        link = make_board_link(self.config, self.paths)
        self.addCleanup(link.close)
        self.assertTrue(wait_until(lambda: link.connected))
        self.assertTrue(link.send("?"))
        expected = f"k {TOKEN}\n?\n".encode("utf-8")
        server.wait_for_bytes(len(expected))
        self.assertEqual(server.lines(), [f"k {TOKEN}", "?"])
        link.close()
        self.assertFalse(link.connected)


if __name__ == "__main__":
    unittest.main()
