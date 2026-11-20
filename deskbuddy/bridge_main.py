"""Windows launcher for upstream's tools/buddy_bridge.py, run as `pythonw -m deskbuddy.bridge_main`.

Upstream's bridge is loaded unchanged from the repo and given Windows parts: the port's
BoardLink in place of its Device, NullFocus, and its own Sounds class whose `afplay` calls are
routed to a SoundPlayer by replacing the module's `subprocess` name (deskbuddy.platform.afplay_shim).
Everything else (hook rules, HTTP handler, calendar, Slack, state file) is upstream code.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import IO, Any, Mapping, Optional, Protocol, TextIO, cast

from deskbuddy.config import AppConfig, load_app_config, repo_root
from deskbuddy.contracts import BoardLink, PathProvider, SoundPlayer, WindowWatcher
from deskbuddy.errors import ConfigError, DeskBuddyError
from deskbuddy.paths import HOME_ENV, RuntimePaths
from deskbuddy.platform.afplay_shim import AfplayShim
from deskbuddy.platform.null import NullFocus, NullWatcher

__all__ = [
    "BridgeBuddy",
    "UPSTREAM_BRIDGE",
    "UPSTREAM_LOGGER",
    "redirect_missing_streams",
    "load_upstream",
    "build",
    "main",
]

log = logging.getLogger("deskbuddy.bridge_main")

UPSTREAM_BRIDGE = Path("tools") / "buddy_bridge.py"     # relative to the repo root
UPSTREAM_MODULE_NAME = "buddy_bridge"
UPSTREAM_LOGGER = "bridge"                              # upstream's logger, which owns bridge.log
PORT_LOGGER = "deskbuddy"


class BridgeBuddy(Protocol):
    """The parts of upstream's Buddy the launcher and its tests use."""

    def resend(self) -> None: ...
    def board_line(self, text: str) -> None: ...
    def hook(self, payload: Mapping[str, object]) -> None: ...
    def status(self) -> Mapping[str, object]: ...


def redirect_missing_streams(paths: PathProvider) -> Optional[IO[str]]:
    """Under pythonw sys.stdout and sys.stderr are None, and upstream calls sys.stderr.isatty()
    at import. If either is None, point both at `paths.bridge_out` (append, line-buffered,
    UTF-8) and return the opened file; otherwise change nothing and return None.
    """
    stdout = cast("Optional[TextIO]", sys.stdout)
    stderr = cast("Optional[TextIO]", sys.stderr)
    if stdout is not None and stderr is not None:
        return None
    paths.home.mkdir(parents=True, exist_ok=True)
    stream = open(paths.bridge_out, "a", encoding="utf-8", buffering=1, newline="\n")
    sys.stdout = stream
    sys.stderr = stream
    return stream


def load_upstream(root: Path) -> ModuleType:
    """Execute `<root>/tools/buddy_bridge.py` as a fresh module, the way tests/test_bridge.py does.

    Upstream reads DESKBUDDY_HOME and opens bridge.log while it loads, so set the environment first.
    """
    source = root / UPSTREAM_BRIDGE
    if not source.is_file():
        raise ConfigError(f"{source}: upstream bridge not found; run the launcher from a full checkout")
    spec = importlib.util.spec_from_file_location(UPSTREAM_MODULE_NAME, source)
    if spec is None or spec.loader is None:
        raise ConfigError(f"{source}: cannot be loaded as a Python module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _share_upstream_log() -> None:
    """Send deskbuddy.* info lines to upstream's bridge.log handler(s) too (one rotating file)."""
    port_logger = logging.getLogger(PORT_LOGGER)
    for handler in logging.getLogger(UPSTREAM_LOGGER).handlers:
        if handler not in port_logger.handlers:
            port_logger.addHandler(handler)
    if port_logger.level == logging.NOTSET or port_logger.level > logging.INFO:
        port_logger.setLevel(logging.INFO)


def _watch_windows(watcher: WindowWatcher, app: Any) -> None:
    """Daemon thread: feed each non-None watcher snapshot to upstream's AppPages.snapshot()."""
    last_problem: Optional[str] = None
    while True:
        try:
            snapshot = watcher.snapshot()
            if snapshot is not None:
                app.snapshot(dict(snapshot.payload))
            last_problem = None
        except Exception as exc:      # thread top level: one bad snapshot must not stop watching
            problem = f"{type(exc).__name__}: {exc}"
            if problem != last_problem:
                log.exception("window watcher failed")
                last_problem = problem
        time.sleep(watcher.poll_seconds)


def build(
    config: AppConfig,
    paths: PathProvider,
    link: BoardLink,
    sound_player: SoundPlayer,
    watcher: WindowWatcher,
    port: Optional[int] = None,
) -> tuple[ThreadingHTTPServer, BridgeBuddy, ModuleType]:
    """Load upstream's bridge, wire the Windows parts in, and bind (not serve) its HTTP server.

    Sets DESKBUDDY_HOME to `paths.home` for this process. `port` overrides bridge.http_port
    (tests pass 0 for an ephemeral port). Starts upstream's daemon threads (tick, calendar,
    Slack) and, if `watcher.available`, a watcher thread.
    """
    os.environ[HOME_ENV] = str(paths.home)
    paths.ensure()
    if not paths.sounds_json.exists():
        log.info("no %s yet: sounds stay off until tools/make_sounds.py has made them", paths.sounds_json)

    module = load_upstream(repo_root())
    _share_upstream_log()
    setattr(module, "subprocess", AfplayShim(sound_player))

    upstream: Any = module          # dynamically loaded upstream code: untyped by nature
    buddy: Any = upstream.Buddy(dev=link, focus=NullFocus(), sounds=upstream.Sounds())
    link.on_ready = buddy.resend
    link.on_line = buddy.board_line
    setattr(module, "buddy", buddy)
    buddy.app = upstream.AppPages(buddy)
    buddy.calendar = upstream.Calendar()
    buddy.slack = upstream.SlackWatch(buddy)

    if watcher.available:
        threading.Thread(
            target=_watch_windows, args=(watcher, buddy.app), name="window-watcher", daemon=True
        ).start()

    host = config.bridge.http_host
    server = ThreadingHTTPServer((host, config.bridge.http_port if port is None else port), upstream.Handler)
    bound_port = int(server.server_address[1])
    log.info("desk-buddy bridge listening on %s:%d", host, bound_port)
    return server, cast(BridgeBuddy, buddy), module


def main() -> int:
    """Entry point for the scheduled task. Returns the process exit code."""
    paths = RuntimePaths()
    redirect_missing_streams(paths)
    try:
        config = load_app_config()
    except DeskBuddyError as exc:
        print(f"desk-buddy bridge: {exc}", file=sys.stderr)
        return 1

    from deskbuddy.device.link import make_board_link
    from deskbuddy.platform.windows.sound import WinsoundPlayer

    link = make_board_link(config, paths)
    try:
        server, _buddy, _module = build(config, paths, link, WinsoundPlayer(paths.sounds_dir), NullWatcher())
    except DeskBuddyError as exc:
        link.close()
        print(f"desk-buddy bridge: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        link.close()
        print(
            f"desk-buddy bridge: cannot listen on {config.bridge.http_host}:{config.bridge.http_port} "
            f"({exc.strerror or exc}); is another bridge already running?",
            file=sys.stderr,
        )
        return 1
    try:
        server.serve_forever()
    finally:
        server.server_close()
        link.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
