"""Build and flash the board over USB. Windows port of upstream tools/flash.sh.

    python -m deskbuddy.flash [--dry-run] [--no-build] [--no-art] [--art-only] [--art PATH]
                              [--paced] [--port COMx] [--baud N] [--restore PATH]

Writes the bootloader, partition table, boot_app0 (makes app0 the boot slot), the program and,
unless --no-art, the art blob into the partition named by art.partition_name. Every offset
except the bootloader's and the partition table's comes from firmware/partitions_lump.csv.
The art blob is validated before the board is touched. The bridge's scheduled task is paused
while esptool owns the COM port. One attempt only: on failure it says what to try and stops.

Day to day, `python -m deskbuddy.ota` updates the board over Wi-Fi instead.
"""
from __future__ import annotations

import argparse
import codecs
import dataclasses
import logging
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Generator, Mapping, Optional, Sequence

from deskbuddy.art.herdbin import HerdBlobInfo, parse_herd, split_art
from deskbuddy.art.lumpbin import parse_blob
from deskbuddy.config import (
    AppConfig,
    Partition,
    SerialConfig,
    load_app_config,
    read_partition,
    repo_root,
)
from deskbuddy.contracts import (
    BOARD_READY_MARKER,
    BlobInfo,
    PortScanner,
    ServiceManager,
    ServiceState,
)
from deskbuddy.device.ports import describe_ports, select_board_port, wait_for_board
from deskbuddy.errors import (
    ArtBudgetExceeded,
    ArtError,
    ArtFormatError,
    BoardNotFound,
    ConfigError,
    DeskBuddyError,
    HardwareAttentionNeeded,
    ServiceError,
    TransportError,
)

__all__ = [
    "HARDWARE_CHECKLIST",
    "ART_MISSING_MARKER",
    "MODE_FULL",
    "MODE_APP",
    "MODE_ART",
    "MODE_RESTORE",
    "FlashFiles",
    "FlashLayout",
    "FlashWrite",
    "FlashPlan",
    "FlashOptions",
    "FlashDeps",
    "RunResult",
    "Runner",
    "BannerReader",
    "read_layout",
    "plan_flash",
    "ArtFileInfo",
    "check_art_file",
    "validate_art",
    "resolve_art",
    "check_plan_files",
    "flash_size_bytes",
    "platformio_env",
    "build_firmware",
    "bridge_paused",
    "run_streaming",
    "read_boot_banner",
    "parse_options",
    "console_write",
    "run_flash",
    "main",
]

log = logging.getLogger("deskbuddy.flash")

HARDWARE_CHECKLIST = "\n".join(
    [
        "Hardware checklist:",
        "  1. Plug into a USB 2.0 port directly on the motherboard (back panel), not a hub.",
        "  2. Some USB-A to USB-C adapters and cables carry power only: try another one.",
        "  3. Force download mode: hold BOOT, tap RESET, release BOOT",
        "     (or plug the cable in while holding BOOT).",
        "  4. A healthy board shows in Device Manager under Ports (COM & LPT) as",
        '     "USB-Enhanced-SERIAL CH343 (COMn)" (WCH driver) or "USB Serial Device (COMn)",',
        "     VID 1A86.",
    ]
)

ART_MISSING_MARKER = "err lump art missing"     # firmware boot line when the art is absent or bad

MODE_FULL = "full"          # bootloader, partitions, boot_app0, program, art
MODE_APP = "app"            # the same without art (--no-art)
MODE_ART = "art"            # only the art blob (--art-only)
MODE_RESTORE = "restore"    # a whole-flash image at offset 0 (--restore)

# Fixed by the ESP32-S3 boot ROM and the Arduino build's partition table location; they are
# not in partitions_lump.csv. Everything else is read from the CSV.
BOOTLOADER_OFFSET = 0x0
PARTITION_TABLE_OFFSET = 0x8000
OTADATA_PARTITION = "otadata"       # boot_app0.bin initialises it so app0 boots
APP_PARTITION = "app0"

