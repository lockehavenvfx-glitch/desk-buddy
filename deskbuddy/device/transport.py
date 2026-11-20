"""SerialTransport (USB) and WifiTransport (TCP): the real DeviceTransport implementations.

Both follow the line rules in contracts.DeviceTransport. FakeTransport lives in deskbuddy.fakes.
"""
from __future__ import annotations

import logging
import select
import socket
import sys
import threading
import time
from typing import Callable, Optional, Protocol, cast

from deskbuddy.config import SerialConfig, WifiConfig
from deskbuddy.contracts import LINK_USB, LINK_WIFI, PortScanner
from deskbuddy.device.ports import select_board_port
from deskbuddy.errors import TransportError

__all__ = ["SerialPort", "SerialFactory", "SocketFactory", "SerialTransport", "WifiTransport"]

log = logging.getLogger("deskbuddy.device.transport")

_SERIAL_READ_TIMEOUT = 0.05     # seconds one pyserial read may block; keeps read_lines responsive
_SERIAL_WRITE_TIMEOUT = 2.0     # seconds before a stuck write counts as a lost link
_CONNECT_TIMEOUT = 5.0          # seconds for the TCP connect to the board
_SOCKET_IO_TIMEOUT = 5.0        # seconds a TCP send may block
_RECV_BYTES = 4096
_KEEPALIVE_IDLE = 10            # seconds of silence before the first keepalive probe
_KEEPALIVE_INTERVAL = 5         # seconds between probes
_KEEPALIVE_COUNT = 3            # probes before the connection is declared dead (non-Windows)


class SerialPort(Protocol):
    """The part of pyserial's Serial this module uses (pyserial ships no type stubs)."""

    port: Optional[str]
    baudrate: int
    timeout: Optional[float]
    write_timeout: Optional[float]
    dtr: bool
    rts: bool

    @property
    def in_waiting(self) -> int: ...

    def open(self) -> None: ...
    def close(self) -> None: ...
    def read(self, size: int = 1) -> bytes: ...
    def write(self, data: bytes) -> Optional[int]: ...
    def flush(self) -> None: ...


SerialFactory = Callable[[], SerialPort]
SocketFactory = Callable[[int, int], socket.socket]


def _pyserial_port() -> SerialPort:
    import serial

    return cast(SerialPort, serial.Serial())


def _encode_line(line: str) -> bytes:
    if "\n" in line or "\r" in line:
        raise ValueError("one command per line: the text must not contain a line break")
    return (line + "\n").encode("utf-8")


class _LineBuffer:
    """Assembles received bytes into clean lines; keeps a trailing partial line."""

    def __init__(self) -> None:
        self._pending = b""

    def clear(self) -> None:
        self._pending = b""

    def feed(self, data: bytes) -> None:
        self._pending += data

    def take(self) -> tuple[str, ...]:
        if b"\n" not in self._pending:
            return ()
        *complete, self._pending = self._pending.split(b"\n")
        lines = (raw.decode("utf-8", errors="replace").strip() for raw in complete)
        return tuple(line for line in lines if line)


class SerialTransport:
    """USB serial link to the board.

    The port is chosen afresh by select_board_port on every open(), because the COM number
    can change after a reset. DTR and RTS are held low so opening does not reset the board.
    """

    def __init__(
        self,
        scanner: PortScanner,
        serial_config: SerialConfig,
        serial_factory: Optional[SerialFactory] = None,
    ) -> None:
        self._scanner = scanner
        self._config = serial_config
        self._factory: SerialFactory = serial_factory or _pyserial_port
        self._state = threading.Lock()
        self._read_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._port: Optional[SerialPort] = None
        self._buffer = _LineBuffer()
        if serial_config.port is not None:
            self._description = serial_config.port
        else:
            self._description = "USB serial (board not looked for yet)"

    @property
    def kind(self) -> str:
        return LINK_USB

    @property
    def is_open(self) -> bool:
        return self._port is not None

    @property
    def description(self) -> str:
        return self._description

    def open(self) -> None:
        with self._state:
            if self._port is not None:
                return
            chosen = select_board_port(self._scanner.scan(), self._config)
            self._description = f"{chosen.device} ({chosen.usb_id()})"
            port = self._factory()
            port.port = chosen.device
            port.baudrate = self._config.baud
            port.timeout = _SERIAL_READ_TIMEOUT
            port.write_timeout = _SERIAL_WRITE_TIMEOUT
            port.dtr = False
            port.rts = False
            try:
                port.open()
            except (OSError, ValueError) as exc:
                raise TransportError(
                    f"Could not open {self._description}: {exc}. If a serial monitor or flash "
                    "tool has the port open, close it and the link will retry."
                ) from exc
            self._buffer.clear()
            self._port = port

    def close(self) -> None:
        with self._state:
            port, self._port = self._port, None
        if port is None:
            return
        try:
            port.close()
        except OSError as exc:
            log.debug("closing %s: %s", self._description, exc)

    def _require_open(self) -> SerialPort:
        port = self._port
        if port is None:
            raise TransportError(f"{self._description} is not open")
        return port

    def _lost(self, port: SerialPort, exc: OSError) -> TransportError:
        with self._state:
            mine = self._port is port
            if mine:
                self._port = None
        if mine:
            try:
                port.close()
            except OSError:
                pass
        return TransportError(f"Lost the link to the board on {self._description}: {exc}")

    def write_line(self, line: str) -> None:
        data = _encode_line(line)
        with self._write_lock:
            port = self._require_open()
            try:
                port.write(data)
                port.flush()
            except OSError as exc:
                raise self._lost(port, exc) from exc

    def read_lines(self, timeout: float) -> tuple[str, ...]:
        with self._read_lock:
            port = self._require_open()
            deadline = time.monotonic() + timeout
            while True:
                lines = self._buffer.take()
                if lines:
                    return lines
                if time.monotonic() >= deadline:
                    return ()
                try:
                    data = port.read(max(1, port.in_waiting))
                except OSError as exc:
                    raise self._lost(port, exc) from exc
                if self._port is not port:
                    raise TransportError(f"{self._description} was closed")
                self._buffer.feed(data)


