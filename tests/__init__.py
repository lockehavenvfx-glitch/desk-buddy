"""Test discovery for the whole suite: `python -m unittest discover -s tests -t .`

Upstream's tests/test_bridge.py is left out of plain discovery and run by
tests/port/test_upstream_bridge.py instead, which imports it once and lets it delete its temp
bridge.log on Windows (see that module). Everything else is discovered as usual.
"""
from __future__ import annotations

import fnmatch
import os
import unittest
from typing import Optional

_RUN_ELSEWHERE = ("test_bridge.py",)        # run by tests/port/test_upstream_bridge.py


def load_tests(
    loader: unittest.TestLoader, standard_tests: unittest.TestSuite, pattern: Optional[str]
) -> unittest.TestSuite:
    here = os.path.dirname(os.path.abspath(__file__))
    top = os.path.dirname(here)
    match = pattern or "test*.py"
    for entry in sorted(os.listdir(here)):
        full = os.path.join(here, entry)
        if os.path.isdir(full):
            if os.path.isfile(os.path.join(full, "__init__.py")):
                standard_tests.addTests(loader.discover(full, match, top))
        elif entry.endswith(".py") and fnmatch.fnmatch(entry, match) and entry not in _RUN_ELSEWHERE:
            standard_tests.addTests(loader.loadTestsFromName(f"{__name__}.{entry[:-3]}"))
    return standard_tests