RESTORE_CONFIRMATION = "restore"
_TAIL_CHARS = 8000
_TAIL_LINES = 15
_BANNER_SECONDS = 8.0
_READ_CHUNK = 4096

_DATA_ERROR = re.compile(
    r"checksum|0105|invalid|timed? ?out|packet|corrupt|md5|serial data stream stopped|"
    r"failed to write|unexpected",
    re.IGNORECASE,
)
_MID_WRITE = re.compile(r"writing at", re.IGNORECASE)
_PORT_BUSY = re.compile(r"access is denied|permissionerror|could not open port", re.IGNORECASE)


# ---------------------------------------------------------------- data

@dataclass(frozen=True)
class FlashFiles:
    """Where the tools and build outputs live. `for_repo` gives the real layout."""

    repo: Path
    firmware_dir: Path
    build_dir: Path
    partitions_csv: Path
    platformio_core: Path
    boot_app0: Path
    pio: Path
    paced_script: Path

    @classmethod
    def for_repo(cls, repo: Path) -> "FlashFiles":
        core = repo / ".platformio"
        firmware = repo / "firmware"
        return cls(
            repo=repo,
            firmware_dir=firmware,
            build_dir=firmware / ".pio" / "build" / "buddy",
            partitions_csv=firmware / "partitions_lump.csv",
            platformio_core=core,
            boot_app0=core / "packages" / "framework-arduinoespressif32" / "tools" / "partitions"
            / "boot_app0.bin",
            pio=_find_pio(repo),
            paced_script=repo / "tools" / "paced_esptool.py",
        )

    @property
    def firmware_bin(self) -> Path:
        return self.build_dir / "firmware.bin"


@dataclass(frozen=True)
class FlashLayout:
    """The partitions the flash tool writes into, from the partitions CSV."""

    otadata: Partition
    app: Partition
    art: Partition


@dataclass(frozen=True)
class FlashWrite:
    offset: int
    path: Path
    label: str


@dataclass(frozen=True)
class FlashPlan:
    """One esptool run: what goes where, and the exact argument list."""

    mode: str
    port: str
    paced: bool
    writes: tuple[FlashWrite, ...]
    argv: tuple[str, ...]

    @property
    def command_line(self) -> str:
        """The argv as one line the user can paste (paths with spaces quoted)."""
        return subprocess.list2cmdline(list(self.argv))


@dataclass(frozen=True)
class FlashOptions:
    dry_run: bool = False
    no_build: bool = False
    mode: str = MODE_FULL
    art: Optional[Path] = None
    paced: bool = False
    port: Optional[str] = None
    baud: Optional[int] = None
    restore: Optional[Path] = None


@dataclass(frozen=True)
class RunResult:
    returncode: int
    output: str        # the last part of the combined stdout/stderr


Echo = Callable[[str], None]
Runner = Callable[[Sequence[str], Mapping[str, str], Optional[Path], Echo], RunResult]
"""Runs argv with env and cwd, passing output text to the echo as it arrives."""

BannerReader = Callable[[SerialConfig, float], Optional[str]]
"""Opens the board's port read-only for up to N seconds; returns the banner line or None."""


@dataclass(frozen=True)
class FlashDeps:
    """Everything that touches the outside world, so tests can replace it."""

    scanner: PortScanner
    service: ServiceManager
    runner: Runner
    read_banner: BannerReader
    ask: Callable[[str], str]
    echo: Echo                          # one line of our own output
    stream: Echo                        # raw subprocess output, no newline added
    sleep: Callable[[float], None] = time.sleep


# ---------------------------------------------------------------- pure planning

def read_layout(csv_path: Path, art_partition_name: str) -> FlashLayout:
    return FlashLayout(
        otadata=read_partition(csv_path, OTADATA_PARTITION),
        app=read_partition(csv_path, APP_PARTITION),
        art=read_partition(csv_path, art_partition_name),
    )


