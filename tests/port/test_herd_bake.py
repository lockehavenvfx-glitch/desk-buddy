"""Work package J: the herd sprite baker, its bake CLI integration and the herd preview."""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence
from unittest import mock

import yaml

from deskbuddy.art.bake import PngArtBaker, main as bake_main, tick_count
from deskbuddy.art.herd_bake import bake_herd, choose_key
from deskbuddy.art.herdbin import HerdBlobInfo, HerdFrame, build_herd, encode_sprite, parse_herd, split_art
from deskbuddy.art.lumpbin import decode_frame, frame_offsets, parse_blob, rgb565, rgb565_to_rgb, tint_would_recolour
from deskbuddy.art.preview import (
    compose_herd,
    herd_lineups,
    herd_sprites,
    parse_lineup,
    pil_draw,
    pil_image,
    write_contact_sheet,
    write_herd_gif,
    write_herd_sheet,
)
from deskbuddy.config import HERD_STATES, AppConfig, ArtManifest, HerdConfig, load_art_manifest, load_herd, load_states
from deskbuddy.errors import ArtBudgetExceeded, ArtError
from tests.contracts.support import (
    FIXTURE_STATES_YAML,
    SMALL,
    small_config,
    write_display_yaml,
    write_manifest,
    write_png_sequence,
)

RED = (220, 30, 30, 255)
GREEN = (30, 200, 60, 255)
BLUE = (30, 60, 220, 255)
YELLOW = (230, 210, 40, 255)
CLEAR = (0, 0, 0, 0)
SOURCE = (40, 32)
ROOMY = 10_000_000

HERD: dict[str, Any] = {
    "herd": {
        "enabled": True,
        "min_deer": 2,
        "layers": [
            {"name": "back", "scale": 0.5, "brightness": 0.5},
            {"name": "front", "scale": 1.0, "brightness": 1.0},
        ],
        "slots": [
            {"layer": "front", "x": 0.3, "y": 1.0},
            {"layer": "front", "x": 0.9, "y": 1.0},      # sticks out on the right
            {"layer": "back", "x": 0.5, "y": 0.6},
        ],
        "states": {"idle": "idle", "working": "run", "alert": "idle", "done": "run", "night": "idle"},
    }
}

# A palette with dim shades, so the dimmed back layer has somewhere to go.
PALETTE = [(16, 32, 48), (220, 30, 30), (110, 15, 15), (30, 200, 60), (15, 100, 30), (30, 60, 220),
           (230, 210, 40), (115, 105, 20)]


def write_rgba(folder: Path, frames: Sequence[Mapping[tuple[int, int, int, int], tuple[int, int, int, int]]],
               size: tuple[int, int] = SOURCE) -> None:
    """One PNG per frame: transparent, with each (left, top, right, bottom) box filled with its colour."""
    folder.mkdir(parents=True, exist_ok=True)
    for index, boxes in enumerate(frames):
        image = pil_image().new("RGBA", size, CLEAR)
        draw = pil_draw(image)
        for (left, top, right, bottom), colour in boxes.items():
            draw.rectangle((left, top, right - 1, bottom - 1), fill=colour)
        image.save(folder / f"frame_{index + 1:04d}.png", format="PNG")


def opaque_pixels(info: HerdBlobInfo, frame: HerdFrame) -> list[int]:
    return [value for value in frame.pixels if value != info.key]


