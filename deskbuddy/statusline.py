"""Claude Code status line: `python -m deskbuddy.statusline <usage-url>`.

Port of upstream's tools/statusline.sh without bash, curl or jq. Reads the status line JSON
from stdin, prints one UTF-8 line (model, 5-hour and weekly usage) and then forwards the JSON
to the bridge's /usage endpoint. stdout is released before the POST, so a slow or absent bridge
cannot hold back the line. Prints nothing else and always exits 0.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Mapping, Optional, cast

from deskbuddy.hook_client import post, read_stdin

__all__ = ["SEPARATOR", "POST_TIMEOUT_SECONDS", "format_line", "main"]

SEPARATOR = " · "             # space, middle dot, space: upstream's jq join
POST_TIMEOUT_SECONDS = 0.5


def _mapping(value: object) -> Optional[Mapping[str, Any]]:
    """`value` as a JSON object, or None."""
    if isinstance(value, dict):
        return cast("dict[str, Any]", value)
    return None


def _percent(window: object) -> Optional[int]:
    """Floor of the window's used_percentage, or None when it is missing or not a number."""
    data = _mapping(window)
    value: object = None if data is None else data.get("used_percentage")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return int(value // 1)
    except (OverflowError, ValueError):            # inf, nan
        return None


def format_line(status: object) -> str:
    """The text upstream's jq expression prints for this status JSON (missing parts omitted)."""
    data = _mapping(status)
    if data is None:
        return ""
    parts: list[str] = []
    model = _mapping(data.get("model"))
    name: object = None if model is None else model.get("display_name")
    if isinstance(name, str) and name:
        parts.append(name)
    limits = _mapping(data.get("rate_limits")) or {}
    five_hour = _percent(limits.get("five_hour"))
    if five_hour is not None:
        parts.append(f"5h {five_hour}%")
    week = _percent(limits.get("seven_day"))
    if week is not None:
        parts.append(f"week {week}%")
    return SEPARATOR.join(parts)


def _print_and_close(text: str) -> None:
    """Write `text` and a newline to fd 1 as UTF-8 (whatever the code page), then release fd 1."""
    data = (text + "\n").encode("utf-8")
    try:
        while data:
            written = os.write(1, data)
            data = data[written:]
    except OSError:
        pass
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)                         # closes the pipe; later writes go nowhere
        os.close(devnull)
    except OSError:
        pass


def main(argv: list[str]) -> int:
    """Entry point. Always returns 0."""
    raw = read_stdin()
    try:
        status: object = json.loads(raw.decode("utf-8")) if raw.strip() else None
    except ValueError:                              # bad JSON or bad UTF-8
        status = None
    if _mapping(status) is not None:
        _print_and_close(format_line(status))
    if raw.strip() and len(argv) >= 2:
        post(argv[1], raw, POST_TIMEOUT_SECONDS)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