def _hex(value: int) -> str:
    return f"0x{value:x}"


def plan_flash(
    config: AppConfig,
    files: FlashFiles,
    layout: FlashLayout,
    port: str,
    mode: str,
    art: Optional[Path] = None,
    paced: bool = False,
    baud: Optional[int] = None,
    restore_image: Optional[Path] = None,
    python: str = sys.executable,
) -> FlashPlan:
    """The esptool command for one flash. Touches no file and no device."""
    flash = config.device.flash
    writes: list[FlashWrite] = []
    flash_mode, flash_size = flash.flash_mode, flash.flash_size
    if mode == MODE_RESTORE:
        if restore_image is None:
            raise ConfigError("--restore needs the path of a full-flash image")
        writes.append(FlashWrite(BOOTLOADER_OFFSET, restore_image, "full-flash image"))
        flash_mode, flash_size = "keep", "keep"       # write the image byte for byte
    else:
        if mode in (MODE_FULL, MODE_APP):
            writes += [
                FlashWrite(BOOTLOADER_OFFSET, files.build_dir / "bootloader.bin", "bootloader"),
                FlashWrite(
                    PARTITION_TABLE_OFFSET, files.build_dir / "partitions.bin", "partition table"
                ),
                FlashWrite(layout.otadata.offset, files.boot_app0, "boot_app0"),
                FlashWrite(layout.app.offset, files.firmware_bin, "program"),
            ]
        elif mode != MODE_ART:
            raise ConfigError(f"unknown flash mode {mode!r}")
        if mode in (MODE_FULL, MODE_ART):
            if art is None:
                raise ConfigError("flashing art needs the path of an art blob")
            writes.append(FlashWrite(layout.art.offset, art, f"art ({layout.art.name} partition)"))
    if paced:
        argv = [python, "-I", str(files.paced_script)]
        argv += ["--chip", flash.chip, "--port", port, "--no-stub"]
    else:
        argv = [python, "-m", "esptool", "--chip", flash.chip, "--port", port]
    argv += [
        "--baud", str(baud if baud is not None else config.device.serial.flash_baud),
        "write-flash", "--flash-mode", flash_mode, "--flash-size", flash_size,
    ]
    for write in writes:
        argv += [_hex(write.offset), str(write.path)]
    return FlashPlan(mode=mode, port=port, paced=paced, writes=tuple(writes), argv=tuple(argv))


def flash_size_bytes(text: str) -> int:
    """"16MB" -> bytes. Raises ConfigError for "detect", "keep" or anything unreadable."""
    found = re.fullmatch(r"(\d+)\s*(KB|MB)", text.strip(), re.IGNORECASE)
    if found is None:
        raise ConfigError(
            f"display.yaml: device.flash.flash_size is {text!r}; "
            "--restore needs a fixed size such as 16MB"
        )
    unit = 1024 if found.group(2).upper() == "KB" else 1024 * 1024
    return int(found.group(1)) * unit


# ---------------------------------------------------------------- checks before the board

def resolve_art(override: Optional[Path], config: AppConfig, repo: Path) -> Path:
    """--art PATH if given, else the active art set's output under the repo root."""
    if override is not None:
        return override if override.is_absolute() else override.resolve()
    return repo / config.art.output_for(config.art.active)


@dataclass(frozen=True)
class ArtFileInfo:
    """A checked art file: the LUMP blob, the herd section after it (if any), the file size."""

    blob: BlobInfo
    herd: Optional[HerdBlobInfo]
    total_bytes: int

    def describe(self) -> str:
        """E.g. "3,155,118 bytes, 248 frames, 10 moods" plus the herd part when there is one."""
        text = f"{self.total_bytes:,} bytes, {self.blob.frame_count:,} frames, {len(self.blob.moods)} moods"
        if self.herd is not None:
            text += (f"; herd {self.herd.total_bytes:,} bytes, {self.herd.frame_count:,} sprites, "
                     f"{len(self.herd.slots)} slots")
        return text


