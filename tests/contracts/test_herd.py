"""Contract: the herd (config/herd.yaml, the HERD v1 sprite section, the "g" board command)."""
from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from deskbuddy.art.herdbin import (
    build_herd,
    decode_sprite,
    encode_sprite,
    join_art,
    parse_herd,
    split_art,
)
from deskbuddy.art.lumpbin import blob_length, parse_blob
from deskbuddy.config import HERD_STATES, config_dir, load_herd
from deskbuddy.errors import ArtFormatError, ConfigError
from deskbuddy.fakes import FakeBoard, FakeTransport
from tests.contracts.support import FIXTURE_HERD_YAML, UPSTREAM_BLOB, real_config, small_config

REAL_HERD_YAML = config_dir() / "herd.yaml"
KEY = 0x0020


def tiny_herd() -> bytes:
    """Two layers, two slots, the five states; three frames."""
    solid = encode_sprite(1, 0, 2, 2, [0xF800] * 4)
    holed = encode_sprite(0, 1, 3, 1, [KEY, 0x07E0, KEY])
    empty = encode_sprite(0, 0, 0, 0, [])
    back = [[0], [0, 1], [1], [0], [2]]
    front = [[1], [1, 0], [0], [1], [2]]
    return build_herd(12, 2, KEY, [(3, 2), (4, 3)], [(1, -1, 5), (0, 10, 2)], HERD_STATES, [back, front],
                      [solid, holed, empty])


class HerdConfigFile(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db herd ")
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name)
        self.data: Any = yaml.safe_load(FIXTURE_HERD_YAML.read_text(encoding="utf-8"))

    def bad(self, mentions: str) -> None:
        path = self.folder / "herd.yaml"
        path.write_text(yaml.safe_dump(self.data), encoding="utf-8")
        with self.assertRaises(ConfigError) as caught:
            load_herd(path)
        self.assertIn(mentions, str(caught.exception))

    def test_real_file_loads(self) -> None:
        herd = load_herd(REAL_HERD_YAML)
        self.assertGreaterEqual(len(herd.slots), 4)
        self.assertLessEqual(herd.fill_to, len(herd.slots))
        self.assertEqual(set(herd.animations), set(HERD_STATES))
        self.assertEqual([layer.name for layer in herd.layers], ["back", "middle", "front"])
        scales = [layer.scale for layer in herd.layers]
        self.assertEqual(scales, sorted(scales), "layers go back to front, small to large")

    def test_cells_follow_the_panel(self) -> None:
        herd = load_herd(REAL_HERD_YAML)
        small = small_config(self.folder / "cfg").display            # 20x16, safe box 16x12
        front = len(herd.layers) - 1
        self.assertEqual(herd.cell_size(front, small), (round(16 * herd.layers[front].scale),
                                                        round(12 * herd.layers[front].scale)))
        real = real_config().display
        for slot in range(len(herd.slots)):
            width, height = herd.cell_size(herd.slots[slot].layer, real)
            x, y = herd.cell_origin(slot, real)
            self.assertLessEqual(width, 255)
            self.assertLessEqual(height, 255)
            self.assertEqual(y + height, round(herd.slots[slot].y * real.height))
            self.assertLess(abs((x + width / 2) - herd.slots[slot].x * real.width), 1)

    def test_draw_order_is_back_to_front(self) -> None:
        herd = load_herd(REAL_HERD_YAML)
        layers = [herd.slots[index].layer for index in herd.draw_order]
        self.assertEqual(layers, sorted(layers))
        self.assertEqual(sorted(herd.draw_order), list(range(len(herd.slots))))

    def test_rejects_bad_values(self) -> None:
        self.data["herd"]["layers"][0]["scale"] = 1.5
        self.bad("herd.layers[0].scale")
        self.data["herd"]["layers"][0]["scale"] = 0.4
        self.data["herd"]["slots"][0]["layer"] = "sky"
        self.bad("herd.slots[0].layer")
        self.data["herd"]["slots"][0]["layer"] = "front"
        self.data["herd"]["min_deer"] = 9
        self.bad("herd.min_deer")
        self.data["herd"]["min_deer"] = 2
        del self.data["herd"]["states"]["night"]
        self.bad("night")
        self.data["herd"]["states"]["night"] = "sleep"
        self.data["herd"]["states"]["needs_you"] = "needs_you"
        self.bad("needs_you")


