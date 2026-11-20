"""The herd in firmware/src/main.cpp (work package K), checked off-target.

The firmware cannot run here, so this file holds a line-by-line Python mirror of the C++ that
finds, parses and draws the HERD section (lumpEnd, parseHerd, herdSprite/herdDraw in main.cpp),
and checks the mirror against the oracle in deskbuddy.art.herdbin. If the C++ and this mirror
drift apart the mirror is wrong too, so keep them in step. The rest are static checks on
main.cpp: reply strings, limits and the `g` handler match the contract.
"""
from __future__ import annotations

import random
import re
import struct
import unittest
from typing import Optional, Sequence

from deskbuddy.art.herdbin import (
    HERD_MAX_LAYERS,
    HERD_MAX_SLOTS,
    HERD_MAX_STATES,
    build_herd,
    decode_sprite,
    encode_sprite,
    join_art,
    parse_herd,
    split_art,
)
from deskbuddy.art.lumpbin import blob_length, build_blob, encode_frame
from deskbuddy.config import HERD_STATES, repo_root
from deskbuddy.contracts import SequenceInfo, SequenceKind
from deskbuddy.fakes import FakeBoard
from tests.contracts.support import UPSTREAM_BLOB, real_config

FIRMWARE_MAIN = repo_root() / "firmware" / "src" / "main.cpp"
ERASED = 0xFF
KEY = 0x0020


# ---------- mirror of main.cpp ----------

def _u16(data: bytes, at: int) -> int:
    return int(struct.unpack_from("<H", data, at)[0])


def _u32(data: bytes, at: int) -> int:
    return int(struct.unpack_from("<I", data, at)[0])


def lump_frames(part: bytes) -> tuple[int, list[int]]:
    """What parseAnim leaves behind: (A.data position, frame offsets). Assumes a valid blob."""
    position = 6
    frame_count = _u16(part, position)
    mood_count = part[position + 2]
    position += 4
    for _ in range(mood_count):
        position += 2 + part[position + 1]
    sequence_count = part[position]
    position += 1
    for _ in range(sequence_count):
        position += 3
        position += 1 + part[position]
        position += 2 + 2 * _u16(part, position)
    offsets = [_u32(part, position + 4 * index) for index in range(frame_count)]
    return position + 4 * frame_count, offsets


def lump_end(part: bytes, pixel_count: int) -> int:
    """lumpEnd(): largest frame offset, then walk its runs to pixel_count. 0 = can't tell."""
    data_start, offsets = lump_frames(part)
    position = data_start + max(offsets)
    covered = 0
    while covered < pixel_count:
        if len(part) - position < 3 or part[position] == 0 or covered + part[position] > pixel_count:
            return 0
        covered += part[position]
        position += 3
    return position


def herd_start(part: bytes, pixel_count: int) -> Optional[int]:
    """The section-locating half of parseHerd(): align up to 4, padding all 0xFF, room for a header."""
    end = lump_end(part, pixel_count)
    if not end or end > len(part):
        return None
    start = (end + 3) & ~3
    if start > len(part) or len(part) - start < 16:
        return None
    if any(byte != ERASED for byte in part[end:start]):
        return None
    return start


