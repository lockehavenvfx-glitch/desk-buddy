"""Work package E: PngArtBaker, effects, preview, stand-in and the bake CLI."""
from __future__ import annotations

import contextlib
import io
import os
import random
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from deskbuddy.art.bake import PngArtBaker, encode_frame_fast, main as bake_main, natural_key, source_index, tick_count
from deskbuddy.art.effects import apply_effect, effect_phase, footprint_mask, stretched_cycles
from deskbuddy.art.lumpbin import decode_frame, encode_frame, frame_offsets, parse_blob, rgb565, tint_would_recolour
from deskbuddy.art.preview import write_contact_sheet, write_loop_gif
from deskbuddy.config import EffectSpec, load_art_manifest, load_states
from deskbuddy.contracts import ArtBaker
from tests.contracts.support import (
    FIXTURE_STATES_YAML,
    SMALL,
    UPSTREAM_BLOB,
    small_config,
    write_display_yaml,
    write_manifest,
    write_png_sequence,
)
from tests.contracts.test_baker import ArtBakerContract

RED = (220, 30, 30, 255)
GREEN = (30, 200, 60, 255)
BLUE = (30, 60, 220, 255)
YELLOW = (230, 210, 40, 255)


class PngArtBakerContractTest(ArtBakerContract, unittest.TestCase):
    def make_baker(self) -> ArtBaker:
        return PngArtBaker()


class _TempCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="db port bake ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "with space"
        self.root.mkdir()
        self.config = small_config(self.root / "cfg")
        self.display = self.config.display

    def bake_small(self, idle: Any = (RED, GREEN, BLUE), run: Any = (YELLOW, BLUE), gradient: bool = False) -> bytes:
        write_png_sequence(self.root / "idle", idle, gradient=gradient)
        write_png_sequence(self.root / "run", run, gradient=gradient)
        path = write_manifest(self.root, [{"name": "idle", "source_dir": "idle"}, {"name": "run", "source_dir": "run"}])
        manifest = load_art_manifest(path, self.display)
        output = self.root / "out" / "blob.bin"
        PngArtBaker().bake(manifest, load_states(FIXTURE_STATES_YAML), self.config, output, 10_000_000)
        return output.read_bytes()


