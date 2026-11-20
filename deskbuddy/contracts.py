"""Interfaces every implementation is written against. Owned by the main session: do not edit.

Five groups:
  1. Platform services   PathProvider, SoundPlayer, ServiceManager, WindowWatcher, FocusProvider
  2. Device              PortScanner, DeviceTransport, BoardLink
  3. Bridge              the names the upstream bridge and firmware exchange (see docs/PROTOCOL.md)
  4. Art pipeline        ArtBaker, BakeReport, BlobInfo
  5. Installers          HookInstaller

The behaviour each Protocol promises is in its docstring and enforced by tests/contracts/.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Mapping, Optional, Protocol, Sequence, runtime_checkable

from deskbuddy.config import AppConfig, ArtManifest, StatesConfig

__all__ = [
    "PathProvider",
    "SoundHandle",
    "SoundPlayer",
    "ServiceState",
    "ServiceStatus",
    "ServiceManager",
    "WindowSnapshot",
    "WindowWatcher",
    "FocusProvider",
    "PortInfo",
    "PortScanner",
    "DeviceTransport",
    "LineCallback",
    "ReadyCallback",
    "BoardLink",
    "LINK_USB",
    "LINK_WIFI",
    "LINK_FAKE",
    "BOARD_READY_MARKER",
    "BOARD_RESYNC",
    "BOARD_TAP",
    "BOARD_GAG_PREFIX",
    "BOARD_PAIRING_REFUSED",
    "SequenceKind",
    "SequenceInfo",
    "BlobInfo",
    "BakeAttempt",
    "BakeReport",
    "ArtBaker",
    "HookChange",
    "HookInstaller",
]


# =============================================================== 1. platform services

@runtime_checkable
class PathProvider(Protocol):
    """Where the runtime files live. The one place the home directory is decided.

    `home` is %USERPROFILE%\\.desk-buddy unless the DESKBUDDY_HOME environment variable is set
    (upstream's bridge honours the same variable). All other paths are inside `home`, are
    absolute, and are returned whether or not they exist. Only `ensure()` creates anything.
    """

    @property
    def home(self) -> Path: ...
    @property
    def venv_dir(self) -> Path: ...           # home / "venv"
    @property
    def python(self) -> Path: ...             # the venv's console interpreter (python.exe)
    @property
    def pythonw(self) -> Path: ...            # the venv's windowless interpreter (pythonw.exe)
    @property
    def config_json(self) -> Path: ...        # home / "config.json"  (calendar, Slack, lump_token, lump_host)
    @property
    def sounds_json(self) -> Path: ...        # home / "sounds.json"
    @property
    def sounds_dir(self) -> Path: ...         # home / "sounds"
    @property
    def state_json(self) -> Path: ...         # home / "state.json"
    @property
    def bridge_log(self) -> Path: ...         # home / "bridge.log"   (upstream's rotating log)
    @property
    def bridge_out(self) -> Path: ...         # home / "bridge.out"   (stdout/stderr of the background bridge)

    def ensure(self) -> None:
        """Create `home` and `sounds_dir` if missing. Idempotent."""
        ...


@runtime_checkable
class SoundHandle(Protocol):
    """A sound that was started. Mirrors the two subprocess.Popen methods upstream uses."""

    def poll(self) -> Optional[int]:
        """None while the sound may still be playing, 0 once it finished or was stopped,
        1 if it never started."""
        ...

    def terminate(self) -> None:
        """Stop the sound if it is still playing. Safe to call more than once."""
        ...


@runtime_checkable
class SoundPlayer(Protocol):
    """Plays a sound file through the PC's speakers without blocking.

    - `play_file` returns within 50 ms whatever the file's length.
    - It never raises for a missing file, an unsupported format or a busy audio device: it
      logs once per distinct problem and returns a handle whose poll() is 1.
    - `supported_suffixes` are lower-case with the dot, e.g. (".wav",). A file with any other
      suffix is "unsupported".
    - `volume` is 0.0 to 1.0 (values outside are clamped). An implementation that cannot set
      volume must say so in `honours_volume` and play at system volume.
    - One voice: starting a sound stops the previous one from this player.
    """

    @property
    def supported_suffixes(self) -> tuple[str, ...]: ...
    @property
    def honours_volume(self) -> bool: ...

    def play_file(self, path: Path, volume: float = 1.0) -> SoundHandle: ...

    def play_named(self, name: str, volume: float = 1.0) -> SoundHandle:
        """Play `<sounds_dir>/<name><suffix>` for the first supported suffix that exists."""
        ...

    def stop(self) -> None:
        """Stop whatever this player is playing."""
        ...


class ServiceState(Enum):
    NOT_INSTALLED = "not_installed"
    STOPPED = "stopped"          # installed, not running
    RUNNING = "running"


@dataclass(frozen=True)
class ServiceStatus:
    state: ServiceState
    detail: str                  # one line for the user, e.g. the task's last result


@runtime_checkable
class ServiceManager(Protocol):
    """Runs the bridge in the background from logon, and restarts it if it dies.

    - `install` is idempotent: installing twice leaves exactly one registration, updated to
      the current command. It does not start the bridge.
    - `uninstall` stops the bridge first, then removes the registration. Uninstalling when
      nothing is installed succeeds silently. It never deletes the runtime folder.
    - `start` on a running bridge and `stop` on a stopped one succeed silently.
    - `start`, `stop` on a bridge that is not installed raise ServiceError.
    - `status` never raises.
    - Failures raise ServiceError with the underlying tool's message included.
    - `command` is what will be run: an argument list whose first item is an absolute path.
      An empty list or a relative first item raises ServiceError and installs nothing.
      Arguments and paths containing spaces must survive unchanged.
    """

    @property
    def name(self) -> str: ...

    def install(self, command: Sequence[str], working_dir: Path) -> None: ...
    def uninstall(self) -> None: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def status(self) -> ServiceStatus: ...


@dataclass(frozen=True)
class WindowSnapshot:
    """What a watcher saw in the Claude desktop app, in the shape upstream's POST /app takes.

    `payload` is exactly the JSON body documented in docs/PROTOCOL.md ("/app"):
    {"trusted": bool, "copies": [{"account", "pages", "sidebar", "tabs", "labels"}, ...]}.
    """

    payload: Mapping[str, object]


@runtime_checkable
class WindowWatcher(Protocol):
    """Reports the Claude desktop app's Chat/Cowork state. Extension point.

    v1 on Windows ships NullWatcher (available is False, snapshot() is None), so Chat and
    Cowork never change the mood. A real watcher (UI Automation) implements `snapshot()`;
    the launcher polls it every `poll_seconds` and feeds each non-None result to the bridge's
    AppPages.snapshot(), exactly as upstream's Swift helper does over HTTP.
    """

    @property
    def available(self) -> bool: ...
    @property
    def poll_seconds(self) -> float: ...

    def snapshot(self) -> Optional[WindowSnapshot]:
        """Current state, or None when there is nothing to report. Must not raise."""
        ...


@runtime_checkable
class FocusProvider(Protocol):
    """What the person is looking at. The attributes upstream's Buddy reads from its `focus`.

    v1 on Windows ships NullFocus: front False, account None, code_session None. With that,
    a finished session counts as "unseen" until the next prompt, a tap, or 15 minutes.
    """

    @property
    def front(self) -> bool: ...                      # is a Claude app window in front
    @property
    def account(self) -> Optional[str]: ...           # which account's copy is in front
    @property
    def code_session(self) -> Optional[str]: ...      # session_id showing in that copy's Code tab


# =============================================================== 2. device

@dataclass(frozen=True)
class PortInfo:
    """One serial port as the OS lists it."""

    device: str                  # "COM5"
    description: str             # "USB-Enhanced-SERIAL CH343 (COM5)"
    vid: Optional[int]           # None for non-USB ports such as the motherboard's COM1
    pid: Optional[int]
    serial_number: Optional[str]
    hwid: str                    # raw hardware id string, shown to the user as-is

    def usb_id(self) -> str:
        """"1A86:55D3", or "-" for a port that is not USB."""
        if self.vid is None or self.pid is None:
            return "-"
        return f"{self.vid:04X}:{self.pid:04X}"


@runtime_checkable
class PortScanner(Protocol):
    """Lists serial ports. The seam that lets port selection be tested with no hardware."""

    def scan(self) -> tuple[PortInfo, ...]:
        """Every serial port present right now, sorted by device name. Never raises;
        an OS failure is logged and yields an empty tuple."""
        ...


LINK_USB = "usb"
LINK_WIFI = "wifi"
LINK_FAKE = "fake"


@runtime_checkable
class DeviceTransport(Protocol):
    """A line-oriented connection to the board. Serial, Wi-Fi and Fake implement it.

    Lines are text without the trailing newline. The transport adds "\\n" on write and splits
    on "\\n" on read, strips "\\r" and surrounding spaces, drops empty lines, and decodes
    bytes as UTF-8 with errors replaced.

    - `kind` is LINK_USB, LINK_WIFI or LINK_FAKE and never changes.
    - `open` on an open transport is a no-op. It raises TransportError (BoardNotFound when no
      port matches) and leaves the transport closed. Opening must not reset the board
      (serial: DTR and RTS held low). The Wi-Fi transport sends "k <token>" as its first line.
    - `write_line` and `read_lines` on a closed transport raise TransportError.
    - `write_line` rejects text containing "\\n" or "\\r" with ValueError (one command per line).
    - `read_lines(timeout)` returns the complete lines that arrived, in order, waiting at
      most `timeout` seconds for the first; an empty tuple means nothing arrived. A partial
      line is kept for the next call.
    - A failure while reading or writing closes the transport and raises TransportError.
    - `close` never raises and may be called at any time, from any thread.
    - `write_line` may be called from a different thread than `read_lines`.
    """

    @property
    def kind(self) -> str: ...
    @property
    def is_open(self) -> bool: ...
    @property
    def description(self) -> str:
        """For logs: "COM5 (1A86:55D3)" or "lump.local:4210". Never contains the pairing token."""
        ...

    def open(self) -> None: ...
    def close(self) -> None: ...
    def write_line(self, line: str) -> None: ...
    def read_lines(self, timeout: float) -> tuple[str, ...]: ...


# Lines the board prints that the link reacts to (firmware/src/main.cpp).
BOARD_READY_MARKER = "lump ready"          # substring of the boot banner
BOARD_RESYNC = "resync"                    # whole line: the board had gone offline, resend state
BOARD_TAP = "tap"                          # whole line: the glass was tapped
BOARD_GAG_PREFIX = "gag "                  # "gag tap_<gag>_<mood>": a gag started playing
BOARD_PAIRING_REFUSED = "err pairing"      # Wi-Fi only: wrong token

ReadyCallback = Callable[[], None]
LineCallback = Callable[[str], None]


@runtime_checkable
class BoardLink(Protocol):
    """What upstream's Buddy needs from its `dev`: a drop-in for upstream's Device class.

    Owns a background reader thread that keeps one transport open, preferring USB and
    falling back to Wi-Fi, and reconnects when the board is unplugged, resets or changes
    COM number.

    - `connected` is True only while a transport is open.
    - `link` is LINK_USB / LINK_WIFI / LINK_FAKE while connected, else None.
    - `send(cmd)` writes one command line. It returns True if the line was written, False
      if not connected or the write failed. It never raises and never blocks on reconnecting.
      With quiet=False the command is logged at info level; quiet=True (heartbeats) is not.
    - `on_ready` is called (on the reader thread) each time the link comes up, and each time
      the board prints a line containing BOARD_READY_MARKER or exactly BOARD_RESYNC.
    - `on_line` is called with the line for exactly BOARD_TAP and for lines starting with
      BOARD_GAG_PREFIX. No other line reaches it.
    - An exception from either callback is logged and does not stop the reader.
    - Callbacks may be assigned after construction; None means "not wired yet".
    - `close()` stops the reader thread and closes the transport; after it, `connected` is
      False and `send` returns False.
    """

    on_ready: Optional[ReadyCallback]
    on_line: Optional[LineCallback]

    @property
    def connected(self) -> bool: ...
    @property
    def link(self) -> Optional[str]: ...

    def send(self, cmd: str, quiet: bool = False) -> bool: ...
    def close(self) -> None: ...


# =============================================================== 4. art pipeline

class SequenceKind(Enum):
    LOOP = 0
    TRANSITION = 1
    EVENT = 2


@dataclass(frozen=True)
class SequenceInfo:
    kind: SequenceKind
    from_mood: str
    to_mood: str
    name: str
    frame_indices: tuple[int, ...]    # one per tick at the blob's fps


@dataclass(frozen=True)
class BlobInfo:
    """A parsed and validated LUMP v3 blob (deskbuddy.art.lumpbin.parse_blob)."""

    version: int
    fps: int
    moods: tuple[str, ...]            # index order
    mood_bases: tuple[int, ...]       # base mood index per mood
    sequences: tuple[SequenceInfo, ...]
    frame_count: int                  # unique frames stored
    frame_sizes: tuple[int, ...]      # encoded bytes per frame
    total_bytes: int

    def loop_for(self, mood: str) -> SequenceInfo:
        for sequence in self.sequences:
            if sequence.kind is SequenceKind.LOOP and sequence.from_mood == mood:
                return sequence
        raise KeyError(mood)


@dataclass(frozen=True)
class BakeAttempt:
    palette_size: int
    total_bytes: int
    fits: bool


@dataclass(frozen=True)
class BakeReport:
    """What a bake produced. `attempts` lists every palette size tried, in ladder order."""

    output: Path
    blob: BlobInfo
    palette_size: int                       # the size that was kept
    attempts: tuple[BakeAttempt, ...]
    budget_bytes: int
    source_frames: Mapping[str, int]        # animation name -> PNGs read
    placeholders: tuple[str, ...]           # moods flagged placeholder in states.yaml
    tint_hazard_pixels: int                 # pixels the firmware's body tint would recolour if on
    preview: Optional[Path]

    @property
    def headroom_bytes(self) -> int:
        return self.budget_bytes - self.blob.total_bytes


@runtime_checkable
class ArtBaker(Protocol):
    """Turns PNG sequences into the blob the firmware plays.

    Input: an ArtManifest (one folder of PNGs per animation) and a StatesConfig (mood ->
    animation, optional effect). Geometry, fps, fit, palette ladder, black threshold and
    budget all come from the AppConfig passed in; nothing is defaulted in code.

    `bake` must:
    - read each animation's PNGs in natural filename order; fail with ArtError naming the
      folder if it is missing or has no PNG;
    - composite transparency over display.background, fit into display.safe_box per art.fit,
      pad to the full panel with display.background, snap near-black to the background;
      an animation's manifest `offset` (source pixels) moves the fitted frame by
      round(offset * fit scale) panel pixels; shifted art may enter the safe-area margin
      and is clipped at the panel edge;
      "near-black" is max(r, g, b) <= art.black_threshold, tested on the fitted frame;
    - resample each animation from its own fps to display.fps so a loop keeps its real-time
      duration: ticks = max(1, round(source_frames * display.fps / source_fps)), and tick t
      shows source frame floor(t * source_fps / display.fps);
    - apply each mood's effect to its fitted RGB frames, before quantization. An effect never
      changes a loop's length: its period is stretched to the nearest value that divides the
      loop evenly (period = ticks / max(1, round(ticks / period_frames))), so loops stay
      seamless. pulse_border draws a band `width` pixels wide just inside the safe box whose
      brightness follows a raised cosine over the period; brighten_pulse multiplies RGB by a
      gain rising from 1 to `gain` and back over the period; dim multiplies RGB by `factor`.
      Effects never touch pixels outside the safe box;
    - quantize every frame of every mood with one shared palette, no dithering, then
      deduplicate identical frames, so moods that share an animation and have no effect
      share every frame;
    - emit all ten moods in REQUIRED_MOODS order, each with exactly one LOOP sequence named
      after the mood, with bases from states.yaml; no transitions or events in v1;
    - try art.palette_ladder in order and keep the first size whose blob is <= art.budget_bytes
      and <= `partition_size`; if none fits raise ArtBudgetExceeded carrying the smallest
      size reached and the limit, and write nothing;
    - write the blob atomically to `output` and return a report whose `blob` is the result
      of parsing the written file (so the report is checked against the real format);
    - be deterministic: same inputs give byte-identical output.
    """

    def bake(
        self,
        manifest: ArtManifest,
        states: StatesConfig,
        config: AppConfig,
        output: Path,
        partition_size: int,
        preview: Optional[Path] = None,
    ) -> BakeReport: ...


# =============================================================== 5. installers

@dataclass(frozen=True)
class HookChange:
    """Result of an install or uninstall run."""

    settings_path: Path
    backup_path: Optional[Path]        # None when there was no settings.json to back up
    changed: tuple[str, ...]           # event names (and "statusLine") added or removed
    notes: tuple[str, ...]             # things the user should know (e.g. existing status line kept)


@runtime_checkable
class HookInstaller(Protocol):
    """Adds and removes the bridge's hooks in a Claude Code settings.json.

    - Before any write, the existing file is copied next to itself as
      settings.json.bak-YYYYMMDD-HHMMSS. If the copy fails nothing is written
      (HookInstallError).
    - A settings.json that is not valid JSON is never overwritten (HookInstallError).
    - Every key and hook that is not ours is preserved exactly; key order is kept.
    - `install` twice changes nothing the second time (`changed` is empty) and makes no
      second backup when nothing changed.
    - `uninstall` removes hooks in both the port's exec form and upstream's shell form, and
      the status line only if it is ours. After install then uninstall, the file's parsed
      content equals the original's.
    - An existing status line that is not ours is left alone and mentioned in `notes`.
    - `restore(backup)` puts a backup back, after backing up the current file the same way.
    - The file is written atomically, UTF-8, 2-space indent, trailing newline.
    """

    def install(self, config_dir: Path) -> HookChange: ...
    def uninstall(self, config_dir: Path) -> HookChange: ...
    def restore(self, config_dir: Path, backup: Path) -> HookChange: ...