class _HerdCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="db herd bake ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "art with space"
        self.root.mkdir()
        self.config: AppConfig = small_config(self.root / "cfg")
        self.display = self.config.display
        self.states = load_states(FIXTURE_STATES_YAML)

    def herd_config(self, changes: Optional[Mapping[str, Any]] = None, name: str = "herd.yaml") -> HerdConfig:
        data = yaml.safe_load(yaml.safe_dump(HERD))
        data["herd"].update(changes or {})
        path = self.root / name
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8", newline="\n")
        return load_herd(path)

    def manifest(self, idle: Optional[Sequence[Mapping[Any, Any]]] = None, run: Optional[Sequence[Mapping[Any, Any]]] = None,
                 idle_extra: Optional[Mapping[str, Any]] = None, name: str = "m") -> ArtManifest:
        folder = self.root / name
        deer = {(10, 4, 30, 30): RED, (14, 8, 26, 14): YELLOW}
        write_rgba(folder / "idle", idle if idle is not None else [deer, {(12, 4, 30, 30): GREEN}, deer])
        write_rgba(folder / "run", run if run is not None else [{(8, 6, 32, 28): BLUE}, {(6, 6, 34, 28): BLUE}])
        idle_entry: dict[str, Any] = {"name": "idle", "source_dir": "idle"}
        idle_entry.update(idle_extra or {})
        path = write_manifest(folder, [idle_entry, {"name": "run", "source_dir": "run"}])
        return load_art_manifest(path, self.display)

    def bake(self, manifest: ArtManifest, herd: Optional[HerdConfig] = None,
             palette: Sequence[tuple[int, int, int]] = PALETTE) -> tuple[HerdBlobInfo, tuple[HerdFrame, ...]]:
        section = bake_herd(manifest, herd or self.herd_config(), self.config, palette)
        return herd_sprites(section)