class EffectTests(_TempCase):
    def frame(self, colour: tuple[int, int, int]) -> Any:
        import numpy as np

        frame = np.zeros((self.display.height, self.display.width, 3), dtype=np.uint8)
        frame[:, :] = self.display.background
        left, top, right, bottom = self.display.safe_box
        frame[top:bottom, left:right] = colour
        return frame

    def outside_safe_box(self) -> Any:
        return ~footprint_mask(self.display, self.display.safe_box, 0)

    def test_period_is_stretched_to_divide_the_loop(self) -> None:
        self.assertEqual(stretched_cycles(48, 24), 2)
        self.assertEqual(stretched_cycles(3, 24), 1)
        self.assertEqual(stretched_cycles(50, 12), 4)        # period 12.5
        spec = EffectSpec("brighten_pulse", {"period_frames": 12, "gain": 1.5})
        phases = [effect_phase(spec, tick, 50) for tick in range(50)]
        self.assertEqual(phases[0], 0.0)
        self.assertAlmostEqual(phases[1], 4 / 50)
        self.assertEqual(effect_phase(spec, 50, 50), 0.0)   # seamless wrap

    def test_dim_scales_content_only_inside_the_safe_box(self) -> None:
        frame = self.frame((200, 100, 50))
        out = apply_effect(frame, EffectSpec("dim", {"factor": 0.5}), self.display, 0, 1)
        left, top, _, _ = self.display.safe_box
        self.assertEqual(tuple(int(v) for v in out[top, left]), (100, 50, 25))
        outside = self.outside_safe_box()
        self.assertTrue((out[outside] == frame[outside]).all())

    def test_brighten_pulse_rises_and_returns(self) -> None:
        frame = self.frame((100, 100, 100))
        spec = EffectSpec("brighten_pulse", {"period_frames": 4, "gain": 1.5})
        left, top, _, _ = self.display.safe_box
        values = [int(apply_effect(frame, spec, self.display, tick, 4)[top, left, 0]) for tick in range(4)]
        self.assertEqual(values, [100, 125, 150, 125])

    def test_brighten_leaves_background_pixels_alone(self) -> None:
        import numpy as np

        frame = np.zeros((self.display.height, self.display.width, 3), dtype=np.uint8)
        frame[:, :] = self.display.background
        out = apply_effect(frame, EffectSpec("brighten_pulse", {"period_frames": 2, "gain": 2.0}), self.display, 1, 2)
        self.assertTrue((out == frame).all())

    def test_pulse_border_band_and_colour(self) -> None:
        config = small_config(self.root / "wide", {"display.width": 40, "display.height": 30})
        display = config.display
        import numpy as np

        frame = np.zeros((display.height, display.width, 3), dtype=np.uint8)
        frame[:, :] = display.background
        spec = EffectSpec("pulse_border", {"color": "#FFB547", "period_frames": 2, "width": 3})
        quiet = apply_effect(frame, spec, display, 0, 2)
        peak = apply_effect(frame, spec, display, 1, 2)
        self.assertTrue((quiet == frame).all())
        left, top, right, bottom = display.safe_box
        mid_y = (top + bottom) // 2
        self.assertEqual(tuple(int(v) for v in peak[mid_y, left]), (0xFF, 0xB5, 0x47))
        self.assertEqual(tuple(int(v) for v in peak[mid_y, left + 2]), (0xFF, 0xB5, 0x47))
        self.assertTrue((peak[mid_y, left + 3] == frame[mid_y, left + 3]).all())
        self.assertTrue((peak[(display.height - 1) // 2, (left + right) // 2] == frame[0, 0]).all())
        outside = ~footprint_mask(display, display.safe_box, 0)
        self.assertTrue((peak[outside] == frame[outside]).all())

    def test_bad_parameter_is_an_art_error(self) -> None:
        from deskbuddy.errors import ArtError

        with self.assertRaises(ArtError):
            apply_effect(self.frame((1, 2, 3)), EffectSpec("dim", {"factor": "lots"}), self.display, 0, 1)


class TimingAndOrderTests(unittest.TestCase):
    def test_tick_formula(self) -> None:
        self.assertEqual(tick_count(48, 12.0, 24), 96)
        self.assertEqual([source_index(t, 48, 12.0, 24) for t in range(4)], [0, 0, 1, 1])
        self.assertEqual(tick_count(5, 30.0, 24), 4)
        self.assertEqual(tick_count(1, 60.0, 24), 1)

    def test_natural_key(self) -> None:
        names = ["frame_10.png", "frame_2.png", "frame_1.png"]
        self.assertEqual(sorted(names, key=natural_key), ["frame_1.png", "frame_2.png", "frame_10.png"])


class EncoderIdentityTests(unittest.TestCase):
    def test_numpy_encoder_matches_reference(self) -> None:
        import numpy as np

        rng = random.Random(7)
        cases: list[list[int]] = [[5], [5] * 255, [5] * 256, [5] * 511, [5] * 765 + [6], [1, 2, 3, 3, 3]]
        for _ in range(40):
            pixels: list[int] = []
            while len(pixels) < 3000:
                pixels.extend([rng.choice((0, 1, 0xFFFF, rng.randrange(65536)))] * rng.choice((1, 2, 7, 254, 255, 256, 600)))
            cases.append(pixels)
        for pixels in cases:
            self.assertEqual(encode_frame_fast(np.array(pixels, dtype=np.uint16)), encode_frame(pixels))


class QuantizationTests(_TempCase):
    def test_background_survives_quantization_exactly(self) -> None:
        data = self.bake_small(gradient=True)
        info = parse_blob(data, self.display.pixel_count)
        background = rgb565(*self.display.background)
        starts = frame_offsets(data)
        for index in range(info.frame_count):
            pixels, _ = decode_frame(data, starts[index], self.display.pixel_count)
            self.assertEqual(pixels[0], background)
            self.assertEqual(pixels[-1], background)
        # The gradient used the whole ladder size and the background still kept its exact value.
        colours = {value for index in range(info.frame_count)
                   for value in decode_frame(data, starts[index], self.display.pixel_count)[0]}
        self.assertIn(background, colours)
        self.assertLessEqual(len(colours), self.config.art.palette_ladder[0])


class PreviewTests(_TempCase):
    def test_contact_sheet_from_a_small_blob(self) -> None:
        from PIL import Image

        data = self.bake_small()
        out = write_contact_sheet(data, self.display, self.root / "sheet dir" / "sheet.png")
        with Image.open(out) as image:
            self.assertEqual(image.format, "PNG")
            self.assertGreater(image.width, self.display.width * 3)
            self.assertGreater(image.height, self.display.height * 10)

    def test_gif_has_one_frame_per_tick(self) -> None:
        from PIL import Image

        data = self.bake_small(idle=(RED, GREEN, BLUE, YELLOW))
        info = parse_blob(data, self.display.pixel_count)
        loop = info.loop_for("alert").frame_indices
        self.assertTrue(all(a != b for a, b in zip(loop, loop[1:])))
        out = write_loop_gif(data, self.display, self.root / "alert.gif", "alert", scale=3)
        with Image.open(out) as image:
            self.assertEqual(getattr(image, "n_frames", 1), len(loop))
            self.assertEqual(image.size, (self.display.width * 3, self.display.height * 3))
            total = 0
            for index in range(len(loop)):
                image.seek(index)
                total += int(image.info.get("duration", 0))
        self.assertAlmostEqual(total, len(loop) * 1000 / info.fps, delta=10)

    @unittest.skipUnless(UPSTREAM_BLOB.exists(), "upstream blob not present")
    def test_contact_sheet_from_the_upstream_blob(self) -> None:
        from PIL import Image

        from tests.contracts.support import real_config

        display = real_config().display
        out = write_contact_sheet(UPSTREAM_BLOB.read_bytes(), display, self.root / "lump.png", max_per_row=4)
        with Image.open(out) as image:
            self.assertEqual(image.format, "PNG")
            self.assertGreaterEqual(image.width, display.width * 4)
            self.assertGreaterEqual(image.height, display.height * 10)


class StandinTests(unittest.TestCase):
    def test_standin_frames_and_manifest(self) -> None:
        import numpy as np
        from PIL import Image

        from deskbuddy.art import standin

        with tempfile.TemporaryDirectory(prefix="db standin ") as folder:
            root = Path(folder) / "stand in"
            with mock.patch.object(standin, "IDLE_FRAMES", 3), mock.patch.object(standin, "RUN_FRAMES", 2):
                manifest_path = standin.write_standin(root)
            self.assertEqual(len(list((root / "idle").glob("*.png"))), 3)
            with Image.open(root / "run" / "frame_0001.png") as image:
                self.assertEqual(image.size, (standin.CANVAS, standin.CANVAS))
                rgba = np.array(image.convert("RGBA"))
            self.assertEqual(int(rgba[-1, -1, 3]), 0)
            opaque = rgba[rgba[:, :, 3] == 255][:, :3]
            colours = {tuple(int(v) for v in row) for row in np.unique(opaque, axis=0)}
            hazards = [c for c in colours if tint_would_recolour(rgb565(*c))]
            self.assertEqual(hazards, [], "stand-in uses pink/magenta-like colours")
            text = manifest_path.read_text(encoding="utf-8")
            self.assertIn("STAND-IN", text)
            self.assertIn("body_tint: false", text)


class BakeCliTests(_TempCase):
    def run_cli(self, *args: str) -> tuple[int, str, str]:
        config_dir = self.root / "config dir"
        write_display_yaml(config_dir, SMALL)
        shutil.copy(FIXTURE_STATES_YAML, config_dir / "states.yaml")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"DESKBUDDY_CONFIG_DIR": str(config_dir)}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bake_main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_cli_bakes_and_reports(self) -> None:
        write_png_sequence(self.root / "idle", (RED, GREEN))
        write_png_sequence(self.root / "run", (YELLOW,))
        manifest = write_manifest(self.root, [{"name": "idle", "source_dir": "idle"}, {"name": "run", "source_dir": "run"}])
        output = self.root / "out dir" / "cli.bin"
        code, out, err = self.run_cli("--manifest", str(manifest), "--output", str(output))
        self.assertEqual(code, 0, err)
        self.assertTrue(output.exists())
        self.assertTrue((self.root / "out dir" / "cli_preview.png").exists())
        for needle in ("idle: 2", "run: 1", "unique frames", "palette kept: 8", "headroom",
                       "tint-hazard pixels", "not yet created", "alert"):
            self.assertIn(needle, out)

    def test_cli_error_is_one_line_and_exit_1(self) -> None:
        manifest = write_manifest(self.root, [{"name": "idle", "source_dir": "missing"},
                                              {"name": "run", "source_dir": "missing"}])
        code, out, err = self.run_cli("--manifest", str(manifest), "--output", str(self.root / "x.bin"), "--no-preview")
        self.assertEqual(code, 1)
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertFalse((self.root / "x.bin").exists())

    def test_cli_lump_set_does_not_bake(self) -> None:
        code, out, _ = self.run_cli("--set", "lump")
        self.assertEqual(code, 0)
        self.assertIn("used as is", out)


if __name__ == "__main__":
    unittest.main()
