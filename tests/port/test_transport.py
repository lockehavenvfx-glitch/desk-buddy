"""SerialTransport and WifiTransport against the DeviceTransport contract, with no hardware.

Serial runs over a fake pyserial object; Wi-Fi runs over a real TCP server on 127.0.0.1.
"""
from __future__ import annotations

import dataclasses
import socket
import struct
import threading
import time
import unittest
from typing import Callable, Optional
from unittest import mock

from deskbuddy.config import SerialConfig, WifiConfig
from deskbuddy.contracts import LINK_USB, LINK_WIFI, DeviceTransport, PortInfo
from deskbuddy.device.transport import SerialTransport, WifiTransport
from deskbuddy.errors import BoardNotFound, TransportError
from deskbuddy.fakes import FakePortScanner
from tests.contracts.support import real_config
from tests.contracts.test_transport import TransportContract

TOKEN = "s3cret-pairing-token-7f"


def board_port(device: str) -> PortInfo:
    return PortInfo(device=device, description=f"USB-Enhanced-SERIAL CH343 ({device})", vid=0x1A86,
                    pid=0x55D3, serial_number="5A7B", hwid="USB VID:PID=1A86:55D3 SER=5A7B")


COM1 = PortInfo(device="COM1", description="Communications Port (COM1)", vid=None, pid=None,
                serial_number=None, hwid="ACPI\\PNP0501\\0")


def serial_config() -> SerialConfig:
    return real_config().device.serial


# ---------------------------------------------------------------- fake pyserial


class SerialFarSide:
    """The board end of a fake serial cable. `factory` makes pyserial-shaped port objects."""

    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.incoming = bytearray()
        self.written = bytearray()
        self.broken = False
        self.fail_open: Optional[str] = None
        self.opens: list[tuple[Optional[str], int, bool, bool]] = []   # port, baud, dtr, rts at open()

    def factory(self) -> "FakeSerial":
        return FakeSerial(self)

    def prints(self, data: bytes) -> None:
        with self.condition:
            self.incoming.extend(data)
            self.condition.notify_all()

    def lines(self) -> list[str]:
        with self.condition:
            text = self.written.decode("utf-8")
        return text.split("\n")[:-1]


class FakeSerial:
    def __init__(self, far: SerialFarSide) -> None:
        self.far = far
        self.port: Optional[str] = None
        self.baudrate = 9600
        self.timeout: Optional[float] = None
        self.write_timeout: Optional[float] = None
        self.dtr = True
        self.rts = True
        self.is_open = False

    def _check(self) -> None:
        import serial

        if not self.is_open:
            raise serial.PortNotOpenError()
        if self.far.broken:
            raise serial.SerialException("ClearCommError failed (the device was removed)")

    def open(self) -> None:
        import serial

        if self.far.fail_open is not None:
            raise serial.SerialException(self.far.fail_open)
        self.far.opens.append((self.port, self.baudrate, self.dtr, self.rts))
        self.is_open = True

    def close(self) -> None:
        with self.far.condition:
            self.is_open = False
            self.far.condition.notify_all()

    @property
    def in_waiting(self) -> int:
        with self.far.condition:
            self._check()
            return len(self.far.incoming)

    def read(self, size: int = 1) -> bytes:
        with self.far.condition:
            self._check()
            if not self.far.incoming:
                self.far.condition.wait(self.timeout)
                if not self.is_open:
                    return b""
                self._check()
            data = bytes(self.far.incoming[:size])
            del self.far.incoming[:size]
            return data

    def write(self, data: bytes) -> int:
        with self.far.condition:
            self._check()
            self.far.written.extend(data)
            return len(data)

    def flush(self) -> None:
        with self.far.condition:
            self._check()


class SerialTransportContract(TransportContract, unittest.TestCase):
    supports_partial = True

    def make_transport(self) -> DeviceTransport:
        self.far = SerialFarSide()
        self.scanner = FakePortScanner([COM1, board_port("COM5")])
        return SerialTransport(self.scanner, serial_config(), self.far.factory)

    def make_unopenable(self) -> DeviceTransport:
        return SerialTransport(FakePortScanner([COM1]), serial_config(), SerialFarSide().factory)

    def board_prints(self, text: str) -> None:
        self.far.prints(text.encode("utf-8"))

    def lines_written(self) -> list[str]:
        return self.far.lines()

    def break_link(self) -> None:
        self.far.broken = True


