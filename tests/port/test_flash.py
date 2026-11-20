"""deskbuddy.flash with no board: plans, pre-flight checks, bridge pausing, failure handling."""
from __future__ import annotations

import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Optional, Sequence

from deskbuddy.art.herdbin import join_art
from deskbuddy.art.lumpbin import build_blob, encode_frame
from deskbuddy.config import AppConfig, SerialConfig
from deskbuddy.contracts import PortInfo, SequenceInfo, SequenceKind
from deskbuddy.errors import ArtBudgetExceeded, ArtFormatError, ConfigError
from deskbuddy.fakes import FakePortScanner, FakeServiceManager
from deskbuddy.flash import (
    HARDWARE_CHECKLIST,
    MODE_APP,
    MODE_ART,
    MODE_FULL,
    MODE_RESTORE,
    FlashDeps,
    FlashFiles,
    FlashOptions,
    RunResult,
    check_art_file,
    check_plan_files,
    flash_size_bytes,
    parse_options,
    plan_flash,
    read_layout,
    run_flash,
    validate_art,
)
from tests.contracts.support import small_config
from tests.contracts.test_herd import tiny_herd

# Deliberately different from firmware/partitions_lump.csv.
CSV = """# Name, Type, SubType, Offset, Size
nvs,      data, nvs,     0x9000,   0x4000
otadata,  data, ota,     0xd000,   0x2000
app0,     app,  ota_0,   0x20000,  0x100000
app1,     app,  ota_1,   0x120000, 0x100000
lump,     data, 0x40,    0x300000, 0x8000
"""
ART_OFFSET = 0x300000
ART_SIZE = 0x8000
BOARD = PortInfo("COM7", "USB-Enhanced-SERIAL CH343 (COM7)", 0x1A86, 0x55D3, None, "USB VID:PID=1A86:55D3")
OTHER = PortInfo("COM1", "Communications Port (COM1)", None, None, None, "ACPI\\PNP0501")
PYTHON = "C:/Py thon/python.exe"


def make_blob(pixel_count: int, frames: int = 1) -> bytes:
    encoded = [encode_frame([index] * pixel_count) for index in range(frames)]
    loop = SequenceInfo(SequenceKind.LOOP, "idle", "idle", "idle", tuple(range(frames)))
    return build_blob(12, [("idle", 0)], [loop], encoded)


class FakeRunner:
    """Records calls; checks the bridge is stopped while esptool runs."""

    def __init__(self, service: FakeServiceManager, results: Sequence[RunResult] = ()) -> None:
        self.service = service
        self.results = list(results)
        self.calls: list[tuple[list[str], dict[str, str], Optional[Path]]] = []
        self.running_during: list[bool] = []

    def __call__(self, argv: Sequence[str], env: Mapping[str, str], cwd: Optional[Path], echo: object) -> RunResult:
        self.calls.append((list(argv), dict(env), cwd))
        self.running_during.append(self.service.running)
        return self.results.pop(0) if self.results else RunResult(0, "Hash of data verified.\n")


class FlashTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="flash test ")
        self.root = Path(self._tmp.name) / "repo with space"
        self.config: AppConfig = small_config(Path(self._tmp.name) / "cfg")
        build = self.root / "firmware" / ".pio" / "build" / "buddy"
        build.mkdir(parents=True)
        for name in ("bootloader.bin", "partitions.bin", "firmware.bin"):
            (build / name).write_bytes(b"\x00" * 64)
        core = self.root / ".plat formio"
        boot = core / "packages" / "framework-arduinoespressif32" / "tools" / "partitions" / "boot_app0.bin"
        boot.parent.mkdir(parents=True)
        boot.write_bytes(b"\x01" * 32)
        csv = self.root / "firmware" / "partitions_lump.csv"
        csv.write_text(CSV, encoding="utf-8")
        pio = self.root / ".venv" / "Scripts" / "pio.exe"
        pio.parent.mkdir(parents=True)
        pio.write_bytes(b"")
        self.files = FlashFiles(
            repo=self.root,
            firmware_dir=self.root / "firmware",
            build_dir=build,
            partitions_csv=csv,
            platformio_core=core,
            boot_app0=boot,
            pio=pio,
            paced_script=self.root / "tools" / "paced_esptool.py",
        )
        self.layout = read_layout(csv, self.config.art.partition_name)
        self.art = self.root / "art dir" / "deer.bin"
        self.art.parent.mkdir()
        self.art.write_bytes(make_blob(self.config.display.pixel_count))
        self.service = FakeServiceManager()
        self.service.install([PYTHON], self.root)
        self.service.start()
        self.runner = FakeRunner(self.service)
        self.scanner = FakePortScanner([OTHER, BOARD])
        self.lines: list[str] = []
        self.answers: list[str] = []
        self.banner: Optional[str] = "desk-buddy lump ready: 10 moods, 10 sequences, 1 frames"
        self.banner_calls: list[SerialConfig] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def read_banner(self, serial: SerialConfig, seconds: float) -> Optional[str]:
        self.banner_calls.append(serial)
        return self.banner

    def deps(self) -> FlashDeps:
        return FlashDeps(
            scanner=self.scanner,
            service=self.service,
            runner=self.runner,
            read_banner=self.read_banner,
            ask=lambda prompt: self.answers.pop(0),
            echo=self.lines.append,
            stream=lambda text: None,
            sleep=lambda seconds: None,
        )

    def run_flash(self, **options: object) -> int:
        values: dict[str, object] = {"no_build": True, "art": self.art}
        values.update(options)
        return run_flash(FlashOptions(**values), self.config, self.deps(), self.files)  # type: ignore[arg-type]

    @property
    def output(self) -> str:
        return "\n".join(self.lines)

    def esptool_calls(self) -> list[list[str]]:
        return [argv for argv, _env, _cwd in self.runner.calls if "write-flash" in argv]


