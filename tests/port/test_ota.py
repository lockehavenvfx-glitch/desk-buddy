"""deskbuddy.ota against a local HTTP server on 127.0.0.1 emulating the board's update server."""
from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Mapping, Optional, Sequence
from urllib.parse import parse_qs, urlparse

from deskbuddy.art.herdbin import join_art
from deskbuddy.config import AppConfig, load_app_config
from deskbuddy.flash import FlashFiles, RunResult
from deskbuddy.ota import OtaDeps, OtaOptions, OtaTiming, run_ota
from deskbuddy.wifi_setup import save_runtime_config
from tests.contracts.support import write_display_yaml
from tests.contracts.test_herd import tiny_herd
from tests.port.test_flash import CSV, make_blob

TOKEN = "feedfacecafe0123456789ab"
FAST = OtaTiming(info_timeout=5, upload_timeout=10, restart_grace=0, back_within=2, back_poll=0.01,
                 back_info_timeout=2)


class BoardState:
    def __init__(self) -> None:
        self.app = b"old program"
        self.art = b""
        self.app_room = 0x100000
        self.art_room = 0x8000
        self.posts: list[tuple[str, int, Mapping[str, str]]] = []
        self.tokens_seen: list[Optional[str]] = []
        self.lock = threading.Lock()


def _sha(data: bytes, length: int) -> str:
    if length <= 0 or length > len(data):
        return ""
    return hashlib.sha256(data[:length]).hexdigest()


