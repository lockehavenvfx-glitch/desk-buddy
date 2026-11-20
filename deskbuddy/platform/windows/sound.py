"""WinsoundPlayer: the SoundPlayer for Windows, built on the standard library's winsound.

winsound plays WAV files only. Any other suffix (".mp3", ".aiff", ...) is "unsupported": the
handle's poll() is 1 and one log line says so; nothing is converted. A ".wav" whose header
cannot be read (truncated, not RIFF/WAVE) is treated the same way.

winsound cannot report when a sound ends, so the length is read from the WAV header (data
bytes / byte rate) and the handle's poll() turns from None to 0 once that much time has passed.
One voice: a new sound replaces the current one (winsound plays one at a time) and the old
handle's poll() becomes 0. stop() and terminate() purge with PlaySound(None, SND_PURGE), which
waits for Windows' audio thread (typically 5-15 ms, up to about 80 ms just after a start).

winsound has no volume control either. For a volume below full, a scaled copy of the WAV is
written once to `<sounds_dir>/.volume-cache/` (keyed by source path, modification time and the
volume rounded to 0.05) and that copy is played; later plays at the same volume reuse it, so
play_file returns in a few milliseconds. Only 16-bit PCM can be scaled; any other WAV encoding
(8-bit, 24/32-bit, float, ADPCM) plays at full volume and that is logged once per file.
"""
from __future__ import annotations

import array
import hashlib
import logging
import os
import struct
import sys
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from deskbuddy.contracts import SoundHandle

__all__ = ["WinsoundPlayer", "VOLUME_CACHE_DIR"]

log = logging.getLogger("deskbuddy.platform.windows.sound")

VOLUME_CACHE_DIR = ".volume-cache"
_VOLUME_STEP = 0.05
_FULL_VOLUME_FROM = 0.975          # at or above this the original file plays
_WAVE_FORMAT_PCM = 1
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE
_PCM_16_BITS = 16
_PCM_16_BYTES = 2


@dataclass(frozen=True)
class _WavInfo:
    format_tag: int
    channels: int
    sample_rate: int
    bits_per_sample: int
    byte_rate: int
    data_bytes: int

    @property
    def seconds(self) -> float:
        return self.data_bytes / self.byte_rate

    @property
    def is_pcm16(self) -> bool:
        return self.format_tag == _WAVE_FORMAT_PCM and self.bits_per_sample == _PCM_16_BITS


class _WavError(Exception):
    """The file is not a WAV this module can understand."""


def _read_wav_info(path: Path) -> _WavInfo:
    """Parse the RIFF header for the fmt chunk and the data chunk's size. Raises _WavError or OSError."""
    with path.open("rb") as stream:
        header = stream.read(12)
        if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
            raise _WavError("not a RIFF/WAVE file")
        fmt: Optional[tuple[int, int, int, int, int]] = None
        while True:
            chunk = stream.read(8)
            if len(chunk) < 8:
                break
            chunk_id, size = chunk[:4], struct.unpack("<I", chunk[4:])[0]
            if chunk_id == b"fmt ":
                body = stream.read(size)
                if len(body) < 16:
                    raise _WavError("fmt chunk is too short")
                tag, channels, rate, byte_rate, _align, bits = struct.unpack("<HHIIHH", body[:16])
                if tag == _WAVE_FORMAT_EXTENSIBLE and len(body) >= 26:
                    tag = struct.unpack("<H", body[24:26])[0]  # not-display: WAVEFORMATEXTENSIBLE sub-format offset
                fmt = (tag, channels, rate, byte_rate, bits)
                if size % 2:
                    stream.seek(1, os.SEEK_CUR)
            elif chunk_id == b"data":
                if fmt is None:
                    raise _WavError("data chunk comes before the fmt chunk")
                tag, channels, rate, byte_rate, bits = fmt
                if byte_rate <= 0 or channels <= 0 or rate <= 0:
                    raise _WavError("fmt chunk has a zero rate or channel count")
                return _WavInfo(tag, channels, rate, bits, byte_rate, size)
            else:
                stream.seek(size + (size % 2), os.SEEK_CUR)
    raise _WavError("no fmt and data chunks")


