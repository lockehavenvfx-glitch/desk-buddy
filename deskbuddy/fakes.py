"""Reference fakes for every contract, so the whole system runs with no board attached.

Owned by the main session. The fakes are the reference behaviour: each one passes its
contract mixin in tests/contracts/, and real implementations must pass the same mixin.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable, Optional, Sequence

from deskbuddy.config import HERD_STATES, REQUIRED_MOODS
from deskbuddy.contracts import (
    BOARD_RESYNC,
    BOARD_TAP,
    LINK_FAKE,
    PortInfo,
    ServiceState,
    ServiceStatus,
    SoundHandle,
)
from deskbuddy.errors import ServiceError, TransportError

__all__ = [
    "FakeTransport",
    "FakeBoard",
    "FakePortScanner",
    "FakeSoundHandle",
    "FakeSoundPlayer",
    "FakeServiceManager",
]

Responder = Callable[[str], Sequence[str]]


class FakeTransport:
    """DeviceTransport with no device behind it.

    `sent` records every line written. `feed()` makes lines arrive as if the board printed
    them. A `responder` (for example FakeBoard().handle) is called for each written line
    and its return value is fed back. `fail_open` / `fail_io` hold an error message to raise
    once, to act out an absent or unplugged board.
    """

    def __init__(self, responder: Optional[Responder] = None, description: str = "fake board") -> None:
        self._responder = responder
        self._description = description
        self._condition = threading.Condition()
        self._incoming: list[str] = []
        self._open = False
        self.sent: list[str] = []
        self.open_count = 0
        self.absent = False            # while True every open() fails (board not plugged in)
        self.fail_open: Optional[str] = None
        self.fail_io: Optional[str] = None

    @property
    def kind(self) -> str:
        return LINK_FAKE

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def description(self) -> str:
        return self._description

    def open(self) -> None:
        with self._condition:
            if self._open:
                return
            if self.absent:
                raise TransportError(f"{self._description} is not there")
            if self.fail_open is not None:
                message, self.fail_open = self.fail_open, None
                raise TransportError(message)
            self._open = True
            self.open_count += 1

    def close(self) -> None:
        with self._condition:
            self._open = False
            self._condition.notify_all()

    def _check_io(self) -> None:
        if not self._open:
            raise TransportError(f"{self._description} is not open")
        if self.fail_io is not None:
            message, self.fail_io = self.fail_io, None
            self._open = False
            raise TransportError(message)

    def write_line(self, line: str) -> None:
        if "\n" in line or "\r" in line:
            raise ValueError("one command per line: the text must not contain a line break")
        with self._condition:
            self._check_io()
            self.sent.append(line)
        if self._responder is not None:
            for reply in self._responder(line):
                self.feed(reply)

    def read_lines(self, timeout: float) -> tuple[str, ...]:
        with self._condition:
            self._check_io()
            if not self._incoming:
                self._condition.wait(timeout)
                self._check_io()
            lines = tuple(self._incoming)
            self._incoming.clear()
            return lines

    def feed(self, text: str) -> None:
        """Make `text` arrive from the board. May hold several lines; blank ones are dropped."""
        lines = [part.strip() for part in text.replace("\r", "\n").split("\n")]
        with self._condition:
            self._incoming.extend(line for line in lines if line)
            self._condition.notify_all()


class FakeBoard:
    """A stand-in for the firmware's command handler (handleLine in main.cpp).

    Answers the commands the bridge sends the way the firmware does, with the same reply
    strings, so dry runs and end-to-end tests can assert on real protocol text. It does not
    animate: `mood` simply becomes the target. `moods` and `events` are what the loaded art
    would provide (the deer blob has all ten moods and no events).
    """

    def __init__(self, moods: Sequence[str] = REQUIRED_MOODS, events: Sequence[str] = (),
                 herd_slots: int = 0) -> None:
        self.moods = tuple(moods)
        self.events = tuple(events)
        self.mood = self.moods[0]
        self.colour = "FF7A45"         # not-display: firmware's default body colour (Tangerine)
        self.overlay = (0, 0, 0)
        self.prep = False
        self.clock: Optional[int] = None
        self.offline = True
        self.played: list[str] = []
        # Per-slot herd state from the "g" command; herd_slots 0 means art without a herd section.
        self.herd: tuple[Optional[str], ...] = (None,) * herd_slots

    def boot_banner(self) -> str:
        return f"desk-buddy lump ready: {len(self.moods)} moods, {len(self.moods)} sequences, 1 frames"

    def tap(self) -> str:
        """What the board prints when the glass is tapped."""
        return BOARD_TAP

    def _status(self) -> str:
        mode = "offline" if self.offline else "direct"
        return f"ok mode={mode} target={self.mood} playing={self.mood}(loop) fps=0.0 frames=1 seqs={len(self.moods)}"

    def _herd(self, argument: str) -> str:
        if not self.herd:
            return "err no herd art"
        tokens = [] if argument in ("", "off") else argument.split()
        if len(tokens) > len(self.herd):
            return "err too many deer"
        if any(token != "-" and token not in HERD_STATES for token in tokens):
            return "err unknown herd state"
        states: list[Optional[str]] = [None if token == "-" else token for token in tokens]
        states += [None] * (len(self.herd) - len(states))
        self.herd = tuple(states)
        return f"ok herd n={sum(1 for state in states if state is not None)}"

    def handle(self, line: str) -> list[str]:
        text = line.strip()
        if not text:
            return []
        command, argument = text[0], text[1:].strip().lower()
        if command == "W":
            return ["ok wifi=off"]
        if command == "w":
            return ["err use: w <ssid> TAB <password> TAB <token> [TAB <tz>]"]
        replies: list[str] = []
        if self.offline:
            self.offline = False
            replies.append(BOARD_RESYNC)
        if command == "h":
            if argument.isdigit():
                self.clock = int(argument)
            return replies
        if command == "s":
            if argument not in self.moods:
                return replies + ["err unknown mood"]
            self.mood = argument
            return replies + [self._status()]
        if command == "e":
            if argument not in self.events:
                return replies + ["err unknown event"]
            self.played.append(argument)
            return replies + [self._status()]
        if command == "o":
            parts = (argument.split() + ["0", "0", "0"])[:3]
            try:
                working, waiting, unseen = (max(0, int(part)) for part in parts)
            except ValueError:
                working = waiting = unseen = 0
            self.overlay = (working, waiting, unseen)
            return replies + [f"ok overlay working={working} waiting={waiting} unseen={unseen}"]
        if command == "c":
            digits = argument[1:] if argument.startswith("#") else argument
            if len(digits) != 6:
                return replies + ["err bad colour"]
            self.colour = digits.upper()
            return replies + [f"ok colour {self.colour}"]
        if command == "p":
            self.prep = argument not in ("", "0")
            return replies + [f"ok prep={1 if self.prep else 0}"]
        if command == "g":
            return replies + [self._herd(argument)]
        if command == "?":
            return replies + [self._status()]
        return replies + ["err unknown command"]


class FakePortScanner:
    """PortScanner over a list the test controls. Assign `ports` to plug things in and out."""

    def __init__(self, ports: Sequence[PortInfo] = ()) -> None:
        self.ports: list[PortInfo] = list(ports)
        self.scans = 0

    def scan(self) -> tuple[PortInfo, ...]:
        self.scans += 1
        return tuple(sorted(self.ports, key=lambda port: port.device))


class FakeSoundHandle:
    def __init__(self, started: bool) -> None:
        self._code: Optional[int] = None if started else 1

    def poll(self) -> Optional[int]:
        return self._code

    def terminate(self) -> None:
        if self._code is None:
            self._code = 0

    def finish(self) -> None:
        """Test hook: the sound reached its end."""
        self.terminate()


class FakeSoundPlayer:
    """SoundPlayer that records what it would have played. Files must exist to "play"."""

    def __init__(self, sounds_dir: Path, supported_suffixes: tuple[str, ...] = (".wav",)) -> None:
        self._sounds_dir = sounds_dir
        self._suffixes = supported_suffixes
        self._current: Optional[FakeSoundHandle] = None
        self.played: list[tuple[Path, float]] = []

    @property
    def supported_suffixes(self) -> tuple[str, ...]:
        return self._suffixes

    @property
    def honours_volume(self) -> bool:
        return True

    def play_file(self, path: Path, volume: float = 1.0) -> SoundHandle:
        if path.suffix.lower() not in self._suffixes or not path.is_file():
            return FakeSoundHandle(started=False)
        self.stop()
        self.played.append((path, min(1.0, max(0.0, volume))))
        self._current = FakeSoundHandle(started=True)
        return self._current

    def play_named(self, name: str, volume: float = 1.0) -> SoundHandle:
        for suffix in self._suffixes:
            candidate = self._sounds_dir / f"{name}{suffix}"
            if candidate.is_file():
                return self.play_file(candidate, volume)
        return FakeSoundHandle(started=False)

    def stop(self) -> None:
        if self._current is not None:
            self._current.terminate()
            self._current = None


class FakeServiceManager:
    """ServiceManager that keeps its registration in memory."""

    def __init__(self, name: str = "FakeBridge") -> None:
        self._name = name
        self.command: Optional[tuple[str, ...]] = None
        self.working_dir: Optional[Path] = None
        self.running = False
        self.install_count = 0

    @property
    def name(self) -> str:
        return self._name

    def install(self, command: Sequence[str], working_dir: Path) -> None:
        if not command or not Path(command[0]).is_absolute():
            raise ServiceError("the command's first item must be an absolute path to a program")
        self.command = tuple(command)
        self.working_dir = working_dir
        self.install_count += 1

    def uninstall(self) -> None:
        self.running = False
        self.command = None
        self.working_dir = None

    def _require_installed(self) -> None:
        if self.command is None:
            raise ServiceError(f"{self._name} is not installed")

    def start(self) -> None:
        self._require_installed()
        self.running = True

    def stop(self) -> None:
        self._require_installed()
        self.running = False

    def status(self) -> ServiceStatus:
        if self.command is None:
            return ServiceStatus(ServiceState.NOT_INSTALLED, "not installed")
        if self.running:
            return ServiceStatus(ServiceState.RUNNING, "running")
        return ServiceStatus(ServiceState.STOPPED, "installed, not running")
