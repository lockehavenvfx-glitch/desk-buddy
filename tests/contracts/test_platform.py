"""Contracts: PathProvider, SoundPlayer, ServiceManager, WindowWatcher, FocusProvider."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from deskbuddy.contracts import (
    FocusProvider,
    PathProvider,
    ServiceManager,
    ServiceState,
    SoundPlayer,
    WindowWatcher,
)
from deskbuddy.errors import ServiceError
from deskbuddy.fakes import FakeServiceManager, FakeSoundPlayer
from deskbuddy.paths import HOME_ENV, RuntimePaths
from deskbuddy.platform.null import NullFocus, NullWatcher
from tests.contracts.support import write_silent_wav


class PathProviderContract:
    """Subclass provides make_paths(home) -> PathProvider rooted at `home`."""

    def make_paths(self, home: Path) -> PathProvider:
        raise NotImplementedError

    def setUp(self: Any) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db home ")
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "desk buddy home"
        self.paths = self.make_paths(self.home)

    def test_is_a_path_provider(self: Any) -> None:
        self.assertIsInstance(self.paths, PathProvider)

    def test_everything_is_absolute_and_inside_home(self: Any) -> None:
        self.assertEqual(self.paths.home, self.home)
        for path in (self.paths.venv_dir, self.paths.python, self.paths.pythonw, self.paths.config_json,
                     self.paths.sounds_json, self.paths.sounds_dir, self.paths.state_json,
                     self.paths.bridge_log, self.paths.bridge_out):
            self.assertTrue(path.is_absolute(), path)
            self.assertIn(self.home, path.parents, path)

    def test_upstream_file_names(self: Any) -> None:
        self.assertEqual(self.paths.config_json.name, "config.json")
        self.assertEqual(self.paths.sounds_json.name, "sounds.json")
        self.assertEqual(self.paths.sounds_dir.name, "sounds")
        self.assertEqual(self.paths.state_json.name, "state.json")
        self.assertEqual(self.paths.bridge_log.name, "bridge.log")
        self.assertEqual(self.paths.venv_dir, self.home / "venv")

    def test_nothing_is_created_until_ensure(self: Any) -> None:
        self.assertFalse(self.home.exists())
        self.paths.ensure()
        self.paths.ensure()
        self.assertTrue(self.home.is_dir())
        self.assertTrue(self.paths.sounds_dir.is_dir())
        self.assertFalse(self.paths.venv_dir.exists())


class RuntimePathsContract(PathProviderContract, unittest.TestCase):
    def make_paths(self, home: Path) -> PathProvider:
        return RuntimePaths(home=home)

    def test_home_from_environment(self) -> None:
        override = self.home / "elsewhere"
        self.assertEqual(RuntimePaths(environ={HOME_ENV: str(override)}).home, override)
        profile = self.home / "Some User"
        self.assertEqual(RuntimePaths(environ={"USERPROFILE": str(profile)}).home, profile / ".desk-buddy")


class SoundPlayerContract:
    """Subclass provides make_player(sounds_dir) -> SoundPlayer. Uses silent WAVs only."""

    def make_player(self, sounds_dir: Path) -> SoundPlayer:
        raise NotImplementedError

    def setUp(self: Any) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db sounds ")
        self.addCleanup(self._tmp.cleanup)
        self.sounds = Path(self._tmp.name) / "my sounds"
        self.long = self.sounds / "needs_you_c.wav"
        self.other = self.sounds / "finished_a.wav"
        write_silent_wav(self.long, seconds=3.0)
        write_silent_wav(self.other, seconds=3.0)
        self.player = self.make_player(self.sounds)
        self.addCleanup(self.player.stop)

    def test_is_a_sound_player(self: Any) -> None:
        self.assertIsInstance(self.player, SoundPlayer)
        self.assertIsInstance(self.player.honours_volume, bool)
        self.assertIn(".wav", self.player.supported_suffixes)
        for suffix in self.player.supported_suffixes:
            self.assertTrue(suffix.startswith(".") and suffix == suffix.lower(), suffix)

    def test_play_does_not_block(self: Any) -> None:
        started = time.monotonic()
        handle = self.player.play_file(self.long)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertIsNone(handle.poll())

    def test_terminate_stops_and_is_repeatable(self: Any) -> None:
        handle = self.player.play_file(self.long)
        handle.terminate()
        handle.terminate()
        self.assertEqual(handle.poll(), 0)

    def test_missing_file_fails_quietly(self: Any) -> None:
        handle = self.player.play_file(self.sounds / "nope.wav")
        self.assertEqual(handle.poll(), 1)
        handle.terminate()
        self.assertEqual(handle.poll(), 1)

    def test_unsupported_format_fails_quietly(self: Any) -> None:
        odd = self.sounds / "tune.xyz"
        odd.write_bytes(b"not audio")
        self.assertEqual(self.player.play_file(odd).poll(), 1)

    def test_broken_file_fails_quietly(self: Any) -> None:
        broken = self.sounds / "broken.wav"
        broken.write_bytes(b"RIFF nonsense")
        handle = self.player.play_file(broken)
        self.assertIn(handle.poll(), (0, 1, None))     # must not raise; may only notice later
        handle.terminate()

    def test_one_voice(self: Any) -> None:
        first = self.player.play_file(self.long)
        second = self.player.play_file(self.other)
        self.assertEqual(first.poll(), 0)
        self.assertIsNone(second.poll())

    def test_stop(self: Any) -> None:
        handle = self.player.play_file(self.long)
        self.player.stop()
        self.player.stop()
        self.assertEqual(handle.poll(), 0)

    def test_play_named(self: Any) -> None:
        self.assertIsNone(self.player.play_named("needs_you_c").poll())
        self.assertEqual(self.player.play_named("no_such_sound").poll(), 1)

    def test_volume_out_of_range_is_clamped(self: Any) -> None:
        self.assertIsNone(self.player.play_file(self.long, volume=5.0).poll())
        self.assertIsNone(self.player.play_file(self.long, volume=-1.0).poll())

    def test_a_sound_ends_by_itself(self: Any) -> None:
        short = self.sounds / "blip.wav"
        write_silent_wav(short, seconds=0.2)
        handle = self.player.play_file(short)
        deadline = time.monotonic() + 3
        while handle.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(handle.poll(), 0)


class FakeSoundPlayerContract(SoundPlayerContract, unittest.TestCase):
    def make_player(self, sounds_dir: Path) -> SoundPlayer:
        self.fake = FakeSoundPlayer(sounds_dir)
        return self.fake

    def test_a_sound_ends_by_itself(self) -> None:
        handle = self.fake.play_file(self.long)
        handle.finish()                                # type: ignore[attr-defined]
        self.assertEqual(handle.poll(), 0)

    def test_records_what_was_played(self) -> None:
        self.fake.play_file(self.long, volume=2.0)
        self.assertEqual(self.fake.played, [(self.long, 1.0)])


class ServiceManagerContract:
    """Subclass provides make_manager() -> ServiceManager (not installed) and a harmless
    absolute command via command(). The mixin leaves nothing installed."""

    def make_manager(self) -> ServiceManager:
        raise NotImplementedError

    def command(self) -> list[str]:
        raise NotImplementedError

    def setUp(self: Any) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db svc ")
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name) / "work dir"
        self.work.mkdir()
        self.manager = self.make_manager()
        self.addCleanup(self.manager.uninstall)

    def state(self: Any) -> ServiceState:
        return self.manager.status().state

    def test_is_a_service_manager(self: Any) -> None:
        self.assertIsInstance(self.manager, ServiceManager)
        self.assertTrue(self.manager.name)

    def test_not_installed_at_first(self: Any) -> None:
        self.assertEqual(self.state(), ServiceState.NOT_INSTALLED)
        self.assertTrue(self.manager.status().detail)
        self.manager.uninstall()                        # silent
        with self.assertRaises(ServiceError):
            self.manager.start()
        with self.assertRaises(ServiceError):
            self.manager.stop()

    def test_install_does_not_start(self: Any) -> None:
        self.manager.install(self.command(), self.work)
        self.assertEqual(self.state(), ServiceState.STOPPED)

    def test_install_twice_keeps_one_registration(self: Any) -> None:
        self.manager.install(self.command(), self.work)
        self.manager.install(self.command(), self.work)
        self.assertEqual(self.state(), ServiceState.STOPPED)
        self.manager.uninstall()
        self.assertEqual(self.state(), ServiceState.NOT_INSTALLED)

    def test_start_stop_are_idempotent(self: Any) -> None:
        self.manager.install(self.command(), self.work)
        self.manager.start()
        self.manager.start()
        self.assertEqual(self.state(), ServiceState.RUNNING)
        self.manager.stop()
        self.manager.stop()
        self.assertEqual(self.state(), ServiceState.STOPPED)

    def test_uninstall_stops_a_running_bridge(self: Any) -> None:
        self.manager.install(self.command(), self.work)
        self.manager.start()
        self.manager.uninstall()
        self.assertEqual(self.state(), ServiceState.NOT_INSTALLED)

    def test_command_must_start_with_an_absolute_path(self: Any) -> None:
        with self.assertRaises(ServiceError):
            self.manager.install(["pythonw", "-m", "deskbuddy.bridge_main"], self.work)
        with self.assertRaises(ServiceError):
            self.manager.install([], self.work)
        self.assertEqual(self.state(), ServiceState.NOT_INSTALLED)


class FakeServiceManagerContract(ServiceManagerContract, unittest.TestCase):
    def make_manager(self) -> ServiceManager:
        return FakeServiceManager()

    def command(self) -> list[str]:
        return [str(self.work / "python w.exe"), "-m", "deskbuddy.bridge_main"]


class NullPlatform(unittest.TestCase):
    def test_null_watcher_reports_nothing(self) -> None:
        watcher = NullWatcher()
        self.assertIsInstance(watcher, WindowWatcher)
        self.assertFalse(watcher.available)
        self.assertIsNone(watcher.snapshot())
        self.assertGreater(watcher.poll_seconds, 0)

    def test_null_focus_never_claims_attention(self) -> None:
        focus = NullFocus()
        self.assertIsInstance(focus, FocusProvider)
        self.assertFalse(focus.front)
        self.assertIsNone(focus.account)
        self.assertIsNone(focus.code_session)


if __name__ == "__main__":
    unittest.main()
