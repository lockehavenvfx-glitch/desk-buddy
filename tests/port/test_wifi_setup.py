"""deskbuddy.wifi_setup against FakeTransport: the w/W exchange, secrets, TZ, netsh, host fallback."""
from __future__ import annotations

import contextlib
import io
import json
import logging
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Optional, Sequence

from deskbuddy.config import AppConfig, SerialConfig
from deskbuddy.contracts import DeviceTransport, PortInfo, PortScanner
from deskbuddy.fakes import FakePortScanner, FakeServiceManager, FakeTransport
from deskbuddy.wifi_setup import (
    WINDOWS_TZ_TO_POSIX,
    WifiDeps,
    WifiOptions,
    WifiTiming,
    current_ssid,
    host_resolves_ipv4,
    load_runtime_config,
    parse_netsh_ssid,
    parse_wifi_status,
    posix_tz_for,
    run_wifi_setup,
)
from tests.contracts.support import real_config

PASSWORD = "s3cret-Pa55-word!"
SSID = "Home Net"
BOARD_IP = "192.168.1.77"
BOARD = PortInfo("COM3", "USB-Enhanced-SERIAL CH343 (COM3)", 0x1A86, 0x55D3, None, "USB VID:PID=1A86:55D3")
FAST = WifiTiming(boot=0.05, confirm=0.3, rejoin=0.05, status_reply=0.2, status_polls=3, poll_gap=0.0)

NETSH_CONNECTED = """
There is 1 interface on the system:

    Name                   : Wi-Fi
    Description            : Intel(R) Wi-Fi 6 AX201 160MHz
    GUID                   : 0b6c3b1e-0000-0000-0000-000000000000
    Physical address       : aa:bb:cc:dd:ee:ff
    State                  : connected
    SSID                   : Home Net
    BSSID                  : 11:22:33:44:55:66
    Network type           : Infrastructure
    Radio type             : 802.11ax
    Authentication         : WPA2-Personal
    Channel                : 6
    Profile                : Home Net

    Hosted network status  : Not available
"""
NETSH_DISCONNECTED = """
There is 1 interface on the system:

    Name                   : Wi-Fi
    State                  : disconnected
    Radio status           : Hardware On
"""
NETSH_NONE = "There is no wireless interface on the system.\n"


class BoardEmulator:
    """Answers `w` and `W` the way firmware/src/main.cpp does."""

    def __init__(self, service: FakeServiceManager, joins_after: int = 1, confirms: bool = True) -> None:
        self.service = service
        self.joins_after = joins_after
        self.confirms = confirms
        self.status_requests = 0
        self.saved: Optional[str] = None
        self.bridge_running_during: list[bool] = []

    def __call__(self, line: str) -> Sequence[str]:
        self.bridge_running_during.append(self.service.running)
        if line == "w":
            return ["ok wifi forgotten, restarting"] if self.confirms else []
        if line.startswith("w "):
            fields = line[2:].split("\t")
            if len(fields) < 3:
                return ["err use: w <ssid> TAB <password> TAB <token> [TAB <tz>]"]
            self.saved = line
            if not self.confirms:
                return []
            return [f"ok wifi saved ssid={fields[0]}, restarting", "desk-buddy lump ready: 10 moods, 10 sequences, 1 frames"]
        if line == "W":
            self.status_requests += 1
            if self.status_requests >= self.joins_after:
                return [f"ok wifi=connected ssid={SSID} ip={BOARD_IP} rssi=-52 clock=internet client=none"]
            return [f"ok wifi=joining ssid={SSID}"]
        return ["err unknown command"]


class WifiSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wifi test ")
        self.home = Path(self._tmp.name) / "desk buddy home"
        self.config_json = self.home / "config.json"
        self.config: AppConfig = real_config()
        self.service = FakeServiceManager()
        self.service.install(["C:/py/python.exe"], self.home)
        self.service.start()
        self.board = BoardEmulator(self.service)
        self.transport = FakeTransport(responder=self.board)
        self.scanner = FakePortScanner([BOARD])
        self.lines: list[str] = []
        self.answers: list[str] = []
        self.secret_answers: list[str] = [PASSWORD]
        self.resolvable = True
        self.zone = ("Pacific Standard Time", "PST8PDT,M3.2.0,M11.1.0")
        self.ssid_default = SSID
        self.opened_with: list[SerialConfig] = []
        self.log_records: list[str] = []
        handler = logging.Handler(logging.DEBUG)
        handler.emit = lambda record: self.log_records.append(record.getMessage())  # type: ignore[method-assign]
        self._handler = handler
        root = logging.getLogger("deskbuddy")
        self._old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)

    def tearDown(self) -> None:
        root = logging.getLogger("deskbuddy")
        root.removeHandler(self._handler)
        root.setLevel(self._old_level)
        self._tmp.cleanup()

    def open_transport(self, scanner: PortScanner, serial: SerialConfig) -> DeviceTransport:
        self.opened_with.append(serial)
        return self.transport

    def deps(self) -> WifiDeps:
        return WifiDeps(
            scanner=self.scanner,
            service=self.service,
            open_transport=self.open_transport,
            config_json=self.config_json,
            ask=lambda prompt: self.answers.pop(0) if self.answers else "",
            ask_secret=lambda prompt: self.secret_answers.pop(0),
            echo=self.lines.append,
            ssid_default=lambda: self.ssid_default,
            tz_rule=lambda: self.zone,
            resolves=lambda host: self.resolvable,
            sleep=lambda seconds: None,
            timing=FAST,
        )

    def run_setup(self, **options: object) -> int:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = run_wifi_setup(WifiOptions(**options), self.config, self.deps())  # type: ignore[arg-type]
        self.lines.append(stdout.getvalue())
        return code

    @property
    def output(self) -> str:
        return "\n".join(self.lines)

    def stored(self) -> dict[str, object]:
        return load_runtime_config(self.config_json)

    def assert_password_nowhere_on_pc(self) -> None:
        self.assertNotIn(PASSWORD, self.output)
        self.assertNotIn(PASSWORD, "\n".join(self.log_records))
        for path in self.home.rglob("*") if self.home.exists() else ():
            if path.is_file():
                self.assertNotIn(PASSWORD.encode(), path.read_bytes(), path)

    # ------------------------------------------------------------ the main flow

    def test_setup_sends_w_line_saves_token_and_joins(self) -> None:
        self.board.joins_after = 2
        self.assertEqual(self.run_setup(), 0)
        self.assertIsNotNone(self.board.saved)
        token = self.stored()["lump_token"]
        assert isinstance(token, str)
        self.assertEqual(len(token), 24)
        self.assertEqual(self.board.saved, f"w {SSID}\t{PASSWORD}\t{token}\tPST8PDT,M3.2.0,M11.1.0")
        self.assertEqual(self.stored()["lump_host"], self.config.device.wifi.host)
        self.assertEqual(self.transport.sent.count("W"), 2)
        self.assertIn("2.4 GHz", self.output)
        self.assertIn("on Wi-Fi", self.output)
        self.assertFalse(self.transport.is_open)
        self.assert_password_nowhere_on_pc()

    def test_bridge_paused_while_talking_and_restarted(self) -> None:
        self.assertEqual(self.run_setup(), 0)
        self.assertTrue(self.board.bridge_running_during)
        self.assertFalse(any(self.board.bridge_running_during))
        self.assertTrue(self.service.running)

    def test_stopped_bridge_stays_stopped(self) -> None:
        self.service.stop()
        self.assertEqual(self.run_setup(), 0)
        self.assertFalse(self.service.running)

    def test_existing_token_and_other_keys_are_kept(self) -> None:
        self.home.mkdir(parents=True)
        self.config_json.write_text(json.dumps({"lump_token": "abc123", "slack_token": "xoxb-1"}), encoding="utf-8")
        self.assertEqual(self.run_setup(host="10.0.0.9"), 0)
        assert self.board.saved is not None
        self.assertTrue(self.board.saved.endswith("\tabc123\tPST8PDT,M3.2.0,M11.1.0"))
        self.assertEqual(self.stored(), {"lump_token": "abc123", "slack_token": "xoxb-1", "lump_host": "10.0.0.9"})
        text = self.config_json.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("}\n"))
        self.assertIn('\n  "lump_token"', text)
        self.assertNotIn("abc123", self.output, "the token is not printed")

    def test_unknown_time_zone_sends_empty_rule_and_says_so(self) -> None:
        self.zone = ("Mars Standard Time", "")
        self.assertEqual(self.run_setup(), 0)
        assert self.board.saved is not None
        self.assertTrue(self.board.saved.endswith("\t"))
        self.assertIn("not in the table", self.output)

    def test_tabs_and_newlines_rejected_before_the_board(self) -> None:
        self.secret_answers = ["pass\tword"]
        self.assertEqual(self.run_setup(), 1)
        self.assertEqual(self.transport.sent, [])
        self.assertEqual(self.opened_with, [])
        self.assertTrue(self.service.running)
        self.assertFalse(self.config_json.exists())

    def test_no_ssid_and_no_default(self) -> None:
        self.ssid_default = ""
        self.assertEqual(self.run_setup(), 1)
        self.assertEqual(self.transport.sent, [])
        self.assertIn("no network name", self.output)

    def test_typed_ssid_overrides_default(self) -> None:
        self.answers = ["Other Net"]
        self.assertEqual(self.run_setup(), 0)
        assert self.board.saved is not None
        self.assertTrue(self.board.saved.startswith("w Other Net\t"))

    def test_board_that_does_not_confirm(self) -> None:
        self.board.confirms = False
        self.assertEqual(self.run_setup(), 1)
        self.assertIn("did not confirm", self.output)
        self.assertFalse(self.config_json.exists())
        self.assertTrue(self.service.running)
        self.assert_password_nowhere_on_pc()

    def test_never_joins_is_bounded(self) -> None:
        self.board.joins_after = 1000
        self.assertEqual(self.run_setup(), 1)
        self.assertEqual(self.transport.sent.count("W"), FAST.status_polls)
        self.assertIn("2.4 GHz", self.output)

    def test_forget(self) -> None:
        self.home.mkdir(parents=True)
        self.config_json.write_text(json.dumps({"lump_token": "abc", "lump_host": "lump.local"}), encoding="utf-8")
        self.assertEqual(self.run_setup(forget=True), 0)
        self.assertIn("w", self.transport.sent)
        self.assertEqual(self.stored(), {"lump_host": "lump.local"})
        self.assertIn("forgotten", self.output)

    def test_no_board(self) -> None:
        self.scanner.ports = []
        self.assertEqual(self.run_setup(), 2)
        self.assertIn("Hardware checklist", self.output)

    def test_port_option(self) -> None:
        self.assertEqual(self.run_setup(port="com3"), 0)
        self.assertEqual(self.opened_with[0].port, "COM3")

    # ------------------------------------------------------------ host fallback

    def test_unresolvable_host_offers_board_ip(self) -> None:
        self.resolvable = False
        self.answers = ["", "y"]          # SSID default, then accept the IP
        self.assertEqual(self.run_setup(), 0)
        self.assertEqual(self.stored()["lump_host"], BOARD_IP)
        self.assertIn(BOARD_IP, self.output)
        self.assert_password_nowhere_on_pc()

    def test_unresolvable_host_declined(self) -> None:
        self.resolvable = False
        self.answers = ["", "n"]
        self.assertEqual(self.run_setup(), 0)
        self.assertEqual(self.stored()["lump_host"], self.config.device.wifi.host)

    def test_resolvable_host_asks_nothing(self) -> None:
        self.answers = [""]
        self.assertEqual(self.run_setup(), 0)
        self.assertEqual(self.answers, [])
        self.assertNotIn("Store", self.output)

    def test_parse_wifi_status(self) -> None:
        self.assertEqual(parse_wifi_status("ok wifi=connected ssid=x ip=10.1.2.3 rssi=-40"), "10.1.2.3")
        self.assertIsNone(parse_wifi_status("ok wifi=joining ssid=x"))

    def test_localhost_resolves_ipv4(self) -> None:
        self.assertTrue(host_resolves_ipv4("127.0.0.1"))
        self.assertFalse(host_resolves_ipv4("no-such-host.invalid"))


