"""End-to-end dry run with no board: `python -m deskbuddy.dry_run`.

Starts the real bridge stack (upstream's bridge through deskbuddy.bridge_main.build, the
ReconnectingBoardLink) on a free port, with a FakeTransport whose replies come from FakeBoard,
in a temporary home folder. Hooks are installed into a temporary settings.json and each step
runs the installed hook command exactly as Claude Code would, with the hook JSON on stdin.
Prints what the (fake) board shows after each step (its mood and its herd of per-session deer)
and the commands it was sent. Exit code 0
when every expectation held, 1 otherwise. Touches no real board, settings.json or home folder,
never uses the bridge's real port, and leaves nothing running.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Mapping, Optional, Sequence, TextIO, cast

from deskbuddy.bridge_main import PORT_LOGGER, UPSTREAM_LOGGER, BridgeBuddy, build
from deskbuddy.config import AppConfig, HerdConfig, load_app_config, load_herd
from deskbuddy.contracts import LINK_FAKE
from deskbuddy.device.link import ReconnectingBoardLink
from deskbuddy.errors import DeskBuddyError
from deskbuddy.fakes import FakeBoard, FakeSoundPlayer, FakeTransport
from deskbuddy.herd import EMPTY_SLOT, HERD_COMMAND
from deskbuddy.hooks import SETTINGS_NAME, SettingsHookInstaller
from deskbuddy.paths import HOME_ENV, RuntimePaths
from deskbuddy.platform.null import NullWatcher

__all__ = [
    "BridgeClock",
    "DryRunStack",
    "StepResult",
    "SESSION_ID",
    "run_scenario",
    "main",
]

log = logging.getLogger("deskbuddy.dry_run")

SESSION_ID = "dryrun01-0000-4000-8000-000000000001"
RETRY_SECONDS = 0.1             # reconnect delay for the fake link (no hardware to wait for)
HOOK_TIMEOUT_SECONDS = 15.0     # a hook subprocess start on a cold disk can be slow
HTTP_TIMEOUT_SECONDS = 10.0
WAIT_SECONDS = 5.0              # longest wait for the board to reach what a step expects
SETTLE_SECONDS = 0.25           # what a step expects must hold this long (no late extra lines)
_POLL_SECONDS = 0.02
HEARTBEAT_PREFIX = "h "         # heartbeats arrive on the bridge's own timer: left out of checks
HERD_PREFIX = f"{HERD_COMMAND} "  # herd lines are checked through the board's herd, not as lines

Herd = tuple[Optional[str], ...]


def _no_tick(now: float) -> None:
    """Stands in for Buddy.tick once the stack is stopped."""


class BridgeClock:
    """Stands in for the `time` module inside the loaded bridge.

    `time()` stays where it is until `advance()` moves it, so the bridge's timers (celebration,
    the re-send after an event, heartbeats) fire only when the scenario says. Everything else
    (sleep, localtime, ...) is the real time module.
    """

    def __init__(self, start: float) -> None:
        self._now = start
        self._lock = threading.Lock()

    def time(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += seconds

    def __getattr__(self, name: str) -> object:
        return cast(object, getattr(time, name))


@dataclasses.dataclass(frozen=True)
class StepResult:
    """What one step saw: the board's mood and herd, and the commands sent during the step."""

    label: str
    ok: bool
    mood: str
    lines: tuple[str, ...]          # sent during the step, no heartbeats or herd lines, each once
    board_said: tuple[str, ...]     # replies from the board that were not plain "ok ..."
    detail: str                     # what was expected, when it did not hold
    herd: Herd = ()                 # per-slot deer state on the board, None for an empty slot


def herd_text(herd: Herd) -> str:
    """A herd as the board's `g` tokens, e.g. "working - - -"; "(no herd)" for none."""
    if not herd:
        return "(no herd)"
    return " ".join(EMPTY_SLOT if state is None else state for state in herd)


def _unique(lines: Sequence[str]) -> tuple[str, ...]:
    kept = (
        line for line in lines
        if not line.startswith(HEARTBEAT_PREFIX) and not line.startswith(HERD_PREFIX)
    )
    return tuple(dict.fromkeys(kept))


def _as_dict(value: object) -> dict[str, Any]:
    """A JSON object as a dict with string keys; {} for anything else."""
    if not isinstance(value, dict):
        return {}
    raw = cast("dict[Any, Any]", value)
    return {str(key): item for key, item in raw.items()}


