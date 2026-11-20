"""Update the board over Wi-Fi: program, art, or both, sending only what changed.

Windows port of upstream tools/ota.py.

    python -m deskbuddy.ota            build, then send whatever differs
    python -m deskbuddy.ota --art      only the art blob of the active art set
    python -m deskbuddy.ota --app      only the program (builds it first)
    options: --force (send even if unchanged)  --no-build  --host <name or IP>

Asks the board for SHA-256 hashes of what it runs (GET /info), compares them with the local
files and POSTs the ones that differ; the board checks each upload and restarts. The pairing
token and host come from config.json in the runtime folder (written by
`python -m deskbuddy.wifi_setup`). The token is never printed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import socket
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, cast

from deskbuddy.config import AppConfig, load_app_config, repo_root
from deskbuddy.errors import ConfigError, DeskBuddyError, TransportError
from deskbuddy.flash import (
    FlashFiles,
    Runner,
    build_firmware,
    check_art_file,
    console_write,
    read_layout,
    resolve_art,
    run_streaming,
)
from deskbuddy.wifi_setup import load_runtime_config

__all__ = [
    "OtaOptions",
    "OtaTiming",
    "OtaDeps",
    "BoardInfo",
    "resolve_ipv4",
    "OtaClient",
    "parse_options",
    "run_ota",
    "main",
]

log = logging.getLogger("deskbuddy.ota")

TOKEN_HEADER = "X-Lump-Token"
_REFUSED = (
    "the board refused the pairing token: run python -m deskbuddy.wifi_setup again "
    "(USB cable needed)."
)


@dataclass(frozen=True)
class OtaOptions:
    app: bool = False
    art: bool = False
    force: bool = False
    no_build: bool = False
    host: Optional[str] = None

    @property
    def want_app(self) -> bool:
        return self.app or not self.art

    @property
    def want_art(self) -> bool:
        return self.art or not self.app


@dataclass(frozen=True)
class OtaTiming:
    """Seconds (upstream's numbers)."""

    info_timeout: float = 30.0      # hashing ~10 MB of flash takes a moment
    upload_timeout: float = 600.0
    restart_grace: float = 3.0      # before asking again after an upload
    back_within: float = 60.0
    back_poll: float = 1.5
    back_info_timeout: float = 3.0


@dataclass(frozen=True)
class BoardInfo:
    """The board's GET /info reply."""

    running: str
    app_sha: str
    art_sha: str
    art_ok: bool
    art_room: int
    app_room: int

    @classmethod
    def from_json(cls, body: str) -> "BoardInfo":
        try:
            data: Any = json.loads(body)
        except ValueError as exc:
            raise TransportError(
                f"the board's /info reply is not JSON ({exc}): {body[:200]!r}"
            ) from exc
        if not isinstance(data, dict):
            raise TransportError(f"the board's /info reply is not a JSON object: {body[:200]!r}")
        fields = cast("dict[str, object]", data)

        def text(key: str) -> str:
            value = fields.get(key)
            return value if isinstance(value, str) else ""

        def number(key: str) -> int:
            value = fields.get(key)
            return value if isinstance(value, int) and not isinstance(value, bool) else 0

        return cls(
            running=text("running"),
            app_sha=text("app_sha"),
            art_sha=text("art_sha"),
            art_ok=fields.get("art_ok") is True,
            art_room=number("art_room"),
            app_room=number("app_room"),
        )

    def describe(self) -> str:
        return f"running {self.running or '?'}, art {'ok' if self.art_ok else 'MISSING/BAD'}"


def resolve_ipv4(host: str, port: int) -> str:
    """The host's IPv4 address. IPv4 only: a .local lookup otherwise waits for an IPv6 answer."""
    try:
        found = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise TransportError(
            f"cannot find {host} on the network ({exc}). Check the board is on Wi-Fi; on Windows "
            ".local names often do not resolve, so pass --host <the board's IP> or run "
            "python -m deskbuddy.wifi_setup to store its IP."
        ) from exc
    for _family, _type, _proto, _name, address in found:
        return str(address[0])
    raise TransportError(f"{host} has no IPv4 address; pass --host <the board's IP>.")


class OtaClient:
    """HTTP calls to the board's update server. Never puts the token in a message."""

    def __init__(self, address: str, port: int, token: str) -> None:
        self._base = f"http://{address}:{port}"
        self._token = token
        self.address = address

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "<token>") if self._token else text

    def request(
        self,
        path: str,
        data: Optional[bytes] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: float = 10.0,
    ) -> tuple[int, str]:
        """(status, body). Network failures raise OSError (URLError is one)."""
        all_headers = {TOKEN_HEADER: self._token, **(headers or {})}
        req = urllib.request.Request(
            self._base + path,
            data=data,
            headers=all_headers,
            method="POST" if data is not None else "GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                status: int = response.status
                return status, self._scrub(response.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            return exc.code, self._scrub(exc.read().decode("utf-8", errors="replace"))

    def info(self, app_len: int, art_len: int, timeout: float) -> BoardInfo:
        status, body = self.request(f"/info?app_len={app_len}&art_len={art_len}", timeout=timeout)
        if status == 401:
            raise TransportError(_REFUSED)
        if status != 200:
            raise TransportError(f"/info failed ({status}): {body.strip()}")
        return BoardInfo.from_json(body)

    def send(self, kind: str, data: bytes, extra: Mapping[str, str], timeout: float) -> None:
        headers = {
            "Content-Type": "application/octet-stream",
            "X-Lump-Size": str(len(data)),
            **extra,
        }
        try:
            status, body = self.request(
                f"/update/{kind}", data=data, headers=headers, timeout=timeout
            )
        except OSError as exc:
            reason = self._scrub(str(exc))
            raise TransportError(f"{kind} upload to {self.address} failed: {reason}") from exc
        if status == 401:
            raise TransportError(_REFUSED)
        if status != 200:
            raise TransportError(f"{kind} update failed ({status}): {body.strip()}")


@dataclass(frozen=True)
class OtaDeps:
    config_json: Path
    files: FlashFiles
    runner: Runner
    echo: Callable[[str], None]
    stream: Callable[[str], None]
    resolve: Callable[[str, int], str] = resolve_ipv4
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    timing: OtaTiming = OtaTiming()


def _wait_back(client: OtaClient, deps: OtaDeps) -> BoardInfo:
    """After a restart: wait (bounded) until the board answers again on Wi-Fi."""
    deadline = deps.clock() + deps.timing.back_within
    deps.sleep(deps.timing.restart_grace)
    while True:
        try:
            return client.info(0, 0, timeout=deps.timing.back_info_timeout)
        except OSError:
            if deps.clock() >= deadline:
                raise TransportError(
                    f"the board did not come back on Wi-Fi within {deps.timing.back_within:g} s. "
                    "Check the glass; a cable flash (python -m deskbuddy.flash) can recover it."
                ) from None
            deps.sleep(deps.timing.back_poll)


def _read(path: Path, what: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"missing {what}: {path} ({exc.strerror or exc})") from exc


def run_ota(options: OtaOptions, config: AppConfig, deps: OtaDeps) -> int:
    """The whole OTA flow. Returns the exit code."""
    try:
        _run(options, config, deps)
    except DeskBuddyError as exc:
        deps.echo(f"error: {exc}")
        return 1
    return 0


def _run(options: OtaOptions, config: AppConfig, deps: OtaDeps) -> None:
    echo = deps.echo
    stored = load_runtime_config(deps.config_json)
    token = stored.get("lump_token")
    if not isinstance(token, str) or not token:
        raise ConfigError(
            f"no pairing token in {deps.config_json}: run python -m deskbuddy.wifi_setup first "
            "(needs the USB cable once)."
        )
    stored_host = stored.get("lump_host")
    if not isinstance(stored_host, str) or not stored_host:
        stored_host = config.device.wifi.host
    host = options.host or stored_host
    files = deps.files
    if options.want_app and not options.no_build:
        echo("Building the firmware...")
        build_firmware(files, deps.runner, deps.stream)
    app = _read(files.firmware_bin, "program (build it first)") if options.want_app else b""
    art = b""
    art_path: Optional[Path] = None
    if options.want_art:
        art_path = resolve_art(None, config, files.repo)
        layout = read_layout(files.partitions_csv, config.art.partition_name)
        checked = check_art_file(art_path, config, layout.art)
        art = _read(art_path, "art blob")
        blob = checked.blob
        herd = checked.herd
        herd_note = "" if herd is None else f"; herd {herd.total_bytes:,} bytes, {herd.frame_count:,} sprites"
        echo(f"Art OK: {art_path} ({checked.total_bytes:,} bytes, {blob.frame_count:,} frames{herd_note})")
    port = config.device.wifi.ota_port
    address = deps.resolve(host, port)
    client = OtaClient(address, port, token)
    try:
        have = client.info(len(app), len(art), timeout=deps.timing.info_timeout)
    except OSError as exc:
        raise TransportError(
            f"could not reach the board at {host} ({address}:{port}): {exc}"
        ) from exc
    echo(f"Board at {address}: {have.describe()}")
    todo: list[tuple[str, bytes, dict[str, str]]] = []
    if options.want_art:
        if len(art) > have.art_room:
            raise ConfigError(
                f"{art_path} is {len(art):,} bytes but the board's art partition holds "
                f"{have.art_room:,} "
                f"(over by {len(art) - have.art_room:,})"
            )
        art_sha = hashlib.sha256(art).hexdigest()
        if options.force or art_sha != have.art_sha:
            todo.append(("art", art, {"X-Lump-Sha256": art_sha}))
        else:
            echo("art: already up to date")
    if options.want_app:
        if len(app) > have.app_room:
            raise ConfigError(
                f"firmware.bin is {len(app):,} bytes but a program slot holds {have.app_room:,} "
                f"(over by {len(app) - have.app_room:,})"
            )
        if options.force or hashlib.sha256(app).hexdigest() != have.app_sha:
            todo.append(("app", app, {"X-Lump-MD5": hashlib.md5(app).hexdigest()}))
        else:
            echo("program: already up to date")
    for kind, data, extra in todo:
        echo(f"sending {kind} ({len(data) / 1e6:.1f} MB)...")
        started = deps.clock()
        client.send(kind, data, extra, deps.timing.upload_timeout)
        elapsed = max(deps.clock() - started, 0.1)
        rate = len(data) * 8 / 1e6 / elapsed
        echo(f"  done in {elapsed:.0f} s ({rate:.1f} Mbit/s); the board is restarting")
        back = _wait_back(client, deps)
        echo(f"  back: {back.describe()}")
    if todo:
        echo("The board is up to date.")


def parse_options(argv: Optional[Sequence[str]] = None) -> OtaOptions:
    parser = argparse.ArgumentParser(
        prog="python -m deskbuddy.ota",
        description="Update the board over Wi-Fi, sending only what changed.",
    )
    parser.add_argument("--app", action="store_true", help="only the program")
    parser.add_argument("--art", action="store_true", help="only the art blob")
    parser.add_argument("--force", action="store_true",
                        help="send even if the board already has it")
    parser.add_argument("--no-build", action="store_true",
                        help="do not run pio before sending the program")
    parser.add_argument("--host",
                        help="board address (default: lump_host, else device.wifi.host)")
    parsed = parser.parse_args(argv)
    host: Optional[str] = parsed.host
    return OtaOptions(
        app=bool(parsed.app),
        art=bool(parsed.art),
        force=bool(parsed.force),
        no_build=bool(parsed.no_build),
        host=host,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    options = parse_options(argv)
    try:
        config = load_app_config()
    except ConfigError as exc:
        print(f"error: {exc}")
        return 1
    from deskbuddy.paths import RuntimePaths

    deps = OtaDeps(
        config_json=RuntimePaths().config_json,
        files=FlashFiles.for_repo(repo_root()),
        runner=run_streaming,
        echo=print,
        stream=console_write,
    )
    return run_ota(options, config, deps)


if __name__ == "__main__":
    sys.exit(main())
