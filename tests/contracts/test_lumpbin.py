"""Contract: the LUMP v3 blob format. The upstream blob is the reference sample."""
from __future__ import annotations

import struct
import unittest

from deskbuddy.config import REQUIRED_MOODS
from deskbuddy.contracts import SequenceInfo, SequenceKind
from deskbuddy.errors import ArtFormatError
from deskbuddy.art.lumpbin import (
    build_blob,
    decode_frame,
    encode_frame,
    frame_offsets,
    parse_blob,
    rgb565,
    rgb565_to_rgb,
    tint_would_recolour,
)
from tests.contracts.support import UPSTREAM_BLOB, real_config

PIXELS = 12          # a 4x3 "panel" for hand-built blobs


def loop(mood: str, indices: tuple[int, ...]) -> SequenceInfo:
    return SequenceInfo(SequenceKind.LOOP, mood, mood, mood, indices)


def tiny_blob() -> bytes:
    red = encode_frame([rgb565(255, 0, 0)] * PIXELS)
    half = encode_frame([rgb565(0, 0, 255)] * 6 + [0] * 6)
    return build_blob(12, [("idle", 0), ("working", 1), ("longhaul", 1)],
                      [loop("idle", (0, 0, 1)), loop("working", (1,)), loop("longhaul", (1,))], [red, half])


class FrameCoding(unittest.TestCase):
    def test_rgb565_packing(self) -> None:
        self.assertEqual(rgb565(255, 255, 255), 0xFFFF)
        self.assertEqual(rgb565(255, 0, 0), 0xF800)
        self.assertEqual(rgb565(0, 255, 0), 0x07E0)
        self.assertEqual(rgb565(0, 0, 255), 0x001F)
        self.assertEqual(rgb565_to_rgb(0xFFFF), (248, 252, 248))

    def test_runs_are_big_endian_and_split_at_255(self) -> None:
        self.assertEqual(encode_frame([0xF800] * 3 + [0x001F]), b"\x03\xf8\x00\x01\x00\x1f")
        self.assertEqual(encode_frame([7] * 600), b"\xff\x00\x07\xff\x00\x07\x5a\x00\x07")

    def test_round_trip(self) -> None:
        pixels = [index % 5 for index in range(1000)] + [9] * 700
        data = encode_frame(pixels)
        decoded, used = decode_frame(data, 0, len(pixels))
        self.assertEqual(decoded, pixels)
        self.assertEqual(used, len(data))

    def test_decode_rejects_what_the_firmware_would_choke_on(self) -> None:
        with self.assertRaises(ArtFormatError):
            decode_frame(b"\x00\x00\x00", 0, 4)                 # zero-length run: firmware would hang
        with self.assertRaises(ArtFormatError):
            decode_frame(b"\x05\x00\x00", 0, 4)                 # overshoot
        with self.assertRaises(ArtFormatError):
            decode_frame(b"\x02\x00\x00", 0, 4)                 # ends early


