"""HerdReporter against a stub Buddy: slots, per-deer states, sending, the thread."""
from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from types import ModuleType
from typing import Optional

from deskbuddy.config import HerdConfig, HerdLayer, HerdSlot, HERD_STATES
from deskbuddy.contracts import LINK_FAKE, LineCallback, ReadyCallback
from deskbuddy.herd import HerdReporter
from tests.contracts.support import wait_until

DONE_SECS = 8
STALE = {"working": 8 * 60, "alert": 15 * 60}
START = 1_000_000.0


class StubClock:
    def __init__(self) -> None:
        self.now = START

    def time(self) -> float:
        return self.now


class StubBuddy:
    """The parts of upstream's Buddy the reporter reads; _effective copies upstream's rules."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sessions: dict[str, dict[str, object]] = {}
        self.mood = "idle"
        self.lock_held_during_send = False

    def mood_locked(self, now: float) -> str:
        return self.mood

    def _effective(self, s: dict[str, object], now: float) -> str:
        state = str(s["state"])
        changed = s["t"]
        assert isinstance(changed, float)
        limit = s.get("stale") or STALE.get(state)
        if state in STALE and isinstance(limit, (int, float)) and now - changed > limit:
            return "idle"
        snooze = s.get("snooze", 0)
        if state == "alert" and isinstance(snooze, float) and snooze > now:
            return "snoozed"
        return "idle" if state == "done" else state

    def set(self, sid: str, state: str, t: float, **extra: object) -> None:
        with self.lock:
            entry: dict[str, object] = {"state": state, "t": t, "cwd": ""}
            entry.update(extra)
            self.sessions[sid] = entry

    def end(self, sid: str) -> None:
        with self.lock:
            self.sessions.pop(sid, None)


class StubLink:
    def __init__(self, buddy: StubBuddy) -> None:
        self.on_ready: Optional[ReadyCallback] = None
        self.on_line: Optional[LineCallback] = None
        self.sent: list[str] = []
        self.accept = True
        self._buddy = buddy

    @property
    def connected(self) -> bool:
        return self.accept

    @property
    def link(self) -> Optional[str]:
        return LINK_FAKE if self.accept else None

    def send(self, cmd: str, quiet: bool = False) -> bool:
        if self._buddy.lock.locked():
            self._buddy.lock_held_during_send = True
        if not self.accept:
            return False
        self.sent.append(cmd)
        return True

    def close(self) -> None:
        self.accept = False


def herd_config(slots: int = 4, enabled: bool = True) -> HerdConfig:
    return HerdConfig(
        enabled=enabled,
        min_deer=2,
        layers=(HerdLayer(name="only", scale=0.5, brightness=1.0),),
        slots=tuple(HerdSlot(layer=0, x=index / slots, y=1.0) for index in range(slots)),
        animations={name: name for name in HERD_STATES},
        source=Path("herd with space.yaml"),
    )


class HerdTestBase(unittest.TestCase):
    def make(self, slots: int = 4, enabled: bool = True, interval: float = 0.5) -> HerdReporter:
        self.clock = StubClock()
        self.bridge = ModuleType("stub_bridge")
        setattr(self.bridge, "time", self.clock)
        setattr(self.bridge, "DONE_SECS", DONE_SECS)
        self.buddy = StubBuddy()
        self.link = StubLink(self.buddy)
        reporter = HerdReporter(self.buddy, self.bridge, self.link, herd_config(slots, enabled), interval)
        self.addCleanup(reporter.close)
        return reporter

    def tokens(self, reporter: HerdReporter) -> list[str]:
        line = reporter.line()
        self.assertTrue(line.startswith("g "), line)
        return line.split()[1:]


class FillTo(HerdTestBase):
    """herd.fill_to keeps a minimum number of deer on screen with quiet extras."""

    def make_filled(self, fill_to: int) -> HerdReporter:
        import dataclasses

        self.make()
        reporter = HerdReporter(self.buddy, self.bridge, self.link,
                                dataclasses.replace(herd_config(4), fill_to=fill_to), 0.5)
        self.addCleanup(reporter.close)
        return reporter

    def test_empty_slots_get_sleeping_deer_up_to_the_minimum(self) -> None:
        reporter = self.make_filled(3)
        self.assertEqual(reporter.line(), "g night night night -")
        self.buddy.set("aaaaaaaa-1", "working", START)
        self.assertEqual(reporter.line(), "g working night night -")
        self.buddy.set("bbbbbbbb-2", "alert", START)
        self.buddy.set("cccccccc-3", "working", START)
        self.buddy.set("dddddddd-4", "working", START)
        self.assertEqual(reporter.line(), "g working alert working working")

    def test_filler_keeps_real_deer_in_their_slots(self) -> None:
        reporter = self.make_filled(4)
        self.buddy.set("aaaaaaaa-1", "working", START)
        self.buddy.set("bbbbbbbb-2", "working", START)
        self.assertEqual(reporter.line(), "g working working night night")
        self.buddy.end("aaaaaaaa-1")
        self.assertEqual(reporter.line(), "g night working night night")
        self.assertEqual([entry and entry["session"] for entry in reporter.status()],
                         [None, "bbbbbbbb", None, None])

    def test_a_quiet_session_stands_while_fillers_sleep(self) -> None:
        reporter = self.make_filled(3)
        self.buddy.set("aaaaaaaa-1", "idle", START)
        self.assertEqual(reporter.line(), "g idle night night -")

    def test_zero_means_only_real_sessions(self) -> None:
        self.assertEqual(self.make_filled(0).line(), "g - - - -")


class InFlightWork(HerdTestBase):
    """A session with subagents or a command still going keeps its deer running."""

    SID = "aaaaaaaa-1"

    def hook(self, reporter: HerdReporter, event: str, **extra: object) -> None:
        reporter.observe({"hook_event_name": event, "session_id": self.SID, **extra})

    def finished_session(self) -> HerdReporter:
        reporter = self.make()
        self.buddy.set(self.SID, "done", START - 600)        # main reply ended ten minutes ago
        self.assertEqual(self.tokens(reporter)[0], "idle")
        return reporter

    def test_running_subagent_keeps_the_deer_running_after_stop(self) -> None:
        reporter = self.finished_session()
        self.hook(reporter, "SubagentStart", agent_id="agent-1")
        self.hook(reporter, "SubagentStart", agent_id="agent-2")
        self.assertEqual(self.tokens(reporter)[0], "working")
        self.hook(reporter, "SubagentStop", agent_id="agent-1")
        self.assertEqual(self.tokens(reporter)[0], "working")
        self.hook(reporter, "SubagentStop", agent_id="agent-2")
        self.assertEqual(self.tokens(reporter)[0], "idle")

    def test_long_command_keeps_the_deer_running(self) -> None:
        reporter = self.finished_session()
        self.hook(reporter, "PreToolUse", tool_use_id="toolu_1", tool_name="Bash")
        self.clock.now += 20 * 60                             # far past upstream's 8 minute stale rule
        self.assertEqual(self.tokens(reporter)[0], "working")
        self.hook(reporter, "PostToolUse", tool_use_id="toolu_1", tool_name="Bash")
        self.assertEqual(self.tokens(reporter)[0], "idle")

    def test_failed_and_denied_calls_also_end(self) -> None:
        reporter = self.finished_session()
        self.hook(reporter, "PreToolUse", tool_use_id="a")
        self.hook(reporter, "PreToolUse", tool_use_id="b")
        self.hook(reporter, "PostToolUseFailure", tool_use_id="a")
        self.hook(reporter, "PermissionDenied", tool_use_id="b")
        self.assertEqual(self.tokens(reporter)[0], "idle")
        self.assertEqual(reporter.in_flight(self.SID), 0)

    def test_events_without_ids_are_paired_in_order(self) -> None:
        reporter = self.finished_session()
        self.hook(reporter, "SubagentStart")
        self.hook(reporter, "PreToolUse")
        self.assertEqual(reporter.in_flight(self.SID), 2)
        self.hook(reporter, "PostToolUse")
        self.assertEqual(self.tokens(reporter)[0], "working")
        self.hook(reporter, "SubagentStop")
        self.assertEqual(self.tokens(reporter)[0], "idle")

    def test_an_interrupted_call_is_forgotten_after_the_timeout(self) -> None:
        reporter = self.finished_session()
        self.hook(reporter, "PreToolUse", tool_use_id="never-finishes")
        self.clock.now += 59 * 60
        self.assertEqual(self.tokens(reporter)[0], "working")
        self.clock.now += 2 * 60
        self.assertEqual(self.tokens(reporter)[0], "idle")
        self.assertEqual(reporter.in_flight(self.SID), 0)

    def test_needs_you_still_wins_and_session_end_clears(self) -> None:
        reporter = self.make()
        self.buddy.set(self.SID, "alert", START)
        self.hook(reporter, "SubagentStart", agent_id="agent-1")
        self.assertEqual(self.tokens(reporter)[0], "alert")
        self.hook(reporter, "SessionEnd")
        self.assertEqual(reporter.in_flight(self.SID), 0)

    def test_busy_session_runs_at_night_while_the_rest_sleep(self) -> None:
        reporter = self.make()
        self.buddy.set(self.SID, "done", START - 600)
        self.buddy.set("bbbbbbbb-2", "idle", START - 600)
        self.buddy.mood = "night"
        self.hook(reporter, "SubagentStart", agent_id="agent-1")
        self.assertEqual(self.tokens(reporter)[:2], ["working", "night"])

    # ---- Claude Code's own list of background tasks (on Stop and SubagentStop)

    @staticmethod
    def task(ident: str, kind: str = "subagent", status: str = "running") -> dict[str, object]:
        return {"id": ident, "type": kind, "status": status, "description": "x"}

    def test_stop_with_running_background_tasks_keeps_running(self) -> None:
        reporter = self.finished_session()
        self.hook(reporter, "Stop", background_tasks=[self.task("a1"), self.task("sh1", "shell")])
        self.assertEqual(self.tokens(reporter)[0], "working")
        self.assertEqual(reporter.in_flight(self.SID), 2)
        self.hook(reporter, "Stop", background_tasks=[self.task("sh1", "shell")])
        self.assertEqual(reporter.in_flight(self.SID), 1)
        self.hook(reporter, "Stop", background_tasks=[])
        self.assertEqual(self.tokens(reporter)[0], "idle")

    def test_stop_list_replaces_what_was_counted(self) -> None:
        reporter = self.finished_session()
        self.hook(reporter, "PreToolUse", tool_use_id="left-open-by-esc")
        self.hook(reporter, "SubagentStart", agent_id="a1")
        self.hook(reporter, "SubagentStart", agent_id="gone-without-a-stop")
        self.hook(reporter, "Stop", background_tasks=[self.task("a1")])
        self.assertEqual(reporter.in_flight(self.SID), 1)        # a1 once, not twice; the rest dropped
        self.hook(reporter, "SubagentStop", agent_id="a1", background_tasks=[self.task("a1")])
        self.assertEqual(self.tokens(reporter)[0], "idle")       # an agent's own stop event may still list it

    def test_only_running_tasks_count(self) -> None:
        reporter = self.finished_session()
        self.hook(reporter, "Stop", background_tasks=[self.task("a1", status="completed"),
                                                      self.task("a2", status="failed"), "junk", {"id": 5}])
        self.assertEqual(self.tokens(reporter)[0], "idle")

    def test_subagent_stop_list_shows_the_shell_still_going(self) -> None:
        reporter = self.finished_session()
        self.hook(reporter, "SubagentStart", agent_id="a1")
        self.hook(reporter, "SubagentStop", agent_id="a1",
                  background_tasks=[self.task("a1"), self.task("sh1", "shell")])
        self.assertEqual(reporter.in_flight(self.SID), 1)
        self.assertEqual(self.tokens(reporter)[0], "working")

    def test_stop_without_a_list_keeps_the_count(self) -> None:
        reporter = self.finished_session()
        self.hook(reporter, "SubagentStart", agent_id="a1")
        self.hook(reporter, "Stop")                                # an older Claude Code: no list
        self.assertEqual(self.tokens(reporter)[0], "working")

    def test_listed_tasks_expire_too(self) -> None:
        reporter = self.finished_session()
        self.hook(reporter, "Stop", background_tasks=[self.task("sh1", "shell")])
        self.clock.now += 61 * 60
        self.assertEqual(self.tokens(reporter)[0], "idle")

    def test_bad_payloads_are_ignored(self) -> None:
        reporter = self.make()
        reporter.observe({})
        reporter.observe({"hook_event_name": "PreToolUse"})
        reporter.observe({"hook_event_name": 5, "session_id": self.SID})
        self.assertEqual(reporter.in_flight(self.SID), 0)

    def test_one_sessions_work_does_not_move_another_deer(self) -> None:
        reporter = self.make()
        self.buddy.set(self.SID, "done", START - 600)
        self.buddy.set("bbbbbbbb-2", "done", START - 600)
        self.hook(reporter, "SubagentStart", agent_id="agent-1")
        self.assertEqual(self.tokens(reporter)[:2], ["working", "idle"])


class SlotAssignment(HerdTestBase):
    def test_first_free_slot_and_stable(self) -> None:
        reporter = self.make()
        self.assertEqual(reporter.line(), "g - - - -")
        self.buddy.set("aaaaaaaa-1", "working", START)
        self.assertEqual(reporter.line(), "g working - - -")
        self.buddy.set("bbbbbbbb-2", "alert", START)
        self.buddy.set("cccccccc-3", "idle", START)
        self.assertEqual(reporter.line(), "g working alert idle -")
        self.buddy.set("aaaaaaaa-1", "idle", START)          # state changes keep the place
        self.assertEqual(reporter.line(), "g idle alert idle -")

    def test_freed_slot_is_reused_others_stay(self) -> None:
        reporter = self.make()
        for sid in ("aaaaaaaa-1", "bbbbbbbb-2", "cccccccc-3"):
            self.buddy.set(sid, "working", START)
        reporter.line()
        self.buddy.end("aaaaaaaa-1")
        self.assertEqual(reporter.line(), "g - working working -")
        self.buddy.set("dddddddd-4", "alert", START)
        self.assertEqual(reporter.line(), "g alert working working -")
        status = reporter.status()
        self.assertEqual(status[0], {"session": "dddddddd", "state": "alert"})
        self.assertEqual(status[1], {"session": "bbbbbbbb", "state": "working"})
        self.assertIsNone(status[3])

    def test_overflow_waits_and_longest_waiting_is_promoted(self) -> None:
        reporter = self.make(slots=2)
        self.buddy.set("aaaaaaaa-1", "working", START)
        self.buddy.set("bbbbbbbb-2", "working", START)
        reporter.line()
        self.buddy.set("cccccccc-3", "alert", START)          # waits first
        reporter.line()
        self.buddy.set("dddddddd-4", "idle", START)           # waits second
        self.assertEqual(reporter.line(), "g working working")
        self.buddy.end("bbbbbbbb-2")
        self.assertEqual(reporter.line(), "g working alert")
        self.buddy.end("aaaaaaaa-1")
        self.assertEqual(reporter.line(), "g idle alert")
        self.assertEqual([entry and entry["session"] for entry in reporter.status()],
                         ["dddddddd", "cccccccc"])

    def test_waiting_session_that_ends_loses_its_turn(self) -> None:
        reporter = self.make(slots=1)
        self.buddy.set("aaaaaaaa-1", "working", START)
        reporter.line()
        self.buddy.set("bbbbbbbb-2", "alert", START)
        reporter.line()
        self.buddy.set("cccccccc-3", "idle", START)
        reporter.line()
        self.buddy.end("bbbbbbbb-2")
        self.buddy.end("aaaaaaaa-1")
        self.assertEqual(reporter.line(), "g idle")

    def test_app_sessions_never_get_a_deer(self) -> None:
        reporter = self.make(slots=2)
        self.buddy.set("app:Planning chat", "working", START)
        self.buddy.set("aaaaaaaa-1", "alert", START)
        self.assertEqual(reporter.line(), "g alert -")
        self.buddy.set("app:Another", "alert", START)
        self.assertEqual(reporter.line(), "g alert -")


class DeerStates(HerdTestBase):
    def test_each_state(self) -> None:
        reporter = self.make()
        self.buddy.set("aaaaaaaa-1", "working", START)
        self.buddy.set("bbbbbbbb-2", "alert", START)
        self.buddy.set("cccccccc-3", "done", START)
        self.buddy.set("dddddddd-4", "idle", START)
        self.assertEqual(self.tokens(reporter), ["working", "alert", "done", "idle"])

    def test_done_lasts_done_secs(self) -> None:
        reporter = self.make()
        self.buddy.set("aaaaaaaa-1", "done", START)
        self.clock.now = START + DONE_SECS - 0.01
        self.assertEqual(self.tokens(reporter)[0], "done")
        self.clock.now = START + DONE_SECS
        self.assertEqual(self.tokens(reporter)[0], "idle")

    def test_finished_and_unseen_is_idle_after_the_window(self) -> None:
        reporter = self.make()
        self.buddy.set("aaaaaaaa-1", "done", START, unseen=START)
        self.clock.now = START + DONE_SECS + 1
        self.assertEqual(self.tokens(reporter)[0], "idle")

    def test_stale_sessions_are_idle(self) -> None:
        reporter = self.make()
        self.buddy.set("aaaaaaaa-1", "working", START)
        self.buddy.set("bbbbbbbb-2", "alert", START)
        self.clock.now = START + STALE["working"] + 1
        self.assertEqual(self.tokens(reporter)[:2], ["idle", "alert"])
        self.clock.now = START + STALE["alert"] + 1
        self.assertEqual(self.tokens(reporter)[:2], ["idle", "idle"])

    def test_snoozed_alert_is_idle(self) -> None:
        reporter = self.make()
        self.buddy.set("aaaaaaaa-1", "alert", START, snooze=START + 120.0)
        self.assertEqual(self.tokens(reporter)[0], "idle")
        self.clock.now = START + 121
        self.assertEqual(self.tokens(reporter)[0], "alert")

    def test_night_for_every_deer(self) -> None:
        reporter = self.make()
        # Upstream only reports night when no session is working, so every deer here is quiet.
        self.buddy.set("aaaaaaaa-1", "done", START - 600)
        self.buddy.set("bbbbbbbb-2", "idle", START)
        self.buddy.mood = "night"
        self.assertEqual(reporter.line(), "g night night - -")


class Sending(HerdTestBase):
    def test_sends_only_changes(self) -> None:
        reporter = self.make()
        self.assertTrue(reporter.tick())
        self.assertFalse(reporter.tick())
        self.buddy.set("aaaaaaaa-1", "working", START)
        self.assertTrue(reporter.tick())
        self.assertFalse(reporter.tick())
        self.assertEqual(self.link.sent, ["g - - - -", "g working - - -"])
        self.assertFalse(self.buddy.lock_held_during_send)

    def test_retries_after_a_failed_send(self) -> None:
        reporter = self.make()
        self.link.accept = False
        self.assertFalse(reporter.tick())
        self.assertFalse(reporter.tick())
        self.link.accept = True
        self.assertTrue(reporter.tick())
        self.assertEqual(self.link.sent, ["g - - - -"])

    def test_failed_send_after_a_success_still_retries(self) -> None:
        reporter = self.make()
        reporter.tick()
        self.buddy.set("aaaaaaaa-1", "working", START)
        self.link.accept = False
        self.assertFalse(reporter.tick())
        self.buddy.end("aaaaaaaa-1")                 # back to the line sent before the failure
        self.link.accept = True
        self.assertTrue(reporter.tick())
        self.assertEqual(self.link.sent, ["g - - - -", "g - - - -"])

    def test_resend_sends_the_same_line_again(self) -> None:
        reporter = self.make()
        self.buddy.set("aaaaaaaa-1", "alert", START)
        reporter.tick()
        self.assertTrue(reporter.resend())
        self.assertEqual(self.link.sent, ["g alert - - -", "g alert - - -"])
        self.assertFalse(reporter.tick())

    def test_disabled_sends_nothing_ever(self) -> None:
        reporter = self.make(enabled=False)
        self.buddy.set("aaaaaaaa-1", "working", START)
        reporter.start()
        reporter.poke()
        self.assertFalse(reporter.tick())
        self.assertFalse(reporter.resend())
        self.assertFalse(reporter.running)
        self.assertEqual(reporter.status(), [])
        self.assertEqual(self.link.sent, [])


class Thread(HerdTestBase):
    def test_thread_ticks_and_poke_is_prompt(self) -> None:
        reporter = self.make(interval=30.0)          # only a poke can make it send in time
        reporter.start()
        self.assertTrue(reporter.running)
        reporter.poke()
        self.assertTrue(wait_until(lambda: self.link.sent == ["g - - - -"]), self.link.sent)
        self.buddy.set("aaaaaaaa-1", "working", START)
        reporter.poke()
        self.assertTrue(wait_until(lambda: self.link.sent[-1:] == ["g working - - -"]), self.link.sent)

    def test_thread_ticks_on_its_own(self) -> None:
        reporter = self.make(interval=0.05)
        reporter.start()
        self.buddy.set("aaaaaaaa-1", "alert", START)
        self.assertTrue(wait_until(lambda: self.link.sent[-1:] == ["g alert - - -"]), self.link.sent)

    def test_close_stops_the_thread(self) -> None:
        reporter = self.make(interval=0.05)
        reporter.start()
        self.assertTrue(reporter.running)
        reporter.close()
        self.assertFalse(reporter.running)
        count = len(self.link.sent)
        self.buddy.set("aaaaaaaa-1", "working", START)
        reporter.poke()
        reporter.start()                             # no restart after close
        self.assertFalse(wait_until(lambda: len(self.link.sent) > count, timeout=0.3))
        reporter.close()                             # twice is fine

    def test_a_failing_read_does_not_kill_the_thread(self) -> None:
        reporter = self.make(interval=0.05)
        broken = {"aaaaaaaa-1": {"state": "working"}}  # no "t": the read raises
        good = self.buddy.sessions
        self.buddy.sessions = broken                 # type: ignore[assignment]
        with self.assertLogs("deskbuddy.herd", "ERROR"):
            reporter.start()
            time.sleep(0.3)
            self.assertTrue(reporter.running)
            self.assertEqual(self.link.sent, [])
        self.buddy.sessions = good
        self.assertTrue(wait_until(lambda: self.link.sent == ["g - - - -"]), self.link.sent)


class Config(unittest.TestCase):
    def test_slot_count_follows_config(self) -> None:
        for slots in (1, 3, 8):
            clock = StubClock()
            bridge = ModuleType("stub_bridge")
            setattr(bridge, "time", clock)
            setattr(bridge, "DONE_SECS", DONE_SECS)
            buddy = StubBuddy()
            reporter = HerdReporter(buddy, bridge, StubLink(buddy), herd_config(slots))
            self.assertEqual(reporter.line(), "g " + " ".join(["-"] * slots))
            self.assertEqual(len(reporter.status()), slots)


if __name__ == "__main__":
    unittest.main()
