"""Install and remove the bridge's hooks and status line in a Claude Code settings.json.

    python -m deskbuddy.hooks                      # %USERPROFILE%\\.claude\\settings.json
    python -m deskbuddy.hooks --config-dir DIR     # another Claude Code config folder
    python -m deskbuddy.hooks --uninstall
    python -m deskbuddy.hooks --restore DIR\\settings.json.bak-YYYYMMDD-HHMMSS
    python -m deskbuddy.hooks --dry-run            # say what would change, write nothing

Each hook is exec form (an interpreter .exe plus an args list), so no shell is involved. The
status line has no exec form: it is one command string that must parse the same under Git Bash
and PowerShell (see docs/PORT_PLAN.md section 5.3).
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, cast

from deskbuddy.config import BridgeConfig
from deskbuddy.contracts import HookChange
from deskbuddy.errors import DeskBuddyError, HookInstallError

__all__ = [
    "EVENTS",
    "HOOK_MODULE",
    "STATUSLINE_MODULE",
    "HOOK_TIMEOUT_SECONDS",
    "SettingsHookInstaller",
    "windows_short_path",
    "main",
]

log = logging.getLogger("deskbuddy.hooks")

# Event name -> matcher (None: the event takes no matcher). Upstream's eleven plus
# PermissionDenied and ElicitationResult, which upstream's bridge handles (docs/PROTOCOL.md 2).
EVENTS: Mapping[str, Optional[str]] = {
    "SessionStart": "*",
    "UserPromptSubmit": None,
    "PreToolUse": "*",
    "PermissionRequest": "*",
    "PermissionDenied": "*",
    "PostToolUse": "*",
    "PostToolUseFailure": "*",
    "Notification": "*",
    "Elicitation": "*",
    "ElicitationResult": "*",
    "Stop": None,
    "StopFailure": "*",
    "SessionEnd": "*",
    # Not handled by upstream's bridge; the herd reporter counts running subagents with them.
    "SubagentStart": None,
    "SubagentStop": None,
}
HOOK_MODULE = "deskbuddy.hook_client"
STATUSLINE_MODULE = "deskbuddy.statusline"
HOOK_TIMEOUT_SECONDS = 5
STATUS_LINE = "statusLine"
SETTINGS_NAME = "settings.json"
BACKUP_STAMP = "%Y%m%d-%H%M%S"

# A status line word made only of these characters means the same to Git Bash and PowerShell
# when written bare (no quotes): no spaces, quotes, $, `, ;, &, |, <, >, (, ), {, }, [, ], @,
# commas or backslashes. "~" is allowed (8.3 names) but never as a word's first character.
_SHELL_NEUTRAL_WORD = re.compile(r"^[A-Za-z0-9._/:-][A-Za-z0-9._/:~-]*$")

ShortPathFinder = Callable[[Path], Optional[Path]]
JsonObject = dict[str, Any]


def windows_short_path(path: Path) -> Optional[Path]:
    """The 8.3 short form of an existing path, or None (not Windows, no short name, missing)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    get_short = ctypes.windll.kernel32.GetShortPathNameW
    get_short.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    get_short.restype = wintypes.DWORD
    size = 1024
    buffer = ctypes.create_unicode_buffer(size)
    length = int(get_short(str(path), buffer, size))
    if length == 0 or length >= size:
        return None
    short = Path(buffer.value)
    return None if short == path else short


def _as_object(value: object) -> Optional[JsonObject]:
    if isinstance(value, dict):
        return cast(JsonObject, value)
    return None


def _as_list(value: object) -> Optional[list[Any]]:
    if isinstance(value, list):
        return cast("list[Any]", value)
    return None