def _as_list(value: object) -> list[Any]:
    """A JSON array as a list; [] for anything else."""
    if isinstance(value, list):
        return cast("list[Any]", value)
    return []


def _first(value: object) -> object:
    """First item of a JSON array, or None."""
    items = _as_list(value)
    return items[0] if items else None


class DryRunStack:
    """The launcher stack on FakeTransport/FakeBoard, with hooks in a temp settings.json.

    `root` is a scratch folder that the caller owns and deletes; everything is written inside it.
    `herd` defaults to config/herd.yaml; the fake board has one herd slot per configured slot.
    """

    def __init__(
        self, root: Path, config: Optional[AppConfig] = None, herd: Optional[HerdConfig] = None
    ) -> None:
        self.root = root
        self.config = config if config is not None else load_app_config()
        # The scenario is about sessions: filler deer (herd.fill_to) would only blur what each step shows.
        self.herd = herd if herd is not None else dataclasses.replace(load_herd(), fill_to=0)
        self.paths = RuntimePaths(home=root / "desk buddy home")
        self.config_dir = root / "claude config"
        self.project = root / "my project"
        self.board = FakeBoard(herd_slots=len(self.herd.slots))
        self.transport = FakeTransport(responder=self._respond, description="fake board")
        self.link = ReconnectingBoardLink((self.transport,), RETRY_SECONDS, start=False)
        self.clock = BridgeClock(time.time())
        self.replies: list[tuple[str, tuple[str, ...]]] = []
        self.port = 0
        self.hooks: dict[str, tuple[str, ...]] = {}
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._buddy: Optional[BridgeBuddy] = None
        self._module: Optional[ModuleType] = None
        self._env_before: Optional[str] = None
        self._handlers_before: list[list[logging.Handler]] = []
        self._level_before = logging.NOTSET
        self._reply_lock = threading.Lock()
        self.request_errors: list[str] = []      # requests the bridge failed while answering

    # ---------------------------------------------------------------- lifecycle

    def _respond(self, line: str) -> list[str]:
        replies = self.board.handle(line)
        with self._reply_lock:
            self.replies.append((line, tuple(replies)))
        return replies

    @property
    def module(self) -> ModuleType:
        if self._module is None:
            raise RuntimeError("the dry-run stack is not started")
        return self._module

    @property
    def default_colour(self) -> str:
        """The bridge's body colour with no usage readings (upstream's DEFAULT_COLOUR)."""
        return str(getattr(self.module, "DEFAULT_COLOUR"))

    @property
    def done_seconds(self) -> float:
        """How long the bridge celebrates a finish when nothing else is going on."""
        return float(getattr(self.module, "DONE_SECS"))

    def start(self) -> None:
        """Build and serve the bridge, connect the fake board, install the hooks."""
        self.project.mkdir(parents=True, exist_ok=True)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self._env_before = os.environ.get(HOME_ENV)
        loggers = [logging.getLogger(UPSTREAM_LOGGER), logging.getLogger(PORT_LOGGER)]
        self._handlers_before = [list(logger.handlers) for logger in loggers]
        self._level_before = loggers[1].level

        player = FakeSoundPlayer(self.paths.sounds_dir)
        server, buddy, module = build(
            self.config, self.paths, self.link, player, NullWatcher(), port=0, herd=self.herd
        )
        self._server, self._buddy, self._module = server, buddy, module
        self._quiet_console(loggers[0])
        setattr(server, "handle_error", self._record_request_error)
        setattr(module, "time", self.clock)
        self.port = int(server.server_address[1])
        self._thread = threading.Thread(
            target=server.serve_forever, name="dry-run-http", daemon=True
        )
        self._thread.start()
        self._install_hooks()
        self.link.start()

    def _quiet_console(self, upstream: logging.Logger) -> None:
        """Upstream also logs to the console when stderr is a terminal; drop that handler."""
        before = self._handlers_before[0]
        for handler in list(upstream.handlers):
            is_console = type(handler) is logging.StreamHandler      # not a FileHandler
            if is_console and handler not in before:
                upstream.removeHandler(cast(logging.Handler, handler))

    def _record_request_error(self, request: object, client_address: object) -> None:
        """Replaces the HTTP server's handle_error (which prints a traceback): remember it.

        A request that fails inside upstream's handler before the body is processed, such as
        POST /hook when the client has already gone, is an event the bridge lost.
        """
        kind, error, _ = sys.exc_info()
        name = kind.__name__ if kind is not None else "error"
        with self._reply_lock:
            self.request_errors.append(f"{name}: {error}")
        log.debug("request from %s failed: %s: %s", client_address, name, error)

    def request_error_mark(self) -> int:
        with self._reply_lock:
            return len(self.request_errors)

    def request_errors_since(self, mark: int) -> tuple[str, ...]:
        with self._reply_lock:
            return tuple(self.request_errors[mark:])

    def _install_hooks(self) -> None:
        """Install the hooks into the temp settings.json and read back what was written."""
        bridge = dataclasses.replace(self.config.bridge, http_port=self.port)
        installer = SettingsHookInstaller(bridge, Path(sys.executable))
        installer.install(self.config_dir)
        text = (self.config_dir / SETTINGS_NAME).read_text(encoding="utf-8")
        hooks = _as_dict(_as_dict(json.loads(text)).get("hooks"))
        for event, groups in hooks.items():
            entry = _as_dict(_first(_as_dict(_first(groups)).get("hooks")))
            args = [str(arg) for arg in _as_list(entry.get("args"))]
            self.hooks[event] = (str(entry.get("command")), *args)

    def stop(self) -> None:
        """Stop everything started by start(). Safe to call more than once."""
        self.link.close()
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if self._buddy is not None:
            setattr(self._buddy, "tick", _no_tick)      # quiet upstream's 1 s loop
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(HTTP_TIMEOUT_SECONDS)
        self._drop_log_handlers()
        if self._env_before is None:
            os.environ.pop(HOME_ENV, None)
        else:
            os.environ[HOME_ENV] = self._env_before

    def _drop_log_handlers(self) -> None:
        """Close the handlers upstream opened on bridge.log, so the temp folder can be deleted."""
        if not self._handlers_before:
            return
        loggers = [logging.getLogger(UPSTREAM_LOGGER), logging.getLogger(PORT_LOGGER)]
        existed = [handler for before in self._handlers_before for handler in before]
        for logger, before in zip(loggers, self._handlers_before):
            for handler in list(logger.handlers):
                if handler not in before:
                    logger.removeHandler(handler)
                    if handler not in existed:
                        handler.close()
        loggers[1].setLevel(self._level_before)
        self._handlers_before = []

    # ---------------------------------------------------------------- driving it

    def payload(self, event: str, **fields: object) -> dict[str, object]:
        """A hook body as Claude Code sends it, for this stack's session and project."""
        return self.session_payload(SESSION_ID, event, **fields)

    def session_payload(self, session_id: str, event: str, **fields: object) -> dict[str, object]:
        """A hook body as Claude Code sends it, for any session of this stack's project."""
        body: dict[str, object] = {
            "session_id": session_id,
            "transcript_path": str(self.project / ".claude" / f"{session_id}.jsonl"),
            "cwd": str(self.project),
            "hook_event_name": event,
        }
        body.update(fields)
        return body

    def run_hook(self, event: str, **fields: object) -> "subprocess.CompletedProcess[bytes]":
        """Run the installed hook command for `event` with the hook JSON on stdin."""
        return self.run_session_hook(SESSION_ID, event, **fields)

    def run_session_hook(
        self, session_id: str, event: str, **fields: object
    ) -> "subprocess.CompletedProcess[bytes]":
        """run_hook for any session id (several Claude Code sessions at once)."""
        command = list(self.hooks[event])
        data = json.dumps(self.session_payload(session_id, event, **fields)).encode("utf-8")
        return subprocess.run(
            command,
            input=data,
            capture_output=True,
            cwd=str(self.project),
            timeout=HOOK_TIMEOUT_SECONDS,
            check=False,
        )

    def request(self, method: str, path: str, body: bytes = b"") -> tuple[int, bytes]:
        url = f"http://{self.config.bridge.http_host}:{self.port}{path}"
        req = urllib.request.Request(url, data=body if method == "POST" else None, method=method)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as reply:
                return int(reply.status), bytes(reply.read())
        except urllib.error.HTTPError as error:
            with error:
                return int(error.code), bytes(error.read())

    def status(self) -> dict[str, Any]:
        """GET /status as a dict."""
        code, body = self.request("GET", "/status")
        if code != 200:
            raise RuntimeError(f"GET /status answered {code}")
        data: Any = json.loads(body)
        if not isinstance(data, dict):
            raise RuntimeError("GET /status did not answer a JSON object")
        return cast("dict[str, Any]", data)

    def mark(self) -> int:
        """Position in the sent-lines record; pass it to lines_since()."""
        return len(self.transport.sent)

    def lines_since(self, mark: int) -> tuple[str, ...]:
        """Commands sent since `mark`, heartbeats left out, each kept once in first-sent order.

        The bridge's 1 s tick and a hook can both notice the same change, so a command may go
        out twice; the board treats a repeat as a no-op.
        """
        return _unique(list(self.transport.sent)[mark:])

    def herd_lines_since(self, mark: int) -> tuple[str, ...]:
        """Herd (`g`) lines sent since `mark`, in order, repeats kept."""
        sent = list(self.transport.sent)[mark:]
        return tuple(line for line in sent if line.startswith(HERD_PREFIX))

    def deer(self, *states: Optional[str]) -> Herd:
        """The herd the board should show: `states` for the first slots, the rest empty.

        All empty when the herd is disabled in config (the bridge then sends no `g` line).
        """
        count = len(self.herd.slots)
        if not self.herd.enabled:
            return (None,) * count
        return tuple(states[:count]) + (None,) * max(0, count - len(states))

    def board_said_since(self, reply_mark: int) -> tuple[str, ...]:
        with self._reply_lock:
            recent = list(self.replies)[reply_mark:]
        said = [reply for _, replies in recent for reply in replies if not reply.startswith("ok ")]
        return tuple(dict.fromkeys(said))

    def reply_mark(self) -> int:
        with self._reply_lock:
            return len(self.replies)

    def wait_for(
        self,
        mark: int,
        mood: str,
        lines: Sequence[str],
        timeout: float = WAIT_SECONDS,
        herd: Optional[Herd] = None,
    ) -> tuple[bool, str, tuple[str, ...]]:
        """Wait until the board shows `mood` (and `herd`, when given) and exactly `lines` were
        sent since `mark`, and that holds for SETTLE_SECONDS. Returns (held, board mood, lines
        seen)."""
        expected = tuple(lines)
        deadline = time.monotonic() + timeout
        held_since: Optional[float] = None
        while True:
            seen = self.lines_since(mark)
            matches = self.board.mood == mood and seen == expected
            matches = matches and (herd is None or self.board.herd == herd)
            now = time.monotonic()
            if matches:
                held_since = held_since if held_since is not None else now
                if now - held_since >= SETTLE_SECONDS:
                    return True, self.board.mood, seen
            else:
                held_since = None
            if now >= deadline:
                return False, self.board.mood, seen
            time.sleep(_POLL_SECONDS)

    def wait_connected(self, opens: int, timeout: float = WAIT_SECONDS) -> bool:
        """Wait until the link is up on its `opens`-th open of the transport."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.link.connected and self.transport.open_count >= opens:
                return True
            time.sleep(_POLL_SECONDS)
        return False


# ---------------------------------------------------------------- the scenario

Report = Callable[[StepResult], None]


class _Scenario:
    def __init__(self, stack: DryRunStack, report: Report, pause: float) -> None:
        self.stack = stack
        self.report = report
        self.pause = pause
        self.results: list[StepResult] = []

    def step(
        self,
        label: str,
        action: Callable[[], Optional[str]],
        mood: str,
        lines: Sequence[str],
        herd: Optional[Herd] = None,
    ) -> bool:
        """Run `action`, then check the board's mood, its herd (when given) and the commands sent.

        `action` returns None when its own checks held, or a message saying what did not.
        """
        mark = self.stack.mark()
        replies = self.stack.reply_mark()
        errors = self.stack.request_error_mark()
        problem = action()
        held, seen_mood, seen = self.stack.wait_for(mark, mood, lines, herd=herd)
        problems = [] if problem is None else [problem]
        if not held:
            expected_herd = "" if herd is None else f", herd {herd_text(herd)}"
            problems.append(f"expected board mood {mood}{expected_herd} and sent {list(lines)}")
        for error in self.stack.request_errors_since(errors):
            problems.append(f"the bridge failed while answering a request ({error})")
        result = StepResult(
            label=label,
            ok=not problems,
            mood=seen_mood,
            lines=seen,
            board_said=self.stack.board_said_since(replies),
            detail="; ".join(problems),
            herd=self.stack.board.herd,
        )
        self.results.append(result)
        self.report(result)
        if self.pause > 0:
            time.sleep(self.pause)
        return result.ok

    def hook(self, event: str, **fields: object) -> Callable[[], Optional[str]]:
        def action() -> Optional[str]:
            done = self.stack.run_hook(event, **fields)
            if done.returncode != 0 or done.stdout or done.stderr:
                return (
                    f"hook command exited {done.returncode}, stdout {done.stdout!r}, "
                    f"stderr {done.stderr!r} (expected 0 and no output)"
                )
            return None

        return action

    def http(
        self, method: str, path: str, body: bytes, want: tuple[int, bytes]
    ) -> Callable[[], Optional[str]]:
        def action() -> Optional[str]:
            got = self.stack.request(method, path, body)
            if got != want:
                return f"{method} {path} {body!r} answered {got}, expected {want}"
            return None

        return action

    def check_status(
        self, want: Mapping[str, object], session_state: Optional[str]
    ) -> Callable[[], Optional[str]]:
        """GET /status must hold `want`; our session must be in `session_state` (None: gone)."""

        def action() -> Optional[str]:
            data = self.stack.status()
            wrong = [
                f"{key}={data.get(key)!r} (expected {value!r})"
                for key, value in want.items()
                if data.get(key) != value
            ]
            ours = _as_dict(data.get("sessions")).get(SESSION_ID[:8])
            if session_state is None and ours is not None:
                wrong.append(f"session {SESSION_ID[:8]} still listed")
            if session_state is not None:
                state = _as_dict(ours).get("state")
                if state != session_state:
                    wrong.append(f"session state {state!r} (expected {session_state!r})")
            return None if not wrong else "GET /status: " + ", ".join(wrong)

        return action


def run_scenario(stack: DryRunStack, report: Report, pause: float = 0.0) -> list[StepResult]:
    """Play the dry-run scenario against a started stack; one StepResult per step, in order."""
    run = _Scenario(stack, report, pause)
    colour = stack.default_colour
    resend_idle = ["s idle", f"c {colour}", "o 0 0 0", "p 0"]
    resend_working = ["s working", f"c {colour}", "o 1 0 0", "p 0"]
    nobody, idle, working, alert = stack.deer(), stack.deer("idle"), stack.deer("working"), stack.deer("alert")
    herd_working = [{"session": SESSION_ID[:8], "state": "working"}] + [None] * (len(working) - 1)
    if not stack.herd.enabled:
        herd_working = []

    def plugged_in() -> Optional[str]:
        return None if stack.wait_connected(1) else "the link did not come up on the fake board"

    run.step("board plugged in", plugged_in, "idle", resend_idle, nobody)
    started = run.hook("SessionStart", source="startup")
    run.step("hook SessionStart", started, "idle", ["e hello"], idle)
    prompt = run.hook("UserPromptSubmit", prompt="tidy the deer frames")
    run.step("hook UserPromptSubmit", prompt, "working", ["s working", "o 1 0 0"], working)
    counts = {"alert": 0, "working": 1, "unseen": 0}
    busy = run.check_status({"mood": "working", "counts": counts, "herd": herd_working}, "working")
    run.step("GET /status", busy, "working", [], working)
    bash: dict[str, object] = {"tool_name": "Bash", "tool_input": {"command": "dir"}}
    run.step("hook PreToolUse Bash", run.hook("PreToolUse", **bash), "working", [], working)
    run.step("hook PostToolUse Bash", run.hook("PostToolUse", **bash), "working", [], working)
    target = {"file_path": str(stack.project / "a b.txt")}
    write: dict[str, object] = {"tool_name": "Write", "tool_input": target}
    asking = run.hook("PermissionRequest", **write)
    run.step("hook PermissionRequest", asking, "alert", ["s alert", "o 0 1 0"], alert)

    def tap() -> Optional[str]:
        stack.transport.feed(stack.board.tap())
        return None

    run.step("board says tap (snooze)", tap, "awake", ["s awake"], idle)
    answered = run.hook("PostToolUse", **write)
    run.step("hook PostToolUse Write", answered, "working", ["s working", "o 1 0 0"], working)
    no_such = (404, b"no such animation (GET /play lists them)")
    nope = run.http("POST", "/play", b"nope", no_such)
    run.step("POST /play nope", nope, "working", [], working)

    def play_disco() -> Optional[str]:
        before = stack.reply_mark()
        problem = run.http("POST", "/play", b"disco", (200, b"ok"))()
        if problem is None and "err unknown event" not in stack.board_said_since(before):
            return "the board did not answer 'err unknown event'"
        return problem

    run.step("POST /play disco", play_disco, "working", ["e tap_disco"], working)

    def resync() -> Optional[str]:
        mark = stack.mark()
        stack.transport.feed("resync")
        if not stack.herd.enabled:
            return None
        deadline = time.monotonic() + WAIT_SECONDS
        while not stack.herd_lines_since(mark):
            if time.monotonic() >= deadline:
                return "the bridge did not resend the herd line"
            time.sleep(_POLL_SECONDS)
        return None

    run.step("board says resync", resync, "working", resend_working, working)

    def unplug() -> Optional[str]:
        opens = stack.transport.open_count
        stack.transport.fail_io = "cable pulled (dry run)"
        if stack.wait_connected(opens + 1):
            return None
        return "the link did not reconnect after the unplug"

    run.step("unplug and replug", unplug, "working", resend_working, working)
    command = run.http("POST", "/cmd", b"s done", (200, b"ok"))
    run.step("POST /cmd s done", command, "done", ["s done"], working)
    stopped = run.hook("Stop", stop_hook_active=False)
    run.step("hook Stop", stopped, "done", ["s done", "o 0 0 1"], stack.deer("done"))

    def later() -> Optional[str]:
        stack.clock.advance(stack.done_seconds + 1)
        return None

    # The jump also passes the bridge's 8 s re-send after an event, so the whole state goes out.
    resend_awake = ["s awake", f"c {colour}", "o 0 0 1", "p 0"]
    run.step(f"{stack.done_seconds + 1:g} s later", later, "awake", resend_awake, idle)
    run.step(
        "GET /status",
        run.check_status(
            {"mood": "awake", "sent": "awake", "device": True, "link": LINK_FAKE,
             "counts": {"alert": 0, "working": 0, "unseen": 1}},
            "done",
        ),
        "awake",
        [],
        idle,
    )
    ended = run.hook("SessionEnd", reason="exit")
    run.step("hook SessionEnd", ended, "idle", ["s idle", "o 0 0 0"], nobody)

    def unplugged_for_good() -> Optional[str]:
        stack.link.close()
        problem = run.http("POST", "/cmd", b"s working", (503, b"board not connected"))()
        if problem is None:
            problem = run.check_status({"device": False, "link": None}, None)()
        return problem

    run.step("link closed, POST /cmd", unplugged_for_good, "idle", [], nobody)
    return run.results


# ---------------------------------------------------------------- command line

def _printer(out: TextIO) -> Report:
    counter = [0]

    def report(result: StepResult) -> None:
        counter[0] += 1
        verdict = "ok  " if result.ok else "FAIL"
        out.write(f"{verdict} {counter[0]:2d}. {result.label:<28} -> board shows {result.mood}\n")
        sent = " | ".join(result.lines) if result.lines else "(nothing)"
        out.write(f"            sent: {sent}\n")
        out.write(f"            herd: {herd_text(result.herd)}\n")
        if result.board_said:
            out.write(f"            board said: {' | '.join(result.board_said)}\n")
        if not result.ok:
            out.write(f"            {result.detail}\n")
        out.flush()

    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point. 0 when every step held, 1 otherwise."""
    parser = argparse.ArgumentParser(
        prog="python -m deskbuddy.dry_run",
        description="Run the bridge against a fake board and play a Claude Code session.",
    )
    parser.add_argument(
        "--pause",
        type=float,
        default=0.4,
        metavar="SECONDS",
        help="pause between steps (default 0.4)",
    )
    args = parser.parse_args(argv)
    pause = max(0.0, cast(float, args.pause))
    out = sys.stdout
    scratch = tempfile.TemporaryDirectory(prefix="desk buddy dry run ", ignore_cleanup_errors=True)
    with scratch as folder:
        stack = DryRunStack(Path(folder))
        try:
            stack.start()
        except (DeskBuddyError, OSError) as exc:
            stack.stop()
            print(f"dry run: could not start the bridge: {exc}", file=sys.stderr)
            return 1
        try:
            where = f"{stack.config.bridge.http_host}:{stack.port}"
            out.write(f"desk-buddy dry run: bridge on {where}, fake board\n")
            out.write(f"home (temporary): {stack.paths.home}\n")
            results = run_scenario(stack, _printer(out), pause)
        finally:
            stack.stop()
    failed = [result for result in results if not result.ok]
    if failed:
        out.write(f"FAILED: {len(failed)} of {len(results)} steps did not hold.\n")
        return 1
    out.write(f"OK: all {len(results)} steps held. Nothing left running.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
