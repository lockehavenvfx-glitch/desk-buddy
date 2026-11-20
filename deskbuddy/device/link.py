"""ReconnectingBoardLink: the BoardLink that replaces upstream's Device, and its factory."""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Optional, Sequence, Union, cast

from deskbuddy.config import AppConfig
from deskbuddy.contracts import (
    BOARD_GAG_PREFIX,
    BOARD_PAIRING_REFUSED,
    BOARD_READY_MARKER,
    BOARD_RESYNC,
    BOARD_TAP,
    DeviceTransport,
    LineCallback,
    PathProvider,
    ReadyCallback,
)
from deskbuddy.device.serial_scan import PORT_ENV, SerialPortScanner
from deskbuddy.device.transport import SerialTransport, WifiTransport
from deskbuddy.errors import TransportError

__all__ = ["ReconnectingBoardLink", "make_board_link", "Candidates", "USB_CHECK_SECONDS"]

log = logging.getLogger("deskbuddy.device.link")

USB_CHECK_SECONDS = 5.0          # while on a fallback transport, try the preferred one this often
_READ_TIMEOUT = 0.2              # seconds per read; bounds how fast close() and switch-back react
_JOIN_TIMEOUT = 5.0

# A fixed list, or a callable giving the current list (re-evaluated before each connect).
Candidates = Union[Sequence[DeviceTransport], Callable[[], Sequence[DeviceTransport]]]


class ReconnectingBoardLink:
    """Keeps one transport open on a daemon reader thread; first candidate is preferred.

    When `candidates` is a callable it is called before every connection attempt, so a
    transport can be rebuilt from fresh settings. on_ready and on_line run on the reader thread.
    """

    def __init__(
        self,
        candidates: Candidates,
        retry_delay: float,
        usb_check_seconds: float = USB_CHECK_SECONDS,
        on_ready: Optional[ReadyCallback] = None,
        on_line: Optional[LineCallback] = None,
        start: bool = True,
    ) -> None:
        self.on_ready: Optional[ReadyCallback] = on_ready
        self.on_line: Optional[LineCallback] = on_line
        self._candidates = candidates
        self._retry_delay = retry_delay
        self._usb_check_seconds = usb_check_seconds
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._current: Optional[DeviceTransport] = None
        self._current_rank = 0          # index of the current transport in the candidate list
        self._last_failure: dict[str, str] = {}
        self._thread: Optional[threading.Thread] = None
        if start:
            self.start()

    # ------------------------------------------------------------ public surface

    @property
    def connected(self) -> bool:
        current = self._current
        return current is not None and current.is_open

    @property
    def link(self) -> Optional[str]:
        current = self._current
        if current is None or not current.is_open:
            return None
        return current.kind

    def current_candidates(self) -> tuple[DeviceTransport, ...]:
        """The transports the next connection attempt would try, preferred first."""
        if callable(self._candidates):
            return tuple(self._candidates())
        return tuple(self._candidates)

    def start(self) -> None:
        """Start the reader thread. Called by the constructor unless start=False."""
        with self._lock:
            if self._thread is not None or self._stop.is_set():
                return
            self._thread = threading.Thread(target=self._run, name="deskbuddy-board-link", daemon=True)
            self._thread.start()

    def send(self, cmd: str, quiet: bool = False) -> bool:
        with self._lock:
            current = self._current
            if current is None or self._stop.is_set():
                return False
            try:
                current.write_line(cmd)
            except ValueError as exc:
                log.warning("not sent to the board (%s): %r", exc, cmd)
                return False
            except TransportError as exc:
                log.info("write failed: %s", exc)
                return False
        if not quiet:
            log.info("-> %s", cmd)
        return True

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            current, self._current = self._current, None
            thread = self._thread
        if current is not None:
            current.close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(_JOIN_TIMEOUT)

    # ------------------------------------------------------------ reader thread

    def _run(self) -> None:
        try:
            self._loop()
        except Exception:
            log.exception("the board link's reader thread failed")
        finally:
            with self._lock:
                current, self._current = self._current, None
            if current is not None:
                current.close()

    def _loop(self) -> None:
        last_check = time.monotonic()
        while not self._stop.is_set():
            current = self._current
            if current is None:
                if self._connect():
                    last_check = time.monotonic()
                else:
                    self._stop.wait(self._retry_delay)
                continue
            if time.monotonic() - last_check >= self._usb_check_seconds:
                last_check = time.monotonic()
                self._try_preferred(current)
                continue
            try:
                lines = current.read_lines(_READ_TIMEOUT)
            except TransportError as exc:
                self._drop(current, f"{current.kind} link lost: {exc}")
                continue
            for line in lines:
                self._handle(line)

    def _candidate_list(self) -> tuple[DeviceTransport, ...]:
        try:
            return self.current_candidates()
        except Exception:
            log.exception("building the list of board connections failed")
            return ()

    def _open(self, transport: DeviceTransport) -> bool:
        try:
            transport.open()
        except TransportError as exc:
            message = str(exc)
            if self._last_failure.get(transport.description) != message:
                self._last_failure[transport.description] = message
                log.info("can't open %s: %s", transport.description, message)
            return False
        self._last_failure.pop(transport.description, None)
        return True

    def _adopt(self, transport: DeviceTransport, rank: int) -> bool:
        with self._lock:
            if self._stop.is_set():
                adopted = False
            else:
                self._current = transport
                self._current_rank = rank
                adopted = True
        if not adopted:
            transport.close()
            return False
        log.info("connected to the board over %s (%s)", transport.kind, transport.description)
        self._call_ready()
        return True

    def _connect(self) -> bool:
        for rank, transport in enumerate(self._candidate_list()):
            if self._stop.is_set():
                return False
            if self._open(transport):
                return self._adopt(transport, rank)
        return False

    def _try_preferred(self, current: DeviceTransport) -> None:
        if self._current_rank == 0:
            return
        candidates = self._candidate_list()
        if not candidates or candidates[0] is current:
            return
        preferred = candidates[0]
        if not self._open(preferred):
            return
        self._drop(current, f"{preferred.kind} board found: switching from {current.kind}")
        self._adopt(preferred, 0)

    def _drop(self, transport: DeviceTransport, why: str) -> None:
        log.info("%s", why)
        with self._lock:
            if self._current is transport:
                self._current = None
        transport.close()

    def _handle(self, line: str) -> None:
        log.debug("board: %s", line)
        if BOARD_READY_MARKER in line or line == BOARD_RESYNC:
            self._call_ready()
        elif line == BOARD_TAP or line.startswith(BOARD_GAG_PREFIX):
            callback = self.on_line
            if callback is not None:
                try:
                    callback(line)
                except Exception:
                    log.exception("on_line callback failed for %r", line)
        elif line == BOARD_PAIRING_REFUSED:
            log.warning("the board refused the pairing token: run the Wi-Fi setup again")

    def _call_ready(self) -> None:
        callback = self.on_ready
        if callback is None:
            return
        try:
            callback()
        except Exception:
            log.exception("on_ready callback failed")


