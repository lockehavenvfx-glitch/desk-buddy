"""Put the board on your Wi-Fi over the USB cable. Windows port of upstream tools/wifi_setup.py.

    python -m deskbuddy.wifi_setup [--forget] [--port COMx] [--host NAME_OR_IP]

Asks for the network name and password. The password is sent straight over USB into the
board's own flash: it is never logged, printed or written anywhere on the PC. Makes (or reuses)
a pairing token so only your bridge can drive the board over the network, and tells the board
your time zone as a POSIX rule so it can keep time from the internet. The token and host go
into config.json in the runtime folder, for the bridge and for `python -m deskbuddy.ota`.
The ESP32 only does 2.4 GHz Wi-Fi.
"""
from __future__ import annotations

import argparse
import dataclasses
import getpass
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, cast

from deskbuddy.config import AppConfig, SerialConfig, load_app_config
from deskbuddy.contracts import BOARD_READY_MARKER, DeviceTransport, PortScanner, ServiceManager
from deskbuddy.device.ports import describe_ports, select_board_port
from deskbuddy.errors import BoardNotFound, ConfigError, DeskBuddyError, TransportError
from deskbuddy.flash import HARDWARE_CHECKLIST, bridge_paused

__all__ = [
    "WINDOWS_TZ_TO_POSIX",
    "WifiTiming",
    "WifiDeps",
    "WifiOptions",
    "parse_netsh_ssid",
    "current_ssid",
    "windows_zone",
    "posix_tz_for",
    "load_runtime_config",
    "save_runtime_config",
    "host_resolves_ipv4",
    "parse_wifi_status",
    "parse_options",
    "run_wifi_setup",
    "main",
]

log = logging.getLogger("deskbuddy.wifi_setup")

# Windows time zone id (tzutil /g) -> POSIX TZ rule the ESP32's clock understands.
WINDOWS_TZ_TO_POSIX: Mapping[str, str] = {
    "Hawaiian Standard Time": "HST10",
    "Alaskan Standard Time": "AKST9AKDT,M3.2.0,M11.1.0",
    "Pacific Standard Time": "PST8PDT,M3.2.0,M11.1.0",
    "US Mountain Standard Time": "MST7",
    "Mountain Standard Time": "MST7MDT,M3.2.0,M11.1.0",
    "Central Standard Time": "CST6CDT,M3.2.0,M11.1.0",
    "Eastern Standard Time": "EST5EDT,M3.2.0,M11.1.0",
    "Atlantic Standard Time": "AST4ADT,M3.2.0,M11.1.0",
    "Newfoundland Standard Time": "NST3:30NDT,M3.2.0,M11.1.0",
    "E. South America Standard Time": "<-03>3",
    "UTC": "UTC0",
    "Greenwich Standard Time": "GMT0",
    "GMT Standard Time": "GMT0BST,M3.5.0/1,M10.5.0",
    "W. Europe Standard Time": "CET-1CEST,M3.5.0,M10.5.0/3",
    "Central Europe Standard Time": "CET-1CEST,M3.5.0,M10.5.0/3",
    "Central European Standard Time": "CET-1CEST,M3.5.0,M10.5.0/3",
    "Romance Standard Time": "CET-1CEST,M3.5.0,M10.5.0/3",
    "E. Europe Standard Time": "EET-2EEST,M3.5.0,M10.5.0/3",
    "FLE Standard Time": "EET-2EEST,M3.5.0/3,M10.5.0/4",
    "GTB Standard Time": "EET-2EEST,M3.5.0/3,M10.5.0/4",
    "South Africa Standard Time": "SAST-2",
    "Israel Standard Time": "IST-2IDT,M3.4.4/26,M10.5.0",
    "Turkey Standard Time": "<+03>-3",
    "Russian Standard Time": "MSK-3",
    "Arabian Standard Time": "<+04>-4",
    "Pakistan Standard Time": "PKT-5",
    "India Standard Time": "IST-5:30",
    "SE Asia Standard Time": "<+07>-7",
    "China Standard Time": "CST-8",
    "Singapore Standard Time": "<+08>-8",
    "W. Australia Standard Time": "AWST-8",
    "Tokyo Standard Time": "JST-9",
    "Korea Standard Time": "KST-9",
    "Cen. Australia Standard Time": "ACST-9:30ACDT,M10.1.0,M4.1.0/3",
    "AUS Central Standard Time": "ACST-9:30",
    "E. Australia Standard Time": "AEST-10",
    "AUS Eastern Standard Time": "AEST-10AEDT,M10.1.0,M4.1.0/3",
    "New Zealand Standard Time": "NZST-12NZDT,M9.5.0,M4.1.0/3",
}