def _write_scaled_pcm16(source: Path, target: Path, gain: float) -> None:
    """Write `source` (16-bit PCM) to `target` with every sample multiplied by `gain` (0..1)."""
    with wave.open(str(source), "rb") as reader:
        params = reader.getparams()
        frames = reader.readframes(reader.getnframes())
    samples = array.array("h")
    usable = len(frames) - (len(frames) % _PCM_16_BYTES)
    samples.frombytes(frames[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    scaled = array.array("h", [int(sample * gain) for sample in samples])
    if sys.byteorder != "little":
        scaled.byteswap()
    temporary = target.with_name(target.name + ".tmp")
    with wave.open(str(temporary), "wb") as writer:
        writer.setparams(params)
        writer.writeframes(scaled.tobytes())
    os.replace(temporary, target)


class _WinsoundHandle:
    """A sound started by WinsoundPlayer. poll() is None until its length has elapsed."""

    def __init__(self, owner: Optional[WinsoundPlayer], seconds: float) -> None:
        self._owner = owner
        self._code: Optional[int] = None if owner is not None else 1
        self._ends_at = time.monotonic() + seconds

    @classmethod
    def failed(cls) -> _WinsoundHandle:
        return cls(None, 0.0)

    def poll(self) -> Optional[int]:
        if self._code is None and time.monotonic() >= self._ends_at:
            self._code = 0
        return self._code

    def terminate(self) -> None:
        if self._code is not None:
            return
        if self._owner is not None:
            self._owner._release(self)      # pyright: ignore[reportPrivateUsage]
        self._code = 0

    def _mark_stopped(self) -> None:
        if self._code is None:
            self._code = 0


class WinsoundPlayer:
    """SoundPlayer over winsound. Thread-safe; one voice per process (winsound's own limit).

    `sounds_dir` is where play_named looks and where the volume cache folder is created.
    """

    def __init__(self, sounds_dir: Path) -> None:
        self._sounds_dir = sounds_dir
        self._lock = threading.Lock()
        self._current: Optional[_WinsoundHandle] = None
        self._logged: set[str] = set()

    @property
    def supported_suffixes(self) -> tuple[str, ...]:
        return (".wav",)

    @property
    def honours_volume(self) -> bool:
        return True

    @property
    def cache_dir(self) -> Path:
        return self._sounds_dir / VOLUME_CACHE_DIR

    def play_file(self, path: Path, volume: float = 1.0) -> SoundHandle:
        volume = min(1.0, max(0.0, volume))
        if path.suffix.lower() not in self.supported_suffixes:
            self._log_once(f"can't play {path}: only WAV files are supported on Windows")
            return _WinsoundHandle.failed()
        try:
            info = _read_wav_info(path)
        except FileNotFoundError:
            self._log_once(f"can't play {path}: the file does not exist")
            return _WinsoundHandle.failed()
        except OSError as exc:
            self._log_once(f"can't play {path}: cannot read it ({exc.strerror or exc})")
            return _WinsoundHandle.failed()
        except (_WavError, struct.error) as exc:
            self._log_once(f"can't play {path}: not a readable WAV file ({exc})")
            return _WinsoundHandle.failed()
        to_play = self._volume_copy(path, info, volume)
        return self._start(to_play, info.seconds)

    def play_named(self, name: str, volume: float = 1.0) -> SoundHandle:
        for suffix in self.supported_suffixes:
            candidate = self._sounds_dir / f"{name}{suffix}"
            if candidate.is_file():
                return self.play_file(candidate, volume)
        self._log_once(f"no sound named {name!r} in {self._sounds_dir}")
        return _WinsoundHandle.failed()

    def stop(self) -> None:
        with self._lock:
            if self._current is None:
                return
            self._purge()
            self._current._mark_stopped()     # pyright: ignore[reportPrivateUsage]
            self._current = None

    # ------------------------------------------------------------ internals

    def _start(self, path: Path, seconds: float) -> SoundHandle:
        import winsound

        with self._lock:
            if self._current is not None:
                # No purge here: an async PlaySound replaces the current sound at once, whereas a
                # purge waits for the audio thread (measured 5-80 ms) and would break the 50 ms promise.
                self._current._mark_stopped()     # pyright: ignore[reportPrivateUsage]
                self._current = None
            flags = winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT
            try:
                winsound.PlaySound(str(path), flags)
            except RuntimeError as exc:
                self._log_once(f"can't play {path}: Windows refused it ({exc}); is an audio device enabled?")
                return _WinsoundHandle.failed()
            handle = _WinsoundHandle(self, seconds)
            self._current = handle
            return handle

    def _release(self, handle: _WinsoundHandle) -> None:
        with self._lock:
            if self._current is handle:
                self._purge()
                self._current = None

    def _purge(self) -> None:
        import winsound

        try:
            winsound.PlaySound(None, winsound.SND_PURGE)
        except RuntimeError as exc:
            self._log_once(f"can't stop the current sound: {exc}")

    def _volume_copy(self, path: Path, info: _WavInfo, volume: float) -> Path:
        """The file to play for `volume`: the original, or a cached scaled copy."""
        if volume >= _FULL_VOLUME_FROM:
            return path
        if not info.is_pcm16:
            self._log_once(
                f"{path} is not 16-bit PCM (format {info.format_tag}, {info.bits_per_sample}-bit): "
                "it plays at full volume"
            )
            return path
        steps = round(volume / _VOLUME_STEP)
        try:
            mtime_ns = path.stat().st_mtime_ns
            key = hashlib.sha1(str(path.resolve()).lower().encode("utf-8")).hexdigest()[:16]
            cached = self.cache_dir / f"{key}-{mtime_ns}-v{steps:02d}.wav"
            if cached.is_file():
                return cached
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self._drop_stale(key, mtime_ns)
            _write_scaled_pcm16(path, cached, steps * _VOLUME_STEP)
            return cached
        except (OSError, wave.Error, EOFError) as exc:
            self._log_once(f"can't make a quieter copy of {path} ({exc}): it plays at full volume")
            return path

    def _drop_stale(self, key: str, mtime_ns: int) -> None:
        """Remove cached copies of the same source made before it last changed."""
        for old in self.cache_dir.glob(f"{key}-*.wav"):
            if not old.name.startswith(f"{key}-{mtime_ns}-"):
                try:
                    old.unlink()
                except OSError as exc:
                    log.debug("could not remove stale volume copy %s: %s", old, exc)

    def _log_once(self, message: str) -> None:
        if message not in self._logged:
            self._logged.add(message)
            log.warning("%s", message)