def validate_art(path: Path, config: AppConfig, partition: Partition) -> BlobInfo:
    """Read and fully check an art file; the LUMP blob's info (see check_art_file)."""
    return check_art_file(path, config, partition).blob


def check_art_file(path: Path, config: AppConfig, partition: Partition) -> ArtFileInfo:
    """Read and fully check an art file (a LUMP blob, optionally followed by a herd section)
    against the panel, the budget and the partition. The whole file counts towards both limits."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ArtError(
            f"cannot read the art blob {path} ({exc.strerror or exc}). Bake it first "
            "(python -m deskbuddy.art.bake) or pass --art PATH."
        ) from exc
    size = len(data)
    for limit, what in (
        (partition.size, f"the {partition.name} partition holds"),
        (config.art.budget_bytes, "art.budget_bytes is"),
    ):
        if size > limit:
            raise ArtBudgetExceeded(
                f"{path} is {size:,} bytes but {what} {limit:,} (over by {size - limit:,}). "
                "Re-bake with a smaller palette or fewer frames.",
                size,
                limit,
            )
    display = config.display
    try:
        lump, herd = split_art(data, display.pixel_count)
        blob = parse_blob(lump, display.pixel_count)
        herd_info = None if herd is None else parse_herd(herd)
    except ArtFormatError as exc:
        raise ArtFormatError(
            f"{path} is not a valid art blob for this {display.width}x{display.height} panel "
            f"({display.pixel_count:,} pixels per frame): {exc}"
        ) from exc
    return ArtFileInfo(blob=blob, herd=herd_info, total_bytes=size)


def check_plan_files(plan: FlashPlan, layout: FlashLayout, config: AppConfig) -> tuple[int, ...]:
    """Size of each write in the plan, after checking every file exists and fits."""
    sizes: list[int] = []
    for write in plan.writes:
        try:
            size = write.path.stat().st_size
        except OSError:
            is_image = write.label == "full-flash image"
            hint = "check the path" if is_image else "run without --no-build"
            raise ConfigError(f"{write.label} not found: {write.path} ({hint})") from None
        sizes.append(size)
        if write.label == "program" and size > layout.app.size:
            raise ConfigError(
                f"{write.path} is {size:,} bytes but the {layout.app.name} slot holds "
                f"{layout.app.size:,} (over by {size - layout.app.size:,})"
            )
    if plan.mode == MODE_RESTORE:
        expected = flash_size_bytes(config.device.flash.flash_size)
        if sizes[0] != expected:
            raise ConfigError(
                f"{plan.writes[0].path} is {sizes[0]:,} bytes; a full-flash image for this "
                f"{config.device.flash.flash_size} board must be exactly {expected:,} bytes "
                f"(off by {sizes[0] - expected:+,})"
            )
    return tuple(sizes)


# ---------------------------------------------------------------- subprocesses

def _find_pio(repo: Path) -> Path:
    scripts = "Scripts" if os.name == "nt" else "bin"
    name = "pio.exe" if os.name == "nt" else "pio"
    candidate = repo / ".venv" / scripts / name
    if candidate.exists():
        return candidate
    beside = Path(sys.executable).parent / name
    return beside if beside.exists() else candidate


def platformio_env(files: FlashFiles, base: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Environment for pio and esptool: the repo's PlatformIO folder, UTF-8 output."""
    env = dict(os.environ if base is None else base)
    env["PLATFORMIO_CORE_DIR"] = str(files.platformio_core)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _last_lines(text: str, count: int = _TAIL_LINES) -> str:
    lines = [line.rstrip() for line in re.split(r"[\r\n]+", text) if line.strip()]
    return "\n".join(lines[-count:])