# ---------------------------------------------------------------- factory

def _read_config_json(paths: PathProvider) -> dict[str, Any]:
    """config.json as a dict; {} when it is missing or unreadable (re-read on every call)."""
    try:
        text = paths.config_json.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        log.debug("cannot read %s: %s", paths.config_json, exc)
        return {}
    try:
        data: Any = json.loads(text)
    except ValueError as exc:
        log.debug("%s is not valid JSON: %s", paths.config_json, exc)
        return {}
    if not isinstance(data, dict):
        return {}
    raw = cast("dict[Any, Any]", data)
    return {str(key): value for key, value in raw.items()}


def _non_empty_text(value: object) -> Optional[str]:
    return value if isinstance(value, str) and value.strip() else None


def _socket_target(url: str) -> tuple[str, int]:
    rest = url[len("socket://"):]
    host, sep, port = rest.rpartition(":")
    if not sep or not host or not port.isdigit():
        raise TransportError(f"{PORT_ENV}={url} is not a socket://host:port URL")
    return host, int(port)


def make_board_link(config: AppConfig, paths: PathProvider, start: bool = True) -> ReconnectingBoardLink:
    """The bridge's board link: USB first, then Wi-Fi when config.json has lump_token.

    DESKBUDDY_PORT, if set, forces a single connection: a COM port name or socket://host:port.
    config.json is re-read whenever the Wi-Fi transport is rebuilt, so a token added later is
    used without a restart.
    """
    device = config.device
    forced = os.environ.get(PORT_ENV, "").strip()

    def wifi_from(host: Optional[str], port: Optional[int], require_token: bool) -> Optional[WifiTransport]:
        settings = _read_config_json(paths)
        token = _non_empty_text(settings.get("lump_token"))
        if token is None and require_token:
            return None
        wifi = device.wifi if port is None else dataclasses.replace(device.wifi, command_port=port)
        chosen_host = host or _non_empty_text(settings.get("lump_host")) or wifi.host
        return WifiTransport(wifi, token or "", host_override=chosen_host)

    if forced.lower().startswith("socket://"):
        host, port = _socket_target(forced)

        def forced_wifi() -> Sequence[DeviceTransport]:
            transport = wifi_from(host, port, require_token=False)
            return () if transport is None else (transport,)

        return ReconnectingBoardLink(forced_wifi, device.serial.rescan_seconds, start=start)

    serial_config = dataclasses.replace(device.serial, port=forced) if forced else device.serial
    usb = SerialTransport(SerialPortScanner(), serial_config)
    if forced:
        return ReconnectingBoardLink((usb,), device.serial.rescan_seconds, start=start)

    def usb_then_wifi() -> Sequence[DeviceTransport]:
        transport = wifi_from(None, None, require_token=True)
        return (usb,) if transport is None else (usb, transport)

    return ReconnectingBoardLink(usb_then_wifi, device.serial.rescan_seconds, start=start)