class WifiTransport:
    """TCP link to the board's command port. Sends "k <token>" first to pair.

    The host is resolved as IPv4 only: a general lookup of a .local name waits seconds for an
    IPv6 answer the board never gives. TCP keepalive is on so a board that vanished from the
    network is noticed. The token never appears in descriptions, logs or exceptions.
    """

    def __init__(
        self,
        wifi_config: WifiConfig,
        token: str,
        host_override: Optional[str] = None,
        socket_factory: Optional[SocketFactory] = None,
        connect_timeout: float = _CONNECT_TIMEOUT,
    ) -> None:
        self._host = host_override or wifi_config.host
        self._port_number = wifi_config.command_port
        self._token = token
        self._factory: SocketFactory = socket_factory or socket.socket
        self._connect_timeout = connect_timeout
        self._state = threading.Lock()
        self._read_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._buffer = _LineBuffer()

    @property
    def kind(self) -> str:
        return LINK_WIFI

    @property
    def is_open(self) -> bool:
        return self._sock is not None

    @property
    def description(self) -> str:
        return f"{self._host}:{self._port_number}"

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "<token>") if self._token else text

    def _resolve(self) -> str:
        try:
            found = socket.getaddrinfo(self._host, self._port_number, socket.AF_INET, socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise TransportError(
                f"Could not find {self._host} on the network ({exc}). Check the board is on Wi-Fi, "
                "or set lump_host in config.json to its IP address."
            ) from exc
        for _family, _type, _proto, _name, address in found:
            return str(address[0])
        raise TransportError(f"{self._host} has no IPv4 address. Set lump_host in config.json to the board's IP.")

    @staticmethod
    def _enable_keepalive(sock: socket.socket) -> None:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if sys.platform == "win32":
            sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, _KEEPALIVE_IDLE * 1000, _KEEPALIVE_INTERVAL * 1000))
            return
        for name, value in (
            ("TCP_KEEPIDLE", _KEEPALIVE_IDLE),
            ("TCP_KEEPALIVE", _KEEPALIVE_IDLE),
            ("TCP_KEEPINTVL", _KEEPALIVE_INTERVAL),
            ("TCP_KEEPCNT", _KEEPALIVE_COUNT),
        ):
            option = getattr(socket, name, None)
            if isinstance(option, int):
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, option, value)
                except OSError as exc:
                    log.debug("keepalive option %s not set: %s", name, exc)

    def open(self) -> None:
        with self._state:
            if self._sock is not None:
                return
            address = self._resolve()
            sock = self._factory(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.settimeout(self._connect_timeout)
                sock.connect((address, self._port_number))
                self._enable_keepalive(sock)
                sock.settimeout(_SOCKET_IO_TIMEOUT)
                sock.sendall(f"k {self._token}\n".encode("utf-8"))
            except OSError as exc:
                sock.close()
                reason = self._scrub(str(exc))
                raise TransportError(
                    f"Could not connect to the board at {self.description} ({reason}). "
                    "Check it is powered and on the same network."
                ) from None
            self._buffer.clear()
            self._sock = sock

    def close(self) -> None:
        with self._state:
            sock, self._sock = self._sock, None
        if sock is None:
            return
        try:
            sock.close()
        except OSError as exc:
            log.debug("closing %s: %s", self.description, exc)

    def _require_open(self) -> socket.socket:
        sock = self._sock
        if sock is None:
            raise TransportError(f"{self.description} is not open")
        return sock

    def _lost(self, sock: socket.socket, why: str) -> TransportError:
        with self._state:
            mine = self._sock is sock
            if mine:
                self._sock = None
        if mine:
            try:
                sock.close()
            except OSError:
                pass
        return TransportError(f"Lost the Wi-Fi link to the board at {self.description}: {self._scrub(why)}")

    def write_line(self, line: str) -> None:
        data = _encode_line(line)
        with self._write_lock:
            sock = self._require_open()
            try:
                sock.sendall(data)
            except OSError as exc:
                raise self._lost(sock, str(exc)) from None

    def read_lines(self, timeout: float) -> tuple[str, ...]:
        with self._read_lock:
            sock = self._require_open()
            deadline = time.monotonic() + timeout
            while True:
                lines = self._buffer.take()
                if lines:
                    return lines
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return ()
                try:
                    readable, _writable, _errored = select.select([sock], [], [], remaining)
                    data = sock.recv(_RECV_BYTES) if readable else None
                except (OSError, ValueError) as exc:
                    if self._sock is not sock:
                        raise TransportError(f"{self.description} was closed") from None
                    raise self._lost(sock, str(exc)) from None
                if self._sock is not sock:
                    raise TransportError(f"{self.description} was closed")
                if data is None:
                    continue
                if not data:
                    raise self._lost(sock, "the board closed the connection")
                self._buffer.feed(data)
