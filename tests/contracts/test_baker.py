"""Contract: ArtBaker. Mixin only; work package E applies it to the real baker.

Every test bakes for a 20x16 panel at 12 fps with a non-black background, so a baker that
assumes the real panel, the real fps or black cannot pass.
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from deskbuddy.config import (
    REQUIRED_MOODS,
    AppConfig,
    ArtManifest,
    StatesConfig,
    load_art_manifest,
    load_states,
)
from deskbuddy.contracts import ArtBaker, BakeReport, SequenceKind
from deskbuddy.errors import ArtBudgetExceeded, ArtError
from deskbuddy.art.lumpbin import decode_frame, frame_offsets, parse_blob, rgb565, rgb565_to_rgb
from tests.contracts.support import FIXTURE_STATES_YAML, small_config, write_manifest, write_png_sequence

RED = (220, 30, 30, 255)
GREEN = (30, 200, 60, 255)
BLUE = (30, 60, 220, 255)
YELLOW = (230, 210, 40, 255)
MAGENTA = (255, 0, 255, 255)
CLEAR = (0, 0, 0, 0)
ROOMY = 10_000_000


class ArtBakerContract:
    """Subclass (also a unittest.TestCase) provides make_baker() -> ArtBaker."""

    def make_baker(self) -> ArtBaker:
        raise NotImplementedError

    def setUp(self: Any) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db bake ")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "art set"
        self.root.mkdir()
        self.config = small_config(self.root / "cfg")
        self.states = load_states(FIXTURE_STATES_YAML)
        self.output = self.root / "out dir" / "deer.bin"
        self.baker = self.make_baker()

    # ---- helpers

    def sources(
        self: Any,
        idle: Sequence[tuple[int, int, int, int]] = (RED, GREEN, BLUE),
        run: Sequence[tuple[int, int, int, int]] = (YELLOW, BLUE),
        idle_fps: Optional[float] = None,
        gradient: bool = False,
        idle_names: Optional[Sequence[str]] = None,
    ) -> ArtManifest:
        write_png_sequence(self.root / "idle", idle, gradient=gradient, names=idle_names)
        write_png_sequence(self.root / "run", run, gradient=gradient)
        idle_entry: dict[str, Any] = {"name": "idle", "source_dir": "idle"}
        if idle_fps is not None:
            idle_entry["fps"] = idle_fps
        path = write_manifest(self.root, [idle_entry, {"name": "run", "source_dir": "run"}])
        return load_art_manifest(path, self.config.display)

    def bake(self: Any, manifest: ArtManifest, config: Optional[AppConfig] = None,
             partition_size: int = ROOMY, preview: Optional[Path] = None) -> BakeReport:
        return self.baker.bake(manifest, self.states, config or self.config, self.output, partition_size, preview)

    def with_config(self: Any, overrides: Mapping[str, Any], name: str) -> AppConfig:
        return small_config(self.root / name, overrides)

    def frame(self: Any, index: int, config: Optional[AppConfig] = None) -> list[int]:
        data = self.output.read_bytes()
        pixels, _ = decode_frame(data, frame_offsets(data)[index], (config or self.config).display.pixel_count)
        return pixels

    def pixel(self: Any, frame: list[int], x: int, y: int) -> tuple[int, int, int]:
        return rgb565_to_rgb(frame[y * self.config.display.width + x])

    # ---- structure

    def test_is_an_art_baker(self: Any) -> None:
        self.assertIsInstance(self.baker, ArtBaker)

    def test_blob_has_all_ten_moods_each_with_one_loop(self: Any) -> None:
        report = self.bake(self.sources())
        info = parse_blob(self.output.read_bytes(), self.config.display.pixel_count)
        self.assertEqual(report.blob, info)
        self.assertEqual(info.moods, REQUIRED_MOODS)
        self.assertEqual(info.fps, self.config.display.fps)
        self.assertEqual(len(info.sequences), len(REQUIRED_MOODS))
        for mood, sequence in zip(REQUIRED_MOODS, info.sequences):
            self.assertIs(sequence.kind, SequenceKind.LOOP)
            self.assertEqual((sequence.name, sequence.from_mood, sequence.to_mood), (mood, mood, mood))
        states: StatesConfig = self.states
        for mood, base in zip(info.moods, info.mood_bases):
            self.assertEqual(info.moods[base], states.mood(mood).base, mood)

    def test_report_describes_the_bake(self: Any) -> None:
        report = self.bake(self.sources())
        self.assertEqual(report.output, self.output)
        self.assertEqual(report.budget_bytes, self.config.art.budget_bytes)
        self.assertEqual(report.blob.total_bytes, self.output.stat().st_size)
        self.assertEqual(report.headroom_bytes, report.budget_bytes - report.blob.total_bytes)
        self.assertEqual(report.palette_size, self.config.art.palette_ladder[0])
        self.assertEqual([a.palette_size for a in report.attempts], [self.config.art.palette_ladder[0]])
        self.assertTrue(report.attempts[0].fits)
        self.assertEqual(dict(report.source_frames), {"idle": 3, "run": 2})
        self.assertEqual(report.placeholders, self.states.placeholders)
        self.assertIsNone(report.preview)

    def test_moods_sharing_an_animation_share_frames(self: Any) -> None:
        info = self.bake(self.sources()).blob
        self.assertEqual(info.loop_for("longhaul").frame_indices, info.loop_for("working").frame_indices)
        self.assertEqual(info.loop_for("awake").frame_indices, info.loop_for("idle").frame_indices)
        self.assertEqual(info.loop_for("letter").frame_indices, info.loop_for("idle").frame_indices)

    def test_effects_produce_their_own_frames(self: Any) -> None:
        info = self.bake(self.sources()).blob
        idle = set(info.loop_for("idle").frame_indices)
        for mood in ("alert", "waiting", "night"):
            self.assertTrue(set(info.loop_for(mood).frame_indices) - idle, f"{mood} looks identical to idle")
        self.assertTrue(set(info.loop_for("done").frame_indices) - set(info.loop_for("working").frame_indices))

    def test_deterministic(self: Any) -> None:
        manifest = self.sources(gradient=True)
        self.bake(manifest)
        first = self.output.read_bytes()
        self.bake(manifest)
        self.assertEqual(self.output.read_bytes(), first)

    # ---- timing

    def test_same_fps_plays_each_source_frame_once(self: Any) -> None:
        info = self.bake(self.sources()).blob
        loop = info.loop_for("idle").frame_indices
        self.assertEqual(len(loop), 3)
        self.assertEqual(len(set(loop)), 3)

    def test_slower_source_repeats_frames_to_keep_its_duration(self: Any) -> None:
        info = self.bake(self.sources(idle_fps=self.config.display.fps / 2)).blob
        loop = info.loop_for("idle").frame_indices
        self.assertEqual(len(loop), 6)
        self.assertEqual(loop[0::2], loop[1::2])
        self.assertEqual(len(set(loop)), 3)

    def test_faster_source_skips_frames(self: Any) -> None:
        colours = (RED, GREEN, BLUE, YELLOW, RED, GREEN)
        info = self.bake(self.sources(idle=colours, idle_fps=self.config.display.fps * 2)).blob
        self.assertEqual(len(info.loop_for("idle").frame_indices), 3)

    def test_natural_file_order(self: Any) -> None:
        manifest = self.sources(idle=(RED, BLUE), idle_names=("frame_2.png", "frame_10.png"))
        info = self.bake(manifest).blob
        first, second = info.loop_for("idle").frame_indices
        centre_x, centre_y = self.config.display.width // 2, self.config.display.height // 2
        red = self.pixel(self.frame(first), centre_x, centre_y)
        blue = self.pixel(self.frame(second), centre_x, centre_y)
        self.assertGreater(red[0], red[2])
        self.assertGreater(blue[2], blue[0])

    # ---- geometry and colour

    def test_safe_area_and_background_come_from_config(self: Any) -> None:
        info = self.bake(self.sources(idle=(RED,))).blob
        frame = self.frame(info.loop_for("idle").frame_indices[0])
        display = self.config.display
        background = rgb565_to_rgb(rgb565(*display.background))
        left, top, right, bottom = display.safe_box
        for x, y in ((0, 0), (display.width - 1, 0), (0, display.height - 1),
                     (display.width - 1, display.height - 1), (left - 1, top), (right, bottom - 1)):
            self.assertEqual(self.pixel(frame, x, y), background, (x, y))
        centre = self.pixel(frame, (left + right) // 2, (top + bottom) // 2)
        self.assertGreater(centre[0], 150)
        self.assertLess(centre[1], 90)

    def test_contain_keeps_the_aspect_ratio(self: Any) -> None:
        # 40x32 source into a 16x12 safe box: contain gives 15x12, so the box's side columns stay background.
        info = self.bake(self.sources(idle=(RED,))).blob
        frame = self.frame(info.loop_for("idle").frame_indices[0])
        display = self.config.display
        left, top, right, bottom = display.safe_box
        background = rgb565_to_rgb(rgb565(*display.background))
        middle_row = (top + bottom) // 2
        row = [self.pixel(frame, x, middle_row) for x in range(left, right)]
        self.assertIn(background, (row[0], row[-1]))
        self.assertEqual(sum(1 for colour in row if colour != background), 15)

    def test_cover_fills_the_safe_area(self: Any) -> None:
        config = self.with_config({"art.fit": "cover"}, "cfg cover")
        info = self.bake(self.sources(idle=(RED,)), config=config).blob
        frame = self.frame(info.loop_for("idle").frame_indices[0], config)
        left, top, right, bottom = config.display.safe_box
        background = rgb565_to_rgb(rgb565(*config.display.background))
        for x, y in ((left, top), (right - 1, top), (left, bottom - 1), (right - 1, bottom - 1)):
            self.assertNotEqual(self.pixel(frame, x, y), background, (x, y))
        self.assertEqual(self.pixel(frame, left - 1, top), background)

    def test_manifest_offset_moves_the_art(self: Any) -> None:
        # 40x32 source, contain scale 0.375: an offset of [8, -8] source pixels is 3 right, 3 up.
        display = self.config.display
        background = rgb565_to_rgb(rgb565(*display.background))

        def red_box(offset: Optional[list[float]]) -> tuple[int, int, int, int]:
            write_png_sequence(self.root / "idle", (RED,))
            write_png_sequence(self.root / "run", (YELLOW,))
            idle: dict[str, Any] = {"name": "idle", "source_dir": "idle"}
            if offset is not None:
                idle["offset"] = offset
            path = write_manifest(self.root, [idle, {"name": "run", "source_dir": "run"}])
            info = self.bake(load_art_manifest(path, display)).blob
            frame = self.frame(info.loop_for("idle").frame_indices[0])
            hits = [(x, y) for y in range(display.height) for x in range(display.width)
                    if self.pixel(frame, x, y) != background]
            xs, ys = [x for x, _ in hits], [y for _, y in hits]
            return (min(xs), min(ys), max(xs), max(ys))

        plain = red_box(None)
        moved = red_box([8, -8])
        self.assertEqual(moved[0], plain[0] + 3)
        self.assertEqual(moved[2], min(plain[2] + 3, display.width - 1))
        self.assertEqual(moved[1], max(plain[1] - 3, 0))
        self.assertEqual(red_box([0, 0]), plain)

    def test_transparency_shows_the_background(self: Any) -> None:
        info = self.bake(self.sources(idle=(CLEAR,))).blob
        frame = self.frame(info.loop_for("idle").frame_indices[0])
        self.assertEqual(set(frame), {rgb565(*self.config.display.background)})

    def test_near_black_snaps_to_the_background(self: Any) -> None:
        threshold = self.config.art.black_threshold
        info = self.bake(self.sources(idle=((threshold, threshold - 1, 0, 255),))).blob
        frame = self.frame(info.loop_for("idle").frame_indices[0])
        self.assertEqual(set(frame), {rgb565(*self.config.display.background)})

    def test_tint_hazard_is_counted(self: Any) -> None:
        self.assertEqual(self.bake(self.sources(idle=(GREEN,), run=(YELLOW,))).tint_hazard_pixels, 0)
        self.assertGreater(self.bake(self.sources(idle=(MAGENTA,), run=(YELLOW,))).tint_hazard_pixels, 0)

    # ---- budget

    def test_over_budget_fails_loudly_and_writes_nothing(self: Any) -> None:
        config = self.with_config({"art.budget_bytes": 60}, "cfg tiny")
        with self.assertRaises(ArtBudgetExceeded) as caught:
            self.bake(self.sources(gradient=True), config=config)
        error = caught.exception
        self.assertEqual(error.budget_bytes, 60)
        self.assertGreater(error.actual_bytes, 60)
        self.assertEqual(error.over_by, error.actual_bytes - 60)
        self.assertIn(str(error.actual_bytes), str(error))
        self.assertIn("60", str(error))
        self.assertFalse(self.output.exists())

    def test_partition_size_is_also_a_limit(self: Any) -> None:
        with self.assertRaises(ArtBudgetExceeded) as caught:
            self.bake(self.sources(gradient=True), partition_size=60)
        self.assertEqual(caught.exception.budget_bytes, 60)
        self.assertFalse(self.output.exists())

    def test_ladder_steps_down_until_it_fits(self: Any) -> None:
        manifest = self.sources(gradient=True)
        large, small = self.config.art.palette_ladder
        size_large = self.bake(manifest, config=self.with_config({"art.palette_ladder": [large]}, "cfg l")).blob.total_bytes
        size_small = self.bake(manifest, config=self.with_config({"art.palette_ladder": [small]}, "cfg s")).blob.total_bytes
        self.assertLess(size_small, size_large, "fewer colours must give longer runs on a gradient")
        config = self.with_config({"art.budget_bytes": size_large - 1}, "cfg step")
        report = self.bake(manifest, config=config)
        self.assertEqual(report.palette_size, small)
        self.assertEqual([(a.palette_size, a.fits) for a in report.attempts], [(large, False), (small, True)])
        self.assertEqual(report.attempts[0].total_bytes, size_large)
        self.assertEqual(report.blob.total_bytes, size_small)

    # ---- inputs and outputs

    def test_missing_or_empty_source_folder(self: Any) -> None:
        manifest = self.sources()
        for png in (self.root / "run").iterdir():
            png.unlink()
        with self.assertRaises(ArtError) as caught:
            self.bake(manifest)
        self.assertIn("run", str(caught.exception))
        (self.root / "run").rmdir()
        with self.assertRaises(ArtError):
            self.bake(manifest)
        self.assertFalse(self.output.exists())

    def test_states_naming_an_unknown_animation(self: Any) -> None:
        write_png_sequence(self.root / "idle", (RED,))
        manifest = load_art_manifest(write_manifest(self.root, [{"name": "idle", "source_dir": "idle"}]),
                                     self.config.display)
        with self.assertRaises(ArtError) as caught:
            self.bake(manifest)
        self.assertIn("run", str(caught.exception))

    def test_preview_is_written_when_asked(self: Any) -> None:
        from PIL import Image

        preview = self.root / "out dir" / "deer preview.png"
        report = self.bake(self.sources(), preview=preview)
        self.assertEqual(report.preview, preview)
        with Image.open(preview) as image:
            self.assertEqual(image.format, "PNG")
            self.assertGreaterEqual(image.width, self.config.display.width)

    def test_output_folder_is_created_and_no_temp_file_is_left(self: Any) -> None:
        self.bake(self.sources())
        self.assertEqual([path.name for path in self.output.parent.iterdir()], ["deer.bin"])
