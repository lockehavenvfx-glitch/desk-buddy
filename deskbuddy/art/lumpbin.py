"""The LUMP v3 art blob: build, parse, validate. Mirrors firmware/src/main.cpp parseAnim().

Owned by the main session: this is the oracle the baker is tested against. Layout
(little-endian), from upstream tools/export_frames.py:

    "LUMP"  u16 version=3  u16 nFrames  u8 nMoods  u8 fps
    per mood:      u8 base mood index, u8 nameLen, name
    u8 nSeqs
    per sequence:  u8 kind, u8 from, u8 to, u8 nameLen, name, u16 length, u16 frame index per tick
    u32 offset[nFrames]      from the start of frame data
    frame data:    runs of [u8 count 1..255][u16 rgb565 big-endian] until pixel_count pixels

Pixel counts are always passed in (from DisplayConfig.pixel_count); nothing here knows the
panel size.
"""
from __future__ import annotations

import struct
from typing import Sequence

from deskbuddy.config import FIRMWARE_MAX_MOODS, FIRMWARE_MAX_SEQUENCES
from deskbuddy.contracts import BlobInfo, SequenceInfo, SequenceKind
from deskbuddy.errors import ArtFormatError

__all__ = [
    "MAGIC",
    "VERSION",
    "MAX_RUN",
    "rgb565",
    "rgb565_to_rgb",
    "encode_frame",
    "decode_frame",
    "build_blob",
    "parse_blob",
    "blob_length",
    "frame_offsets",
    "tint_would_recolour",
]

MAGIC = b"LUMP"
VERSION = 3
MAX_RUN = 255                 # u8 run length
_MAX_FRAMES = 0xFFFF          # u16 frame count and u16 frame indices
_MAX_NAME = 255               # u8 name length
_MAX_SEQUENCE_LENGTH = 0xFFFF


def rgb565(red: int, green: int, blue: int) -> int:
    """8-bit RGB to the 16-bit value the blob stores (same rounding as upstream: truncation)."""
    return ((red >> 3) << 11) | ((green >> 2) << 5) | (blue >> 3)


def rgb565_to_rgb(value: int) -> tuple[int, int, int]:
    """The 8-bit colour the firmware reconstructs from a stored value (low bits zero)."""
    return ((value >> 11) << 3, ((value >> 5) & 0x3F) << 2, (value & 0x1F) << 3)


def encode_frame(pixels: Sequence[int]) -> bytes:
    """Run-length encode rgb565 values, row-major. Runs are split at MAX_RUN."""
    out = bytearray()
    index = 0
    total = len(pixels)
    while index < total:
        value = pixels[index]
        end = index + 1
        while end < total and pixels[end] == value and end - index < MAX_RUN:
            end += 1
        out.append(end - index)
        out += struct.pack(">H", value)
        index = end
    return bytes(out)


def decode_frame(data: bytes, start: int, pixel_count: int) -> tuple[list[int], int]:
    """Decode one frame beginning at `start`. Returns (rgb565 pixels, bytes consumed).

    Stricter than the firmware: a zero-length run, a run that overshoots, or data that ends
    early is an ArtFormatError. (The firmware would hang on a zero run and clamp an overshoot.)
    """
    pixels: list[int] = []
    position = start
    while len(pixels) < pixel_count:
        if position + 3 > len(data):
            raise ArtFormatError(
                f"frame data ends after {len(pixels)} of {pixel_count} pixels (frame starts at byte {start})"
            )
        count = data[position]
        if count == 0:
            raise ArtFormatError(f"zero-length run at byte {position}; the firmware would never finish this frame")
        if len(pixels) + count > pixel_count:
            raise ArtFormatError(
                f"run at byte {position} overshoots the frame: {len(pixels) + count} pixels, panel has {pixel_count}"
            )
        value = (data[position + 1] << 8) | data[position + 2]
        pixels.extend([value] * count)
        position += 3
    return pixels, position - start


def _name_bytes(name: str, what: str) -> bytes:
    raw = name.encode("utf-8")
    if not raw or len(raw) > _MAX_NAME:
        raise ArtFormatError(f"{what} name {name!r} must be 1 to {_MAX_NAME} bytes")
    return bytes([len(raw)]) + raw