def build_firmware(files: FlashFiles, runner: Runner, stream: Echo) -> None:
    """`pio run` in firmware/ (also regenerates the display header). Raises on failure."""
    if not files.pio.exists():
        raise DeskBuddyError(
            f"PlatformIO not found at {files.pio}. Install it into the repo venv "
            "(.venv\\Scripts\\pip install platformio), or pass --no-build."
        )
    argv = [str(files.pio), "run", "-d", str(files.firmware_dir)]
    result = runner(argv, platformio_env(files), files.firmware_dir, stream)
    if result.returncode != 0:
        raise DeskBuddyError(
            f"build failed (pio exit {result.returncode}). "
            f"Last lines:\n{_last_lines(result.output)}"
        )


def run_streaming(
    argv: Sequence[str], env: Mapping[str, str], cwd: Optional[Path], echo: Echo
) -> RunResult:
    """The real runner: one subprocess, output passed to `echo` as it arrives."""
    try:
        process = subprocess.Popen(
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=dict(env),
            cwd=str(cwd) if cwd is not None else None,
        )
    except OSError as exc:
        return RunResult(-1, f"could not start {argv[0]}: {exc}")
    stdout = process.stdout
    if stdout is None:
        return RunResult(process.wait(), "")
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    tail = ""
    fd = stdout.fileno()
    while True:
        chunk = os.read(fd, _READ_CHUNK)
        if not chunk:
            break
        text = decoder.decode(chunk)
        echo(text)
        tail = (tail + text)[-_TAIL_CHARS:]
    stdout.close()
    return RunResult(process.wait(), tail)


@contextmanager
def bridge_paused(service: ServiceManager, echo: Echo) -> Generator[bool, None, None]:
    """Stop the bridge task if it is running; start it again on the way out, only if it was."""
    was_running = service.status().state is ServiceState.RUNNING
    if was_running:
        echo(f"Pausing the bridge task {service.name} so the COM port is free...")
        service.stop()
    try:
        yield was_running
    finally:
        if was_running:
            try:
                service.start()
                echo(f"Bridge task {service.name} started again.")
            except ServiceError as exc:
                echo(f"warning: could not restart the bridge task: {exc}")


def read_boot_banner(serial: SerialConfig, seconds: float) -> Optional[str]:
    """Open the board read-only (no reset, nothing sent) and wait for its boot line."""
    from deskbuddy.device.serial_scan import SerialPortScanner
    from deskbuddy.device.transport import SerialTransport

    transport = SerialTransport(SerialPortScanner(), serial)
    transport.open()
    try:
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            for line in transport.read_lines(min(remaining, 0.5)):
                if BOARD_READY_MARKER in line or ART_MISSING_MARKER in line:
                    return line
    finally:
        transport.close()


# ---------------------------------------------------------------- the command

def _failure_hints(output: str, plan: FlashPlan) -> list[str]:
    hints: list[str] = []
    if _PORT_BUSY.search(output):
        hints.append(
            f"{plan.port} is in use or refused. Close any serial monitor, Arduino IDE or "
            "PlatformIO monitor holding it, then run this again."
        )
    if _MID_WRITE.search(output) and _DATA_ERROR.search(output) and not plan.paced:
        hints.append(
            "The write failed part way in a way that looks like dropped bytes. Run again with "
            "--paced (slower: small bursts, ROM loader)."
        )
    return hints


def _print_plan(plan: FlashPlan, sizes: Sequence[int], echo: Echo) -> None:
    echo(f"esptool ({'paced, ROM loader' if plan.paced else 'plain'}) will write to {plan.port}:")
    for write, size in zip(plan.writes, sizes):
        echo(f"  {_hex(write.offset):>9}  {size:>12,} bytes  {write.label}: {write.path}")
    echo("Command:")
    echo(f"  {plan.command_line}")