_DST_OFF_SUFFIX = "_dstoff"         # tzutil adds this when "adjust for daylight saving" is off
_STANDARD_PART = re.compile(r"(<[^>]+>|[A-Za-z]+)[-+]?\d+(:\d+)?")
_SSID_LINE = re.compile(r"^\s*SSID\s*:\s*(.*?)\s*$", re.MULTILINE)
_BOOT_NOISE = ("ok mode", "ESP-ROM", "Build:", "rst:", "SPIWP", "mode:", "load:", "entry")
_IP_FIELD = re.compile(r"\bip=(\d{1,3}(?:\.\d{1,3}){3})\b")

ProcessRunner = Callable[[Sequence[str]], str]
"""Runs a command and returns its stdout; raises OSError or subprocess.SubprocessError."""


@dataclass(frozen=True)
class WifiTiming:
    """Seconds to wait for the board at each step (upstream's numbers)."""

    boot: float = 4.0               # after opening the port, for a possible restart
    confirm: float = 5.0            # for "restarting" after the w line
    rejoin: float = 8.0             # for the boot banner after the restart
    status_reply: float = 2.0       # for each W reply
    status_polls: int = 20          # W requests before giving up
    poll_gap: float = 1.0


@dataclass(frozen=True)
class WifiOptions:
    forget: bool = False
    port: Optional[str] = None
    host: Optional[str] = None


@dataclass(frozen=True)
class WifiDeps:
    scanner: PortScanner
    service: ServiceManager
    open_transport: Callable[[PortScanner, SerialConfig], DeviceTransport]
    config_json: Path
    ask: Callable[[str], str]
    ask_secret: Callable[[str], str]
    echo: Callable[[str], None]
    ssid_default: Callable[[], str]
    tz_rule: Callable[[], tuple[str, str]]        # (Windows zone id, POSIX rule or "")
    resolves: Callable[[str], bool]
    sleep: Callable[[float], None] = time.sleep
    timing: WifiTiming = WifiTiming()


# ---------------------------------------------------------------- PC facts

def _run_text(argv: Sequence[str]) -> str:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    completed = subprocess.run(
        list(argv),
        capture_output=True,
        encoding="oem" if sys.platform == "win32" else "utf-8",
        errors="replace",
        timeout=5,
        creationflags=flags,
        check=False,
    )
    return completed.stdout or ""


def parse_netsh_ssid(text: str) -> str:
    """The connected SSID from `netsh wlan show interfaces` output, or "" if there is none."""
    for found in _SSID_LINE.finditer(text):
        value = found.group(1)
        if value:
            return value
    return ""


def current_ssid(run: ProcessRunner = _run_text) -> str:
    """The PC's current Wi-Fi network name, or "" (no adapter, not connected, netsh missing)."""
    try:
        return parse_netsh_ssid(run(["netsh", "wlan", "show", "interfaces"]))
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("netsh failed: %s", exc)
        return ""


def windows_zone(run: ProcessRunner = _run_text) -> str:
    """The Windows time zone id (e.g. "Pacific Standard Time") from tzutil, else time.tzname."""
    try:
        zone = run(["tzutil", "/g"]).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("tzutil failed: %s", exc)
        zone = ""
    return zone or time.tzname[0]


def posix_tz_for(zone: str) -> str:
    """POSIX rule for a Windows zone id, or "" when the table does not know it."""
    dst_off = zone.endswith(_DST_OFF_SUFFIX)
    key = zone[: -len(_DST_OFF_SUFFIX)] if dst_off else zone
    rule = WINDOWS_TZ_TO_POSIX.get(key.strip(), "")
    if rule and dst_off:
        found = _STANDARD_PART.match(rule)
        return found.group(0) if found else ""
    return rule


def _pc_tz_rule() -> tuple[str, str]:
    zone = windows_zone()
    return zone, posix_tz_for(zone)


def host_resolves_ipv4(host: str, port: int = 0) -> bool:
    """True when `host` has an IPv4 address from this PC (IPv4 only, as the bridge looks it up)."""
    try:
        return bool(socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM))
    except (OSError, UnicodeError):
        return False


# ---------------------------------------------------------------- config.json

