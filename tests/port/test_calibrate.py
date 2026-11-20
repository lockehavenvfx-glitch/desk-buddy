"""Tests for deskbuddy.art.calibrate: the orientation calibration blob."""
from __future__ import annotations

import contextlib
import io
import itertools
import os
import tempfile
import unittest
from pathlib import Path

import numpy as np

from deskbuddy.art import calibrate
from deskbuddy.art.lumpbin import decode_frame, frame_offsets, parse_blob, rgb565, tint_would_recolour
from deskbuddy.art.preview import orient_frame
from deskbuddy.config import REQUIRED_MOODS, AppConfig, Orientation
from deskbuddy.contracts import SequenceKind
from deskbuddy.errors import ArtBudgetExceeded
from tests.contracts.support import real_config, small_config

ORIENTATIONS = [
    Orientation(rotation=degrees, flip_horizontal=flip_h, flip_vertical=flip_v)
    for degrees, flip_h, flip_v in itertools.product((0, 90, 180, 270), (False, True), (False, True))
]


def _distinct_orientations() -> list[Orientation]:
    """The eight distinct transforms (flip_h + flip_v equals a half turn, so 16 combos give 8)."""
    seen: dict[int, Orientation] = {}
    for orientation in ORIENTATIONS:
        seen.setdefault(orientation.lgfx_rotation, orientation)
    return [seen[index] for index in sorted(seen)]


class _BlobChecks(unittest.TestCase):
    def check_blob(self, config: AppConfig) -> None:
        display = config.display
        blob = calibrate.build_calibration_blob(display)
        info = parse_blob(blob, display.pixel_count)
        ticks = calibrate.lap_ticks(display)
        self.assertEqual(ticks, calibrate.LAP_SECONDS * display.fps)
        self.assertEqual(info.fps, display.fps)
        self.assertEqual(info.moods, REQUIRED_MOODS)
        self.assertEqual(info.mood_bases, tuple(range(len(REQUIRED_MOODS))))
        self.assertEqual(info.frame_count, ticks)
        loops = [info.loop_for(mood) for mood in REQUIRED_MOODS]
        self.assertTrue(all(loop.kind is SequenceKind.LOOP for loop in loops))
        self.assertEqual({loop.frame_indices for loop in loops}, {tuple(range(ticks))})
        self.assertEqual(len(info.sequences), len(REQUIRED_MOODS))
        self.assertLess(len(blob), config.art.budget_bytes)


class CalibrationBlob(_BlobChecks):
    def test_real_config(self) -> None:
        config = real_config()
        self.check_blob(config)
        # Far under the art budget.
        self.assertLess(len(calibrate.build_calibration_blob(config.display)) * 10, config.art.budget_bytes)

    def test_small_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db calib ") as folder:
            config = small_config(Path(folder) / "with space")
        self.check_blob(config)

    def test_frames_match_the_drawing_at_panel_size(self) -> None:
        display = real_config().display
        blob = calibrate.build_calibration_blob(display)
        starts = frame_offsets(blob)
        drawn = calibrate.calibration_pixels(display, 0, calibrate.lap_ticks(display))
        self.assertEqual(drawn.shape, (display.height, display.width, 3))
        decoded, _ = decode_frame(blob, starts[0], display.pixel_count)
        expected = [rgb565(int(r), int(g), int(b)) for r, g, b in drawn.reshape(-1, 3).tolist()]
        self.assertEqual(decoded, expected)

    def test_dot_moves_every_tick(self) -> None:
        display = real_config().display
        ticks = calibrate.lap_ticks(display)
        frames = [calibrate.calibration_pixels(display, tick, ticks).tobytes() for tick in range(ticks)]
        self.assertEqual(len(set(frames)), ticks)


class PatternIsAsymmetric(unittest.TestCase):
    def check(self, display_config: AppConfig) -> None:
        display = display_config.display
        frame = calibrate.calibration_pixels(display, 0, calibrate.lap_ticks(display))
        transforms = _distinct_orientations()
        self.assertEqual(len(transforms), 8)
        images = [orient_frame(frame, orientation) for orientation in transforms]
        self.assertTrue(np.array_equal(images[0], frame))      # setRotation 0 is the identity
        for index, image in enumerate(images[1:], start=1):
            same = image.shape == frame.shape and np.array_equal(image, frame)
            self.assertFalse(same, f"pattern looks the same under {transforms[index]}")
        # And all eight results differ from one another, so each orientation can be named.
        for a, b in itertools.combinations(range(8), 2):
            self.assertFalse(images[a].shape == images[b].shape and np.array_equal(images[a], images[b]),
                             (transforms[a], transforms[b]))

    def test_real_config(self) -> None:
        self.check(real_config())

    def test_small_square_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db calib ") as folder:
            config = small_config(Path(folder), {"display.width": 32, "display.height": 32})
        self.check(config)


class Colours(unittest.TestCase):
    def test_no_pattern_colour_is_recoloured_by_the_body_tint(self) -> None:
        for colour in calibrate.PATTERN_COLOURS:
            self.assertFalse(tint_would_recolour(rgb565(*colour)), colour)

    def test_frames_use_only_flat_pattern_colours(self) -> None:
        display = real_config().display
        frame = calibrate.calibration_pixels(display, 5, calibrate.lap_ticks(display))
        used = {tuple(int(c) for c in pixel) for pixel in np.unique(frame.reshape(-1, 3), axis=0)}
        allowed = set(calibrate.PATTERN_COLOURS) | {display.background}
        self.assertLessEqual(used, allowed, used - allowed)


class WriteAndCli(unittest.TestCase):
    def test_write_with_preview(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db calib ") as folder:
            root = Path(folder) / "out dir"
            config = small_config(Path(folder) / "cfg")
            result = calibrate.write_calibration(config, root / "calibrate.bin", root / "sheet.png", view="panel")
            data = (root / "calibrate.bin").read_bytes()
            self.assertEqual(result.total_bytes, len(data))
            self.assertEqual(result.frame_count, calibrate.lap_ticks(config.display))
            parse_blob(data, config.display.pixel_count)
            self.assertTrue((root / "sheet.png").is_file())
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["calibrate.bin", "sheet.png"])

    def test_over_budget_is_refused_with_numbers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db calib ") as folder:
            config = small_config(Path(folder) / "cfg", {"art.budget_bytes": 100})
            target = Path(folder) / "calibrate.bin"
            with self.assertRaises(ArtBudgetExceeded) as caught:
                calibrate.write_calibration(config, target)
            self.assertFalse(target.exists())
        self.assertEqual(caught.exception.budget_bytes, 100)
        self.assertIn("100", str(caught.exception))
        self.assertIn("over", str(caught.exception))

    def test_cli_uses_the_configured_display(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db calib ") as folder:
            small_config(Path(folder))
            target = Path(folder) / "blob dir" / "c.bin"
            previous = os.environ.get("DESKBUDDY_CONFIG_DIR")
            os.environ["DESKBUDDY_CONFIG_DIR"] = folder
            try:
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    code = calibrate.main(["--output", str(target), "--preview", str(Path(folder) / "p.png")])
            finally:
                if previous is None:
                    del os.environ["DESKBUDDY_CONFIG_DIR"]
                else:
                    os.environ["DESKBUDDY_CONFIG_DIR"] = previous
            self.assertEqual(code, 0)
            parse_blob(target.read_bytes(), 20 * 16)
            self.assertTrue((Path(folder) / "p.png").is_file())
        output = stdout.getvalue()
        self.assertIn("bytes", output)
        self.assertIn("unique frames", output)
        self.assertIn("20x16", output)


if __name__ == "__main__":
    unittest.main()