def run_flash(options: FlashOptions, config: AppConfig, deps: FlashDeps, files: FlashFiles) -> int:
    """The whole flash flow. Returns the exit code (0 ok, 1 failure, 2 no board)."""
    echo = deps.echo
    serial = config.device.serial
    if options.port is not None:
        serial = dataclasses.replace(serial, port=options.port)
    ports = deps.scanner.scan()
    echo("Serial ports:")
    echo(describe_ports(ports))
    try:
        chosen = select_board_port(ports, serial)
    except BoardNotFound as exc:
        echo(f"Board: none. {str(exc).split(chr(10) + 'Ports found:', 1)[0]}")
        echo(HARDWARE_CHECKLIST)
        return 2
    echo(f"Board: {chosen.device} ({chosen.usb_id()}) {chosen.description}")
    try:
        return _flash_on(options, config, deps, files, serial, chosen.device)
    except HardwareAttentionNeeded as exc:
        echo(f"error: {exc}")
        echo(exc.instruction)
        return 1
    except DeskBuddyError as exc:
        echo(f"error: {exc}")
        return 1


def _flash_on(
    options: FlashOptions,
    config: AppConfig,
    deps: FlashDeps,
    files: FlashFiles,
    serial: SerialConfig,
    port: str,
) -> int:
    echo = deps.echo
    mode = MODE_RESTORE if options.restore is not None else options.mode
    layout = read_layout(files.partitions_csv, config.art.partition_name)
    paced = options.paced or config.device.flash.paced
    if mode in (MODE_FULL, MODE_APP) and not options.no_build:
        command = subprocess.list2cmdline([str(files.pio), "run", "-d", str(files.firmware_dir)])
        if options.dry_run:
            echo("Dry run: not building; a real run first runs "
                 f"(PLATFORMIO_CORE_DIR={files.platformio_core}):")
            echo(f"  {command}")
        else:
            echo("Building the firmware...")
            build_firmware(files, deps.runner, deps.stream)
    art: Optional[Path] = None
    if mode in (MODE_FULL, MODE_ART):
        art = resolve_art(options.art, config, files.repo)
        checked = check_art_file(art, config, layout.art)
        echo(
            f"Art OK: {art} ({checked.describe()}; "
            f"{layout.art.name} partition {layout.art.size:,} bytes at "
            f"{_hex(layout.art.offset)}, budget {config.art.budget_bytes:,})"
        )
    restore = options.restore
    if restore is not None and not restore.is_absolute():
        restore = restore.resolve()
    plan = plan_flash(
        config, files, layout, port, mode,
        art=art, paced=paced, baud=options.baud, restore_image=restore,
    )
    sizes = check_plan_files(plan, layout, config)
    _print_plan(plan, sizes, echo)
    if options.dry_run:
        status = deps.service.status()
        echo(f"Bridge task {deps.service.name}: {status.state.value} ({status.detail}); a real run "
             "stops it first if running and starts it again afterwards.")
        echo("Dry run: nothing was written; the bridge task was not touched.")
        return 0
    if mode == MODE_RESTORE:
        echo(f"This overwrites the WHOLE flash of the board on {port} with {plan.writes[0].path}.")
        answer = deps.ask(f"Type {RESTORE_CONFIRMATION} to go ahead: ").strip()
        if answer != RESTORE_CONFIRMATION:
            echo("Not confirmed; nothing was written.")
            return 1
    with bridge_paused(deps.service, echo):
        result = deps.runner(plan.argv, platformio_env(files), files.repo, deps.stream)
        if result.returncode != 0:
            hints = _failure_hints(result.output, plan)
            raise HardwareAttentionNeeded(
                f"esptool failed (exit {result.returncode}). "
                f"Last lines:\n{_last_lines(result.output)}",
                "\n".join([*hints, HARDWARE_CHECKLIST]),
            )
        echo("Flash written. Waiting for the board to come back...")
        try:
            back = wait_for_board(
                deps.scanner, serial, serial.reset_settle_seconds, sleep=deps.sleep
            )
        except BoardNotFound as exc:
            raise HardwareAttentionNeeded(
                f"the flash was written but the board did not come back within "
                f"{serial.reset_settle_seconds:g} s: {exc}",
                "Press RESET on the board (or unplug and replug it), then run "
                "python -m deskbuddy.device.serial_scan.\n" + HARDWARE_CHECKLIST,
            ) from None
        echo(f"Board is back on {back.device} ({back.usb_id()}).")
        try:
            back_serial = dataclasses.replace(serial, port=back.device)
            banner = deps.read_banner(back_serial, _BANNER_SECONDS)
        except TransportError as exc:
            echo(f"warning: could not read the boot line: {exc}")
            return 0
        if banner is None:
            echo(f"No boot line seen in {_BANNER_SECONDS:g} s (it may have printed before the port "
                 "opened). Press RESET with a serial monitor open to see it.")
        elif ART_MISSING_MARKER in banner:
            echo(f"Board: {banner}")
            echo("The program runs but has no valid art: flash it with --art-only.")
        else:
            echo(f"Board: {banner}")
    return 0


