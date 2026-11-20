"""SerialPortScanner: the PortScanner backed by pyserial's port list.

Run `python -m deskbuddy.device.serial_scan` to print every serial port and which one the
board link would choose.
"""
from __future__ import annotations

import dataclasses
import logging
import os
import sys
from typing import Optional

from deskbuddy.config import load_app_config
from deskbuddy.contracts import PortInfo
from deskbuddy.device.ports import describe_ports, natural_key, select_board_port
from deskbuddy.errors import BoardNotFound, ConfigError

__all__ = ["SerialPortScanner", "PORT_ENV", "main"]

log = logging.getLogger("deskbuddy.device.serial_scan")

PORT_ENV = "DESKBUDDY_PORT"     # forces one port (or socket://host:port URL); docs/PROTOCOL.md 7


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _optional_text(value: object) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _optional_int(value: object) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _port_info(entry: object) -> Optional[PortInfo]:
    device = _text(getattr(entry, "device", None))
    if not device:
        return None
    return PortInfo(
        device=device,
        description=_text(getattr(entry, "description", None)) or device,
        vid=_optional_int(getattr(entry, "vid", None)),
        pid=_optional_int(getattr(entry, "pid", None)),
        serial_number=_optional_text(getattr(entry, "serial_number", None)),
        hwid=_text(getattr(entry, "hwid", None)),
    )


class SerialPortScanner:
    """Lists the serial ports Windows (or any pyserial platform) reports right now."""

    def __init__(self) -> None:
        self._last_problem: Optional[str] = None

    def scan(self) -> tuple[PortInfo, ...]:
        """Every port, sorted COM9 before COM10. An OS failure is logged once and gives ()."""
        try:
            from serial.tools import list_ports

            entries: list[object] = list(list_ports.comports())
        except (ImportError, OSError, ValueError) as exc:
            problem = f"cannot list serial ports: {exc}"
            if problem != self._last_problem:
                self._last_problem = problem
                log.warning("%s", problem)
            return ()
        self._last_problem = None
        ports = [info for info in (_port_info(entry) for entry in entries) if info is not None]
        return tuple(sorted(ports, key=lambda port: natural_key(port.device)))


def main() -> int:
    """Print the port table and the port that would be chosen. Exit 1 when none would be."""
    try:
        config = load_app_config()
    except ConfigError as exc:
        print(f"error: {exc}")
        return 1
    serial = config.device.serial
    forced = os.environ.get(PORT_ENV)
    ports = SerialPortScanner().scan()
    print("Serial ports:")
    print(describe_ports(ports))
    if forced:
        if forced.lower().startswith("socket://"):
            print(f"{PORT_ENV} is set to {forced}: the board link would use Wi-Fi, not a serial port.")
            return 0
        print(f"{PORT_ENV} is set: only {forced} is considered.")
        serial = dataclasses.replace(serial, port=forced)
    try:
        chosen = select_board_port(ports, serial)
    except BoardNotFound as exc:
        reason = str(exc).split("\nPorts found:", 1)[0]
        print(f"Board: none. {reason}")
        return 1
    print(f"Board: {chosen.device} ({chosen.usb_id()}) {chosen.description}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