def load_runtime_config(path: Path) -> dict[str, object]:
    """config.json as a dict ({} when missing). Bad JSON raises ConfigError, file untouched."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read ({exc.strerror or exc})") from exc
    try:
        data: Any = json.loads(text)
    except ValueError as exc:
        raise ConfigError(
            f"{path}: not valid JSON ({exc}); fix or remove it, then run this again"
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a JSON object")
    return dict(cast("dict[str, object]", data))


def save_runtime_config(path: Path, data: Mapping[str, object]) -> None:
    """Write config.json atomically in upstream's format (2-space indent, trailing newline)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(dict(data), handle, indent=2)
        handle.write("\n")
    os.replace(temporary, path)


def _text_value(data: Mapping[str, object], key: str) -> Optional[str]:
    value = data.get(key)
    return value if isinstance(value, str) and value else None


# ---------------------------------------------------------------- talking to the board

def parse_wifi_status(line: str) -> Optional[str]:
    """The board's IP from a `W` reply ("ok wifi=connected ... ip=1.2.3.4 ..."), or None."""
    found = _IP_FIELD.search(line)
    return found.group(1) if found else None


def _read_until(
    transport: DeviceTransport,
    marker: str,
    seconds: float,
    echo: Callable[[str], None],
) -> Optional[str]:
    """Show the board's lines until one contains `marker` or time runs out; return that line."""
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        for line in transport.read_lines(min(remaining, 0.5)):
            if not line.startswith(_BOOT_NOISE):
                echo(f"  board: {line}")
            if marker in line:
                return line


def _wait_connected(transport: DeviceTransport, deps: WifiDeps) -> Optional[str]:
    """Ask `W` until the board says wifi=connected (bounded). Returns the last W reply."""
    status: Optional[str] = None
    for _ in range(deps.timing.status_polls):
        transport.write_line("W")
        status = _read_until(transport, "ok wifi=", deps.timing.status_reply, deps.echo)
        if status is not None and "wifi=connected" in status:
            return status
        deps.sleep(deps.timing.poll_gap)
    return status


# ---------------------------------------------------------------- the command

def _ask_details(deps: WifiDeps, token: str) -> Optional[str]:
    """Prompt for SSID and password and build the `w` line, or None after telling the user why."""
    default = deps.ssid_default()
    deps.echo("The board only joins 2.4 GHz networks (not 5 GHz-only ones).")
    prompt = f"Wi-Fi network name [{default}]: " if default else "Wi-Fi network name: "
    ssid = deps.ask(prompt).strip() or default
    if not ssid:
        deps.echo("error: no network name given.")
        return None
    password = deps.ask_secret(f"Password for {ssid} (not shown): ")
    if any(bad in ssid + password for bad in ("\t", "\n", "\r")):
        deps.echo("error: tabs and line breaks cannot be sent to the board; nothing was changed.")
        return None
    zone, rule = deps.tz_rule()
    if rule:
        deps.echo(f"Time zone: {zone} -> {rule}")
    else:
        deps.echo(f"Time zone: {zone or 'unknown'} is not in the table, so none is sent; the board "
                  "keeps time from the bridge's heartbeat instead.")
    return f"w {ssid}\t{password}\t{token}\t{rule}"


def run_wifi_setup(options: WifiOptions, config: AppConfig, deps: WifiDeps) -> int:
    """The whole setup flow. Returns the exit code (0 ok, 1 failure, 2 no board)."""
    echo = deps.echo
    serial = config.device.serial
    if options.port is not None:
        serial = dataclasses.replace(serial, port=options.port)
    ports = deps.scanner.scan()
    try:
        chosen = select_board_port(ports, serial)
    except BoardNotFound as exc:
        echo("Serial ports:")
        echo(describe_ports(ports))
        echo(f"Board: none. {str(exc).split(chr(10) + 'Ports found:', 1)[0]}")
        echo(HARDWARE_CHECKLIST)
        return 2
    echo(f"Board: {chosen.device} ({chosen.usb_id()}) {chosen.description}")
    serial = dataclasses.replace(serial, port=chosen.device)
    try:
        stored = load_runtime_config(deps.config_json)
        token = _text_value(stored, "lump_token") or secrets.token_hex(12)
        line = "w" if options.forget else _ask_details(deps, token)
        if line is None:
            return 1
        with bridge_paused(deps.service, echo):
            status = _talk(line, serial, deps, options, stored, token, config)
            del line
    except DeskBuddyError as exc:
        echo(f"error: {exc}")
        return 1
    if options.forget:
        echo("Wi-Fi forgotten.")
        return 0
    if status is None or "wifi=connected" not in status:
        echo("The board saved the details but has not joined yet. Check the network name and "
             "password (and that it is a 2.4 GHz network), then run this again.")
        return 1
    _check_host(status, deps)
    return 0