# ---------------------------------------------------------------- command line

def parse_options(argv: Optional[Sequence[str]] = None) -> FlashOptions:
    parser = argparse.ArgumentParser(
        prog="python -m deskbuddy.flash",
        description="Build and flash the board over USB "
        "(first install, new partition layout, recovery).",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="check everything, print the commands, write nothing")
    parser.add_argument("--no-build", action="store_true", help="flash the existing build outputs")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--no-art", action="store_true", help="skip the art blob")
    group.add_argument("--art-only", action="store_true", help="write only the art blob")
    group.add_argument("--restore", type=Path, metavar="PATH",
                       help="write a full-flash backup image at 0x0")
    parser.add_argument("--art", type=Path, metavar="PATH",
                        help="art blob to write (default: the active set's)")
    parser.add_argument("--paced", action="store_true",
                        help="use upstream's paced uploader (slow, robust)")
    parser.add_argument("--port", metavar="COMx", help="serial port to use instead of auto-detect")
    parser.add_argument("--baud", type=int, metavar="N",
                        help="flash baud rate (default: device.serial.flash_baud)")
    parsed = parser.parse_args(argv)
    no_art = bool(parsed.no_art)
    art_only = bool(parsed.art_only)
    art: Optional[Path] = parsed.art
    restore: Optional[Path] = parsed.restore
    if art is not None and (no_art or restore is not None):
        parser.error("--art cannot be combined with --no-art or --restore")
    port: Optional[str] = parsed.port
    baud: Optional[int] = parsed.baud
    return FlashOptions(
        dry_run=bool(parsed.dry_run),
        no_build=bool(parsed.no_build),
        mode=MODE_APP if no_art else MODE_ART if art_only else MODE_FULL,
        art=art,
        paced=bool(parsed.paced),
        port=port,
        baud=baud,
        restore=restore,
    )


def console_write(text: str) -> None:
    stream = sys.stdout
    encoding = stream.encoding or "utf-8"
    stream.write(text.encode(encoding, errors="replace").decode(encoding, errors="replace"))
    stream.flush()


def console_line(text: str) -> None:
    console_write(text + "\n")


def main(argv: Optional[Sequence[str]] = None) -> int:
    options = parse_options(argv)
    try:
        config = load_app_config()
    except ConfigError as exc:
        print(f"error: {exc}")
        return 1
    from deskbuddy.device.serial_scan import SerialPortScanner
    from deskbuddy.platform.windows.service import TaskSchedulerService

    deps = FlashDeps(
        scanner=SerialPortScanner(),
        service=TaskSchedulerService.from_config(config.bridge),
        runner=run_streaming,
        read_banner=read_boot_banner,
        ask=input,
        echo=console_line,
        stream=console_write,
    )
    return run_flash(options, config, deps, FlashFiles.for_repo(repo_root()))


if __name__ == "__main__":
    sys.exit(main())