class SpriteCoding(unittest.TestCase):
    def test_round_trip(self) -> None:
        pixels = [KEY] * 300 + [0xFFFF] * 5 + [KEY] * 25
        data = encode_sprite(3, 4, 33, 10, pixels)
        self.assertEqual(data[:4], bytes((3, 4, 33, 10)))
        frame, used = decode_sprite(data, 0)
        self.assertEqual((frame.x, frame.y, frame.width, frame.height), (3, 4, 33, 10))
        self.assertEqual(list(frame.pixels), pixels)
        self.assertEqual(used, len(data))
        self.assertEqual(data[4:7], b"\xff\x00\x20")          # runs split at 255, colour big-endian

    def test_empty_sprite_is_four_bytes(self) -> None:
        self.assertEqual(encode_sprite(0, 0, 0, 0, []), b"\x00\x00\x00\x00")

    def test_rejects_bad_input(self) -> None:
        with self.assertRaises(ArtFormatError):
            encode_sprite(0, 0, 2, 2, [1, 2, 3])
        with self.assertRaises(ArtFormatError):
            encode_sprite(0, 0, 256, 1, [0] * 256)
        with self.assertRaises(ArtFormatError):
            decode_sprite(b"\x00\x00\x02\x01\x00\x00\x00", 0)      # zero-length run
        with self.assertRaises(ArtFormatError):
            decode_sprite(b"\x00\x00\x02\x01\x03\x00\x00", 0)      # overshoot
        with self.assertRaises(ArtFormatError):
            decode_sprite(b"\x00\x00\x02\x01\x01\x00\x00", 0)      # ends early


class HerdSection(unittest.TestCase):
    def test_round_trip(self) -> None:
        info = parse_herd(tiny_herd())
        self.assertEqual((info.version, info.fps, info.min_deer, info.key), (1, 12, 2, KEY))
        self.assertEqual(info.cells, ((3, 2), (4, 3)))
        self.assertEqual(info.slots, ((1, -1, 5), (0, 10, 2)))
        self.assertEqual(info.states, HERD_STATES)
        self.assertEqual(info.sequence(0, "working"), (0, 1))
        self.assertEqual(info.sequence(1, "night"), (2,))
        self.assertEqual(info.frame_count, 3)
        self.assertEqual(info.total_bytes, len(tiny_herd()))

    def test_header_layout(self) -> None:
        blob = tiny_herd()
        self.assertEqual(blob[:4], b"HERD")
        self.assertEqual(struct.unpack_from("<HBBBBBBHH", blob, 4), (1, 12, 2, 2, 2, 5, 0, 3, KEY))
        self.assertEqual(blob[16:20], bytes((3, 2, 4, 3)))                       # layer cells
        self.assertEqual(struct.unpack_from("<Bhh", blob, 20), (1, -1, 5))       # first slot

    def test_rejects_damage(self) -> None:
        blob = tiny_herd()
        for damaged in (b"HURD" + blob[4:], blob[:4] + b"\x02\x00" + blob[6:], blob[:-1], blob + b"\x00", blob[:18]):
            with self.assertRaises(ArtFormatError):
                parse_herd(damaged)

    def test_sprite_must_fit_its_layers_cell(self) -> None:
        wide = encode_sprite(2, 0, 2, 1, [0xF800] * 2)                # x 2 + w 2 > cell width 3
        with self.assertRaises(ArtFormatError):
            parse_herd(build_herd(12, 1, KEY, [(3, 2)], [(0, 0, 0)], HERD_STATES, [[[0]] * 5], [wide]))

    def test_build_enforces_limits(self) -> None:
        frame = encode_sprite(0, 0, 1, 1, [0])
        one = [[[0]] * 5]
        with self.assertRaises(ArtFormatError):
            build_herd(12, 1, KEY, [(1, 1)] * 5, [(0, 0, 0)], HERD_STATES, one * 5, [frame])      # layers
        with self.assertRaises(ArtFormatError):
            build_herd(12, 1, KEY, [(1, 1)], [(0, 0, 0)] * 13, HERD_STATES, one, [frame])          # slots
        with self.assertRaises(ArtFormatError):
            build_herd(12, 2, KEY, [(1, 1)], [(0, 0, 0)], HERD_STATES, one, [frame])              # min_deer
        with self.assertRaises(ArtFormatError):
            build_herd(12, 1, KEY, [(1, 1)], [(1, 0, 0)], HERD_STATES, one, [frame])              # slot layer
        with self.assertRaises(ArtFormatError):
            build_herd(12, 1, KEY, [(1, 1)], [(0, 0, 0)], HERD_STATES, [[[1]] * 5], [frame])      # frame index
        with self.assertRaises(ArtFormatError):
            build_herd(12, 1, KEY, [(1, 1)], [(0, 0, 0)], HERD_STATES, [[[0]] * 4], [frame])      # a state missing