class PcFactsTests(unittest.TestCase):
    def test_netsh_connected(self) -> None:
        self.assertEqual(parse_netsh_ssid(NETSH_CONNECTED), "Home Net")

    def test_netsh_disconnected_and_no_adapter(self) -> None:
        self.assertEqual(parse_netsh_ssid(NETSH_DISCONNECTED), "")
        self.assertEqual(parse_netsh_ssid(NETSH_NONE), "")
        self.assertEqual(parse_netsh_ssid(""), "")

    def test_current_ssid_survives_missing_netsh(self) -> None:
        def missing(argv: Sequence[str]) -> str:
            raise FileNotFoundError(argv[0])

        def slow(argv: Sequence[str]) -> str:
            raise subprocess.TimeoutExpired(list(argv), 5)

        self.assertEqual(current_ssid(missing), "")
        self.assertEqual(current_ssid(slow), "")
        self.assertEqual(current_ssid(lambda argv: NETSH_CONNECTED), "Home Net")

    def test_tz_table(self) -> None:
        self.assertEqual(posix_tz_for("Pacific Standard Time"), "PST8PDT,M3.2.0,M11.1.0")
        self.assertEqual(posix_tz_for("W. Europe Standard Time"), "CET-1CEST,M3.5.0,M10.5.0/3")
        self.assertEqual(posix_tz_for("India Standard Time"), "IST-5:30")
        self.assertEqual(posix_tz_for("Unknown Zone"), "")
        self.assertEqual(posix_tz_for("Pacific Standard Time_dstoff"), "PST8")
        self.assertEqual(posix_tz_for("Newfoundland Standard Time_dstoff"), "NST3:30")
        self.assertEqual(posix_tz_for("E. South America Standard Time"), "<-03>3")
        for zone, rule in WINDOWS_TZ_TO_POSIX.items():
            self.assertRegex(rule, r"^[A-Za-z<>+\-0-9,./:]+$", zone)


if __name__ == "__main__":
    unittest.main()
