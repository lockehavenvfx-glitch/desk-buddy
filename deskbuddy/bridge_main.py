"""Windows launcher for upstream's tools/buddy_bridge.py, run as `pythonw -m deskbuddy.bridge_main`.

Upstream's bridge is loaded unchanged from the repo and given Windows parts: the port's
BoardLink in place of its Device, NullFocus, and its own Sounds class whose `afplay` calls are
routed to a SoundPlayer by replacing the module's `subprocess` name (deskbuddy.platform.afplay_shim).
Everything else (hook rules, HTTP handler, calendar, Slack, state file) is upstream code.

The herd (docs/PROTOCOL.md section 8) is added from the outside: a HerdReporter watches the
Buddy, a Handler subclass pokes it after every POST, Buddy.status is wrapped on the instance to
add the `herd` key, and the link's on_ready resends the `g` line after upstream's resend.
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

from deskbuddy.config import AppConfig, HerdConfig, config_dir, load_app_config, load_herd, repo_root
from deskbuddy.contracts import BoardLink, PathProvider, SoundPlayer, WindowWatcher
from deskbuddy.errors import ConfigError, DeskBuddyError
from deskbuddy.herd import HerdReporter
from deskbuddy.paths import HOME_ENV, RuntimePaths
from deskbuddy.platform.afplay_shim import AfplayShim
from deskbuddy.platform.null import NullFocus, NullWatcher

__all__ = [
    "BridgeBuddy",
    "BridgeServer",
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


class BridgeServer(ThreadingHTTPServer):
    """Upstream's HTTP server; server_close() also stops the herd reporter's thread."""

    herd: Optional[HerdReporter] = None

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            reporter = self.herd
            if reporter is not None:
                reporter.close()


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


def _load_herd_or_disabled() -> HerdConfig:
    """herd.yaml, or a disabled herd if the file is missing or wrong.

    The bridge runs windowless: refusing to start over a typo in a layout file would freeze
    the cube with nothing on screen to say why. The single deer keeps working instead, and
    bridge.log says what is wrong with the file.
    """
    try:
        return load_herd()
    except ConfigError as exc:
        log.warning("herd disabled: %s", exc)
        return HerdConfig(enabled=False, min_deer=1, layers=(), slots=(), animations={},
                          source=config_dir() / "herd.yaml")


def _herd_handler(handler: Any, reporter: HerdReporter) -> Any:
    """A subclass of upstream's Handler whose do_POST pokes the herd reporter afterwards."""
    upstream_post: Any = handler.do_POST

    def do_post(self: Any) -> None:
        try:
            upstream_post(self)
        finally:
            reporter.poke()

    return type("HerdHandler", (handler,), {"do_POST": do_post})


def _wrap_hook(buddy: Any, reporter: HerdReporter) -> None:
    """Replace buddy.hook on the instance so the herd reporter sees each hook payload first."""
    upstream_hook: Any = buddy.hook

    def hook(payload: Any) -> None:
        if isinstance(payload, dict):
            reporter.observe(cast("dict[str, object]", payload))
        upstream_hook(payload)

    setattr(buddy, "hook", hook)


def _wrap_status(buddy: Any, reporter: HerdReporter) -> None:
    """Replace buddy.status on the instance with one that adds the `herd` key last."""
    upstream_status: Any = buddy.status

    def status() -> dict[str, object]:
        data = cast("dict[str, object]", upstream_status())
        data["herd"] = reporter.status()
        return data

    setattr(buddy, "status", status)


def build(
    config: AppConfig,
    paths: PathProvider,
    link: BoardLink,
    sound_player: SoundPlayer,
    watcher: WindowWatcher,
    port: Optional[int] = None,
    herd: Optional[HerdConfig] = None,
) -> tuple[BridgeServer, BridgeBuddy, ModuleType]:
    """Load upstream's bridge, wire the Windows parts in, and bind (not serve) its HTTP server.

    Sets DESKBUDDY_HOME to `paths.home` for this process. `port` overrides bridge.http_port
    (tests pass 0 for an ephemeral port); `herd` defaults to load_herd(). Starts upstream's
    daemon threads (tick, calendar, Slack), the herd reporter's thread once the server is
    bound (server.server_close() stops it; it is `server.herd`) and, if `watcher.available`,
    a watcher thread.
    """
    herd_config = herd if herd is not None else _load_herd_or_disabled()
    os.environ[HOME_ENV] = str(paths.home)
    paths.ensure()
    if not paths.sounds_json.exists():
        log.info("no %s yet: sounds stay off until tools/make_sounds.py has made them", paths.sounds_json)

    module = load_upstream(repo_root())
    _share_upstream_log()
    setattr(module, "subprocess", AfplayShim(sound_player))

    upstream: Any = module          # dynamically loaded upstream code: untyped by nature
    buddy: Any = upstream.Buddy(dev=link, focus=NullFocus(), sounds=upstream.Sounds())
    reporter = HerdReporter(buddy, module, link, herd_config)

    def on_ready() -> None:
        buddy.resend()
        reporter.resend()

    link.on_ready = on_ready
    link.on_line = buddy.board_line
    _wrap_status(buddy, reporter)
    _wrap_hook(buddy, reporter)
    setattr(module, "buddy", buddy)
    buddy.app = upstream.AppPages(buddy)
    buddy.calendar = upstream.Calendar()
    buddy.slack = upstream.SlackWatch(buddy)

    if watcher.available:
        threading.Thread(
            target=_watch_windows, args=(watcher, buddy.app), name="window-watcher", daemon=True
        ).start()

    host = config.bridge.http_host
    handler = _herd_handler(upstream.Handler, reporter)
    server = BridgeServer((host, config.bridge.http_port if port is None else port), handler)
    server.herd = reporter
    reporter.start()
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