def make_handler(state: BoardState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _reply(self, status: int, body: str, content_type: str = "text/plain") -> None:
            raw = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorised(self) -> bool:
            token = self.headers.get("X-Lump-Token")
            state.tokens_seen.append(token)
            if token != TOKEN:
                self._reply(401, "pairing token needed")
                return False
            return True

        def do_GET(self) -> None:
            if not self._authorised():
                return
            url = urlparse(self.path)
            if url.path != "/info":
                self._reply(404, "not found")
                return
            query = parse_qs(url.query)
            app_len = int(query.get("app_len", ["0"])[0])
            art_len = int(query.get("art_len", ["0"])[0])
            with state.lock:
                body = {
                    "running": "app0",
                    "app_sha": _sha(state.app, app_len),
                    "art_sha": _sha(state.art, art_len),
                    "art_ok": bool(state.art),
                    "art_room": state.art_room,
                    "app_room": state.app_room,
                }
            self._reply(200, json.dumps(body), "application/json")

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            data = self.rfile.read(length)
            if not self._authorised():
                return
            kind = self.path.rsplit("/", 1)[-1]
            headers = {key: value for key, value in self.headers.items()}
            if self.headers.get("X-Lump-Size") != str(len(data)):
                self._reply(500, "err size mismatch")
                return
            with state.lock:
                state.posts.append((kind, len(data), headers))
                if kind == "art":
                    if self.headers.get("X-Lump-Sha256") != hashlib.sha256(data).hexdigest():
                        self._reply(500, "err hash mismatch")
                        return
                    state.art = data
                elif kind == "app":
                    if self.headers.get("X-Lump-MD5") != hashlib.md5(data).hexdigest():
                        self._reply(500, "err md5 mismatch")
                        return
                    state.app = data
                else:
                    self._reply(404, "not found")
                    return
            self._reply(200, "ok, restarting")

    return Handler


class OtaTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ota test ")
        base = Path(self._tmp.name)
        self.state = BoardState()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        port = self.server.server_address[1]
        self.config: AppConfig = load_app_config(write_display_yaml(base / "cfg", {"device.wifi.ota_port": port}))
        self.root = base / "repo with space"
        build = self.root / "firmware" / ".pio" / "build" / "buddy"
        build.mkdir(parents=True)
        self.app = b"new program bytes" * 10
        (build / "firmware.bin").write_bytes(self.app)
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
            platformio_core=self.root / ".platformio",
            boot_app0=self.root / "boot_app0.bin",
            pio=pio,
            paced_script=self.root / "tools" / "paced_esptool.py",
        )
        self.art_path = self.root / self.config.art.output_for(self.config.art.active)
        self.art_path.parent.mkdir(parents=True)
        self.art = make_blob(self.config.display.pixel_count)
        self.art_path.write_bytes(self.art)
        self.config_json = base / "home dir" / "config.json"
        save_runtime_config(self.config_json, {"lump_token": TOKEN, "lump_host": "127.0.0.1"})
        self.lines: list[str] = []
        self.runs: list[list[str]] = []

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def runner(self, argv: Sequence[str], env: Mapping[str, str], cwd: Optional[Path], echo: object) -> RunResult:
        self.runs.append(list(argv))
        return RunResult(0, "SUCCESS")

    def run_ota(self, **options: object) -> int:
        deps = OtaDeps(
            config_json=self.config_json,
            files=self.files,
            runner=self.runner,
            echo=self.lines.append,
            stream=lambda text: None,
            sleep=lambda seconds: None,
            timing=FAST,
        )
        values: dict[str, object] = {"no_build": True}
        values.update(options)
        code = run_ota(OtaOptions(**values), self.config, deps)  # type: ignore[arg-type]
        self.assertNotIn(TOKEN, "\n".join(self.lines), "the token is never printed")
        return code

    @property
    def output(self) -> str:
        return "\n".join(self.lines)

    def test_sends_what_differs_then_nothing(self) -> None:
        self.assertEqual(self.run_ota(), 0)
        self.assertEqual([kind for kind, _size, _headers in self.state.posts], ["art", "app"])
        self.assertEqual(self.state.art, self.art)
        self.assertEqual(self.state.app, self.app)
        self.lines.clear()
        self.assertEqual(self.run_ota(), 0)
        self.assertEqual(len(self.state.posts), 2, "unchanged content is not re-sent")
        self.assertIn("art: already up to date", self.output)
        self.assertIn("program: already up to date", self.output)

    def test_art_only(self) -> None:
        self.assertEqual(self.run_ota(art=True), 0)
        self.assertEqual([kind for kind, _size, _headers in self.state.posts], ["art"])
        self.assertEqual(self.runs, [])

    def test_force_resends(self) -> None:
        self.state.art = self.art
        self.assertEqual(self.run_ota(art=True), 0)
        self.assertEqual(self.state.posts, [])
        self.assertEqual(self.run_ota(art=True, force=True), 0)
        self.assertEqual(len(self.state.posts), 1)

    def test_every_request_carries_the_token(self) -> None:
        self.assertEqual(self.run_ota(app=True), 0)
        self.assertTrue(self.state.tokens_seen)
        self.assertEqual(set(self.state.tokens_seen), {TOKEN})

    def test_wrong_token_is_401(self) -> None:
        save_runtime_config(self.config_json, {"lump_token": "wrong-token", "lump_host": "127.0.0.1"})
        self.assertEqual(self.run_ota(), 1)
        self.assertIn("refused the pairing token", self.output)
        self.assertNotIn("wrong-token", self.output)
        self.assertEqual(self.state.posts, [])

    def test_no_token(self) -> None:
        save_runtime_config(self.config_json, {"lump_host": "127.0.0.1"})
        self.assertEqual(self.run_ota(), 1)
        self.assertIn("wifi_setup", self.output)
        self.assertEqual(self.state.tokens_seen, [])

    def test_invalid_art_is_never_sent(self) -> None:
        self.art_path.write_bytes(make_blob(self.config.display.pixel_count + 1))
        self.assertEqual(self.run_ota(art=True), 1)
        self.assertEqual(self.state.tokens_seen, [], "nothing reached the board")
        self.assertIn("not a valid art blob", self.output)

    def test_art_with_a_herd_is_sent_whole(self) -> None:
        joined = join_art(self.art, tiny_herd())
        self.art_path.write_bytes(joined)
        self.assertEqual(self.run_ota(art=True), 0)
        self.assertEqual(self.state.art, joined)
        self.assertIn("herd", self.output)

    def test_garbage_after_the_blob_is_never_sent(self) -> None:
        self.art_path.write_bytes(self.art + b"\x00\x00\x00\x00junk")
        self.assertEqual(self.run_ota(art=True), 1)
        self.assertEqual(self.state.posts, [])
        self.assertIn("not a valid art blob", self.output)

    def test_art_bigger_than_board_room(self) -> None:
        self.state.art_room = len(self.art) - 1
        self.assertEqual(self.run_ota(art=True), 1)
        self.assertIn("over by 1", self.output)
        self.assertEqual(self.state.posts, [])

    def test_build_runs_pio_for_app(self) -> None:
        self.assertEqual(self.run_ota(app=True, no_build=False), 0)
        self.assertEqual(self.runs, [[str(self.files.pio), "run", "-d", str(self.files.firmware_dir)]])

    def test_host_option_and_unresolvable_host(self) -> None:
        self.assertEqual(self.run_ota(art=True, host="no-such-board.invalid"), 1)
        self.assertIn("--host", self.output)
        self.assertEqual(self.state.tokens_seen, [])


if __name__ == "__main__":
    unittest.main()