class SerialTransportExtras(unittest.TestCase):
    def setUp(self) -> None:
        self.far = SerialFarSide()
        self.scanner = FakePortScanner([COM1, board_port("COM5")])
        self.transport = SerialTransport(self.scanner, serial_config(), self.far.factory)
        self.addCleanup(self.transport.close)

    def test_kind_and_description(self) -> None:
        self.assertEqual(self.transport.kind, LINK_USB)
        self.transport.open()
        self.assertEqual(self.transport.description, "COM5 (1A86:55D3)")

    def test_dtr_and_rts_are_low_before_open(self) -> None:
        self.transport.open()
        self.assertEqual(self.far.opens, [("COM5", serial_config().baud, False, False)])

    def test_port_is_selected_again_on_every_open(self) -> None:
        self.transport.open()
        self.transport.close()
        self.scanner.ports = [COM1, board_port("COM8")]
        self.transport.open()
        self.assertEqual([entry[0] for entry in self.far.opens], ["COM5", "COM8"])
        self.assertEqual(self.transport.description, "COM8 (1A86:55D3)")
        self.assertEqual(self.scanner.scans, 2)

    def test_board_not_found_propagates_from_open(self) -> None:
        self.scanner.ports = [COM1]
        with self.assertRaises(BoardNotFound) as caught:
            self.transport.open()
        self.assertIsInstance(caught.exception, TransportError)
        self.assertIn("COM1", str(caught.exception))
        self.assertFalse(self.transport.is_open)

    def test_forced_port_is_used(self) -> None:
        forced = dataclasses.replace(serial_config(), port="com1")
        transport = SerialTransport(self.scanner, forced, self.far.factory)
        self.addCleanup(transport.close)
        self.assertEqual(transport.description, "com1")
        transport.open()
        self.assertEqual(self.far.opens[-1][0], "COM1")

    def test_port_busy_becomes_transport_error(self) -> None:
        self.far.fail_open = "could not open port 'COM5': PermissionError(13, 'Access is denied.')"
        with self.assertRaises(TransportError) as caught:
            self.transport.open()
        self.assertIn("Access is denied", str(caught.exception))
        self.assertFalse(self.transport.is_open)

    def test_bad_utf8_is_replaced_and_split_characters_join(self) -> None:
        self.transport.open()
        deer = "ok café".encode("utf-8")
        self.far.prints(b"\xff tap\n" + deer[:-1])
        self.assertEqual(self.transport.read_lines(0.5), ("� tap",))
        self.far.prints(deer[-1:] + b"\r\n")
        self.assertEqual(self.transport.read_lines(0.5), ("ok café",))

    def test_close_from_another_thread_ends_a_read(self) -> None:
        self.transport.open()
        timer = threading.Timer(0.1, self.transport.close)
        timer.start()
        self.addCleanup(timer.join)
        started = time.monotonic()
        with self.assertRaises(TransportError):
            self.transport.read_lines(2.0)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertFalse(self.transport.is_open)


# ---------------------------------------------------------------- TCP board stand-in


class BoardServer:
    """A TCP server on 127.0.0.1 acting as the board's command port.

    Records every byte received over all connections. A new connection replaces the old one,
    as on the board.
    """

    def __init__(self) -> None:
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(5)
        self.listener.settimeout(0.05)
        self.port: int = self.listener.getsockname()[1]
        self.condition = threading.Condition()
        self.received = bytearray()
        self.conn: Optional[socket.socket] = None
        self.connections = 0
        self.stopping = threading.Event()
        self.threads: list[threading.Thread] = []
        self.all_conns: list[socket.socket] = []
        self._spawn(self._accept_loop)

    def _spawn(self, target: Callable[[], None]) -> None:
        thread = threading.Thread(target=target, daemon=True)
        self.threads.append(thread)
        thread.start()

    def _accept_loop(self) -> None:
        while not self.stopping.is_set():
            try:
                conn, _address = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(0.05)
            with self.condition:
                old, self.conn = self.conn, conn
                self.all_conns.append(conn)
                self.connections += 1
                self.condition.notify_all()
            if old is not None:
                old.close()
            self._spawn(lambda: self._read_loop(conn))

    def _read_loop(self, conn: socket.socket) -> None:
        while not self.stopping.is_set():
            try:
                data = conn.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                return
            if not data:
                return
            with self.condition:
                self.received.extend(data)
                self.condition.notify_all()

    def wait_for_connections(self, count: int, timeout: float = 3.0) -> socket.socket:
        with self.condition:
            if not self.condition.wait_for(lambda: self.connections >= count, timeout):
                raise AssertionError(f"the server saw {self.connections} connection(s), wanted {count}")
            assert self.conn is not None
            return self.conn

    def wait_for_bytes(self, count: int, timeout: float = 3.0) -> None:
        with self.condition:
            self.condition.wait_for(lambda: len(self.received) >= count, timeout)

    def lines(self) -> list[str]:
        with self.condition:
            return self.received.decode("utf-8").split("\n")[:-1]

    def close(self) -> None:
        self.stopping.set()
        self.listener.close()
        for thread in self.threads:
            thread.join(3)
        with self.condition:
            conns = list(self.all_conns)
        for conn in conns:
            conn.close()


class CountingSockets:
    """socket_factory that remembers its sockets and counts the bytes they sent."""

    def __init__(self) -> None:
        self.sent = 0
        self.created: list[socket.socket] = []
        self._lock = threading.Lock()

    def __call__(self, family: int, kind: int) -> socket.socket:
        counter = self

        class Counting(socket.socket):
            def sendall(self, data: bytes, flags: int = 0) -> None:  # type: ignore[override]
                super().sendall(data, flags)
                with counter._lock:
                    counter.sent += len(data)

        sock = Counting(family, kind)
        self.created.append(sock)
        return sock


