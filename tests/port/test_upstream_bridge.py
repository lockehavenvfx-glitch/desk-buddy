"""Upstream's tests/test_bridge.py, run unchanged on Windows.

Upstream's setUp deletes every file in its temp DESKBUDDY_HOME, including bridge.log, which
the bridge module's RotatingFileHandler keeps open. POSIX allows that; Windows refuses
(WinError 32). Here the upstream module is imported once (tests/__init__.py keeps plain
discovery from importing it a second time) and the `os` name inside it is given a `remove`
that first closes any log handler holding that file. The handler reopens the file on its next
record. Every upstream test and assertion runs as written.

Run the whole suite with `python -m unittest discover -s tests -t .`;
`python -m unittest tests.test_bridge` on its own still fails on Windows.
"""
from __future__ import annotations

import importlib
import logging
import os
import unittest
from types import ModuleType
from typing import Optional

UPSTREAM_TESTS = "tests.test_bridge"
UPSTREAM_LOGGER = "bridge"


def _same_file(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _release_log_file(path: str) -> None:
    """Close every file handler on upstream's logger (and the port's) that has `path` open."""
    for name in (UPSTREAM_LOGGER, "deskbuddy"):
        for handler in logging.getLogger(name).handlers:
            if isinstance(handler, logging.FileHandler) and _same_file(handler.baseFilename, path):
                handler.close()


class _LogAwareOs:
    """Stands in for `os` inside upstream's test module; only `remove` differs."""

    def __init__(self, real: ModuleType) -> None:
        self._real = real

    def remove(self, path: str) -> None:
        _release_log_file(path)
        self._real.remove(path)

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)


def _upstream() -> ModuleType:
    module = importlib.import_module(UPSTREAM_TESTS)      # executed once per run, then cached
    if not isinstance(getattr(module, "os"), _LogAwareOs):
        setattr(module, "os", _LogAwareOs(os))
    return module


class UpstreamLoadedOnce(unittest.TestCase):
    def test_one_log_handler_for_upstream_home(self) -> None:
        module = _upstream()
        home = getattr(module, "HOME")
        log_file = os.path.join(home, "bridge.log")
        handlers = [
            handler
            for handler in logging.getLogger(UPSTREAM_LOGGER).handlers
            if isinstance(handler, logging.FileHandler) and _same_file(handler.baseFilename, log_file)
        ]
        self.assertEqual(len(handlers), 1)


def load_tests(
    loader: unittest.TestLoader, standard_tests: unittest.TestSuite, pattern: Optional[str]
) -> unittest.TestSuite:
    standard_tests.addTests(loader.loadTestsFromModule(_upstream()))
    return standard_tests
