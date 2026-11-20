"""Choosing which serial port is the board. Pure logic; the OS scan is behind PortScanner.

Owned by the main session (it is the rule every tool shares). The pyserial-backed scanner
lives in deskbuddy/device/serial_scan.py (work package D).
"""
from __future__ import annotations

import re
import time
from typing import Callable, Sequence

from deskbuddy.config import SerialConfig, UsbId
from deskbuddy.contracts import PortInfo, PortScanner
from deskbuddy.errors import BoardNotFound

__all__ = ["natural_key", "matches", "select_board_port", "describe_ports", "wait_for_board"]


def natural_key(device: str) -> tuple[str, int]:
    """Sort key that puts COM9 before COM10."""
    found = re.fullmatch(r"(.*?)(\d+)", device)
    if found is None:
        return (device.upper(), -1)
    return (found.group(1).upper(), int(found.group(2)))


def matches(port: PortInfo, usb_id: UsbId) -> bool:
    if port.vid != usb_id.vid:
        return False
    return usb_id.pid is None or port.pid == usb_id.pid


def describe_ports(ports: Sequence[PortInfo]) -> str:
    """A table of every port for the user: device, USB id, description. One line per port."""
    if not ports:
        return "  (no serial ports found)"
    ordered = sorted(ports, key=lambda p: natural_key(p.device))
    width = max(len(p.device) for p in ordered)
    return "\n".join(f"  {p.device:<{width}}  {p.usb_id():<9}  {p.description}" for p in ordered)


def select_board_port(ports: Sequence[PortInfo], serial: SerialConfig) -> PortInfo:
    """The port to use, or BoardNotFound (carrying `ports`) explaining why there is none.

    1. If display.yaml forces a port (device.serial.port), that port and nothing else; the
       comparison ignores case. Missing -> BoardNotFound.
    2. Otherwise walk device.serial.usb_ids in order; the first id that matches any port
       decides. Exactly one match -> that port. Several ports matching that id ->
       BoardNotFound asking for an explicit port (flashing the wrong device is worse than
       stopping).
    3. Nothing matches -> BoardNotFound.
    """
    seen = tuple(sorted(ports, key=lambda p: natural_key(p.device)))
    if serial.port is not None:
        for port in seen:
            if port.device.upper() == serial.port.upper():
                return port
        raise BoardNotFound(
            f"{serial.port} is set as device.serial.port in display.yaml but is not present.\n"
            f"Ports found:\n{describe_ports(seen)}",
            seen,
        )
    for usb_id in serial.usb_ids:
        hits = [port for port in seen if matches(port, usb_id)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            names = ", ".join(port.device for port in hits)
            raise BoardNotFound(
                f"More than one port looks like the board ({usb_id.label}): {names}.\n"
                "Unplug the other device, or set device.serial.port in config/display.yaml.\n"
                f"Ports found:\n{describe_ports(seen)}",
                seen,
            )
    raise BoardNotFound(f"No serial port matches the board.\nPorts found:\n{describe_ports(seen)}", seen)


def wait_for_board(
    scanner: PortScanner,
    serial: SerialConfig,
    timeout: float,
    poll_seconds: float = 0.5,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> PortInfo:
    """Re-scan until the board is there (its COM number may differ after a reset).

    Scans at least once. Raises the last BoardNotFound when `timeout` seconds pass.
    """
    deadline = clock() + timeout
    while True:
        try:
            return select_board_port(scanner.scan(), serial)
        except BoardNotFound:
            if clock() >= deadline:
                raise
        sleep(poll_seconds)
