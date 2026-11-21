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
SECONDS_PER_MINUTE = 60.0
MAX_LOGGED_SHAPES = 64        # distinct (event, field names) lines written to bridge.log, then no more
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


_ENUM_KEYS = ("type", "status", "kind", "state", "task_type")


def _structure(value: object, depth: int = 0) -> str:
    """The shape of a JSON value for the log: key names and types. Values are shown only for
    short strings under a few enum-like keys (type, status, ...); never commands, paths or text."""
    if isinstance(value, dict):
        if depth >= 3:
            return "{...}"
        parts: list[str] = []
        for key, item in sorted(cast("dict[str, object]", value).items()):
            if key in _ENUM_KEYS and isinstance(item, str) and len(item) <= 24:   # not-display: longest value worth logging
                parts.append(f"{key}={item!r}")
            else:
                parts.append(f"{key}:{_structure(item, depth + 1)}")
        return "{" + ", ".join(parts) + "}"
    if isinstance(value, list):
        items = cast("list[object]", value)
        shapes = sorted({_structure(item, depth + 1) for item in items[:8]})
        return f"[{len(items)}: " + " | ".join(shapes) + "]"
    return type(value).__name__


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
        # Work still in flight per session: subagents started and tool calls begun but not yet
        # finished, each with the time it was last heard of. Guarded by _busy_lock (a leaf lock).
        self._busy_lock = threading.Lock()
        self._in_flight: dict[str, dict[str, float]] = {}
        self._shapes: set[str] = set()
        self._task_summary: dict[str, str] = {}
        self._anonymous = 0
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
        # herd.fill_to: keep at least that many deer on screen. A deer with no session is
        # asleep on the ground, so standing and running always mean a real session.
        shown = sum(1 for token in tokens if token != EMPTY_SLOT)
        filler = "night"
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

    def observe(self, payload: Mapping[str, object]) -> None:
        """Note a Claude Code hook event (called for every POST /hook, before upstream sees it).

        Upstream only knows "an event arrived", so a session whose main turn has ended looks
        finished even while its subagents work, and one long command (a render, a build)
        looks like silence. This keeps count of what has started and not finished:
        SubagentStart..SubagentStop, and PreToolUse..PostToolUse / PostToolUseFailure /
        PermissionDenied. A session with anything in flight is busy. Never raises.
        """
        event = payload.get("hook_event_name")
        sid = payload.get("session_id")
        if not isinstance(event, str) or not isinstance(sid, str):
            return
        shape = f"{event}: {', '.join(sorted(str(key) for key in payload))}"
        now = self._now()
        with self._busy_lock:
            if shape not in self._shapes and len(self._shapes) < MAX_LOGGED_SHAPES:
                self._shapes.add(shape)
                log.info("hook fields seen for %s", shape)       # names only, never values
            if "background_tasks" in payload:
                tasks_shape = f"{event} background_tasks: {_structure(payload['background_tasks'])}"
                if tasks_shape not in self._shapes and len(self._shapes) < MAX_LOGGED_SHAPES:
                    self._shapes.add(tasks_shape)
                    log.info("hook structure seen for %s", tasks_shape)
            flights = self._in_flight.setdefault(sid, {})
            if event == "SubagentStart":
                flights[self._key("agent", payload.get("agent_id"))] = now
            elif event == "SubagentStop":
                self._finish(flights, "agent", payload.get("agent_id"))
                self._take_task_list(sid, flights, payload, now, ended=payload.get("agent_id"))
            elif event in ("Stop", "StopFailure"):
                # The main reply is over, so no foreground call can still be open. If Claude
                # Code says what is still running in the background, that list is the truth
                # and replaces everything counted so far (this also clears what an earlier
                # Esc left behind). Without a list, keep the count as it is.
                if isinstance(payload.get("background_tasks"), list):
                    flights.clear()
                    self._take_task_list(sid, flights, payload, now, ended=None)
            elif event == "PreToolUse":
                flights[self._key("tool", payload.get("tool_use_id"))] = now
            elif event in ("PostToolUse", "PostToolUseFailure", "PermissionDenied"):
                self._finish(flights, "tool", payload.get("tool_use_id"))
            elif event == "SessionEnd":
                flights.clear()
                self._task_summary.pop(sid, None)
            if not flights:
                self._in_flight.pop(sid, None)

    def _take_task_list(self, sid: str, flights: dict[str, float], payload: Mapping[str, object],
                        now: float, ended: object) -> None:
        """Replace the session's background-task entries with Claude Code's own list.

        `background_tasks` (on Stop and SubagentStop) has one item per background subagent or
        shell command: {"id", "type": "subagent" | "shell", "status": "running", ...}. Only
        running ones count. `ended` is the agent this very event says has stopped; it can
        still be listed as running in its own stop event.
        """
        tasks = payload.get("background_tasks")
        if not isinstance(tasks, list):
            return
        for key in [key for key in flights if key.startswith("task:")]:
            del flights[key]
        kinds: dict[str, int] = {}
        for item in cast("list[object]", tasks):
            if not isinstance(item, dict):
                continue
            task = cast("dict[str, object]", item)
            ident, status, kind = task.get("id"), task.get("status"), task.get("type")
            if status != "running" or not isinstance(ident, str) or not ident or ident == ended:
                continue
            flights[f"task:{ident}"] = now
            flights.pop(f"agent:{ident}", None)          # the same agent, counted from its start event
            label = kind if isinstance(kind, str) else "task"
            kinds[label] = kinds.get(label, 0) + 1
        summary = ", ".join(f"{count} {label}" for label, count in sorted(kinds.items())) or "nothing"
        if self._task_summary.get(sid) != summary:
            self._task_summary[sid] = summary
            log.info("herd: %s has %s running in the background", sid[:SESSION_ID_CHARS], summary)

    def _key(self, kind: str, ident: object) -> str:
        if isinstance(ident, str) and ident:
            return f"{kind}:{ident}"
        self._anonymous += 1
        return f"{kind}:?{self._anonymous}"

    @staticmethod
    def _finish(flights: dict[str, float], kind: str, ident: object) -> None:
        """Drop the matching entry; without an id, the oldest of that kind."""
        if isinstance(ident, str) and f"{kind}:{ident}" in flights:
            del flights[f"{kind}:{ident}"]
            return
        candidates = [key for key in flights if key.startswith(f"{kind}:")]
        if candidates and not (isinstance(ident, str) and ident):
            del flights[min(candidates, key=lambda key: flights[key])]

    def busy(self, sid: str, now: float) -> bool:
        """Has this session a subagent or tool call in flight, heard of within the busy timeout?

        The timeout exists because an interrupted call (Esc) fires no closing event; without
        it such a deer would run forever.
        """
        limit = self._herd.busy_timeout_minutes * SECONDS_PER_MINUTE
        with self._busy_lock:
            flights = self._in_flight.get(sid)
            if not flights:
                return False
            for key in [key for key, seen in flights.items() if now - seen > limit]:
                del flights[key]
            if not flights:
                del self._in_flight[sid]
                return False
            return True

    def in_flight(self, sid: str) -> int:
        with self._busy_lock:
            return len(self._in_flight.get(sid, {}))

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
                None if sid is None else (sid, self._state(sid, sessions[sid], mood, now, done_seconds))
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

    def _state(self, sid: str, session: Session, mood: str, now: float, done_seconds: float) -> str:
        effective = self._effective(session, now)
        if effective == "alert":
            return "alert"
        if effective == "working" or self.busy(sid, now):
            return "working"                     # agents or a long command still going: keep running
        if mood == "night":
            return "night"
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