class JoinAndSplit(unittest.TestCase):
    """The herd rides behind the LUMP blob; upstream's blob is the sample."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.pixels = real_config().display.pixel_count
        cls.lump = UPSTREAM_BLOB.read_bytes()

    def test_blob_length_finds_the_end(self) -> None:
        self.assertEqual(blob_length(self.lump, self.pixels), len(self.lump))
        self.assertEqual(blob_length(self.lump + b"\xff\xffHERD", self.pixels), len(self.lump))

    def test_without_a_herd_nothing_changes(self) -> None:
        self.assertEqual(join_art(self.lump, None), self.lump)
        self.assertEqual(split_art(self.lump, self.pixels), (self.lump, None))

    def test_join_then_split(self) -> None:
        herd = tiny_herd()
        joined = join_art(self.lump, herd)
        self.assertEqual(joined[:len(self.lump)], self.lump)
        self.assertEqual((len(joined) - len(herd)) % 4, 0)
        self.assertEqual(joined[-len(herd):], herd)
        lump, found = split_art(joined, self.pixels)
        self.assertEqual(lump, self.lump)
        self.assertEqual(found, herd)
        parse_blob(lump, self.pixels)
        parse_herd(herd)

    def test_other_trailing_bytes_are_an_error(self) -> None:
        with self.assertRaises(ArtFormatError):
            split_art(self.lump + b"\x00\x00\x00\x00junk", self.pixels)


class FakeBoardHerd(unittest.TestCase):
    """The "g" command, as docs/PROTOCOL.md section 8 defines it."""

    def setUp(self) -> None:
        self.board = FakeBoard(herd_slots=4)
        self.transport = FakeTransport(responder=self.board.handle)
        self.transport.open()
        self.ask("?")

    def ask(self, line: str) -> tuple[str, ...]:
        self.transport.write_line(line)
        return self.transport.read_lines(0.05)

    def test_sets_each_slot(self) -> None:
        self.assertEqual(self.ask("g working - idle alert"), ("ok herd n=3",))
        self.assertEqual(self.board.herd, ("working", None, "idle", "alert"))

    def test_fewer_tokens_clear_the_rest(self) -> None:
        self.ask("g working idle done night")
        self.assertEqual(self.ask("g idle"), ("ok herd n=1",))
        self.assertEqual(self.board.herd, ("idle", None, None, None))

    def test_off(self) -> None:
        self.ask("g working idle")
        self.assertEqual(self.ask("g"), ("ok herd n=0",))
        self.assertEqual(self.ask("g off"), ("ok herd n=0",))
        self.assertEqual(self.board.herd, (None, None, None, None))

    def test_errors_change_nothing(self) -> None:
        self.ask("g working idle")
        self.assertEqual(self.ask("g working sideways"), ("err unknown herd state",))
        self.assertEqual(self.ask("g idle idle idle idle idle"), ("err too many deer",))
        self.assertEqual(self.board.herd, ("working", "idle", None, None))

    def test_board_without_herd_art(self) -> None:
        plain = FakeBoard()
        self.assertEqual(plain.handle("?")[0], "resync")
        self.assertEqual(plain.handle("g working idle"), ["err no herd art"])


if __name__ == "__main__":
    unittest.main()
