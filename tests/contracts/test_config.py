"""Contract: the YAML schema (config/display.yaml, config/states.yaml, art manifests, partitions)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from deskbuddy.config import (
    FIRMWARE_MAX_MOODS,
    REQUIRED_MOODS,
    load_app_config,
    load_art_manifest,
    load_states,
    parse_colour,
    read_partition,
)
from deskbuddy.errors import ConfigError
from tests.contracts.support import (
    FIXTURE_STATES_YAML,
    PARTITIONS_CSV,
    REAL_STATES_YAML,
    real_config,
    small_config,
    write_display_yaml,
    write_manifest,
)


class RealFiles(unittest.TestCase):
    """The files in the repo load, and agree with the firmware's partition table."""

    def test_display_yaml_loads(self) -> None:
        config = real_config()
        self.assertEqual(config.display.pixel_count, config.display.width * config.display.height)
        self.assertEqual(config.display.pixel_format, "rgb565")
        self.assertIn(config.art.active, config.art.outputs)

    def test_budget_fits_the_partition(self) -> None:
        config = real_config()
        partition = read_partition(PARTITIONS_CSV, config.art.partition_name)
        self.assertLessEqual(config.art.budget_bytes, partition.size)
        self.assertGreater(partition.offset, 0)

    def test_states_yaml_maps_every_mood(self) -> None:
        states = load_states(REAL_STATES_YAML)
        self.assertEqual(tuple(spec.name for spec in states.moods), REQUIRED_MOODS)
        self.assertLessEqual(len(states.moods), FIRMWARE_MAX_MOODS)
        self.assertEqual(states.mood("waiting").base, "alert")
        self.assertEqual(states.mood("longhaul").base, "working")
        self.assertEqual(states.mood("idle").base, "idle")

    def test_states_yaml_default_mapping(self) -> None:
        states = load_states(REAL_STATES_YAML)
        self.assertEqual(states.mood("idle").animation, "idle")
        self.assertEqual(states.mood("working").animation, "run")
        self.assertNotIn("idle", states.placeholders)
        self.assertNotIn("working", states.placeholders)
        self.assertLessEqual({"idle", "run"}, set(states.animations_used))

    def test_states_yaml_only_uses_animations_the_active_art_has(self) -> None:
        config = real_config()
        if config.art.active == "lump":
            self.skipTest("the upstream blob is not baked from a manifest")
        manifest = load_art_manifest(REAL_STATES_YAML.parents[1] / "art" / config.art.active / "manifest.yaml",
                                     config.display)
        known = {animation.name for animation in manifest.animations}
        self.assertLessEqual(set(load_states(REAL_STATES_YAML).animations_used), known)

    def test_fixture_mapping_is_the_placeholder_set(self) -> None:
        states = load_states(FIXTURE_STATES_YAML)
        self.assertEqual(set(states.animations_used), {"idle", "run"})
        self.assertIn("alert", states.placeholders)
        self.assertIn("done", states.placeholders)

    def test_bridge_url(self) -> None:
        bridge = real_config().bridge
        self.assertEqual(bridge.url("/hook"), f"http://{bridge.http_host}:{bridge.http_port}/hook")


class DisplayValidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db cfg ")
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name)

    def bad(self, overrides: dict[str, object], mentions: str) -> None:
        path = write_display_yaml(self.folder, overrides)
        with self.assertRaises(ConfigError) as caught:
            load_app_config(path)
        self.assertIn(mentions, str(caught.exception))
        self.assertIn("display.yaml", str(caught.exception))

    def test_overrides_are_read_not_defaulted(self) -> None:
        config = small_config(self.folder)
        self.assertEqual((config.display.width, config.display.height), (20, 16))
        self.assertEqual(config.display.pixel_count, 320)
        self.assertEqual(config.display.fps, 12)
        self.assertEqual(config.display.background, (0x10, 0x20, 0x30))
        self.assertEqual(config.display.safe_box, (2, 1, 18, 13))
        self.assertEqual(config.art.palette_ladder, (8, 4))

    def test_rejects_bad_values(self) -> None:
        self.bad({"display.width": 0}, "display.width")
        self.bad({"display.height": "240"}, "display.height")
        self.bad({"display.fps": 256}, "display.fps")
        self.bad({"display.fps": True}, "display.fps")
        self.bad({"display.pixel_format": "rgb888"}, "display.pixel_format")
        self.bad({"display.background": "black"}, "display.background")
        self.bad({"display.orientation.rotation": 45}, "display.orientation.rotation")
        self.bad({"display.orientation.rotation": "90"}, "display.orientation.rotation")
        self.bad({"display.orientation.flip_vertical": "yes"}, "display.orientation.flip_vertical")
        self.bad({"art.budget_bytes": 0}, "art.budget_bytes")
        self.bad({"art.fit": "stretch"}, "art.fit")
        self.bad({"art.palette_ladder": []}, "art.palette_ladder")
        self.bad({"art.palette_ladder": [16, 32]}, "art.palette_ladder")
        self.bad({"art.palette_ladder": [300]}, "art.palette_ladder")
        self.bad({"art.active": "moose"}, "art.active")
        self.bad({"device.wifi.command_port": 70000}, "device.wifi.command_port")
        self.bad({"device.serial.usb_ids": []}, "device.serial.usb_ids")
        self.bad({"bridge.http_port": 0}, "bridge.http_port")

    def test_default_orientation_is_upstreams_prism_setting(self) -> None:
        orientation = real_config().display.orientation
        self.assertEqual((orientation.rotation, orientation.flip_horizontal, orientation.flip_vertical),
                         (0, False, True))
        self.assertEqual(orientation.lgfx_rotation, 4)      # upstream: setRotation(PRISM_MIRROR ? 4 : 0)

    def test_every_orientation_maps_to_its_own_panel_rotation(self) -> None:
        from deskbuddy.config import Orientation

        index = {(r, h, v): Orientation(r, h, v).lgfx_rotation
                 for r in (0, 90, 180, 270) for h in (False, True) for v in (False, True)}
        self.assertEqual(set(index.values()), set(range(8)))
        for r in (0, 90, 180, 270):
            self.assertEqual(index[(r, False, False)], r // 90)                      # plain turns
            self.assertEqual(index[(r, False, True)], 4 + r // 90)                   # turned, then flipped
            self.assertEqual(index[(r, True, True)], index[((r + 180) % 360, False, False)])   # both flips = half turn
            self.assertEqual(index[(r, True, False)], index[((r + 180) % 360, False, True)])
        self.assertFalse(Orientation(180, True, False).swaps_axes)
        self.assertTrue(Orientation(270, False, False).swaps_axes)

    def test_orientation_is_read_from_yaml(self) -> None:
        config = small_config(self.folder, {"display.orientation": {
            "rotation": 90, "flip_horizontal": True, "flip_vertical": False}})
        self.assertEqual(config.display.orientation.lgfx_rotation, 7)

    def test_safe_area_must_leave_room(self) -> None:
        self.bad({"display.width": 20, "display.safe_area": {"left": 10, "top": 0, "right": 10, "bottom": 0}},
                 "display.safe_area")

    def test_missing_key_is_named(self) -> None:
        data = yaml.safe_load(write_display_yaml(self.folder).read_text(encoding="utf-8"))
        del data["display"]["fps"]
        path = self.folder / "display.yaml"
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        with self.assertRaises(ConfigError) as caught:
            load_app_config(path)
        self.assertIn("display.fps is missing", str(caught.exception))

    def test_missing_file(self) -> None:
        with self.assertRaises(ConfigError):
            load_app_config(self.folder / "nope.yaml")

    def test_serial_port_override(self) -> None:
        self.assertIsNone(small_config(self.folder).device.serial.port)
        self.assertEqual(small_config(self.folder, {"device.serial.port": "COM7"}).device.serial.port, "COM7")

    def test_usb_id_without_pid_matches_any(self) -> None:
        ids = small_config(self.folder).device.serial.usb_ids
        self.assertTrue(any(usb_id.pid is None for usb_id in ids))
        self.assertTrue(all(0 <= usb_id.vid <= 0xFFFF for usb_id in ids))


class StatesValidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db states ")
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "states.yaml"
        self.data = yaml.safe_load(FIXTURE_STATES_YAML.read_text(encoding="utf-8"))

    def load_bad(self, mentions: str) -> None:
        self.path.write_text(yaml.safe_dump(self.data), encoding="utf-8")
        with self.assertRaises(ConfigError) as caught:
            load_states(self.path)
        self.assertIn(mentions, str(caught.exception))

    def test_missing_mood(self) -> None:
        del self.data["moods"]["night"]
        self.load_bad("night")

    def test_unknown_mood(self) -> None:
        self.data["moods"]["needs_you"] = {"animation": "idle"}
        self.load_bad("needs_you")

    def test_unknown_effect(self) -> None:
        self.data["moods"]["done"]["effect"] = {"type": "confetti"}
        self.load_bad("moods.done.effect.type")

    def test_effect_missing_parameter(self) -> None:
        self.data["moods"]["alert"]["effect"] = {"type": "pulse_border", "color": "#FFB547"}
        self.load_bad("period_frames")

    def test_base_must_be_a_base(self) -> None:
        self.data["moods"]["night"]["base"] = "waiting"
        self.load_bad("moods.night.base")


class ManifestAndPartitions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db art ")
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name)
        self.display = small_config(self.folder / "cfg").display

    def test_manifest_defaults(self) -> None:
        path = write_manifest(self.folder, [
            {"name": "idle", "source_dir": "idle"},
            {"name": "run", "source_dir": "run frames", "fps": 30, "loop": True},
        ])
        manifest = load_art_manifest(path, self.display)
        self.assertFalse(manifest.body_tint)
        self.assertEqual(manifest.animation("idle").fps, float(self.display.fps))
        self.assertEqual(manifest.animation("run").fps, 30.0)
        self.assertTrue(manifest.animation("idle").loop)
        self.assertTrue(manifest.animation("run").source_dir.is_absolute())
        self.assertEqual(manifest.animation("run").source_dir.name, "run frames")

    def test_manifest_offset(self) -> None:
        path = write_manifest(self.folder, [
            {"name": "idle", "source_dir": "idle"},
            {"name": "done", "source_dir": "done", "offset": [85, -2.5]},
        ])
        manifest = load_art_manifest(path, self.display)
        self.assertEqual(manifest.animation("idle").offset, (0.0, 0.0))
        self.assertEqual(manifest.animation("done").offset, (85.0, -2.5))
        for bad in ([1], [1, 2, 3], "right", [True, 0], ["a", 0]):
            with self.assertRaises(ConfigError):
                load_art_manifest(write_manifest(self.folder, [{"name": "a", "source_dir": "a", "offset": bad}]),
                                  self.display)

    def test_manifest_rejects_duplicates_and_empty(self) -> None:
        with self.assertRaises(ConfigError):
            load_art_manifest(write_manifest(self.folder, [{"name": "a", "source_dir": "a"}] * 2), self.display)
        with self.assertRaises(ConfigError):
            load_art_manifest(write_manifest(self.folder, []), self.display)

    def test_read_partition(self) -> None:
        csv = self.folder / "parts.csv"
        csv.write_text("# Name, Type, SubType, Offset, Size\nnvs, data, nvs, 0x9000, 0x5000\n"
                       "art, data, 0x40, 0x20000, 4096  # comment\n", encoding="utf-8")
        partition = read_partition(csv, "art")
        self.assertEqual((partition.offset, partition.size), (0x20000, 4096))
        with self.assertRaises(ConfigError):
            read_partition(csv, "missing")

    def test_parse_colour(self) -> None:
        self.assertEqual(parse_colour("#FFB547"), (255, 181, 71))
        self.assertEqual(parse_colour("3d8bff"), (61, 139, 255))
        for bad in ("#FFF", "orange", 123, "#GGGGGG"):
            with self.assertRaises(ConfigError):
                parse_colour(bad)


if __name__ == "__main__":
    unittest.main()