class SettingsHookInstaller:
    """HookInstaller for Claude Code's settings.json (see contracts.HookInstaller).

    `interpreter` is the python written into the hook entries and the status line; it defaults
    to the runtime venv's pythonw.exe. With `dry_run` nothing is backed up or written, and the
    returned HookChange says what would have changed.
    """

    def __init__(
        self,
        bridge: BridgeConfig,
        interpreter: Optional[Path] = None,
        *,
        dry_run: bool = False,
        short_path: ShortPathFinder = windows_short_path,
    ) -> None:
        if interpreter is None:
            from deskbuddy.paths import RuntimePaths

            interpreter = RuntimePaths().pythonw
        self._interpreter = interpreter if interpreter.is_absolute() else interpreter.absolute()
        self._hook_url = bridge.url("/hook")
        self._usage_url = bridge.url("/usage")
        self._marker = f"{bridge.http_host}:{bridge.http_port}/"
        self._dry_run = dry_run
        self._short_path = short_path

    # ---------------------------------------------------------------- what we write

    @property
    def interpreter(self) -> Path:
        return self._interpreter

    def hook_entry(self) -> JsonObject:
        """The exec-form hook written for every event."""
        return {
            "type": "command",
            "command": self._interpreter.as_posix(),
            "args": ["-m", HOOK_MODULE, self._hook_url],
            "async": True,
            "timeout": HOOK_TIMEOUT_SECONDS,
        }

    def hook_group(self, event: str) -> JsonObject:
        group: JsonObject = {}
        matcher = EVENTS[event]
        if matcher is not None:
            group["matcher"] = matcher
        group["hooks"] = [self.hook_entry()]
        return group

    def status_line_command(self) -> tuple[Optional[str], Optional[str]]:
        """(command, None), or (None, note) when no shell-neutral command can be written.

        The interpreter is written bare, because a quoted program is a string expression to
        PowerShell, and `& "..."` means "run in the background" to Git Bash. A path with a space
        or other shell character is replaced by its 8.3 short name when the volume has one.
        """
        program = self._interpreter.as_posix()
        if not _SHELL_NEUTRAL_WORD.match(program):
            short = self._short_path(self._interpreter)
            if short is None or not _SHELL_NEUTRAL_WORD.match(short.as_posix()):
                return None, (
                    f"The status line was not installed: the interpreter path {program!r} "
                    "contains a space or a shell character and has no 8.3 short name, so no "
                    "command string parses the same under Git Bash and PowerShell. Hooks still "
                    "work. Put the runtime venv in a folder without spaces to get the usage colour."
                )
            program = short.as_posix()
        if not _SHELL_NEUTRAL_WORD.match(self._usage_url):
            return None, (
                f"The status line was not installed: the bridge URL {self._usage_url!r} has a "
                "character that Git Bash or PowerShell would interpret. Check bridge.http_host."
            )
        return f"{program} -m {STATUSLINE_MODULE} {self._usage_url}", None

    # ---------------------------------------------------------------- recognising ours

    def _is_our_hook(self, hook: object) -> bool:
        entry = _as_object(hook)
        if entry is None:
            return False
        args = _as_list(entry.get("args"))
        if args is not None and self._hook_url in args:
            return True
        command = entry.get("command")
        return isinstance(command, str) and self._marker in command

    @staticmethod
    def _is_our_status_line(line: object) -> bool:
        entry = _as_object(line)
        if entry is None:
            return False
        command = entry.get("command")
        return isinstance(command, str) and STATUSLINE_MODULE in command

    def _group_is_ours(self, group: object) -> bool:
        """True when any hook in the group is ours."""
        group_object = _as_object(group) or {}
        return any(self._is_our_hook(hook) for hook in _as_list(group_object.get("hooks")) or [])

    def _has_our_hook(self, settings: Mapping[str, Any], event: str) -> bool:
        hooks = _as_object(settings.get("hooks")) or {}
        return any(self._group_is_ours(group) for group in _as_list(hooks.get(event)) or [])

    def _strip_ours(self, groups: list[Any]) -> tuple[list[Any], bool]:
        """Groups with our hooks taken out; a group left with no hooks is dropped."""
        kept: list[Any] = []
        removed = False
        for group in groups:
            group_object = _as_object(group)
            hooks = None if group_object is None else _as_list(group_object.get("hooks"))
            if group_object is None or hooks is None:
                kept.append(group)
                continue
            others = [hook for hook in hooks if not self._is_our_hook(hook)]
            if len(others) == len(hooks):
                kept.append(group)
                continue
            removed = True
            if others:
                kept.append(dict(group_object, hooks=others))
        return kept, removed

    # ---------------------------------------------------------------- HookInstaller

    def install(self, config_dir: Path) -> HookChange:
        """Add the hooks and, unless someone else's is there, the status line."""
        path = config_dir / SETTINGS_NAME
        original = _read_settings(path)
        settings = copy.deepcopy(original) if original is not None else {}
        changed: list[str] = []
        notes: list[str] = []

        hooks = self._hooks_object(settings, path)
        if hooks is None:
            hooks = {}
            settings["hooks"] = hooks
        for event in EVENTS:
            wanted = self.hook_group(event)
            groups = _as_list(hooks.get(event))
            if event in hooks and groups is None:
                raise HookInstallError(
                    f"{path}: hooks.{event} is not a list, so it was not changed. "
                    "Fix it by hand and run the installer again."
                )
            groups = groups or []
            if [group for group in groups if self._group_is_ours(group)] == [wanted]:
                continue
            others, removed = self._strip_ours(groups)
            if removed:
                notes.append(f"{event}: replaced an older desk-buddy hook with the current one.")
            hooks[event] = others + [wanted]
            changed.append(event)

        command, problem = self.status_line_command()
        line = settings.get(STATUS_LINE)
        if problem is not None:
            notes.append(problem)
        elif not line:
            settings[STATUS_LINE] = {"type": "command", "command": command}
            changed.append(STATUS_LINE)
        elif self._is_our_status_line(line):
            wanted_line = dict(_as_object(line) or {}, type="command", command=command)
            if wanted_line != line:
                settings[STATUS_LINE] = wanted_line
                changed.append(STATUS_LINE)
        else:
            current = (_as_object(line) or {}).get("command")
            notes.append(
                f"You already have a status line ({current!r}), so it was left alone. The "
                f"usage colour needs the status line JSON: have yours also run {command}"
            )
        return self._finish(path, original, settings, changed, notes)

    def uninstall(self, config_dir: Path) -> HookChange:
        """Remove our hooks (exec and upstream shell form) and our status line."""
        path = config_dir / SETTINGS_NAME
        original = _read_settings(path)
        if original is None:
            return HookChange(settings_path=path, backup_path=None, changed=(), notes=())
        settings = copy.deepcopy(original)
        changed: list[str] = []
        hooks = self._hooks_object(settings, path)
        if hooks is not None:
            for event in list(hooks):
                groups = _as_list(hooks[event])
                if groups is None:
                    continue
                kept, removed = self._strip_ours(groups)
                if not removed:
                    continue
                changed.append(event)
                if kept:
                    hooks[event] = kept
                else:
                    del hooks[event]
            if changed and not hooks:
                del settings["hooks"]
        if self._is_our_status_line(settings.get(STATUS_LINE)):
            del settings[STATUS_LINE]
            changed.append(STATUS_LINE)
        return self._finish(path, original, settings, changed, [])

    def restore(self, config_dir: Path, backup: Path) -> HookChange:
        """Put `backup` back as settings.json, after backing up the current file."""
        path = config_dir / SETTINGS_NAME
        try:
            content = backup.read_bytes()
        except OSError as exc:
            raise HookInstallError(
                f"Cannot read the backup {backup} ({exc.strerror or exc}). Nothing was changed."
            ) from exc
        restored = _parse_settings(content, backup)
        if path.exists() and backup.resolve() == path.resolve():
            raise HookInstallError(
                f"{backup} is settings.json itself, not a backup. Nothing was changed."
            )
        try:
            current = _read_settings(path) or {}
        except HookInstallError:                    # a broken file is what restore is for
            current = {}
        changed = [
            event for event in EVENTS
            if self._has_our_hook(current, event) != self._has_our_hook(restored, event)
        ]
        if self._is_our_status_line(current.get(STATUS_LINE)) != self._is_our_status_line(
            restored.get(STATUS_LINE)
        ):
            changed.append(STATUS_LINE)
        if self._dry_run:
            return HookChange(path, None, tuple(changed), ())
        backup_path = _backup(path) if path.exists() else None
        _write_atomic(path, content)
        log.info("restored %s from %s", path, backup)
        return HookChange(path, backup_path, tuple(changed), ())

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _hooks_object(settings: JsonObject, path: Path) -> Optional[JsonObject]:
        """The settings' "hooks" object (the same dict, not a copy), or None when absent."""
        if "hooks" not in settings:
            return None
        value: object = settings["hooks"]
        hooks = _as_object(value)
        if hooks is None:
            raise HookInstallError(
                f"{path}: \"hooks\" is not an object, so the file was not changed. "
                "Fix it by hand and run the installer again."
            )
        return hooks

    def _finish(
        self,
        path: Path,
        original: Optional[JsonObject],
        settings: JsonObject,
        changed: Sequence[str],
        notes: Sequence[str],
    ) -> HookChange:
        """Back up and write `settings` if it differs from `original`."""
        if not changed or settings == original:
            return HookChange(path, None, (), tuple(notes))
        if self._dry_run:
            return HookChange(path, None, tuple(changed), tuple(notes))
        backup_path = _backup(path) if original is not None else None
        text = json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
        _write_atomic(path, text.encode("utf-8"))
        log.info("%s: changed %s", path, ", ".join(changed))
        return HookChange(path, backup_path, tuple(changed), tuple(notes))


