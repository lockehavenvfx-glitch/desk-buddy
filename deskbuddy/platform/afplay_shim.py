"""AfplayShim: stands in for the `subprocess` module inside upstream's bridge.

Upstream's Sounds class plays a file with
`subprocess.Popen(["afplay", "-v", "<volume>", "<path>"], stdout=..., stderr=...)` and later
calls only poll() and terminate() on the result. The launcher replaces the bridge module's
`subprocess` name with this shim, which routes exactly those calls to a SoundPlayer and passes
every other attribute and every other Popen call through to the real subprocess module.
"""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any, Sequence, Union, cast

from deskbuddy.contracts import SoundHandle, SoundPlayer

__all__ = ["AfplayShim", "AFPLAY"]

log = logging.getLogger("deskbuddy.platform.afplay_shim")

AFPLAY = "afplay"
_VOLUME_FLAG = "-v"


def _parse_afplay(args: Sequence[object]) -> tuple[Path, float]:
    """(path, volume) from an afplay argument list. Raises ValueError for anything else."""
    volume = 1.0
    path: Union[str, None] = None
    rest = [str(item) for item in args[1:]]
    index = 0
    while index < len(rest):
        item = rest[index]
        if item == _VOLUME_FLAG:
            if index + 1 >= len(rest):
                raise ValueError("afplay: -v needs a volume value")
            try:
                volume = float(rest[index + 1])
            except ValueError:
                raise ValueError(f"afplay: volume {rest[index + 1]!r} is not a number") from None
            index += 2
            continue
        path = item
        index += 1
    if not path:
        raise ValueError(f"afplay: no file to play in {list(args)!r}")
    return Path(path), volume


class AfplayShim:
    """A `subprocess` look-alike whose Popen plays afplay commands through `player`."""

    def __init__(self, player: SoundPlayer, real: ModuleType = subprocess) -> None:
        self._player = player
        self._real = real

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def Popen(  # noqa: N802 (subprocess's name)
        self, args: object, *more: Any, **kwargs: Any
    ) -> Union[SoundHandle, "subprocess.Popen[Any]"]:
        """SoundHandle for ["afplay", ...]; a real subprocess.Popen for anything else.

        A malformed afplay command raises ValueError, as a failed Popen would raise OSError;
        upstream catches both and logs "afplay failed".
        """
        if isinstance(args, (list, tuple)) and args:
            items = cast("Sequence[object]", args)
            if str(items[0]) == AFPLAY:
                path, volume = _parse_afplay(items)
                handle = self._player.play_file(path, volume)
                log.debug("afplay %s at volume %.2f -> %s", path, volume, handle.poll())
                return handle
        return cast("subprocess.Popen[Any]", self._real.Popen(args, *more, **kwargs))
