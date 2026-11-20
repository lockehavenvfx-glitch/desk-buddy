"""RuntimePaths: the PathProvider implementation (see contracts.PathProvider)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping, Optional

__all__ = ["RuntimePaths", "HOME_ENV", "HOME_DIR_NAME"]

HOME_ENV = "DESKBUDDY_HOME"        # upstream's bridge reads the same variable
HOME_DIR_NAME = ".desk-buddy"


class RuntimePaths:
    """Runtime file locations under %USERPROFILE%\\.desk-buddy (or DESKBUDDY_HOME).

    `home` may be given directly (tests); otherwise it is read once, at construction, from
    `environ`.
    """

    def __init__(self, home: Optional[Path] = None, environ: Optional[Mapping[str, str]] = None) -> None:
        env = os.environ if environ is None else environ
        if home is not None:
            chosen = home
        elif env.get(HOME_ENV):
            chosen = Path(env[HOME_ENV])
        else:
            profile = env.get("USERPROFILE") or env.get("HOME")
            chosen = (Path(profile) if profile else Path.home()) / HOME_DIR_NAME
        self._home = chosen if chosen.is_absolute() else chosen.resolve()

    @property
    def home(self) -> Path:
        return self._home

    @property
    def venv_dir(self) -> Path:
        return self._home / "venv"

    @property
    def _scripts(self) -> Path:
        return self.venv_dir / ("Scripts" if os.name == "nt" else "bin")

    @property
    def python(self) -> Path:
        return self._scripts / ("python.exe" if os.name == "nt" else "python")

    @property
    def pythonw(self) -> Path:
        return self._scripts / ("pythonw.exe" if os.name == "nt" else "python")

    @property
    def config_json(self) -> Path:
        return self._home / "config.json"

    @property
    def sounds_json(self) -> Path:
        return self._home / "sounds.json"

    @property
    def sounds_dir(self) -> Path:
        return self._home / "sounds"

    @property
    def state_json(self) -> Path:
        return self._home / "state.json"

    @property
    def bridge_log(self) -> Path:
        return self._home / "bridge.log"

    @property
    def bridge_out(self) -> Path:
        return self._home / "bridge.out"

    def ensure(self) -> None:
        self._home.mkdir(parents=True, exist_ok=True)
        self.sounds_dir.mkdir(parents=True, exist_ok=True)