class BuildAndParse(unittest.TestCase):
    def test_round_trip(self) -> None:
        info = parse_blob(tiny_blob(), PIXELS)
        self.assertEqual((info.version, info.fps, info.frame_count), (3, 12, 2))
        self.assertEqual(info.moods, ("idle", "working", "longhaul"))
        self.assertEqual(info.mood_bases, (0, 1, 1))
        self.assertEqual(info.loop_for("idle").frame_indices, (0, 0, 1))
        self.assertEqual(info.frame_sizes, (3, 6))
        self.assertEqual(info.total_bytes, len(tiny_blob()))
        self.assertEqual(sum(info.frame_sizes) + frame_offsets(tiny_blob())[0], info.total_bytes)

    def test_header_bytes_match_the_firmware_layout(self) -> None:
        blob = tiny_blob()
        self.assertEqual(blob[:4], b"LUMP")
        self.assertEqual(struct.unpack_from("<HHBB", blob, 4), (3, 2, 3, 12))
        self.assertEqual(blob[10:16], b"\x00\x04idle")

    def test_wrong_panel_size_is_caught(self) -> None:
        with self.assertRaises(ArtFormatError):
            parse_blob(tiny_blob(), PIXELS + 1)
        with self.assertRaises(ArtFormatError):
            parse_blob(tiny_blob(), PIXELS - 1)

    def test_parse_rejects_damage(self) -> None:
        blob = tiny_blob()
        for damaged in (b"LAMP" + blob[4:], blob[:4] + b"\x02\x00" + blob[6:], blob[:-1], blob + b"\x00", blob[:20]):
            with self.assertRaises(ArtFormatError):
                parse_blob(damaged, PIXELS)

    def test_every_mood_needs_a_loop(self) -> None:
        frame = encode_frame([0] * PIXELS)
        blob = build_blob(12, [("idle", 0), ("working", 1)], [loop("idle", (0,))], [frame])
        with self.assertRaises(ArtFormatError) as caught:
            parse_blob(blob, PIXELS)
        self.assertIn("working", str(caught.exception))

    def test_build_enforces_firmware_limits(self) -> None:
        frame = encode_frame([0] * PIXELS)
        thirteen = [(f"m{index}", index) for index in range(13)]
        with self.assertRaises(ArtFormatError):
            build_blob(12, thirteen, [loop(name, (0,)) for name, _ in thirteen], [frame])
        with self.assertRaises(ArtFormatError):
            build_blob(12, [("idle", 0)], [loop("idle", (0,))] * 251, [frame])
        with self.assertRaises(ArtFormatError):
            build_blob(12, [("idle", 0)], [loop("idle", (1,))], [frame])       # frame index out of range
        with self.assertRaises(ArtFormatError):
            build_blob(0, [("idle", 0)], [loop("idle", (0,))], [frame])
        with self.assertRaises(ArtFormatError):
            build_blob(12, [("idle", 3)], [loop("idle", (0,))], [frame])       # base out of range
        with self.assertRaises(ArtFormatError):
            build_blob(12, [("idle", 0)], [loop("idle", (0,))], [])


class UpstreamBlob(unittest.TestCase):
    """Lump's own art must parse: proof the reader matches what the firmware already plays."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = real_config()
        cls.info = parse_blob(UPSTREAM_BLOB.read_bytes(), cls.config.display.pixel_count)

    def test_shape(self) -> None:
        self.assertEqual(self.info.version, 3)
        self.assertEqual(self.info.fps, self.config.display.fps)
        self.assertEqual(self.info.moods, REQUIRED_MOODS)
        self.assertEqual(self.info.total_bytes, UPSTREAM_BLOB.stat().st_size)
        self.assertLessEqual(self.info.total_bytes, self.config.art.budget_bytes)

    def test_bases(self) -> None:
        base_of = {mood: self.info.moods[base] for mood, base in zip(self.info.moods, self.info.mood_bases)}
        self.assertEqual(base_of["waiting"], "alert")
        self.assertEqual(base_of["longhaul"], "working")
        self.assertEqual(base_of["night"], "idle")

    def test_every_required_mood_has_a_loop(self) -> None:
        for mood in REQUIRED_MOODS:
            self.assertTrue(self.info.loop_for(mood).frame_indices)

    def test_rebuilding_gives_the_same_bytes(self) -> None:
        data = UPSTREAM_BLOB.read_bytes()
        starts = frame_offsets(data)
        frames = [data[start:start + size] for start, size in zip(starts, self.info.frame_sizes)]
        moods = list(zip(self.info.moods, self.info.mood_bases))
        self.assertEqual(build_blob(self.info.fps, moods, self.info.sequences, frames), data)


class TintHazard(unittest.TestCase):
    def test_lump_marker_colours_are_recoloured(self) -> None:
        self.assertTrue(tint_would_recolour(rgb565(255, 0, 255)))        # pure body magenta
        self.assertTrue(tint_would_recolour(rgb565(255, 120, 238)))      # soft body edge

    def test_ordinary_deer_colours_are_left_alone(self) -> None:
        for colour in ((0, 0, 0), (255, 241, 220), (150, 100, 60), (128, 128, 128), (255, 255, 255),
                       (40, 160, 60), (255, 200, 0)):
            self.assertFalse(tint_would_recolour(rgb565(*colour)), colour)

    def test_pinks_and_purples_are_a_hazard(self) -> None:
        self.assertTrue(tint_would_recolour(rgb565(230, 120, 200)))
        self.assertTrue(tint_would_recolour(rgb565(160, 60, 200)))


if __name__ == "__main__":
    unittest.main()
