"""Tests for the preview's orientation transform and its art/panel views."""
from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from deskbuddy.art import preview
from deskbuddy.art.calibrate import build_calibration_blob
from deskbuddy.art.preview import VIEWS, describe_orientation, orient_frame, write_contact_sheet, write_loop_gif
from deskbuddy.config import Orientation
from deskbuddy.errors import ArtError
from tests.contracts.support import small_config

# A 2x3 grid (2 rows, 3 columns) with every value different, so every transform is visible.
#   a b c
#   d e f
GRID = np.array([["a", "b", "c"], ["d", "e", "f"]])

# Hand-worked results: rotate clockwise by `rotation`, then mirror left-right, then top-bottom.
EXPECTED = {
    (0, False, False): [["a", "b", "c"], ["d", "e", "f"]],
    (90, False, False): [["d", "a"], ["e", "b"], ["f", "c"]],
    (180, False, False): [["f", "e", "d"], ["c", "b", "a"]],
    (270, False, False): [["c", "f"], ["b", "e"], ["a", "d"]],
    (0, False, True): [["d", "e", "f"], ["a", "b", "c"]],
    (90, False, True): [["f", "c"], ["e", "b"], ["d", "a"]],
    (180, False, True): [["c", "b", "a"], ["f", "e", "d"]],
    (270, False, True): [["a", "d"], ["b", "e"], ["c", "f"]],
    (0, True, False): [["c", "b", "a"], ["f", "e", "d"]],
    (90, True, False): [["a", "d"], ["b", "e"], ["c", "f"]],
    (180, True, False): [["d", "e", "f"], ["a", "b", "c"]],
    (270, True, False): [["f", "c"], ["e", "b"], ["d", "a"]],
    (0, True, True): [["f", "e", "d"], ["c", "b", "a"]],
    (90, True, True): [["c", "f"], ["b", "e"], ["a", "d"]],
    (180, True, True): [["a", "b", "c"], ["d", "e", "f"]],
    (270, True, True): [["d", "a"], ["e", "b"], ["f", "c"]],
}


def _orientation(key: tuple[int, bool, bool]) -> Orientation:
    return Orientation(rotation=key[0], flip_horizontal=key[1], flip_vertical=key[2])


class OrientFrame(unittest.TestCase):
    def test_all_sixteen_settings_on_a_tiny_asymmetric_grid(self) -> None:
        for key, expected in EXPECTED.items():
            with self.subTest(key=key):
                self.assertEqual(orient_frame(GRID, _orientation(key)).tolist(), expected)

    def test_eight_distinct_results_match_the_lovyangfx_index(self) -> None:
        # Settings with the same setRotation index must give the same picture, and the eight
        # indices must give eight different pictures.
        by_index: dict[int, list[list[str]]] = {}
        for key in EXPECTED:
            orientation = _orientation(key)
            result = orient_frame(GRID, orientation).tolist()
            previous = by_index.setdefault(orientation.lgfx_rotation, result)
            self.assertEqual(previous, result, key)
        self.assertEqual(sorted(by_index), list(range(8)))
        pictures = [str(value) for value in by_index.values()]
        self.assertEqual(len(set(pictures)), 8)

    def test_channels_and_purity(self) -> None:
        rgb = np.arange(2 * 3 * 3, dtype=np.uint8).reshape(2, 3, 3)
        before = rgb.copy()
        turned = orient_frame(rgb, Orientation(rotation=90, flip_horizontal=False, flip_vertical=True))
        self.assertEqual(turned.shape, (3, 2, 3))
        self.assertTrue(np.array_equal(turned[0, 0], rgb[1, 2]))
        self.assertTrue(np.array_equal(rgb, before))

    def test_describe(self) -> None:
        text = describe_orientation(Orientation(rotation=0, flip_horizontal=False, flip_vertical=True))
        self.assertEqual(text, "rotation 0, flip_h no, flip_v yes (setRotation 4)")


class Views(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="db view ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "with space"
        self.root.mkdir()

    def test_sheet_caption_names_orientation_and_view(self) -> None:
        config = small_config(self.root / "cfg")
        blob = build_calibration_blob(config.display)
        captions: list[str] = []
        real_draw = preview.pil_draw

        def spy(image: preview.PilImage) -> preview.PilDraw:
            draw = real_draw(image)
            original = draw.text

            def text(xy: preview.Point, text: str, fill: preview.Colour, font: object = None) -> None:
                captions.append(text)
                original(xy, text, fill=fill, font=font)

            setattr(draw, "text", text)
            return draw

        with mock.patch.object(preview, "pil_draw", spy):
            for view in VIEWS:
                write_contact_sheet(blob, config.display, self.root / f"{view}.png", moods=["idle"], view=view)
        joined = "\n".join(captions)
        described = describe_orientation(config.display.orientation)
        self.assertIn(f"orientation: {described}; view: art", joined)
        self.assertIn(f"orientation: {described}; view: panel", joined)

    def test_panel_view_is_the_transformed_art_view(self) -> None:
        from PIL import Image

        # rotation 90 on the 20x16 panel: the panel cell is 16 wide and 20 tall.
        config = small_config(self.root / "turn", {
            "display.orientation": {"rotation": 90, "flip_horizontal": False, "flip_vertical": True},
        })
        blob = build_calibration_blob(config.display)
        cells = {}
        for view in VIEWS:
            path = self.root / f"{view}.png"
            write_contact_sheet(blob, config.display, path, moods=["idle"], max_per_row=1, min_cell=20, view=view)
            with Image.open(path) as image:
                sheet = np.asarray(image.convert("RGB"))
            top = preview.CAPTION * 3 + preview.GAP
            left = preview.LABEL_WIDTH
            height, width = (config.display.height, config.display.width) if view == "art" else (
                config.display.width, config.display.height)
            cells[view] = sheet[top:top + height, left:left + width]
        self.assertEqual(cells["panel"].shape[:2], (config.display.width, config.display.height))
        self.assertTrue(np.array_equal(orient_frame(cells["art"], config.display.orientation), cells["panel"]))

    def test_gif_views(self) -> None:
        config = small_config(self.root / "gif")
        blob = build_calibration_blob(config.display)
        for view in VIEWS:
            path = write_loop_gif(blob, config.display, self.root / f"{view}.gif", "idle", scale=1, view=view)
            self.assertTrue(path.is_file())

    def test_unknown_view_is_refused(self) -> None:
        config = small_config(self.root / "bad")
        blob = build_calibration_blob(config.display)
        with self.assertRaises(ArtError):
            write_contact_sheet(blob, config.display, self.root / "x.png", view="sideways")
        with self.assertRaises(ArtError):
            write_loop_gif(blob, config.display, self.root / "x.gif", "idle", view="sideways")
        self.assertFalse((self.root / "x.png").exists())

    def test_cli_view_flag(self) -> None:
        config = small_config(self.root / "cli")
        blob_path = self.root / "blob dir" / "c.bin"
        blob_path.parent.mkdir()
        blob_path.write_bytes(build_calibration_blob(config.display))
        output = self.root / "sheet.png"
        with mock.patch.object(preview, "load_app_config", return_value=config), \
                contextlib.redirect_stdout(io.StringIO()):
            code = preview.main(["--blob", str(blob_path), "--output", str(output), "--view", "panel", "--gif"])
        self.assertEqual(code, 0)
        self.assertTrue(output.is_file())
        self.assertTrue(output.with_name("sheet_idle.gif").is_file())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            preview.main(["--view", "sideways"])


if __name__ == "__main__":
    unittest.main()
