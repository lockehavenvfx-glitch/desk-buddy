"""Acceptance guard: no display, budget or device value is hardcoded outside the YAML files.

Scans every Python file in deskbuddy/ for numeric literals equal to a value configured in
config/display.yaml or derived from it. A literal that merely happens to equal one of them
must carry a trailing comment `# not-display: <reason>` on its line.

Not scanned for: the safe-area insets and the prism corner radius (small numbers that collide
with ordinary code). Those are covered by the baker contract, which bakes for a panel with
different insets.
"""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from deskbuddy.config import read_partition, repo_root
from tests.contracts.support import PARTITIONS_CSV, real_config

PRAGMA = "# not-display:"
PACKAGE = repo_root() / "deskbuddy"
FIRMWARE_MAIN = repo_root() / "firmware" / "src" / "main.cpp"
GENERATED_HEADER = "display_config.h"


def forbidden_numbers() -> dict[float, str]:
    config = real_config()
    partition = read_partition(PARTITIONS_CSV, config.art.partition_name)
    display, device = config.display, config.device
    return {
        float(display.width): "display.width",
        float(display.height): "display.height",
        float(display.pixel_count): "display.width * display.height",
        float(display.fps): "display.fps",
        float(config.art.budget_bytes): "art.budget_bytes",
        float(partition.size): "the art partition's size (firmware/partitions_lump.csv)",
        float(partition.offset): "the art partition's offset (firmware/partitions_lump.csv)",
        float(device.serial.baud): "device.serial.baud",
        float(device.serial.flash_baud): "device.serial.flash_baud",
        float(device.wifi.command_port): "device.wifi.command_port",
        float(config.bridge.http_port): "bridge.http_port",
    }


def violations(path: Path, forbidden: dict[float, str]) -> list[str]:
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    found: list[str] = []
    for node in ast.walk(ast.parse(source, filename=str(path))):
        if not isinstance(node, ast.Constant) or isinstance(node.value, bool):
            continue
        if not isinstance(node.value, (int, float)) or float(node.value) not in forbidden:
            continue
        if PRAGMA in lines[node.lineno - 1]:
            continue
        relative = path.relative_to(repo_root()).as_posix() if repo_root() in path.parents else path.name
        found.append(f"{relative}:{node.lineno}: literal {node.value!r} repeats {forbidden[float(node.value)]}")
    return found


class NoHardcodedDisplayValues(unittest.TestCase):
    def test_python_package_has_no_display_literals(self) -> None:
        forbidden = forbidden_numbers()
        found: list[str] = []
        files = sorted(PACKAGE.rglob("*.py"))
        self.assertGreater(len(files), 5)
        for path in files:
            found.extend(violations(path, forbidden))
        self.assertEqual(found, [], "\n" + "\n".join(found) + f"\nRead the value from deskbuddy.config, "
                         f"or mark a coincidence with '{PRAGMA} <reason>'.")

    def test_the_scanner_catches_a_planted_literal(self) -> None:
        import tempfile

        config = real_config()
        with tempfile.TemporaryDirectory(prefix="db scan ") as folder:
            planted = Path(folder) / "planted.py"
            planted.write_text(
                f"SIZE = ({config.display.width}, 3)\n"
                f"OK = {config.display.pixel_count}  {PRAGMA} test\n"
                f"PORT = {config.bridge.http_port}\n",
                encoding="utf-8",
            )
            found = sorted(violations(planted, forbidden_numbers()))
        self.assertEqual(len(found), 2, found)
        self.assertTrue(found[0].startswith("planted.py:1:") and "display." in found[0], found)
        self.assertTrue(found[1].startswith("planted.py:3:") and "bridge.http_port" in found[1], found)

    def test_firmware_uses_the_generated_header(self) -> None:
        source = FIRMWARE_MAIN.read_text(encoding="utf-8")
        if GENERATED_HEADER not in source:
            self.skipTest("firmware/src/main.cpp is still upstream's (work package H not done)")
        config = real_config()
        code = re.sub(r"//[^\n]*", "", source)
        # Upstream caps an incoming command line at 240 characters (serial and Wi-Fi readers).
        # That is a protocol limit that happens to equal the panel width, not a display value.
        code = re.sub(r"buf\.length\(\)\s*<\s*\d+", "buf.length() < LINE_LIMIT", code)
        for value, name in ((config.display.width, "display.width"), (config.display.height, "display.height")):
            hits = [number for number in re.findall(r"(?<![\w.])\d+(?![\w.])", code) if int(number) == value]
            self.assertEqual(hits, [], f"main.cpp still has the literal {value} ({name}); use the generated header")
        self.assertNotIn(str(config.display.pixel_count), code)


if __name__ == "__main__":
    unittest.main()