# ---------------------------------------------------------------- file handling

def _parse_settings(content: bytes, path: Path) -> JsonObject:
    try:
        data: object = json.loads(content.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise HookInstallError(
            f"{path} is not valid JSON ({exc}), so it was not changed. "
            "Fix it by hand or restore a backup, then run the installer again."
        ) from exc
    settings = _as_object(data)
    if settings is None:
        raise HookInstallError(
            f"{path} does not hold a JSON object, so it was not changed. Fix it by hand first."
        )
    return settings


def _read_settings(path: Path) -> Optional[JsonObject]:
    """Parsed settings.json, or None when the file does not exist."""
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise HookInstallError(
            f"Cannot read {path} ({exc.strerror or exc}). Nothing was changed."
        ) from exc
    return _parse_settings(content, path)


def _backup(path: Path) -> Path:
    """Copy `path` to settings.json.bak-YYYYMMDD-HHMMSS beside it. Raises HookInstallError."""
    current = path.read_bytes()
    for _ in range(3):
        target = path.with_name(f"{path.name}.bak-{time.strftime(BACKUP_STAMP)}")
        if not target.exists():
            break
        if target.read_bytes() == current:
            return target                          # same second, same content: already saved
        time.sleep(1.0 - (time.time() % 1.0) + 0.01)
    else:
        raise HookInstallError(
            f"Cannot pick a free backup name next to {path}. Nothing was changed."
        )
    try:
        shutil.copy2(path, target)
    except OSError as exc:
        raise HookInstallError(
            f"Cannot back up {path} to {target} ({exc.strerror or exc}), so nothing was written."
        ) from exc
    return target


def _write_atomic(path: Path, content: bytes) -> None:
    """Write `content` to path.tmp, then replace `path` with it."""
    temporary = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(temporary, "wb") as handle:
            handle.write(content)
        os.replace(temporary, path)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise HookInstallError(
            f"Cannot write {path} ({exc.strerror or exc}). It was not changed."
        ) from exc


# ---------------------------------------------------------------- command line

def _default_config_dir() -> Path:
    profile = os.environ.get("USERPROFILE")
    if not profile:
        raise HookInstallError("USERPROFILE is not set. Pass --config-dir.")
    return Path(profile) / ".claude"


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Command-line entry point. Exit 0 on success, 1 with one line on stderr on failure."""
    parser = argparse.ArgumentParser(
        prog="python -m deskbuddy.hooks",
        description="Add or remove desk-buddy's Claude Code hooks and status line.",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--uninstall", action="store_true", help="remove the hooks and status line")
    action.add_argument(
        "--restore", type=Path, metavar="BACKUP", help="put a settings.json backup back"
    )
    parser.add_argument(
        "--config-dir", type=Path, help="Claude Code config folder (default ~/.claude)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="say what would change, write nothing"
    )
    args = parser.parse_args(argv)
    uninstall = cast(bool, args.uninstall)
    restore = cast(Optional[Path], args.restore)
    dry_run = cast(bool, args.dry_run)
    config_dir_arg = cast(Optional[Path], args.config_dir)

    try:
        from deskbuddy.config import load_app_config

        config_dir = config_dir_arg if config_dir_arg is not None else _default_config_dir()
        installer = SettingsHookInstaller(load_app_config().bridge, dry_run=dry_run)
        if uninstall:
            change = installer.uninstall(config_dir)
        elif restore is not None:
            change = installer.restore(config_dir, restore)
        else:
            if not installer.interpreter.exists() and not dry_run:
                raise HookInstallError(
                    f"The runtime interpreter {installer.interpreter} does not exist. "
                    "Create the runtime venv first, then run this again."
                )
            change = installer.install(config_dir)
    except DeskBuddyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    prefix = "Would change" if dry_run else ("Removed" if uninstall else "Changed")
    print(f"{prefix}: {', '.join(change.changed)}" if change.changed else "Nothing to change.")
    for note in change.notes:
        print(f"note: {note}")
    if change.backup_path is not None:
        print(f"backup: {change.backup_path}")
    print(f"({change.settings_path})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
