"""WinsoundPlayer (contract + volume cache) and the afplay shim. Silent WAVs only."""
from __future__ import annotations

import array
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from typing import cast

from deskbuddy.contracts import SoundHandle, SoundPlayer
from deskbuddy.fakes import FakeSoundPlayer
from deskbuddy.platform.afplay_shim import AfplayShim
from deskbuddy.platform.windows.sound import VOLUME_CACHE_DIR, WinsoundPlayer
from tests.contracts.support import write_silent_wav
from tests.contracts.test_platform import SoundPlayerContract


def write_quiet_ramp(path: Path, samples: int = 400, rate: int = 8000) -> None:
    """A 16-bit PCM file of very small sample values (inaudible), so scaling can be checked."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = array.array("h", [(index % 21) - 10 for index in range(samples)])
    if sys.byteorder != "little":
        data.byteswap()
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(data.tobytes())


def read_samples(path: Path) -> list[int]:
    with wave.open(str(path), "rb") as reader:
        frames = reader.readframes(reader.getnframes())
    data = array.array("h")
    data.frombytes(frames)
    if sys.byteorder != "little":
        data.byteswap()
    return list(data)


@unittest.skipUnless(sys.platform == "win32", "winsound exists only on Windows")
class WinsoundPlayerContract(SoundPlayerContract, unittest.TestCase):
    def make_player(self, sounds_dir: Path) -> SoundPlayer:
        return WinsoundPlayer(sounds_dir)


@unittest.skipUnless(sys.platform == "win32", "winsound exists only on Windows")
class WinsoundVolumeCache(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="db volume ")
        self.addCleanup(tmp.cleanup)
        self.sounds = Path(tmp.name) / "my sounds"
        self.source = self.sounds / "ramp_a.wav"
        write_quiet_ramp(self.source)
        self.player = WinsoundPlayer(self.sounds)
        self.addCleanup(self.player.stop)
        self.cache = self.sounds / VOLUME_CACHE_DIR

    def cached(self) -> list[Path]:
        return sorted(self.cache.glob("*.wav")) if self.cache.is_dir() else []

    def test_honours_volume(self) -> None:
        self.assertTrue(self.player.honours_volume)

    def test_full_volume_plays_the_original(self) -> None:
        self.assertIsNone(self.player.play_file(self.source, 1.0).poll())
        self.assertIsNone(self.player.play_file(self.source, 0.98).poll())
        self.assertEqual(self.cached(), [])

    def test_lower_volume_writes_one_scaled_copy(self) -> None:
        self.assertIsNone(self.player.play_file(self.source, 0.5).poll())
        copies = self.cached()
        self.assertEqual(len(copies), 1)
        original = read_samples(self.source)
        scaled = read_samples(copies[0])
        self.assertEqual(scaled, [int(sample * 0.5) for sample in original])

    def test_volume_is_rounded_to_a_twentieth(self) -> None:
        self.player.play_file(self.source, 0.5)
        self.player.play_file(self.source, 0.51)
        self.assertEqual(len(self.cached()), 1)
        self.player.play_file(self.source, 0.3)
        self.assertEqual(len(self.cached()), 2)

    def test_cached_copy_is_reused_quickly(self) -> None:
        self.player.play_file(self.source, 0.4)
        started = time.monotonic()
        handle = self.player.play_file(self.source, 0.4)
        self.assertLess(time.monotonic() - started, 0.05)
        self.assertIsNone(handle.poll())

    def test_changed_source_replaces_its_old_copies(self) -> None:
        self.player.play_file(self.source, 0.5)
        first = self.cached()
        time.sleep(0.02)
        write_quiet_ramp(self.source, samples=800)
        self.player.play_file(self.source, 0.5)
        second = self.cached()
        self.assertEqual(len(second), 1)
        self.assertNotEqual(first, second)
        self.assertEqual(len(read_samples(second[0])), 800)

    def test_non_pcm16_plays_unscaled(self) -> None:
        eight_bit = self.sounds / "eight.wav"
        with wave.open(str(eight_bit), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(1)
            out.setframerate(8000)
            out.writeframes(b"\x80" * 800)
        with self.assertLogs("deskbuddy.platform.windows.sound", "WARNING") as logs:
            self.assertIsNone(self.player.play_file(eight_bit, 0.5).poll())
            self.player.play_file(eight_bit, 0.5)
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertEqual(self.cached(), [])

    def test_problems_are_logged_once(self) -> None:
        missing = self.sounds / "gone.wav"
        with self.assertLogs("deskbuddy.platform.windows.sound", "WARNING") as logs:
            for _ in range(3):
                self.assertEqual(self.player.play_file(missing).poll(), 1)
            self.assertEqual(self.player.play_file(self.sounds / "x.mp3").poll(), 1)
        self.assertEqual(len(logs.output), 2, logs.output)

    def test_duration_comes_from_the_header(self) -> None:
        short = self.sounds / "short.wav"
        write_silent_wav(short, seconds=0.3)
        handle = self.player.play_file(short)
        self.assertIsNone(handle.poll())
        time.sleep(0.45)
        self.assertEqual(handle.poll(), 0)


class AfplayShimTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="db shim ")
        self.addCleanup(tmp.cleanup)
        self.sounds = Path(tmp.name) / "my sounds"
        self.wav = self.sounds / "needs_you_c.wav"
        write_silent_wav(self.wav, seconds=0.5)
        self.player = FakeSoundPlayer(self.sounds)
        self.shim = AfplayShim(self.player)

    def test_afplay_goes_to_the_player(self) -> None:
        handle = self.shim.Popen(
            ["afplay", "-v", "0.4", str(self.wav)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        self.assertIsInstance(handle, SoundHandle)
        self.assertEqual(self.player.played, [(self.wav, 0.4)])
        self.assertIsNone(handle.poll())
        handle.terminate()
        self.assertEqual(handle.poll(), 0)

    def test_afplay_without_volume(self) -> None:
        self.shim.Popen(["afplay", str(self.wav)])
        self.assertEqual(self.player.played, [(self.wav, 1.0)])

    def test_missing_file_gives_a_failed_handle(self) -> None:
        handle = self.shim.Popen(["afplay", "-v", "1.0", str(self.sounds / "nope.wav")])
        self.assertEqual(handle.poll(), 1)

    def test_bad_afplay_arguments_raise_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.shim.Popen(["afplay", "-v", "loud", str(self.wav)])
        with self.assertRaises(ValueError):
            self.shim.Popen(["afplay", "-v"])

    def test_other_commands_pass_through(self) -> None:
        proc = self.shim.Popen(
            [sys.executable, "-c", "print('hi')"], stdout=self.shim.PIPE, stderr=subprocess.DEVNULL
        )
        self.assertIsInstance(proc, subprocess.Popen)
        child = cast("subprocess.Popen[bytes]", proc)
        output, _ = child.communicate(timeout=30)
        self.assertEqual(output.strip(), b"hi")
        self.assertEqual(self.player.played, [])

    def test_attributes_pass_through(self) -> None:
        self.assertIs(self.shim.DEVNULL, subprocess.DEVNULL)
        self.assertIs(self.shim.run, subprocess.run)
        self.assertIs(self.shim.CalledProcessError, subprocess.CalledProcessError)


if __name__ == "__main__":
    unittest.main()
