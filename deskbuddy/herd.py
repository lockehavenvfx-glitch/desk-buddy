"""HerdReporter: one deer per Claude Code session, sent to the board as the `g` line.

Watches upstream's Buddy (tools/buddy_bridge.py) from the outside, without changing it, and
sends `g <state> <state> ...` through the board link whenever the line changes
(docs/PROTOCOL.md section 8).
"""
from __future__ import annotations

import logging
import threading
from contextlib import AbstractContextManager
from types import ModuleType
from typing import Callable, Mapping, Optional, Protocol, cast

from deskbuddy.config import HerdConfig
from deskbuddy.contracts import BoardLink

__all__ = ["HerdBuddy", "HerdReporter", "HERD_COMMAND", "EMPTY_SLOT", "TICK_SECONDS", "APP_PREFIX"]

log = logging.getLogger("deskbuddy.herd")

HERD_COMMAND = "g"
EMPTY_SLOT = "-"
TICK_SECONDS = 0.5           # the line is checked at least this often
APP_PREFIX = "app:"          # Chat/Cowork sessions from the window watcher: no deer
SESSION_ID_CHARS = 8         # GET /status shows session ids cut to this many characters
_JOIN_TIMEOUT = 5.0

Session = Mapping[str, object]
HerdEntry = Optional[dict[str, str]]


class HerdBuddy(Protocol):
    """The parts of upstream's Buddy the reporter reads (plus `_effective`, read by name)."""

    @property
    def lock(self) -> AbstractContextManager[object]: ...
    @property
    def sessions(self) -> Mapping[str, Session]: ...

    def mood_locked(self, now: float) -> str: ...


class HerdReporter:
    """Assigns sessions to herd slots and keeps the board's `g` line up to date.

    `bridge` is the loaded upstream module: its `time` (looked up on every call, so a test
    that replaces the module's clock is followed) and its `DONE_SECS` are used. Buddy's lock
    is held only while reading sessions, never while writing to the link. With the herd
    disabled in config nothing is ever sent. The checking thread starts with start() and
    stops with close().
    """

    def __init__(
        self,
        buddy: HerdBuddy,
        bridge: ModuleType,
        link: BoardLink,
        herd: HerdConfig,
        interval: float = TICK_SECONDS,
    ) -> None:
        self._buddy = buddy
        self._effective = cast(Callable[[Session, float], str], getattr(buddy, "_effective"))
        self._bridge = bridge
        self._link = link
        self._herd = herd
        self._interval = interval
        self._slots: list[Optional[str]] = [None] * len(herd.slots)   # guarded by buddy.lock
        self._night = False
        self._waiting: list[str] = []          # sessions with no slot, longest waiting first
        self._last_sent: Optional[str] = None
        self._send_lock = threading.Lock()     # taken before buddy.lock, never after it
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_problem: Optional[str] = None

    # ------------------------------------------------------------ public surface

    @property
    def enabled(self) -> bool:
        return self._herd.enabled

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> None:
        """Start the daemon thread that calls tick() every `interval` and after each poke()."""
        if not self.enabled or self._thread is not None or self._stop.is_set():
            return
        self._thread = threading.Thread(target=self._run, name="deskbuddy-herd", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Stop the thread (waits for it). Safe to call more than once."""
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(_JOIN_TIMEOUT)

    def poke(self) -> None:
        """Ask the thread to check the line now (after a hook) instead of at its next tick."""
        self._wake.set()

    def tick(self) -> bool:
        """Send the line if it differs from the last one the link accepted. True if sent."""
        if not self.enabled:
            return False
        with self._send_lock:
            return self._send_if_changed()

    def resend(self) -> bool:
        """Forget the last line sent and send the current one (the board resynced)."""
        if not self.enabled:
            return False
        with self._send_lock:
            self._last_sent = None
            return self._send_if_changed()

    def line(self) -> str:
        """The full `g ...` line: one token per slot, `-` for an empty one."""
        tokens = [EMPTY_SLOT if entry is None else entry[1] for entry in self._snapshot()]
        # herd.fill_to: keep at least that many deer on screen. Extra deer belong to no
        # session; they are quiet (idle), or asleep with everyone else at night.
        shown = sum(1 for token in tokens if token != EMPTY_SLOT)
        filler = "night" if self._night else "idle"
        for index, token in enumerate(tokens):
            if shown >= self._herd.fill_to:
                break
            if token == EMPTY_SLOT:
                tokens[index] = filler
                shown += 1
        return " ".join([HERD_COMMAND, *tokens])

    def status(self) -> list[HerdEntry]:
        """The `herd` array for GET /status: per slot None or {"session", "state"}.

        Empty when the herd is disabled.
        """
        if not self.enabled:
            return []
        return [
            None if entry is None else {"session": entry[0][:SESSION_ID_CHARS], "state": entry[1]}
            for entry in self._snapshot()
        ]

    # ------------------------------------------------------------ internals

    def _now(self) -> float:
        clock = getattr(self._bridge, "time")
        return float(clock.time())

    def _send_if_changed(self) -> bool:
        line = self.line()
        if line == self._last_sent:
            return False
        if self._link.send(line):
            self._last_sent = line
            return True
        self._last_sent = None
        return False

    def _snapshot(self) -> list[Optional[tuple[str, str]]]:
        """(session id, deer state) per slot, read under buddy.lock."""
        now = self._now()
        done_seconds = float(getattr(self._bridge, "DONE_SECS"))
        buddy = self._buddy
        with buddy.lock:
            mood = buddy.mood_locked(now)          # also drops sessions silent for FORGET
            self._night = mood == "night"
            sessions = buddy.sessions
            self._assign(sessions)
            return [
                None if sid is None else (sid, self._state(sessions[sid], mood, now, done_seconds))
                for sid in self._slots
            ]

    def _assign(self, sessions: Mapping[str, Session]) -> None:
        """Free the slots of vanished sessions, queue new ones, fill free slots from the queue."""
        for index, sid in enumerate(self._slots):
            if sid is not None and sid not in sessions:
                self._slots[index] = None
        self._waiting = [sid for sid in self._waiting if sid in sessions]
        placed = set(self._slots)
        queued = set(self._waiting)
        for sid in sessions:
            if sid.startswith(APP_PREFIX) or sid in placed or sid in queued:
                continue
            self._waiting.append(sid)
        for index, sid in enumerate(self._slots):
            if not self._waiting:
                break
            if sid is None:
                self._slots[index] = self._waiting.pop(0)

    def _state(self, session: Session, mood: str, now: float, done_seconds: float) -> str:
        if mood == "night":
            return "night"
        effective = self._effective(session, now)
        if effective in ("alert", "working"):
            return effective
        changed = session.get("t")
        if (
            session.get("state") == "done"
            and isinstance(changed, (int, float))
            and now - changed < done_seconds
        ):
            return "done"
        return "idle"

    def _run(self) -> None:
        """Thread body: tick on every wake-up or interval until close()."""
        while not self._stop.is_set():
            self._wake.wait(self._interval)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.tick()
                self._last_problem = None
            except Exception as exc:      # thread top level: one bad read must not stop the herd
                problem = f"{type(exc).__name__}: {exc}"
                if problem != self._last_problem:
                    log.exception("herd update failed")
                    self._last_problem = problem
