"""`python -m deskbuddy.dry_run`: plays the scenario, prints each step, exits 0, cleans up."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.contracts.support import FIXTURE_HERD_YAML
from deskbuddy.config import load_herd
from deskbuddy.dry_run import DryRunStack, StepResult, run_scenario
from deskbuddy.paths import HOME_ENV


class DryRunCommand(unittest.TestCase):
    def test_module_exits_0_and_prints_the_steps(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db dry run ") as folder:
            env = dict(os.environ)
            env["TEMP"] = env["TMP"] = folder          # its scratch folder lands here
            env.pop(HOME_ENV, None)
            done = subprocess.run(
                [sys.executable, "-m", "deskbuddy.dry_run", "--pause", "0"],
                capture_output=True,
                cwd=folder,
                env=env,
                timeout=120,
                check=False,
            )
            out = done.stdout.decode("utf-8", "replace")
            self.assertEqual(done.returncode, 0, out + done.stderr.decode("utf-8", "replace"))
            self.assertIn("hook UserPromptSubmit", out)
            self.assertIn("-> board shows working", out)
            self.assertIn("sent: s alert | o 0 1 0", out)
            self.assertIn("board said: err unknown event", out)
            herd = load_herd(FIXTURE_HERD_YAML)
            empty = " ".join(["-"] * (len(herd.slots) - 1))
            first = "alert" if herd.enabled else "-"
            self.assertIn(f"herd: {first} {empty}".rstrip(), out)
            self.assertEqual(out.count("            herd: "), out.count(" -> board shows "))
            self.assertIn("OK: all ", out)
            self.assertNotIn("FAIL", out)
            self.assertEqual(os.listdir(folder), [], "the dry run left files behind")


class DryRunScenario(unittest.TestCase):
    def test_a_broken_expectation_is_reported(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db dry run ", ignore_cleanup_errors=True) as folder:
            stack = DryRunStack(Path(folder) / "with space")
            stack.start()
            try:
                stack.board.moods = tuple(m for m in stack.board.moods if m != "alert")
                results: list[StepResult] = []
                run_scenario(stack, results.append)
            finally:
                stack.stop()
        failed = [result for result in results if not result.ok]
        self.assertEqual([result.label for result in failed], ["hook PermissionRequest"])
        self.assertEqual(failed[0].mood, "working")
        self.assertIn("expected board mood alert", failed[0].detail)
        self.assertIn("err unknown mood", failed[0].board_said)


if __name__ == "__main__":
    unittest.main()
