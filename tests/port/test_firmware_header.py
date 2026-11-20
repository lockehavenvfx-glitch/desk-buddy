"""Tests for deskbuddy.firmware_header and the display_config.h patch in firmware/src/main.cpp."""
from __future__ import annotations

import ast
import contextlib
import io
import os
import re
import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Optional

import yaml

from deskbuddy.config import read_partition, repo_root
from deskbuddy.errors import ConfigError
from deskbuddy.firmware_header import body_tint_for, header_for, main, render_header, write_header
from tests.contracts.support import PARTITIONS_CSV, real_config, small_config

FIRMWARE_MAIN = repo_root() / "firmware" / "src" / "main.cpp"

# Every display-relative expression the port put into main.cpp, with the literal upstream had
# in its place. At the real panel size each must evaluate to exactly that literal.
UPSTREAM_LITERALS: Mapping[str, int] = {
    "DISPLAY_WIDTH": 240,
    "DISPLAY_HEIGHT": 240,
    "DISPLAY_WIDTH - 40": 200,         # offline mark: plug x
    "DISPLAY_WIDTH - 54": 186,         # offline mark: cable x
    "DISPLAY_HEIGHT - 14": 226,        # cable y, working dots y
    "DISPLAY_HEIGHT - 19": 221,        # plug y
    "DISPLAY_HEIGHT - 17": 223,        # prong y
    "DISPLAY_HEIGHT - 11": 229,        # prong y
    "DISPLAY_WIDTH - 20": 220,         # socket x
    "DISPLAY_HEIGHT - 21": 219,        # socket y
    "DISPLAY_WIDTH - 16": 224,         # unseen sparkle x
    "DISPLAY_WIDTH / 2": 120,          # centred text x
    "DISPLAY_HEIGHT / 2 - 20": 100,    # progress caption y
    "DISPLAY_WIDTH / 8": 30,           # progress frame x
    "DISPLAY_HEIGHT / 2 + 5": 125,     # progress frame y
    "DISPLAY_WIDTH * 3 / 4": 180,      # progress frame width
    "DISPLAY_WIDTH / 8 + 2": 32,       # progress fill x
    "DISPLAY_HEIGHT / 2 + 7": 127,     # progress fill y
    "DISPLAY_WIDTH * 3 / 4 - 4": 176,  # progress fill full width
    "DISPLAY_HEIGHT / 2 - 16": 104,    # "no drawings yet" y
    "DISPLAY_HEIGHT / 2 + 4": 124,     # "tools/ota.py --art" y
}
EXPRESSION = re.compile(r"DISPLAY_(?:WIDTH|HEIGHT)(?:\s*[-+*/]\s*\d+(?![\w.]))*")


def _defines(header: str) -> dict[str, str]:
    return dict(re.findall(r"^#define (\w+) (\S+)$", header, flags=re.MULTILINE))