def build_blob(
    fps: int,
    moods: Sequence[tuple[str, int]],
    sequences: Sequence[SequenceInfo],
    frames: Sequence[bytes],
) -> bytes:
    """Assemble a blob. `moods` is (name, base index) in index order; `frames` are already
    encoded with encode_frame. Structure is checked here; pixel counts are checked by parse_blob."""
    names = [name for name, _ in moods]
    if not 1 <= fps <= 255:
        raise ArtFormatError(f"fps {fps} does not fit the blob header (1 to 255)")
    if not 1 <= len(moods) <= FIRMWARE_MAX_MOODS:
        raise ArtFormatError(f"{len(moods)} moods; the firmware holds 1 to {FIRMWARE_MAX_MOODS}")
    if len(set(names)) != len(names):
        raise ArtFormatError("mood names must be unique")
    if len(sequences) > FIRMWARE_MAX_SEQUENCES:
        raise ArtFormatError(f"{len(sequences)} sequences; the firmware holds {FIRMWARE_MAX_SEQUENCES}")
    if not 1 <= len(frames) <= _MAX_FRAMES:
        raise ArtFormatError(f"{len(frames)} unique frames; the format holds 1 to {_MAX_FRAMES}")

    out = bytearray(MAGIC)
    out += struct.pack("<HHBB", VERSION, len(frames), len(moods), fps)
    for name, base in moods:
        if not 0 <= base < len(moods):
            raise ArtFormatError(f"mood {name!r} has base index {base}, outside 0..{len(moods) - 1}")
        out.append(base)
        out += _name_bytes(name, "mood")
    out.append(len(sequences))
    for sequence in sequences:
        if sequence.from_mood not in names or sequence.to_mood not in names:
            raise ArtFormatError(f"sequence {sequence.name!r} refers to a mood that is not in the blob")
        length = len(sequence.frame_indices)
        if not 1 <= length <= _MAX_SEQUENCE_LENGTH:
            raise ArtFormatError(f"sequence {sequence.name!r} has {length} ticks; must be 1 to {_MAX_SEQUENCE_LENGTH}")
        for frame_index in sequence.frame_indices:
            if not 0 <= frame_index < len(frames):
                raise ArtFormatError(f"sequence {sequence.name!r} uses frame {frame_index}, but there are {len(frames)}")
        out += struct.pack("<BBB", sequence.kind.value, names.index(sequence.from_mood), names.index(sequence.to_mood))
        out += _name_bytes(sequence.name, "sequence")
        out += struct.pack("<H", length)
        out += struct.pack(f"<{length}H", *sequence.frame_indices)
    offset = 0
    for frame in frames:
        out += struct.pack("<I", offset)
        offset += len(frame)
    for frame in frames:
        out += frame
    return bytes(out)


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.position = 0

    def take(self, count: int, what: str) -> bytes:
        if self.position + count > len(self.data):
            raise ArtFormatError(f"blob ends inside {what} (at byte {self.position} of {len(self.data)})")
        chunk = self.data[self.position:self.position + count]
        self.position += count
        return chunk

    def u8(self, what: str) -> int:
        return self.take(1, what)[0]

    def u16(self, what: str) -> int:
        return int(struct.unpack("<H", self.take(2, what))[0])

    def name(self, what: str) -> str:
        length = self.u8(what)
        return self.take(length, what).decode("utf-8", errors="replace")


