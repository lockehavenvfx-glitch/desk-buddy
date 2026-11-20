"""The HERD v1 sprite section: build, parse, validate, and join to / split from a LUMP blob.

Owned by the main session: this is the oracle the herd baker and the firmware are written
against. The herd section sits in the art partition directly after the LUMP v3 blob, padded
with 0xFF to a 4-byte boundary. Upstream firmware ignores it; the port's firmware finds it by
walking to the end of the LUMP blob.

Layout (little-endian):

    "HERD"  u16 version=1  u8 fps  u8 minDeer  u8 nLayers  u8 nSlots  u8 nStates  u8 0
            u16 nFrames  u16 key
    per layer:  u8 cellW, u8 cellH                  cell size in panel pixels, back to front
    per slot:   u8 layer, i16 x, i16 y              cell top-left on the panel (may be off-panel)
    per state:  u8 nameLen, name                    in HERD_STATES order
    per layer, per state:  u16 length, u16 frame index per tick
    u32 offset[nFrames]                             from the start of frame data
    frame data: u8 x, u8 y, u8 w, u8 h              bounding box inside the cell (w*h may be 0)
                runs of [u8 count 1..255][u16 rgb565 big-endian] covering exactly w*h pixels,
                row-major; a run whose colour equals `key` is transparent.

A deer in slot s showing state t at tick k draws frame seq[layer(s)][t][k % length] with its
box at (slot.x + frame.x, slot.y + frame.y), clipped to the panel. Slots are drawn in order of
layer, then slot index.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Optional, Sequence

from deskbuddy.art.lumpbin import MAX_RUN, blob_length
from deskbuddy.errors import ArtFormatError

__all__ = [
    "HERD_MAGIC",
    "HERD_VERSION",
    "HERD_MAX_LAYERS",
    "HERD_MAX_SLOTS",
    "HERD_MAX_STATES",
    "HerdFrame",
    "HerdBlobInfo",
    "encode_sprite",
    "decode_sprite",
    "build_herd",
    "parse_herd",
    "join_art",
    "split_art",
]

HERD_MAGIC = b"HERD"
HERD_VERSION = 1
HERD_MAX_LAYERS = 4       # firmware array sizes
HERD_MAX_SLOTS = 12
HERD_MAX_STATES = 8
_MAX_CELL = 255           # u8 cell and box sizes
_PAD = 0xFF               # erased-flash value, used to align the section


@dataclass(frozen=True)
class HerdFrame:
    """One decoded sprite: its box inside the cell and w*h rgb565 values (key = transparent)."""

    x: int
    y: int
    width: int
    height: int
    pixels: tuple[int, ...]


@dataclass(frozen=True)
class HerdBlobInfo:
    version: int
    fps: int
    min_deer: int
    key: int
    cells: tuple[tuple[int, int], ...]                 # per layer (w, h)
    slots: tuple[tuple[int, int, int], ...]            # per slot (layer, x, y)
    states: tuple[str, ...]
    sequences: tuple[tuple[tuple[int, ...], ...], ...]  # [layer][state] -> frame index per tick
    frame_count: int
    frame_sizes: tuple[int, ...]                       # encoded bytes per frame, header included
    total_bytes: int

    def sequence(self, layer: int, state: str) -> tuple[int, ...]:
        return self.sequences[layer][self.states.index(state)]


def encode_sprite(x: int, y: int, width: int, height: int, pixels: Sequence[int]) -> bytes:
    """Encode one sprite frame. `pixels` is width*height rgb565 values, row-major."""
    if len(pixels) != width * height:
        raise ArtFormatError(f"sprite has {len(pixels)} pixels for a {width}x{height} box")
    for value, what in ((x, "x"), (y, "y"), (width, "width"), (height, "height")):
        if not 0 <= value <= _MAX_CELL:
            raise ArtFormatError(f"sprite {what} {value} does not fit in one byte")
    out = bytearray((x, y, width, height))
    index, total = 0, len(pixels)
    while index < total:
        value = pixels[index]
        end = index + 1
        while end < total and pixels[end] == value and end - index < MAX_RUN:
            end += 1
        out.append(end - index)
        out += struct.pack(">H", value)
        index = end
    return bytes(out)


def decode_sprite(data: bytes, start: int) -> tuple[HerdFrame, int]:
    """Decode the sprite at `start`. Returns (frame, bytes consumed). Strict like decode_frame."""
    if start + 4 > len(data):
        raise ArtFormatError(f"herd data ends inside a sprite header at byte {start}")
    x, y, width, height = data[start:start + 4]
    wanted = width * height
    pixels: list[int] = []
    position = start + 4
    while len(pixels) < wanted:
        if position + 3 > len(data):
            raise ArtFormatError(f"herd sprite at byte {start} ends after {len(pixels)} of {wanted} pixels")
        count = data[position]
        if count == 0:
            raise ArtFormatError(f"zero-length run at byte {position} in a herd sprite")
        if len(pixels) + count > wanted:
            raise ArtFormatError(f"run at byte {position} overshoots its {width}x{height} sprite")
        pixels.extend([(data[position + 1] << 8) | data[position + 2]] * count)
        position += 3
    return HerdFrame(x, y, width, height, tuple(pixels)), position - start


def build_herd(
    fps: int,
    min_deer: int,
    key: int,
    cells: Sequence[tuple[int, int]],
    slots: Sequence[tuple[int, int, int]],
    states: Sequence[str],
    sequences: Sequence[Sequence[Sequence[int]]],
    frames: Sequence[bytes],
) -> bytes:
    """Assemble a herd section. `sequences[layer][state]` lists frame indices per tick;
    `frames` are already encoded with encode_sprite."""
    if not 1 <= fps <= 255:
        raise ArtFormatError(f"fps {fps} does not fit the herd header (1 to 255)")
    if not 1 <= len(cells) <= HERD_MAX_LAYERS:
        raise ArtFormatError(f"{len(cells)} layers; the firmware holds 1 to {HERD_MAX_LAYERS}")
    if not 1 <= len(slots) <= HERD_MAX_SLOTS:
        raise ArtFormatError(f"{len(slots)} slots; the firmware holds 1 to {HERD_MAX_SLOTS}")
    if not 1 <= len(states) <= HERD_MAX_STATES or len(set(states)) != len(states):
        raise ArtFormatError(f"herd needs 1 to {HERD_MAX_STATES} distinct state names")
    if not 1 <= min_deer <= len(slots):
        raise ArtFormatError(f"min_deer {min_deer} must be between 1 and the slot count {len(slots)}")
    if not 1 <= len(frames) <= 0xFFFF:
        raise ArtFormatError(f"{len(frames)} herd frames; the format holds 1 to 65535")
    if len(sequences) != len(cells) or any(len(per_layer) != len(states) for per_layer in sequences):
        raise ArtFormatError("herd needs one sequence per layer per state")
    out = bytearray(HERD_MAGIC)
    out += struct.pack("<HBBBBBBHH", HERD_VERSION, fps, min_deer, len(cells), len(slots), len(states), 0,
                       len(frames), key)
    for width, height in cells:
        if not 1 <= width <= _MAX_CELL or not 1 <= height <= _MAX_CELL:
            raise ArtFormatError(f"cell {width}x{height} must be 1..{_MAX_CELL} pixels each way")
        out += bytes((width, height))
    for layer, x, y in slots:
        if not 0 <= layer < len(cells):
            raise ArtFormatError(f"slot refers to layer {layer}, but there are {len(cells)}")
        out += struct.pack("<Bhh", layer, x, y)
    for name in states:
        raw = name.encode("utf-8")
        if not 1 <= len(raw) <= 255:
            raise ArtFormatError(f"state name {name!r} must be 1 to 255 bytes")
        out += bytes([len(raw)]) + raw
    for per_layer in sequences:
        for indices in per_layer:
            if not 1 <= len(indices) <= 0xFFFF:
                raise ArtFormatError(f"a herd sequence has {len(indices)} ticks; must be 1 to 65535")
            if any(not 0 <= index < len(frames) for index in indices):
                raise ArtFormatError("a herd sequence uses a frame index that does not exist")
            out += struct.pack("<H", len(indices)) + struct.pack(f"<{len(indices)}H", *indices)
    offset = 0
    for frame in frames:
        out += struct.pack("<I", offset)
        offset += len(frame)
    for frame in frames:
        out += frame
    return bytes(out)


def parse_herd(data: bytes) -> HerdBlobInfo:
    """Parse and fully validate a herd section (exactly the section, nothing before or after)."""
    def take(position: int, count: int, what: str) -> bytes:
        if position + count > len(data):
            raise ArtFormatError(f"herd section ends inside {what} (at byte {position} of {len(data)})")
        return data[position:position + count]

    if take(0, 4, "the magic") != HERD_MAGIC:
        raise ArtFormatError("not a herd section: it does not start with HERD")
    version, fps, min_deer, layer_count, slot_count, state_count, _, frame_count, key = struct.unpack(
        "<HBBBBBBHH", take(4, 12, "the header"))
    if version != HERD_VERSION:
        raise ArtFormatError(f"herd version {version}; the firmware reads version {HERD_VERSION}")
    if fps == 0 or frame_count == 0:
        raise ArtFormatError("herd fps and frame count must not be 0")
    if not 1 <= layer_count <= HERD_MAX_LAYERS or not 1 <= slot_count <= HERD_MAX_SLOTS \
            or not 1 <= state_count <= HERD_MAX_STATES:
        raise ArtFormatError(f"herd has {layer_count} layers, {slot_count} slots, {state_count} states; "
                             f"limits are {HERD_MAX_LAYERS}, {HERD_MAX_SLOTS}, {HERD_MAX_STATES}")
    if not 1 <= min_deer <= slot_count:
        raise ArtFormatError(f"herd min_deer {min_deer} is outside 1..{slot_count}")
    position = 16
    cells: list[tuple[int, int]] = []
    for _ in range(layer_count):
        width, height = take(position, 2, "the layer table")
        if width == 0 or height == 0:
            raise ArtFormatError("a herd layer has an empty cell")
        cells.append((width, height))
        position += 2
    slots: list[tuple[int, int, int]] = []
    for _ in range(slot_count):
        layer, x, y = struct.unpack("<Bhh", take(position, 5, "the slot table"))
        if layer >= layer_count:
            raise ArtFormatError(f"a herd slot refers to layer {layer}, but there are {layer_count}")
        slots.append((layer, x, y))
        position += 5
    states: list[str] = []
    for _ in range(state_count):
        length = take(position, 1, "the state table")[0]
        states.append(take(position + 1, length, "a state name").decode("utf-8", errors="replace"))
        position += 1 + length
    if len(set(states)) != len(states):
        raise ArtFormatError("herd state names are not unique")
    sequences: list[tuple[tuple[int, ...], ...]] = []
    for _ in range(layer_count):
        per_layer: list[tuple[int, ...]] = []
        for _ in range(state_count):
            length = int(struct.unpack("<H", take(position, 2, "a herd sequence"))[0])
            if length == 0:
                raise ArtFormatError("a herd sequence is empty")
            indices = struct.unpack(f"<{length}H", take(position + 2, length * 2, "a herd sequence"))
            if any(index >= frame_count for index in indices):
                raise ArtFormatError(f"a herd sequence uses a frame index beyond {frame_count - 1}")
            per_layer.append(tuple(int(index) for index in indices))
            position += 2 + length * 2
        sequences.append(tuple(per_layer))
    offsets = struct.unpack(f"<{frame_count}I", take(position, frame_count * 4, "the frame offset table"))
    data_start = position + frame_count * 4
    owner = {index: layer for layer, per_layer in enumerate(sequences) for seq in per_layer for index in seq}
    sizes: list[int] = []
    expected = data_start
    for index, offset in enumerate(offsets):
        if data_start + offset != expected:
            raise ArtFormatError(f"herd frame {index} is not stored directly after frame {index - 1}")
        frame, used = decode_sprite(data, expected)
        if index in owner:
            cell_w, cell_h = cells[owner[index]]
            if frame.x + frame.width > cell_w or frame.y + frame.height > cell_h:
                raise ArtFormatError(f"herd frame {index} sticks out of its {cell_w}x{cell_h} cell")
        sizes.append(used)
        expected += used
    if expected != len(data):
        raise ArtFormatError(f"{len(data) - expected} unexpected bytes after the last herd frame")
    return HerdBlobInfo(
        version=version, fps=fps, min_deer=min_deer, key=key, cells=tuple(cells), slots=tuple(slots),
        states=tuple(states), sequences=tuple(sequences), frame_count=frame_count,
        frame_sizes=tuple(sizes), total_bytes=len(data),
    )


def join_art(lump: bytes, herd: Optional[bytes]) -> bytes:
    """The art partition image: the LUMP blob, then (if given) padding to 4 bytes and the herd."""
    if herd is None:
        return lump
    padding = (-len(lump)) % 4
    return lump + bytes([_PAD]) * padding + herd


def split_art(data: bytes, pixel_count: int) -> tuple[bytes, Optional[bytes]]:
    """Undo join_art: (LUMP blob, herd section or None). Anything else after the blob is an error."""
    end = blob_length(data, pixel_count)
    if end == len(data):
        return data, None
    start = end + (-end) % 4
    if data[end:start].strip(bytes([_PAD])) or data[start:start + 4] != HERD_MAGIC:
        raise ArtFormatError(f"{len(data) - end} unexpected bytes after the art blob (not a herd section)")
    return data[:end], data[start:]