def _c_int(expression: str, width: int, height: int) -> int:
    """Evaluate a +-*/ integer expression the way C does for positive ints."""
    text = expression.replace("DISPLAY_WIDTH", str(width)).replace("DISPLAY_HEIGHT", str(height))

    def walk(node: ast.expr) -> int:
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            return node.value
        if isinstance(node, ast.BinOp):
            left, right = walk(node.left), walk(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left // right
        raise ValueError(f"unexpected expression {expression!r}")

    return walk(ast.parse(text, mode="eval").body)


def _write_art_set(art_root: Path, name: str, body_tint: Optional[bool]) -> None:
    folder = art_root / name
    folder.mkdir(parents=True)
    data: dict[str, object] = {"name": name, "animations": [{"name": "idle", "source_dir": "idle"}]}
    if body_tint is not None:
        data["body_tint"] = body_tint
    (folder / "manifest.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


class RenderHeader(unittest.TestCase):
    def test_real_config(self) -> None:
        config = real_config()
        header = render_header(config, body_tint=False)
        values = _defines(header)
        self.assertEqual(values["DISPLAY_WIDTH"], str(config.display.width))
        self.assertEqual(values["DISPLAY_HEIGHT"], str(config.display.height))
        self.assertEqual(values["DISPLAY_PIXELS"], str(config.display.pixel_count))
        self.assertEqual(values["DISPLAY_MIRROR"], str(int(config.display.mirror)))
        self.assertEqual(
            (values["DISPLAY_BG_R"], values["DISPLAY_BG_G"], values["DISPLAY_BG_B"]),
            tuple(str(c) for c in config.display.background),
        )
        self.assertEqual(values["ART_BODY_TINT"], "0")
        self.assertEqual(values["ART_BUDGET_BYTES"], f"{config.art.budget_bytes}UL")
        self.assertIn("do not edit", header)
        self.assertIn("config/display.yaml", header)
        self.assertTrue(header.startswith("// Generated"))
        self.assertIn("#ifndef DESKBUDDY_DISPLAY_CONFIG_H", header)
        self.assertTrue(header.rstrip().endswith("#endif  // DESKBUDDY_DISPLAY_CONFIG_H"))

    def test_small_config_differs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db fw ") as folder:
            config = small_config(Path(folder), {"display.mirror": False})
            values = _defines(render_header(config, body_tint=True))
        self.assertEqual(values["DISPLAY_WIDTH"], "20")
        self.assertEqual(values["DISPLAY_HEIGHT"], "16")
        self.assertEqual(values["DISPLAY_PIXELS"], "320")
        self.assertEqual(values["DISPLAY_MIRROR"], "0")
        self.assertEqual((values["DISPLAY_BG_R"], values["DISPLAY_BG_G"], values["DISPLAY_BG_B"]), ("16", "32", "48"))
        self.assertEqual(values["ART_BODY_TINT"], "1")
        self.assertEqual(values["ART_BUDGET_BYTES"], "200000UL")
        self.assertNotEqual(render_header(real_config(), body_tint=False), render_header(config, body_tint=False))


class BodyTint(unittest.TestCase):
    def test_deer_follows_its_manifest(self) -> None:
        config = real_config()
        self.assertEqual(config.art.active, "deer")
        self.assertFalse(body_tint_for(config))
        self.assertEqual(_defines(header_for(config))["ART_BODY_TINT"], "0")

    def test_lump_always_tints(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db fw ") as folder:
            config = small_config(Path(folder), {"art.active": "lump"})
            self.assertTrue(body_tint_for(config, Path(folder) / "no art here"))
            self.assertEqual(_defines(header_for(config))["ART_BODY_TINT"], "1")

    def test_manifest_value_is_used(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db fw ") as folder:
            art_root = Path(folder) / "art sets"
            _write_art_set(art_root, "pink", body_tint=True)
            _write_art_set(art_root, "plain", body_tint=None)
            outputs = {"pink": "build/art/pink.bin", "plain": "build/art/plain.bin"}
            pink = small_config(Path(folder) / "a", {"art.outputs": outputs, "art.active": "pink"})
            plain = small_config(Path(folder) / "b", {"art.outputs": outputs, "art.active": "plain"})
            self.assertEqual(_defines(header_for(pink, art_root=art_root))["ART_BODY_TINT"], "1")
            self.assertEqual(_defines(header_for(plain, art_root=art_root))["ART_BODY_TINT"], "0")

    def test_missing_manifest_is_a_config_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db fw ") as folder:
            config = small_config(Path(folder), {"art.outputs": {"ghost": "x.bin"}, "art.active": "ghost"})
            with self.assertRaises(ConfigError) as caught:
                body_tint_for(config, Path(folder))
        self.assertIn("ghost", str(caught.exception))


class Budget(unittest.TestCase):
    def test_budget_over_partition_raises_with_numbers(self) -> None:
        size = read_partition(PARTITIONS_CSV, real_config().art.partition_name).size
        with tempfile.TemporaryDirectory(prefix="db fw ") as folder:
            config = small_config(Path(folder), {"art.budget_bytes": size + 1})
            target = Path(folder) / "include" / "display_config.h"
            with self.assertRaises(ConfigError) as caught:
                write_header(target, config)
            self.assertFalse(target.exists())
        message = str(caught.exception)
        self.assertIn(f"{size + 1:,}", message)
        self.assertIn(f"{size:,}", message)
        self.assertIn("1 too many", message)

    def test_budget_equal_to_partition_is_fine(self) -> None:
        size = read_partition(PARTITIONS_CSV, real_config().art.partition_name).size
        with tempfile.TemporaryDirectory(prefix="db fw ") as folder:
            config = small_config(Path(folder), {"art.budget_bytes": size})
            self.assertIn(str(size), header_for(config))


class WriteHeader(unittest.TestCase):
    def test_unchanged_content_is_not_rewritten(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db fw ") as folder:
            config = small_config(Path(folder) / "cfg")
            target = Path(folder) / "inc dir" / "display_config.h"
            self.assertTrue(write_header(target, config))
            self.assertEqual(target.read_bytes().count(b"\r"), 0)
            old = 1_000_000_000
            os.utime(target, (old, old))
            self.assertFalse(write_header(target, config))
            self.assertEqual(int(target.stat().st_mtime), old)
            changed = small_config(Path(folder) / "cfg2", {"display.width": 24})
            self.assertTrue(write_header(target, changed))
            self.assertNotEqual(int(target.stat().st_mtime), old)
            self.assertIn("#define DISPLAY_WIDTH 24\n", target.read_text(encoding="utf-8"))
            self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["display_config.h"])

    def test_cli_check(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db fw ") as folder:
            target = Path(folder) / "out dir" / "display_config.h"
            self.assertEqual(self._run(["--output", str(target), "--check"]), 1)
            self.assertEqual(self._run(["--output", str(target)]), 0)
            self.assertEqual(self._run(["--output", str(target), "--check"]), 0)
            target.write_text(target.read_text(encoding="utf-8") + "// edited\n", encoding="utf-8")
            self.assertEqual(self._run(["--output", str(target), "--check"]), 1)

    def test_cli_reports_a_bad_config_with_exit_1(self) -> None:
        size = read_partition(PARTITIONS_CSV, real_config().art.partition_name).size
        with tempfile.TemporaryDirectory(prefix="db fw ") as folder:
            small_config(Path(folder), {"art.budget_bytes": size * 2})
            previous = os.environ.get("DESKBUDDY_CONFIG_DIR")
            os.environ["DESKBUDDY_CONFIG_DIR"] = folder
            try:
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                    code = main(["--output", str(Path(folder) / "h.h")])
            finally:
                if previous is None:
                    del os.environ["DESKBUDDY_CONFIG_DIR"]
                else:
                    os.environ["DESKBUDDY_CONFIG_DIR"] = previous
            self.assertEqual(code, 1)
            self.assertIn("art.budget_bytes", stderr.getvalue())
            self.assertFalse((Path(folder) / "h.h").exists())

    @staticmethod
    def _run(argv: list[str]) -> int:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return main(argv)


class MainCppPatch(unittest.TestCase):
    def setUp(self) -> None:
        source = FIRMWARE_MAIN.read_text(encoding="utf-8")
        self.code = re.sub(r"//[^\n]*", "", source)
        self.source = source

    def test_includes_the_header(self) -> None:
        self.assertIn('#include "display_config.h"', self.source)

    def test_expressions_reproduce_upstream_literals(self) -> None:
        found = [" ".join(match.split()) for match in EXPRESSION.findall(self.code)]
        self.assertGreater(len(found), 20)
        for expression in found:
            self.assertIn(expression, UPSTREAM_LITERALS, f"main.cpp has an untabled expression {expression!r}")
            self.assertEqual(_c_int(expression, 240, 240), UPSTREAM_LITERALS[expression], expression)
        self.assertEqual(sorted(set(found)), sorted(UPSTREAM_LITERALS), "a tabled expression is gone from main.cpp")

    def test_layout_stays_on_a_different_panel(self) -> None:
        for width, height in ((320, 240), (135, 240)):
            for expression in set(EXPRESSION.findall(self.code)):
                value = _c_int(" ".join(expression.split()), width, height)
                self.assertTrue(0 <= value <= max(width, height), (expression, width, height, value))

    def test_switches_come_from_the_header(self) -> None:
        self.assertIn("PRISM_MIRROR = DISPLAY_MIRROR;", self.code)
        self.assertRegex(self.code, r"recolor\(uint16_t stored\) \{\s*if \(!ART_BODY_TINT\) return stored;")
        self.assertIn("i < DISPLAY_PIXELS", self.code)
        self.assertIn("p.memory_height = 320;", self.code)


if __name__ == "__main__":
    unittest.main()