def _parse_header(data: bytes) -> tuple[int, tuple[str, ...], tuple[int, ...], tuple[SequenceInfo, ...], int, int]:
    """Everything before the frame data. Returns (fps, moods, bases, sequences, frame_count, offsets_start)."""
    reader = _Reader(data)
    if reader.take(4, "the magic") != MAGIC:
        raise ArtFormatError("not an art blob: it does not start with LUMP")
    version = reader.u16("the header")
    if version != VERSION:
        raise ArtFormatError(f"blob version {version}; the firmware only reads version {VERSION}")
    frame_count = reader.u16("the header")
    mood_count = reader.u8("the header")
    fps = reader.u8("the header")
    if fps == 0:
        raise ArtFormatError("fps is 0")
    if not 1 <= mood_count <= FIRMWARE_MAX_MOODS:
        raise ArtFormatError(f"{mood_count} moods; the firmware holds 1 to {FIRMWARE_MAX_MOODS}")
    moods: list[str] = []
    bases: list[int] = []
    for _ in range(mood_count):
        base = reader.u8("the mood table")
        if base >= mood_count:
            raise ArtFormatError(f"mood base index {base} is outside 0..{mood_count - 1}")
        bases.append(base)
        moods.append(reader.name("the mood table"))
    if len(set(moods)) != len(moods):
        raise ArtFormatError("mood names are not unique")
    sequence_count = reader.u8("the sequence table")
    if sequence_count > FIRMWARE_MAX_SEQUENCES:
        raise ArtFormatError(f"{sequence_count} sequences; the firmware holds {FIRMWARE_MAX_SEQUENCES}")
    sequences: list[SequenceInfo] = []
    for _ in range(sequence_count):
        kind_value = reader.u8("a sequence")
        from_index = reader.u8("a sequence")
        to_index = reader.u8("a sequence")
        name = reader.name("a sequence name")
        if kind_value not in (0, 1, 2):
            raise ArtFormatError(f"sequence {name!r} has unknown kind {kind_value}")
        if from_index >= mood_count or to_index >= mood_count:
            raise ArtFormatError(f"sequence {name!r} refers to mood index outside 0..{mood_count - 1}")
        length = reader.u16("a sequence")
        if length == 0:
            raise ArtFormatError(f"sequence {name!r} is empty")
        indices = struct.unpack(f"<{length}H", reader.take(length * 2, f"sequence {name!r}"))
        for frame_index in indices:
            if frame_index >= frame_count:
                raise ArtFormatError(f"sequence {name!r} uses frame {frame_index}, but there are {frame_count}")
        sequences.append(
            SequenceInfo(
                kind=SequenceKind(kind_value),
                from_mood=moods[from_index],
                to_mood=moods[to_index],
                name=name,
                frame_indices=tuple(int(i) for i in indices),
            )
        )
    for mood in moods:
        loops = [s for s in sequences if s.kind is SequenceKind.LOOP and s.from_mood == mood]
        if not loops:
            raise ArtFormatError(f"mood {mood!r} has no loop; the firmware refuses such a blob")
    return fps, tuple(moods), tuple(bases), tuple(sequences), frame_count, reader.position


def frame_offsets(data: bytes) -> tuple[int, ...]:
    """Absolute byte position of each frame's data in a blob (for the preview decoder)."""
    _, _, _, _, frame_count, offsets_start = _parse_header(data)
    table_end = offsets_start + frame_count * 4
    if table_end > len(data):
        raise ArtFormatError("blob ends inside the frame offset table")
    relative = struct.unpack(f"<{frame_count}I", data[offsets_start:table_end])
    return tuple(table_end + int(offset) for offset in relative)


def blob_length(data: bytes, pixel_count: int) -> int:
    """Number of bytes the LUMP blob at the start of `data` occupies; more may follow it.

    The art partition can hold a second section after the blob (the herd sprites, see
    deskbuddy.art.herdbin). The format has no length field, so the end is found the way the
    firmware finds it: where the last frame's runs stop.
    """
    starts = frame_offsets(data)
    if not starts:
        raise ArtFormatError("blob has no frames")
    _, used = decode_frame(data, max(starts), pixel_count)
    return max(starts) + used


def parse_blob(data: bytes, pixel_count: int) -> BlobInfo:
    """Parse and fully validate a blob for a panel of `pixel_count` pixels.

    Checks everything the firmware checks, and also that every frame decodes to exactly
    `pixel_count` pixels, frames are stored back to back in order, and nothing trails them.
    """
    fps, moods, bases, sequences, frame_count, _ = _parse_header(data)
    if frame_count == 0:
        raise ArtFormatError("blob has no frames")
    starts = frame_offsets(data)
    sizes: list[int] = []
    expected = starts[0]
    for index, start in enumerate(starts):
        if start != expected:
            raise ArtFormatError(f"frame {index} starts at byte {start}, expected {expected} (frames must be contiguous)")
        _, used = decode_frame(data, start, pixel_count)
        sizes.append(used)
        expected = start + used
    if expected != len(data):
        raise ArtFormatError(f"{len(data) - expected} unexpected bytes after the last frame")
    return BlobInfo(
        version=VERSION,
        fps=fps,
        moods=moods,
        mood_bases=bases,
        sequences=sequences,
        frame_count=frame_count,
        frame_sizes=tuple(sizes),
        total_bytes=len(data),
    )


def tint_would_recolour(value: int) -> bool:
    """Would the firmware's body tint (recolor() in main.cpp) change this stored rgb565 value?

    The firmware treats a pixel as "body" when it looks like a mix of magenta and cream:
    red clearly above green, and blue high. Art that is not drawn in upstream's magenta
    convention must either avoid such colours or be flashed with the tint off.
    """
    red, green, blue = rgb565_to_rgb(value)
    if red < 8 and green < 8 and blue < 8:        # not-display: firmware's "black" test
        return False
    beta = green / 241.0                          # not-display: cream's green channel in firmware
    alpha = red / 255.0 - beta
    if alpha <= 0.02:
        return False
    return not blue < alpha * 255 + beta * 220 - 48    # not-display: firmware recolor() constants
