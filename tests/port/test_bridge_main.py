"""The Windows launcher: upstream's bridge built with fakes and served on an ephemeral port."""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

from deskbuddy.bridge_main import UPSTREAM_LOGGER, PORT_LOGGER, build, redirect_missing_streams
from tests.contracts.support import FIXTURE_HERD_YAML
from deskbuddy.config import HerdConfig, load_app_config, load_herd
from deskbuddy.contracts import LINK_FAKE, BoardLink, LineCallback, ReadyCallback
from deskbuddy.fakes import FakeSoundPlayer
from deskbuddy.paths import HOME_ENV, RuntimePaths
from deskbuddy.platform.null import NullWatcher
from tests.contracts.support import wait_until, write_silent_wav


class StubLink:
    """BoardLink that is always connected and records what the bridge sends."""

    def __init__(self) -> None:
        self.on_ready: Optional[ReadyCallback] = None
        self.on_line: Optional[LineCallback] = None
        self.sent: list[str] = []
        self.closed = False
        self._lock = threading.Lock()

    @property
    def connected(self) -> bool:
        return not self.closed

    @property
    def link(self) -> Optional[str]:
        return None if self.closed else LINK_FAKE

    def send(self, cmd: str, quiet: bool = False) -> bool:
        if self.closed:
            return False
        with self._lock:
            self.sent.append(cmd)
        return True

    def close(self) -> None:
        self.closed = True

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self.sent)


def _no_tick(now: float) -> None:
    """Stands in for Buddy.tick once a test is over."""


class LauncherTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="db launcher ", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths(home=Path(tmp.name) / "desk buddy home")
        self._restore_env(os.environ.get(HOME_ENV))
        self._loggers = [logging.getLogger(UPSTREAM_LOGGER), logging.getLogger(PORT_LOGGER)]
        self._handlers_before = [list(logger.handlers) for logger in self._loggers]
        self._level_before = self._loggers[1].level
        self.addCleanup(self._drop_new_log_handlers)

    def _restore_env(self, value: Optional[str]) -> None:
        def restore() -> None:
            if value is None:
                os.environ.pop(HOME_ENV, None)
            else:
                os.environ[HOME_ENV] = value

        self.addCleanup(restore)

    def _drop_new_log_handlers(self) -> None:
        """Close the handlers upstream opened on bridge.log, so Windows can delete the temp dir."""
        existed = [handler for before in self._handlers_before for handler in before]
        for logger, before in zip(self._loggers, self._handlers_before):
            for handler in list(logger.handlers):
                if handler not in before:
                    logger.removeHandler(handler)
                    if handler not in existed:
                        handler.close()
        self._loggers[1].setLevel(self._level_before)

    def start(self, with_sounds: bool = True, herd: Optional[HerdConfig] = None) -> None:
        if with_sounds:
            write_silent_wav(self.paths.sounds_dir / "needs_you_c.wav", seconds=0.5)
            self.paths.sounds_json.write_text(
                json.dumps({"enabled": False, "volume": 0.6, "moments": {}}, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
        self.link = StubLink()
        link: BoardLink = self.link
        self.player = FakeSoundPlayer(self.paths.sounds_dir)
        server, buddy, module = build(
            load_app_config(), self.paths, link, self.player, NullWatcher(), port=0, herd=herd
        )
        self.buddy = buddy
        self.module = module
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop() -> None:
            server.shutdown()
            server.server_close()
            setattr(buddy, "tick", _no_tick)      # quiet upstream's 1 s loop before cleanup
            thread.join(timeout=5)

        self.addCleanup(stop)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def request(self, method: str, path: str, body: bytes = b"") -> tuple[int, bytes]:
        req = urllib.request.Request(self.base + path, data=body if method == "POST" else None, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as reply:
                return reply.status, reply.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read()

    def test_hook_reaches_the_board_and_status(self) -> None:
        self.start()
        hook = {"hook_event_name": "UserPromptSubmit", "session_id": "abcdef123456", "cwd": "C:/x y"}
        status, _ = self.request("POST", "/hook", json.dumps(hook).encode("utf-8"))
        self.assertEqual(status, 204)
        self.assertTrue(wait_until(lambda: "s working" in self.link.snapshot()), self.link.snapshot())
        status, body = self.request("GET", "/status")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["mood"], "working")
        self.assertTrue(data["device"])
        self.assertEqual(data["link"], LINK_FAKE)
        self.assertEqual(data["focus"]["claude_in_front"], False)

    def test_herd_line_and_status(self) -> None:
        herd = dataclasses.replace(load_herd(FIXTURE_HERD_YAML), enabled=True)
        self.start(herd=herd)
        empty = "g " + " ".join(["-"] * len(herd.slots))
        self.assertTrue(wait_until(lambda: empty in self.link.snapshot()), self.link.snapshot())
        hook = {"hook_event_name": "UserPromptSubmit", "session_id": "abcdef123456", "cwd": "C:/x y"}
        status, _ = self.request("POST", "/hook", json.dumps(hook).encode("utf-8"))
        self.assertEqual(status, 204)
        working = "g " + " ".join(["working"] + ["-"] * (len(herd.slots) - 1))
        self.assertTrue(wait_until(lambda: working in self.link.snapshot()), self.link.snapshot())
        status, body = self.request("GET", "/status")
        data = json.loads(body)
        self.assertEqual(list(data)[-1], "herd")
        self.assertEqual(data["herd"][0], {"session": "abcdef12", "state": "working"})
        self.assertEqual(data["herd"][1:], [None] * (len(herd.slots) - 1))
        # on_ready (board resync) resends upstream's state and then the herd line.
        before = len(self.link.snapshot())
        assert self.link.on_ready is not None
        self.link.on_ready()
        resent = [line for line in self.link.snapshot()[before:] if not line.startswith("h ")]
        self.assertIn("s working", resent)
        self.assertEqual(resent[-1], working)

    def test_herd_disabled_sends_no_g_line(self) -> None:
        self.start(herd=dataclasses.replace(load_herd(FIXTURE_HERD_YAML), enabled=False))
        hook = {"hook_event_name": "UserPromptSubmit", "session_id": "abcdef123456", "cwd": "C:/x y"}
        self.request("POST", "/hook", json.dumps(hook).encode("utf-8"))
        self.assertTrue(wait_until(lambda: "s working" in self.link.snapshot()))
        status, body = self.request("GET", "/status")
        self.assertEqual(json.loads(body)["herd"], [])
        self.assertFalse([line for line in self.link.snapshot() if line.startswith("g")])

    def test_sound_play_reaches_the_sound_player(self) -> None:
        self.start()
        status, body = self.request("POST", "/sound", b"play needs_you")
        self.assertEqual((status, body), (200, b"ok"))
        self.assertEqual(self.player.played, [(self.paths.sounds_dir / "needs_you_c.wav", 0.6)])

    def test_callbacks_are_wired(self) -> None:
        self.start()
        self.assertIsNotNone(self.link.on_ready)
        self.assertIsNotNone(self.link.on_line)
        self.assertIs(getattr(self.module, "buddy"), self.buddy)
        self.assertIsNot(getattr(self.module, "subprocess"), __import__("subprocess"))
        assert self.link.on_line is not None
        self.link.on_line("tap")                           # must not raise

    def test_runs_without_sounds_json(self) -> None:
        self.start(with_sounds=False)
        self.assertFalse(self.paths.sounds_json.exists())
        status, body = self.request("GET", "/sound")
        self.assertEqual((status, json.loads(body)), (200, {}))
        status, body = self.request("POST", "/sound", b"play needs_you")
        self.assertEqual((status, body), (404, b"no such sound"))

    def test_home_and_log(self) -> None:
        self.start()
        self.assertEqual(os.environ[HOME_ENV], str(self.paths.home))
        self.assertTrue(self.paths.sounds_dir.is_dir())
        for handler in self._loggers[0].handlers:
            handler.flush()
        self.assertIn("listening on 127.0.0.1:", self.paths.bridge_log.read_text(encoding="utf-8"))


class PythonwStreams(unittest.TestCase):
    def test_none_streams_go_to_bridge_out(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db pythonw ") as folder:
            paths = RuntimePaths(home=Path(folder) / "desk buddy home")
            saved = (sys.stdout, sys.stderr)
            stream = None
            try:
                sys.stdout = None           # type: ignore[assignment]
                sys.stderr = None           # type: ignore[assignment]
                stream = redirect_missing_streams(paths)
                assert stream is not None
                self.assertIs(sys.stdout, stream)
                self.assertIs(sys.stderr, stream)
                self.assertFalse(stream.isatty())           # what upstream calls at import
                print("hello from pythonw")
                print("trouble", file=sys.stderr)
            finally:
                sys.stdout, sys.stderr = saved
                if stream is not None:
                    stream.close()
            text = paths.bridge_out.read_text(encoding="utf-8")
            self.assertIn("hello from pythonw\n", text)
            self.assertIn("trouble\n", text)

    def test_real_streams_are_left_alone(self) -> None:
        with tempfile.TemporaryDirectory(prefix="db pythonw ") as folder:
            paths = RuntimePaths(home=Path(folder) / "desk buddy home")
            saved = (sys.stdout, sys.stderr)
            self.assertIsNone(redirect_missing_streams(paths))
            self.assertEqual((sys.stdout, sys.stderr), saved)
            self.assertFalse(paths.bridge_out.exists())


if __name__ == "__main__":
    unittest.main()