class HerdSectionTests(_HerdCase):
    def test_section_matches_the_config(self) -> None:
        herd = self.herd_config()
        info, _ = self.bake(self.manifest(), herd)
        self.assertEqual(info.fps, self.display.fps)
        self.assertEqual(info.min_deer, herd.min_deer)
        self.assertEqual(info.states, HERD_STATES)
        self.assertEqual(info.cells, tuple(herd.cell_size(layer, self.display) for layer in range(len(herd.layers))))
        self.assertEqual(info.slots, tuple((slot.layer, *herd.cell_origin(index, self.display))
                                           for index, slot in enumerate(herd.slots)))
        self.assertGreater(info.slots[1][1] + info.cells[1][0], self.display.width, "slot 1 sticks out")

    def test_sequence_lengths_follow_the_full_frame_timing(self) -> None:
        herd = self.herd_config()
        for idle_fps in (None, self.display.fps / 2, self.display.fps * 1.5):
            extra = {} if idle_fps is None else {"fps": idle_fps}
            manifest = self.manifest(idle_extra=extra, name=f"fps {idle_fps}")
            info, _ = self.bake(manifest, herd)
            for layer in range(len(herd.layers)):
                for state in HERD_STATES:
                    spec = manifest.animation(herd.animations[state])
                    count = len(list(spec.source_dir.glob("*.png")))
                    self.assertEqual(len(info.sequence(layer, state)), tick_count(count, spec.fps, self.display.fps))

    def test_repeated_source_frames_share_one_sprite(self) -> None:
        info, _ = self.bake(self.manifest(idle_extra={"fps": self.display.fps / 2}))
        idle = info.sequence(1, "idle")
        self.assertEqual(len(idle), 6)
        self.assertEqual(idle[0], idle[1])
        self.assertEqual(idle[0], idle[4], "frames 1 and 3 are the same picture")
        self.assertEqual(info.sequence(1, "alert"), idle, "states playing the same animation share sprites")

    def test_deterministic(self) -> None:
        manifest, herd = self.manifest(), self.herd_config()
        first = bake_herd(manifest, herd, self.config, PALETTE)
        self.assertEqual(first, bake_herd(manifest, herd, self.config, PALETTE))

    def test_back_layer_is_dimmer(self) -> None:
        info, sprites = self.bake(self.manifest())

        def mean_brightness(layer: int) -> float:
            values = opaque_pixels(info, sprites[info.sequence(layer, "idle")[0]])
            return sum(sum(rgb565_to_rgb(value)) for value in values) / len(values)

        self.assertLess(mean_brightness(0), mean_brightness(1) * 0.75)

    def test_fully_transparent_source_gives_empty_sprites(self) -> None:
        info, sprites = self.bake(self.manifest(idle=[{}, {}]))
        for layer in range(len(info.cells)):
            for index in info.sequence(layer, "idle"):
                frame = sprites[index]
                self.assertEqual((frame.x, frame.y, frame.width, frame.height), (0, 0, 0, 0))

    def test_half_transparent_source_crops_to_its_box(self) -> None:
        width, height = SOURCE
        info, sprites = self.bake(self.manifest(idle=[{(0, 0, width // 2, height): RED}]))
        front = sprites[info.sequence(1, "idle")[0]]
        cell_w, cell_h = info.cells[1]
        scale = min(cell_w / width, cell_h / height)
        fitted_w = round(width * scale)
        self.assertEqual((front.y, front.height), (0, cell_h))
        self.assertEqual(front.x, (cell_w - fitted_w) // 2)
        self.assertLessEqual(abs(front.width - fitted_w / 2), 1)
        self.assertEqual(opaque_pixels(info, front), list(front.pixels), "the box is all deer")

    def test_faint_and_near_black_pixels_are_transparent(self) -> None:
        threshold = self.config.art.black_threshold
        boxes = {(0, 0, 8, 32): (200, 200, 200, 100), (10, 4, 30, 30): (threshold, threshold, 0, 255),
                 (14, 8, 26, 14): RED}
        info, sprites = self.bake(self.manifest(idle=[boxes]))
        front = sprites[info.sequence(1, "idle")[0]]
        palette = {rgb565(*colour) for colour in PALETTE}
        self.assertTrue(set(opaque_pixels(info, front)) <= palette)
        self.assertLess(front.width * front.height, info.cells[1][0] * info.cells[1][1] // 4,
                        "only the red box is left")

    def test_key_is_never_an_opaque_colour(self) -> None:
        info, sprites = self.bake(self.manifest())
        palette = {rgb565(*colour) for colour in PALETTE}
        self.assertNotIn(info.key, palette)
        self.assertFalse(tint_would_recolour(info.key))
        for frame in sprites:
            self.assertTrue(set(opaque_pixels(info, frame)) <= palette)
        self.assertEqual(choose_key([0, 1, 2]), 3)

    def test_offset_moves_the_sprite(self) -> None:
        small = {(16, 10, 24, 22): RED}
        plain, plain_sprites = self.bake(self.manifest(idle=[small], name="plain"))
        moved, moved_sprites = self.bake(self.manifest(idle=[small], idle_extra={"offset": [8, -4]}, name="moved"))
        for layer in range(len(plain.cells)):
            cell_w, cell_h = plain.cells[layer]
            scale = min(cell_w / SOURCE[0], cell_h / SOURCE[1])
            before = plain_sprites[plain.sequence(layer, "idle")[0]]
            after = moved_sprites[moved.sequence(layer, "idle")[0]]
            self.assertEqual(after.x - before.x, round(8 * scale))
            self.assertEqual(after.y - before.y, round(-4 * scale))

    def test_missing_animation_names_the_state(self) -> None:
        herd = self.herd_config({"states": {**HERD["herd"]["states"], "night": "sleep"}})
        with self.assertRaises(ArtError) as caught:
            self.bake(self.manifest(), herd)
        self.assertIn("night", str(caught.exception))
        self.assertIn("sleep", str(caught.exception))


class BakeWithHerdTests(_HerdCase):
    def bake_file(self, manifest: ArtManifest, herd: Optional[HerdConfig], output: Path,
                  config: Optional[AppConfig] = None, partition_size: int = ROOMY) -> Any:
        return PngArtBaker().bake_with_herd(manifest, self.states, config or self.config, output,
                                            partition_size, None, herd)

    def test_joined_file_splits_into_the_plain_blob(self) -> None:
        manifest = self.manifest()
        plain_path, herd_path = self.root / "out" / "plain.bin", self.root / "out" / "herd.bin"
        report = PngArtBaker().bake(manifest, self.states, self.config, plain_path, ROOMY)
        result = self.bake_file(manifest, self.herd_config(), herd_path)
        data = herd_path.read_bytes()
        lump, herd = split_art(data, self.display.pixel_count)
        self.assertEqual(lump, plain_path.read_bytes())
        self.assertIsNotNone(herd)
        assert herd is not None
        self.assertEqual(parse_herd(herd), result.herd)
        self.assertEqual(result.report.blob, report.blob)
        self.assertEqual(result.total_bytes, len(data))
        self.assertEqual(result.report.attempts[-1].total_bytes, len(data))

    def test_herd_uses_the_full_frame_colours(self) -> None:
        output = self.root / "out" / "herd.bin"
        self.bake_file(self.manifest(), self.herd_config(), output)
        lump, herd = split_art(output.read_bytes(), self.display.pixel_count)
        assert herd is not None
        used: set[int] = set()
        for start in frame_offsets(lump):
            used.update(decode_frame(lump, start, self.display.pixel_count)[0])
        info, sprites = herd_sprites(herd)
        herd_colours = {value for frame in sprites for value in opaque_pixels(info, frame)}
        self.assertTrue(herd_colours)
        self.assertTrue(herd_colours <= used, herd_colours - used)
        self.assertNotIn(info.key, used)

    def test_without_herd_the_file_is_the_plain_blob(self) -> None:
        manifest = self.manifest()
        plain_path, other = self.root / "out" / "plain.bin", self.root / "out" / "other.bin"
        PngArtBaker().bake(manifest, self.states, self.config, plain_path, ROOMY)
        result = self.bake_file(manifest, None, other)
        self.assertEqual(other.read_bytes(), plain_path.read_bytes())
        self.assertIsNone(result.herd)

    def sizes(self, manifest: ArtManifest, herd: Optional[HerdConfig], ladder: list[int]) -> int:
        config = small_config(self.root / f"cfg {ladder} {herd is not None}",
                              {"art.palette_ladder": ladder, "art.budget_bytes": ROOMY})
        return int(self.bake_file(manifest, herd, self.root / "sizes" / "x.bin", config).total_bytes)

    def gradient_manifest(self) -> ArtManifest:
        folder = self.root / "gradient"
        write_png_sequence(folder / "idle", (RED, GREEN, BLUE), gradient=True)
        write_png_sequence(folder / "run", (YELLOW, BLUE), gradient=True)
        path = write_manifest(folder, [{"name": "idle", "source_dir": "idle"}, {"name": "run", "source_dir": "run"}])
        return load_art_manifest(path, self.display)

    def test_budget_counts_the_herd_and_the_ladder_steps_down(self) -> None:
        manifest, herd = self.gradient_manifest(), self.herd_config()
        large, small = self.config.art.palette_ladder[0], self.config.art.palette_ladder[-1]
        plain_large = self.sizes(manifest, None, [large])
        with_large, with_small = self.sizes(manifest, herd, [large]), self.sizes(manifest, herd, [small])
        self.assertGreater(with_large, with_small, "more colours, more bytes")
        budget = max(with_small, plain_large)
        self.assertLess(budget, with_large, "the blob alone would fit at the large palette")
        config = small_config(self.root / "cfg budget", {"art.budget_bytes": budget})
        output = self.root / "out" / "budget.bin"
        result = self.bake_file(manifest, herd, output, config)
        self.assertEqual(result.report.palette_size, small)
        self.assertEqual([attempt.fits for attempt in result.report.attempts], [False, True])
        self.assertEqual(result.report.attempts[0].total_bytes, with_large)
        self.assertLessEqual(len(output.read_bytes()), budget)

        tight = small_config(self.root / "cfg tight", {"art.budget_bytes": with_small - 1})
        missing = self.root / "out" / "never.bin"
        with self.assertRaises(ArtBudgetExceeded) as caught:
            self.bake_file(manifest, herd, missing, tight)
        self.assertEqual(caught.exception.actual_bytes, with_small)
        self.assertIn("herd", str(caught.exception))
        self.assertIn("over by 1", str(caught.exception))
        self.assertFalse(missing.exists())
        with self.assertRaises(ArtBudgetExceeded):
            self.bake_file(manifest, herd, missing, partition_size=with_small - 1)

    def test_preview_sheet_of_a_joined_file(self) -> None:
        output = self.root / "out" / "herd.bin"
        self.bake_file(self.manifest(), self.herd_config(), output)
        data = output.read_bytes()
        sheet = write_contact_sheet(data, self.display, self.root / "previews" / "moods.png")
        herd_sheet = write_herd_sheet(data, self.display, self.root / "previews" / "herd.png")
        gif = write_herd_gif(data, self.display, self.root / "previews" / "herd.gif", "working idle -")
        for path in (sheet, herd_sheet, gif):
            self.assertGreater(path.stat().st_size, 0)
        with pil_image().open(gif) as opened:
            self.assertEqual(opened.size, (self.display.width * 2, self.display.height * 2))
        plain = self.root / "out" / "plain.bin"
        PngArtBaker().bake(self.manifest(name="m2"), self.states, self.config, plain, ROOMY)
        with self.assertRaises(ArtError):
            write_herd_sheet(plain.read_bytes(), self.display, self.root / "previews" / "none.png")


class BakeCliHerdTests(_HerdCase):
    def run_cli(self, herd: Optional[Mapping[str, Any]], *args: str) -> tuple[int, str, str]:
        config_dir = self.root / "config dir"
        write_display_yaml(config_dir, SMALL)
        shutil.copy(FIXTURE_STATES_YAML, config_dir / "states.yaml")
        herd_yaml = config_dir / "herd.yaml"
        if herd is None:
            if herd_yaml.exists():
                herd_yaml.unlink()
        else:
            herd_yaml.write_text(yaml.safe_dump(herd, sort_keys=False), encoding="utf-8", newline="\n")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"DESKBUDDY_CONFIG_DIR": str(config_dir)}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bake_main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_herd_on_off_and_no_herd(self) -> None:
        manifest = self.manifest().source
        disabled: dict[str, Any] = yaml.safe_load(yaml.safe_dump(HERD))
        disabled["herd"]["enabled"] = False
        outputs: dict[str, bytes] = {}
        for label, herd, extra in (("on", HERD, ()), ("no-herd", HERD, ("--no-herd",)),
                                   ("disabled", disabled, ()), ("absent", None, ())):
            output = self.root / "cli out" / f"{label}.bin"
            code, out, err = self.run_cli(herd, "--manifest", str(manifest), "--output", str(output),
                                          "--no-preview", *extra)
            self.assertEqual(code, 0, err)
            outputs[label] = output.read_bytes()
            if label == "on":
                info = parse_herd(split_art(outputs[label], self.display.pixel_count)[1] or b"")
                for needle in ("herd:", f"{info.total_bytes:,} bytes", f"{info.frame_count} unique sprites",
                               "8x6, 16x12", f"= {len(outputs[label]):,} bytes"):
                    self.assertIn(needle, out)
            else:
                self.assertIn("herd: none", out)
        self.assertNotEqual(outputs["on"], outputs["no-herd"])
        self.assertEqual(outputs["no-herd"], outputs["disabled"])
        self.assertEqual(outputs["no-herd"], outputs["absent"])
        parse_blob(outputs["no-herd"], self.display.pixel_count)

    def test_herd_naming_a_missing_animation_fails_in_one_line(self) -> None:
        manifest = self.manifest().source
        broken: dict[str, Any] = yaml.safe_load(yaml.safe_dump(HERD))
        broken["herd"]["states"]["night"] = "sleep"
        output = self.root / "cli out" / "broken.bin"
        code, _, err = self.run_cli(broken, "--manifest", str(manifest), "--output", str(output), "--no-preview")
        self.assertEqual(code, 1)
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn("sleep", err)
        self.assertFalse(output.exists())


class ComposeHerdTests(_HerdCase):
    """compose_herd on a hand-built section, so the expected pixels are known exactly."""

    KEY = 0x0001
    RED = rgb565(220, 30, 30)
    GREEN = rgb565(30, 200, 60)

    def section(self, slots: Sequence[tuple[int, int, int]]) -> tuple[HerdBlobInfo, tuple[HerdFrame, ...]]:
        back = encode_sprite(0, 0, 4, 4, [self.RED] * 16)
        front = encode_sprite(1, 1, 3, 3, [self.GREEN] * 4 + [self.KEY] + [self.GREEN] * 4)  # hole in the middle
        empty = encode_sprite(0, 0, 0, 0, [])
        sequences = [[[0], [0], [0], [0], [2]], [[1], [1, 2], [1], [1], [2]]]
        return herd_sprites(build_herd(self.display.fps, 1, self.KEY, [(4, 4), (5, 5)], slots, HERD_STATES,
                                       sequences, [back, front, empty]))

    def test_back_to_front_with_key_holes(self) -> None:
        # Slot 0 is the front layer but listed first: draw order must still put it on top.
        info, sprites = self.section([(1, 2, 2), (0, 3, 3)])
        grid = compose_herd(info, sprites, ["idle", "idle"], 0, self.display)
        background = rgb565(*self.display.background)
        self.assertEqual(grid.shape, (self.display.height, self.display.width))
        self.assertEqual(int(grid[0, 0]), background)
        self.assertEqual(int(grid[3, 3]), self.GREEN, "front deer overwrites the back deer")
        self.assertEqual(int(grid[4, 4]), self.RED, "the key shows the back deer through the hole")
        self.assertEqual(int(grid[6, 6]), self.RED, "back deer outside the front box")
        self.assertEqual(int(grid[2, 2]), background, "front box starts at slot + sprite offset")

    def test_states_ticks_and_empty_slots(self) -> None:
        info, sprites = self.section([(1, 2, 2), (0, 3, 3)])
        background = rgb565(*self.display.background)
        working_odd = compose_herd(info, sprites, ["working"], 1, self.display)
        self.assertEqual(int(working_odd[3, 3]), background, "tick 1 of working is the empty sprite")
        working_wrapped = compose_herd(info, sprites, ["working"], 2, self.display)
        self.assertEqual(int(working_wrapped[3, 3]), self.GREEN, "ticks wrap around the sequence")
        only_back = compose_herd(info, sprites, ["-", "idle"], 0, self.display)
        self.assertEqual(int(only_back[3, 3]), self.RED)
        nothing = compose_herd(info, sprites, [], 0, self.display)
        self.assertTrue((nothing == background).all())
        with self.assertRaises(ArtError):
            compose_herd(info, sprites, ["idle", "idle", "idle"], 0, self.display)

    def test_clips_cells_off_the_panel(self) -> None:
        width, height = self.display.width, self.display.height
        info, sprites = self.section([(1, -2, -2), (0, width - 2, height - 2)])
        grid = compose_herd(info, sprites, ["idle", "idle"], 0, self.display)
        self.assertEqual(int(grid[1, 1]), self.GREEN)
        self.assertEqual(int(grid[0, 0]), rgb565(*self.display.background), "the key hole, clipped")
        self.assertEqual(int(grid[height - 1, width - 1]), self.RED)
        info, sprites = self.section([(1, width + 5, 0), (0, -10, -10)])
        grid = compose_herd(info, sprites, ["idle", "idle"], 0, self.display)
        self.assertTrue((grid == rgb565(*self.display.background)).all())

    def test_lineups(self) -> None:
        info, _ = self.section([(1, 0, 0), (0, 5, 5)])
        labels = [label for label, _ in herd_lineups(info)]
        self.assertEqual(labels[:3], ["idle idle", "working working", "working idle"])
        self.assertEqual(len(labels), len(set(labels)))
        self.assertEqual(parse_lineup("working -", info), ("working", None))
        for bad in ("idle idle idle", "idle sideways"):
            with self.assertRaises(ArtError):
                parse_lineup(bad, info)


if __name__ == "__main__":
    unittest.main()