class PlanTests(FlashTestCase):
    def test_plain_full_plan_uses_csv_offsets_and_config_values(self) -> None:
        plan = plan_flash(self.config, self.files, self.layout, "COM7", MODE_FULL, art=self.art, python=PYTHON)
        flash = self.config.device.flash
        build = self.files.build_dir
        self.assertEqual(
            [(w.offset, w.path) for w in plan.writes],
            [
                (0x0, build / "bootloader.bin"),
                (0x8000, build / "partitions.bin"),
                (0xD000, self.files.boot_app0),
                (0x20000, build / "firmware.bin"),
                (ART_OFFSET, self.art),
            ],
        )
        self.assertEqual(
            list(plan.argv),
            [
                PYTHON, "-m", "esptool", "--chip", flash.chip, "--port", "COM7",
                "--baud", str(self.config.device.serial.flash_baud),
                "write-flash", "--flash-mode", flash.flash_mode, "--flash-size", flash.flash_size,
                "0x0", str(build / "bootloader.bin"),
                "0x8000", str(build / "partitions.bin"),
                "0xd000", str(self.files.boot_app0),
                "0x20000", str(build / "firmware.bin"),
                "0x300000", str(self.art),
            ],
        )
        self.assertFalse(plan.paced)

    def test_paced_plan_uses_upstream_wrapper_with_rom_loader(self) -> None:
        plan = plan_flash(self.config, self.files, self.layout, "COM7", MODE_FULL, art=self.art, paced=True,
                          baud=115201, python=PYTHON)
        argv = list(plan.argv)
        self.assertEqual(argv[:3], [PYTHON, "-I", str(self.files.paced_script)])
        self.assertEqual(argv[3:8], ["--chip", self.config.device.flash.chip, "--port", "COM7", "--no-stub"])
        self.assertEqual(argv[8:11], ["--baud", "115201", "write-flash"])
        self.assertNotIn("esptool", argv[:3])

    def test_no_art_plan(self) -> None:
        plan = plan_flash(self.config, self.files, self.layout, "COM7", MODE_APP, python=PYTHON)
        self.assertEqual([w.offset for w in plan.writes], [0x0, 0x8000, 0xD000, 0x20000])
        self.assertNotIn(str(self.art), plan.argv)

    def test_art_only_plan(self) -> None:
        plan = plan_flash(self.config, self.files, self.layout, "COM7", MODE_ART, art=self.art, python=PYTHON)
        self.assertEqual([(w.offset, w.path) for w in plan.writes], [(ART_OFFSET, self.art)])
        self.assertEqual(list(plan.argv[-2:]), ["0x300000", str(self.art)])

    def test_restore_plan_writes_image_at_zero_unchanged(self) -> None:
        image = self.root / "back ups" / "full.bin"
        plan = plan_flash(self.config, self.files, self.layout, "COM7", MODE_RESTORE, restore_image=image,
                          python=PYTHON)
        self.assertEqual([(w.offset, w.path) for w in plan.writes], [(0x0, image)])
        argv = list(plan.argv)
        self.assertEqual(argv[argv.index("--flash-mode") + 1], "keep")
        self.assertEqual(argv[argv.index("--flash-size") + 1], "keep")
        self.assertEqual(argv[-2:], ["0x0", str(image)])

    def test_paths_with_spaces_stay_single_arguments(self) -> None:
        plan = plan_flash(self.config, self.files, self.layout, "COM7", MODE_FULL, art=self.art, python=PYTHON)
        self.assertIn(str(self.art), plan.argv)
        self.assertIn(" ", str(self.art))
        self.assertEqual(subprocess.list2cmdline(list(plan.argv)), plan.command_line)
        self.assertIn(f'"{self.art}"', plan.command_line)

    def test_flash_size_bytes(self) -> None:
        self.assertEqual(flash_size_bytes("16MB"), 16 * 1024 * 1024)
        self.assertEqual(flash_size_bytes("512KB"), 512 * 1024)
        with self.assertRaises(ConfigError):
            flash_size_bytes("detect")

    def test_restore_image_must_be_exact_flash_size(self) -> None:
        image = self.root / "short.bin"
        image.write_bytes(b"\xff" * 100)
        plan = plan_flash(self.config, self.files, self.layout, "COM7", MODE_RESTORE, restore_image=image)
        with self.assertRaises(ConfigError) as caught:
            check_plan_files(plan, self.layout, self.config)
        self.assertIn("100 bytes", str(caught.exception))

    def test_option_parsing(self) -> None:
        self.assertEqual(parse_options(["--no-art"]).mode, MODE_APP)
        self.assertEqual(parse_options(["--art-only"]).mode, MODE_ART)
        self.assertEqual(parse_options([]).mode, MODE_FULL)
        for bad in (["--no-art", "--art", "x.bin"], ["--art-only", "--restore", "x.bin"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                parse_options(bad)


class ArtValidationTests(FlashTestCase):
    def test_valid_blob(self) -> None:
        info = validate_art(self.art, self.config, self.layout.art)
        self.assertEqual(info.frame_count, 1)

    def test_blob_bigger_than_partition_states_numbers(self) -> None:
        big = self.root / "big.bin"
        big.write_bytes(make_blob(self.config.display.pixel_count, frames=ART_SIZE // 3))
        with self.assertRaises(ArtBudgetExceeded) as caught:
            validate_art(big, self.config, self.layout.art)
        self.assertEqual(caught.exception.budget_bytes, ART_SIZE)
        self.assertIn(f"{ART_SIZE:,}", str(caught.exception))
        self.assertIn("over by", str(caught.exception))

    def test_wrong_pixel_count(self) -> None:
        wrong = self.root / "wrong.bin"
        wrong.write_bytes(make_blob(self.config.display.pixel_count + 1))
        with self.assertRaises(ArtFormatError) as caught:
            validate_art(wrong, self.config, self.layout.art)
        self.assertIn(str(self.config.display.pixel_count), str(caught.exception))

    def test_blob_with_a_herd_section(self) -> None:
        lump = make_blob(self.config.display.pixel_count)
        joined = join_art(lump, tiny_herd())
        self.art.write_bytes(joined)
        checked = check_art_file(self.art, self.config, self.layout.art)
        self.assertEqual(checked.total_bytes, len(joined))
        self.assertIsNotNone(checked.herd)
        self.assertEqual(checked.blob.total_bytes, len(lump))
        self.assertIn("herd", checked.describe())
        self.assertEqual(validate_art(self.art, self.config, self.layout.art).frame_count, 1)
        self.assertEqual(self.run_flash(art=self.art), 0)
        self.assertIn("sprites", "\n".join(self.lines))

    def test_plain_blob_has_no_herd(self) -> None:
        checked = check_art_file(self.art, self.config, self.layout.art)
        self.assertIsNone(checked.herd)
        self.assertNotIn("herd", checked.describe())

    def test_garbage_after_the_blob_is_rejected(self) -> None:
        lump = make_blob(self.config.display.pixel_count)
        for tail in (b"\x00\x00\x00\x00junk", b"\xff\xffHURD" + tiny_herd()[4:], tiny_herd()[:-1]):
            self.art.write_bytes(lump + tail)
            with self.assertRaises(ArtFormatError):
                check_art_file(self.art, self.config, self.layout.art)
        self.art.write_bytes(join_art(lump, tiny_herd()[:-1]))
        with self.assertRaises(ArtFormatError):
            validate_art(self.art, self.config, self.layout.art)

    def test_herd_counts_towards_the_partition(self) -> None:
        low, high = 1, ART_SIZE        # the most frames whose blob still fits the partition
        while low < high:
            middle = (low + high + 1) // 2
            if len(make_blob(self.config.display.pixel_count, frames=middle)) <= ART_SIZE:
                low = middle
            else:
                high = middle - 1
        lump = make_blob(self.config.display.pixel_count, frames=low)
        self.assertLessEqual(len(lump), ART_SIZE, "the blob alone fits")
        joined = join_art(lump, tiny_herd())
        self.assertGreater(len(joined), ART_SIZE)
        self.art.write_bytes(joined)
        with self.assertRaises(ArtBudgetExceeded) as caught:
            check_art_file(self.art, self.config, self.layout.art)
        self.assertEqual(caught.exception.actual_bytes, len(joined))
        self.assertIn(f"over by {len(joined) - ART_SIZE:,}", str(caught.exception))

    def test_oversized_blob_never_reaches_the_runner(self) -> None:
        big = self.root / "big.bin"
        big.write_bytes(make_blob(self.config.display.pixel_count, frames=ART_SIZE // 3))
        self.assertEqual(self.run_flash(art=big), 1)
        self.assertEqual(self.runner.calls, [])
        self.assertTrue(self.service.running)
        self.assertIn("over by", self.output)

    def test_wrong_pixel_count_never_reaches_the_runner(self) -> None:
        wrong = self.root / "wrong.bin"
        wrong.write_bytes(make_blob(self.config.display.pixel_count - 1))
        self.assertEqual(self.run_flash(art=wrong, mode=MODE_ART), 1)
        self.assertEqual(self.runner.calls, [])
        self.assertTrue(self.service.running)

    def test_missing_art_fails_before_board(self) -> None:
        self.assertEqual(self.run_flash(art=self.root / "nope.bin"), 1)
        self.assertEqual(self.runner.calls, [])
        self.assertIn("nope.bin", self.output)


class RunTests(FlashTestCase):
    def test_success_pauses_and_restarts_running_bridge(self) -> None:
        self.assertEqual(self.run_flash(), 0)
        self.assertEqual(len(self.esptool_calls()), 1)
        self.assertEqual(self.runner.running_during, [False])
        self.assertTrue(self.service.running)
        self.assertIn("lump ready", self.output)
        self.assertIn("COM7", self.output)
        self.assertEqual(self.banner_calls[0].port, "COM7")

    def test_stopped_bridge_is_left_stopped(self) -> None:
        self.service.stop()
        self.assertEqual(self.run_flash(), 0)
        self.assertFalse(self.service.running)

    def test_uninstalled_bridge_is_fine(self) -> None:
        self.service.uninstall()
        self.assertEqual(self.run_flash(), 0)
        self.assertIsNone(self.service.command)

    def test_esptool_failure_restarts_bridge_and_prints_checklist(self) -> None:
        self.runner.results = [RunResult(2, "Connecting......\nA fatal error occurred: Failed to connect\n")]
        self.assertEqual(self.run_flash(), 1)
        self.assertEqual(len(self.esptool_calls()), 1, "one attempt only")
        self.assertEqual(self.runner.running_during, [False])
        self.assertTrue(self.service.running)
        self.assertIn("Failed to connect", self.output)
        self.assertIn(HARDWARE_CHECKLIST, self.output)
        self.assertNotIn("--paced", self.output)
        self.assertEqual(self.banner_calls, [])

    def test_mid_write_checksum_failure_suggests_paced(self) -> None:
        self.runner.results = [RunResult(2, "Writing at 0x00010000 [  ] 3%\nA fatal error: Checksum error\n")]
        self.assertEqual(self.run_flash(), 1)
        self.assertIn("--paced", self.output)

    def test_paced_failure_does_not_suggest_paced_again(self) -> None:
        self.runner.results = [RunResult(2, "Writing at 0x00010000\nTimed out waiting for packet\n")]
        self.assertEqual(self.run_flash(paced=True), 1)
        self.assertNotIn("Run again with --paced", self.output)
        self.assertIn("--no-stub", self.esptool_calls()[0])

    def test_dry_run_calls_nothing(self) -> None:
        self.assertEqual(self.run_flash(dry_run=True, no_build=False), 0)
        self.assertEqual(self.runner.calls, [])
        self.assertTrue(self.service.running)
        self.assertEqual(self.banner_calls, [])
        self.assertIn("write-flash", self.output)
        self.assertIn(f'"{self.art}"', self.output)
        self.assertIn("pio.exe", self.output)

    def test_no_port_prints_checklist_and_exits_2(self) -> None:
        self.scanner.ports = [OTHER]
        self.assertEqual(self.run_flash(), 2)
        self.assertEqual(self.runner.calls, [])
        self.assertIn(HARDWARE_CHECKLIST, self.output)
        self.assertIn("COM1", self.output)

    def test_port_option_wins(self) -> None:
        self.scanner.ports = [OTHER, BOARD]
        self.assertEqual(self.run_flash(port="com1"), 0)
        argv = self.esptool_calls()[0]
        self.assertEqual(argv[argv.index("--port") + 1], "COM1")

    def test_build_runs_pio_with_core_dir(self) -> None:
        self.assertEqual(self.run_flash(no_build=False), 0)
        argv, env, cwd = self.runner.calls[0]
        self.assertEqual(argv, [str(self.files.pio), "run", "-d", str(self.files.firmware_dir)])
        self.assertEqual(env["PLATFORMIO_CORE_DIR"], str(self.files.platformio_core))
        self.assertEqual(cwd, self.files.firmware_dir)
        self.assertTrue(self.runner.running_during[0], "the bridge keeps running during the build")
        self.assertEqual(len(self.esptool_calls()), 1)

    def test_build_failure_stops_before_board(self) -> None:
        self.runner.results = [RunResult(1, "src/main.cpp:1: error: boom\n")]
        self.assertEqual(self.run_flash(no_build=False), 1)
        self.assertEqual(self.esptool_calls(), [])
        self.assertIn("boom", self.output)

    def test_art_missing_banner_is_explained(self) -> None:
        self.banner = "err lump art missing or bad (send it: tools/ota.py --art)"
        self.assertEqual(self.run_flash(mode=MODE_APP, art=None), 0)
        self.assertIn("--art-only", self.output)

    def test_restore_needs_confirmation(self) -> None:
        image = self.root / "back ups" / "full.bin"
        image.parent.mkdir()
        with open(image, "wb") as handle:
            handle.truncate(flash_size_bytes(self.config.device.flash.flash_size))
        self.answers = ["no"]
        self.assertEqual(self.run_flash(restore=image, art=None), 1)
        self.assertEqual(self.runner.calls, [])
        self.answers = ["restore"]
        self.assertEqual(self.run_flash(restore=image, art=None), 0)
        argv = self.esptool_calls()[0]
        self.assertEqual(argv[-2:], ["0x0", str(image)])
        self.assertTrue(self.service.running)


if __name__ == "__main__":
    unittest.main()