def _talk(
    line: str,
    serial: SerialConfig,
    deps: WifiDeps,
    options: WifiOptions,
    stored: dict[str, object],
    token: str,
    config: AppConfig,
) -> Optional[str]:
    transport = deps.open_transport(deps.scanner, serial)
    try:
        transport.open()
    except TransportError as exc:
        raise TransportError(f"{exc}\n{HARDWARE_CHECKLIST}") from exc
    try:
        _read_until(transport, BOARD_READY_MARKER, deps.timing.boot, deps.echo)
        transport.read_lines(0)
        transport.write_line(line)
        del line
        if _read_until(transport, "restarting", deps.timing.confirm, deps.echo) is None:
            raise TransportError(
                "the board did not confirm. Is the port's firmware flashed "
                "(python -m deskbuddy.flash)?"
            )
        if options.forget:
            stored.pop("lump_token", None)
        else:
            stored["lump_token"] = token
            stored["lump_host"] = options.host or config.device.wifi.host
        save_runtime_config(deps.config_json, stored)
        deps.echo(f"Saved the pairing token and host in {deps.config_json}")
        if options.forget:
            return None
        _read_until(transport, BOARD_READY_MARKER, deps.timing.rejoin, deps.echo)
        deps.echo("Joining the network...")
        return _wait_connected(transport, deps)
    finally:
        transport.close()


def _check_host(status: str, deps: WifiDeps) -> None:
    """After joining: make sure lump_host resolves here; offer the board's IP if it does not."""
    stored = load_runtime_config(deps.config_json)
    host = _text_value(stored, "lump_host") or ""
    ip = parse_wifi_status(status)
    deps.echo("\nThe board is on Wi-Fi.")
    if host and deps.resolves(host):
        deps.echo(f"{host} resolves from this PC; the bridge will find the board there once you "
                  "unplug it and power it from any USB charger.")
        return
    deps.echo(f"{host or 'The host'} does not resolve from this PC "
              "(common on Windows for .local names).")
    if ip is None:
        deps.echo("The board did not report its IP; run this again with --host <the board's IP>.")
        return
    deps.echo(f"The board's IP address is {ip}.")
    answer = deps.ask(f"Store {ip} as lump_host instead? [y/N]: ").strip().lower()
    if answer in ("y", "yes"):
        stored["lump_host"] = ip
        save_runtime_config(deps.config_json, stored)
        deps.echo(f"lump_host is now {ip}. Give the board a fixed IP in your router "
                  "so it stays valid.")
    else:
        deps.echo("Left lump_host as it was.")


# ---------------------------------------------------------------- command line

def parse_options(argv: Optional[Sequence[str]] = None) -> WifiOptions:
    parser = argparse.ArgumentParser(
        prog="python -m deskbuddy.wifi_setup",
        description="Put the board on your Wi-Fi (USB cable needed once).",
    )
    parser.add_argument("--forget", action="store_true", help="turn the board's Wi-Fi off again")
    parser.add_argument("--port", metavar="COMx", help="serial port to use instead of auto-detect")
    parser.add_argument("--host", metavar="NAME_OR_IP",
                        help="store this as lump_host (default: device.wifi.host)")
    parsed = parser.parse_args(argv)
    port: Optional[str] = parsed.port
    host: Optional[str] = parsed.host
    return WifiOptions(forget=bool(parsed.forget), port=port, host=host)


def _serial_transport(scanner: PortScanner, serial: SerialConfig) -> DeviceTransport:
    from deskbuddy.device.transport import SerialTransport

    return SerialTransport(scanner, serial)


def main(argv: Optional[Sequence[str]] = None) -> int:
    options = parse_options(argv)
    try:
        config = load_app_config()
    except ConfigError as exc:
        print(f"error: {exc}")
        return 1
    from deskbuddy.device.serial_scan import SerialPortScanner
    from deskbuddy.paths import RuntimePaths
    from deskbuddy.platform.windows.service import TaskSchedulerService

    deps = WifiDeps(
        scanner=SerialPortScanner(),
        service=TaskSchedulerService.from_config(config.bridge),
        open_transport=_serial_transport,
        config_json=RuntimePaths().config_json,
        ask=input,
        ask_secret=getpass.getpass,
        echo=print,
        ssid_default=current_ssid,
        tz_rule=_pc_tz_rule,
        resolves=host_resolves_ipv4,
    )
    return run_wifi_setup(options, config, deps)


if __name__ == "__main__":
    sys.exit(main())