def parse_section(part: bytes, start: int) -> Optional[dict[str, object]]:
    """The rest of parseHerd(), with its checks in the same order. None = no herd.

    Every read uses indexing or unpack_from, which raise on a read past the partition, so a
    missing bounds check shows up as an exception instead of silently reading zeros.
    """
    end = len(part)
    position = start

    def room(count: int) -> bool:
        return end - position >= count

    if part[position:position + 4] != b"HERD" or _u16(part, position + 4) != 1:
        return None
    fps, min_deer, layers, slots, states = part[position + 6:position + 11]
    frames = _u16(part, position + 12)
    key = _u16(part, position + 14)
    position += 16
    if not fps or not frames or not 1 <= layers <= HERD_MAX_LAYERS or not 1 <= slots <= HERD_MAX_SLOTS \
            or not 1 <= states <= HERD_MAX_STATES or not 1 <= min_deer <= slots:
        return None
    if not room(layers * 2):
        return None
    for _ in range(layers):
        if not part[position] or not part[position + 1]:
            return None
        position += 2
    if not room(slots * 5):
        return None
    slot_table: list[tuple[int, int, int]] = []
    for _ in range(slots):
        layer = part[position]
        x, y = struct.unpack_from("<hh", part, position + 1)
        if layer >= layers:
            return None
        slot_table.append((layer, x, y))
        position += 5
    names: list[bytes] = []
    for _ in range(states):
        if not room(1) or not room(1 + part[position]):
            return None
        length = part[position]
        name = bytes(part[position + 1 + index] for index in range(length))
        if name in names:
            return None
        names.append(name)
        position += 1 + length
    sequences: list[list[list[int]]] = []
    for _ in range(layers):
        per_layer: list[list[int]] = []
        for _ in range(states):
            if not room(2):
                return None
            length = _u16(part, position)
            position += 2
            if not length or not room(length * 2):
                return None
            indices = [_u16(part, position + 2 * k) for k in range(length)]
            if any(index >= frames for index in indices):
                return None
            per_layer.append(indices)
            position += 2 * length
        sequences.append(per_layer)
    if not room(frames * 4):
        return None
    offsets_at = position
    data_at = position + frames * 4
    data_room = end - data_at
    for frame in range(frames):
        offset = _u32(part, offsets_at + 4 * frame)
        if offset > data_room or data_room - offset < 4:
            return None
        at = data_at + offset
        left = data_room - offset - 4
        wanted = part[at + 2] * part[at + 3]
        at += 4
        got = 0
        while got < wanted:
            if left < 3 or not part[at] or got + part[at] > wanted:
                return None
            got += part[at]
            at += 3
            left -= 3
    order = [slot for layer in range(layers) for slot in range(slots) if slot_table[slot][0] == layer]
    return {"fps": fps, "min_deer": min_deer, "layers": layers, "states": [n.decode(errors="replace") for n in names],
            "slots": slot_table, "sequences": sequences, "frames": frames, "key": key, "order": order,
            "offsets_at": offsets_at, "data_at": data_at}


def find_herd(part: bytes, pixel_count: int) -> Optional[dict[str, object]]:
    """The whole of parseHerd(): None = no herd."""
    start = herd_start(part, pixel_count)
    return None if start is None else parse_section(part, start)


def draw(part: bytes, herd: dict[str, object], shown: Sequence[int], width: int, height: int,
         background: int) -> list[int]:
    """herdDraw()/herdSprite(): background, then each slot's frame (-1 = empty) in draw order."""
    out = [background] * (width * height)
    slots: list[tuple[int, int, int]] = herd["slots"]  # type: ignore[assignment]
    order: list[int] = herd["order"]  # type: ignore[assignment]
    key: int = herd["key"]  # type: ignore[assignment]
    for slot in order:
        if shown[slot] < 0:
            continue
        at = int(herd["data_at"]) + _u32(part, int(herd["offsets_at"]) + 4 * shown[slot])  # type: ignore[call-overload]
        x0 = slots[slot][1] + part[at]
        y0 = slots[slot][2] + part[at + 1]
        w, h = part[at + 2], part[at + 3]
        at += 4
        if not w * h or x0 >= width or y0 >= height or x0 + w <= 0 or y0 + h <= 0:
            continue
        col = row = got = 0
        while got < w * h:
            count = part[at]
            value = (part[at + 1] << 8) | part[at + 2]
            at += 3
            got += count
            if value == key:
                col += count
                row += col // w
                col %= w
                continue
            for _ in range(count):
                x, y = x0 + col, y0 + row
                if 0 <= x < width and 0 <= y < height:
                    out[y * width + x] = value
                col += 1
                if col == w:
                    col = 0
                    row += 1
    return out