def free_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port: int = probe.getsockname()[1]
    probe.close()
    return port


def wifi_config(port: int) -> WifiConfig:
    return dataclasses.replace(real_config().device.wifi, command_port=port)


class WifiTransportContract(TransportContract, unittest.TestCase):
    supports_partial = True

    def make_transport(self) -> DeviceTransport:
        self.server = BoardServer()
        self.addCleanup(self.server.close)
        self.sockets = CountingSockets()
        return WifiTransport(wifi_config(self.server.port), TOKEN, host_override="127.0.0.1",
                             socket_factory=self.sockets)

    def make_unopenable(self) -> DeviceTransport:
        return WifiTransport(wifi_config(free_port()), TOKEN, host_override="127.0.0.1", connect_timeout=1.0)

    def _current_conn(self) -> socket.socket:
        return self.server.wait_for_connections(len(self.sockets.created))

    def board_prints(self, text: str) -> None:
        self._current_conn().sendall(text.encode("utf-8"))

    def lines_written(self) -> list[str]:
        self.server.wait_for_bytes(self.sockets.sent)
        return self.server.lines()

    def break_link(self) -> None:
        conn = self._current_conn()
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
        conn.close()


class WifiTransportExtras(unittest.TestCase):
    def setUp(self) -> None:
        self.server = BoardServer()
        self.addCleanup(self.server.close)
        self.sockets = CountingSockets()

    def make(self, host: str = "127.0.0.1") -> WifiTransport:
        transport = WifiTransport(wifi_config(self.server.port), TOKEN, host_override=host,
                                  socket_factory=self.sockets)
        self.addCleanup(transport.close)
        return transport

    def test_first_line_is_the_pairing_token(self) -> None:
        transport = self.make()
        transport.open()
        transport.write_line("?")
        self.server.wait_for_bytes(self.sockets.sent)
        self.assertEqual(self.server.lines(), [f"k {TOKEN}", "?"])

    def test_kind_and_description_hide_the_token(self) -> None:
        transport = self.make()
        self.assertEqual(transport.kind, LINK_WIFI)
        self.assertEqual(transport.description, f"127.0.0.1:{self.server.port}")
        transport.open()
        self.assertNotIn(TOKEN, transport.description)

    def test_default_host_comes_from_config(self) -> None:
        transport = WifiTransport(real_config().device.wifi, TOKEN)
        config = real_config().device.wifi
        self.assertEqual(transport.description, f"{config.host}:{config.command_port}")

    def test_refused_connection_does_not_leak_the_token(self) -> None:
        transport = WifiTransport(wifi_config(free_port()), TOKEN, host_override="127.0.0.1")
        with self.assertRaises(TransportError) as caught:
            transport.open()
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertNotIn(TOKEN, repr(caught.exception.__cause__))
        self.assertFalse(transport.is_open)

    def test_host_is_resolved_as_ipv4_only(self) -> None:
        transport = self.make(host="localhost")
        with mock.patch("deskbuddy.device.transport.socket.getaddrinfo", wraps=socket.getaddrinfo) as lookup:
            transport.open()
        self.assertTrue(transport.is_open)
        self.assertEqual(lookup.call_count, 1)
        args = lookup.call_args[0]
        self.assertEqual(args[0], "localhost")
        self.assertEqual(args[2], socket.AF_INET)
        self.assertEqual(self.sockets.created[0].family, socket.AF_INET)

    def test_unresolvable_host_is_a_transport_error(self) -> None:
        transport = self.make(host="board.invalid")
        failure = socket.gaierror(11001, "getaddrinfo failed")
        with mock.patch("deskbuddy.device.transport.socket.getaddrinfo", side_effect=failure):
            with self.assertRaises(TransportError) as caught:
                transport.open()
        self.assertIn("board.invalid", str(caught.exception))
        self.assertFalse(transport.is_open)

    def test_keepalive_is_on(self) -> None:
        transport = self.make()
        transport.open()
        sock = self.sockets.created[0]
        self.assertNotEqual(sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE), 0)

    def test_board_closing_the_connection_closes_the_transport(self) -> None:
        transport = self.make()
        transport.open()
        self.server.wait_for_connections(1).shutdown(socket.SHUT_RDWR)
        with self.assertRaises(TransportError) as caught:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                transport.read_lines(0.2)
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertFalse(transport.is_open)

    def test_close_from_another_thread_ends_a_read(self) -> None:
        transport = self.make()
        transport.open()
        timer = threading.Timer(0.1, transport.close)
        timer.start()
        self.addCleanup(timer.join)
        started = time.monotonic()
        with self.assertRaises(TransportError):
            deadline = started + 3
            while time.monotonic() < deadline:
                transport.read_lines(0.3)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertFalse(transport.is_open)


if __name__ == "__main__":
    unittest.main()