def frame_of(herd: dict[str, object], slot: int, state: int, age_ms: int) -> int:
    """herdFrameOf(): tick = age * fps / 1000, wrapped to the sequence."""
    slots: list[tuple[int, int, int]] = herd["slots"]  # type: ignore[assignment]
    sequence = herd["sequences"][slots[slot][0]][state]  # type: ignore[index]
    period = 1000 * len(sequence)
    return sequence[(age_ms % period) * int(herd["fps"]) // 1000 % len(sequence)]  # type: ignore[call-overload]


# ---------- fixtures ----------

def tiny_herd(slots: Sequence[tuple[int, int, int]] = ((1, -1, 5), (0, 10, 2))) -> bytes:
    """The contract test's tiny herd: two layers, the five states, three frames."""
    solid = encode_sprite(1, 0, 2, 2, [0xF800] * 4)
    holed = encode_sprite(0, 1, 3, 1, [KEY, 0x07E0, KEY])
    empty = encode_sprite(0, 0, 0, 0, [])
    back = [[0], [0, 1], [1], [0], [2]]
    front = [[1], [1, 0], [0], [1], [2]]
    return build_herd(12, 2, KEY, [(3, 2), (4, 3)], list(slots), HERD_STATES, [back, front],
                      [solid, holed, empty])


def tiny_lump(pixel_count: int, frame_count: int) -> bytes:
    """A valid LUMP blob for a panel of `pixel_count` pixels."""
    frames = [encode_frame([index * 3 + k for k in range(pixel_count)]) for index in range(frame_count)]
    loop = SequenceInfo(SequenceKind.LOOP, "idle", "idle", "idle", tuple(range(frame_count)))
    return build_blob(12, [("idle", 0)], [loop], frames)


def partition(art: bytes, size: int) -> bytes:
    """The mapped partition: the art, then erased flash."""
    return art + bytes([ERASED]) * (size - len(art))


# ---------- tests ----------

class LocatingTheSection(unittest.TestCase):
    def test_upstream_blob_alone_has_no_herd(self) -> None:
        pixels = real_config().display.pixel_count
        lump = UPSTREAM_BLOB.read_bytes()
        self.assertEqual(lump_end(lump, pixels), blob_length(lump, pixels))
        self.assertIsNone(find_herd(partition(lump, len(lump) + 4096), pixels), "erased flash is not a herd")
        self.assertIsNone(find_herd(lump, pixels), "blob filling the partition exactly")

    def test_upstream_blob_with_a_herd_agrees_with_split_art(self) -> None:
        pixels = real_config().display.pixel_count
        lump = UPSTREAM_BLOB.read_bytes()
        herd = tiny_herd()
        joined = join_art(lump, herd)
        oracle_lump, oracle_herd = split_art(joined, pixels)
        assert oracle_herd is not None
        start = herd_start(partition(joined, len(joined) + 64), pixels)
        self.assertEqual(start, len(oracle_lump) + (-len(oracle_lump)) % 4)
        self.assertEqual(joined[start:], oracle_herd)
        parsed = parse_section(partition(joined, len(joined) + 64), start or 0)
        self.assertIsNotNone(parsed)

    def test_every_padding_length(self) -> None:
        herd = tiny_herd()
        for pixel_count in (5, 6, 7, 8):        # varies the blob length mod 4
            lump = tiny_lump(pixel_count, 3)
            joined = join_art(lump, herd)
            _, oracle_herd = split_art(joined, pixel_count)
            start = herd_start(partition(joined, len(joined) + 8), pixel_count)
            self.assertIsNotNone(start, pixel_count)
            self.assertEqual(joined[start:], oracle_herd, pixel_count)

    def test_non_erased_padding_is_no_herd(self) -> None:
        lump = tiny_lump(5, 2)
        self.assertNotEqual(len(lump) % 4, 0)
        joined = bytearray(join_art(lump, tiny_herd()))
        joined[len(lump)] = 0
        self.assertIsNone(herd_start(bytes(joined), 5))


class ParsingTheSection(unittest.TestCase):
    def setUp(self) -> None:
        self.lump = tiny_lump(6, 2)
        self.herd = tiny_herd()
        self.joined = join_art(self.lump, self.herd)
        self.start = len(self.lump) + (-len(self.lump)) % 4

    def test_mirror_reads_what_the_oracle_reads(self) -> None:
        info = parse_herd(self.herd)
        parsed = parse_section(partition(self.joined, len(self.joined) + 16), self.start)
        assert parsed is not None
        self.assertEqual(parsed["fps"], info.fps)
        self.assertEqual(parsed["min_deer"], info.min_deer)
        self.assertEqual(parsed["key"], info.key)
        self.assertEqual(tuple(parsed["slots"]), info.slots)  # type: ignore[arg-type]
        self.assertEqual(tuple(parsed["states"]), info.states)  # type: ignore[arg-type]
        self.assertEqual(parsed["sequences"], [[list(s) for s in layer] for layer in info.sequences])
        self.assertEqual(parsed["frames"], info.frame_count)
        self.assertEqual(parsed["order"], [1, 0], "layer 0 (slot 1) is drawn before layer 1 (slot 0)")

    def test_every_truncation_is_refused_without_reading_past_the_end(self) -> None:
        for cut in range(len(self.herd)):
            part = self.joined[:self.start + cut]
            with self.subTest(cut=cut):
                self.assertIsNone(find_herd(part, 6))

    def test_garbage_never_reads_past_the_end(self) -> None:
        rng = random.Random(7)
        for trial in range(3000):
            herd = bytearray(self.herd)
            for _ in range(rng.randint(1, 4)):
                herd[rng.randrange(4, len(herd))] = rng.randrange(256)
            part = join_art(self.lump, bytes(herd))[: self.start + rng.randint(16, len(herd))]
            with self.subTest(trial=trial):
                parse_section(part, self.start)     # may accept or refuse; must not raise

    def test_empty_sequence_is_refused(self) -> None:
        herd = bytearray(self.herd)
        info = parse_herd(self.herd)
        first_sequence = 16 + 2 * len(info.cells) + 5 * len(info.slots) + sum(1 + len(s) for s in info.states)
        struct.pack_into("<H", herd, first_sequence, 0)
        self.assertIsNone(parse_section(join_art(self.lump, bytes(herd)), self.start))

    def test_frame_index_beyond_the_table_is_refused(self) -> None:
        herd = bytearray(self.herd)
        info = parse_herd(self.herd)
        first_sequence = 16 + 2 * len(info.cells) + 5 * len(info.slots) + sum(1 + len(s) for s in info.states)
        struct.pack_into("<H", herd, first_sequence + 2, info.frame_count)
        self.assertIsNone(parse_section(join_art(self.lump, bytes(herd)), self.start))


class Compositing(unittest.TestCase):
    """The mirror's drawing against a naive drawing from herdbin.decode_sprite."""

    WIDTH, HEIGHT, BACKGROUND = 9, 7, 0x1234

    def naive(self, herd: bytes, shown: Sequence[int]) -> list[int]:
        info = parse_herd(herd)
        offsets_at = 16 + 2 * len(info.cells) + 5 * len(info.slots) + sum(1 + len(s) for s in info.states) \
            + sum(2 + 2 * len(seq) for layer in info.sequences for seq in layer)
        data_at = offsets_at + 4 * info.frame_count
        out = [self.BACKGROUND] * (self.WIDTH * self.HEIGHT)
        order = sorted(range(len(info.slots)), key=lambda slot: (info.slots[slot][0], slot))
        for slot in order:
            if shown[slot] < 0:
                continue
            frame, _ = decode_sprite(herd, data_at + _u32(herd, offsets_at + 4 * shown[slot]))
            for index, value in enumerate(frame.pixels):
                x = info.slots[slot][1] + frame.x + index % max(frame.width, 1)
                y = info.slots[slot][2] + frame.y + index // max(frame.width, 1)
                if value != info.key and 0 <= x < self.WIDTH and 0 <= y < self.HEIGHT:
                    out[y * self.WIDTH + x] = value
        return out

    def check(self, slots: Sequence[tuple[int, int, int]], shown: Sequence[int]) -> None:
        herd = tiny_herd(slots)
        parsed = parse_section(herd, 0)
        assert parsed is not None
        self.assertEqual(draw(herd, parsed, shown, self.WIDTH, self.HEIGHT, self.BACKGROUND),
                         self.naive(herd, shown), (slots, shown))

    def test_positions_including_off_panel_and_negative(self) -> None:
        for x0, y0, x1, y1 in ((-1, 5, 10, 2), (0, 0, 3, 3), (-2, -1, 7, 5), (-40, 3, 8, 6),
                               (-32768, -32768, 32767, 32767), (6, 5, -3, -2)):
            for shown in ((0, 1), (1, 0), (2, 1), (-1, 0), (0, -1), (-1, -1)):
                self.check([(1, x0, y0), (0, x1, y1)], shown)

    def test_overlapping_slots_draw_back_to_front(self) -> None:
        self.check([(1, 1, 1), (0, 1, 1)], (0, 0))     # front layer (slot 0) wins where both draw

    def test_clock(self) -> None:
        parsed = parse_section(tiny_herd(), 0)
        assert parsed is not None
        working = HERD_STATES.index("working")      # [0, 1] on layer 0 (slot 1), at 12 fps
        self.assertEqual([frame_of(parsed, 1, working, ms) for ms in (0, 83, 84, 166, 167, 2000, 2084)],
                         [0, 0, 1, 1, 0, 0, 1])


class FirmwareSource(unittest.TestCase):
    def setUp(self) -> None:
        self.source = re.sub(r"//[^\n]*", "", FIRMWARE_MAIN.read_text(encoding="utf-8"))

    def test_limits_match_herdbin(self) -> None:
        for name, value in (("HERD_MAX_LAYERS", HERD_MAX_LAYERS), ("HERD_MAX_SLOTS", HERD_MAX_SLOTS),
                            ("HERD_MAX_STATES", HERD_MAX_STATES)):
            found = re.findall(rf"\b{name}\s*=\s*(\d+)", self.source)
            self.assertEqual(found, [str(value)], name)

    def test_reply_strings_match_the_fake_board(self) -> None:
        board = FakeBoard(herd_slots=2)
        board.handle("h 0")                      # past the resync
        replies = {
            "g idle working": board.handle("g idle working")[0],
            "g idle working done": board.handle("g idle working done")[0],
            "g bogus": board.handle("g bogus")[0],
        }
        self.assertEqual(replies["g idle working"], "ok herd n=2")
        self.assertIn('say("ok herd n=%d"', self.source)
        for line in ("g idle working done", "g bogus"):
            self.assertIn(f'say("{replies[line]}")', self.source, line)
        self.assertIn(f'say("{FakeBoard().handle("g")[-1]}")', self.source)

    def test_g_is_handled_after_hearing_from_the_bridge(self) -> None:
        handler = self.source[self.source.index("static void handleLine"):self.source.index("static void pollSerial")]
        self.assertIn("cmd == 'g'", handler)
        self.assertLess(handler.index("heardFromHost();\n"), handler.index("cmd == 'g'"))

    def test_offline_empties_the_herd_and_boot_reports_it(self) -> None:
        offline = self.source[self.source.index("static void runOffline"):self.source.index("static bool offlineMark")]
        self.assertIn("herdClear()", offline)
        self.assertRegex(self.source, r'"herd ready: %u layers, %u slots, %u states, %u frames\\n"')


if __name__ == "__main__":
    unittest.main()
