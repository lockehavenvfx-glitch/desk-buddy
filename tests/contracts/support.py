"""Helpers shared by the contract tests: small configs, tiny PNG sequences, waiting."""
from __future__ import annotations

import time
import wave
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

import yaml

from deskbuddy.config import AppConfig, config_dir, load_app_config, repo_root

REPO = repo_root()
REAL_DISPLAY_YAML = REPO / "config" / "display.yaml"
REAL_STATES_YAML = REPO / "config" / "states.yaml"
# A frozen mood mapping that needs only "idle" and "run" animations and uses every effect
# type. Tests bake against this, so editing config/states.yaml for new art cannot break them.
FIXTURE_STATES_YAML = REPO / "tests" / "contracts" / "fixtures" / "states.yaml"
# The same idea for the herd: four slots on three layers, no fill. config/herd.yaml is the owner's to change.
FIXTURE_HERD_YAML = REPO / "tests" / "contracts" / "fixtures" / "herd.yaml"
UPSTREAM_BLOB = REPO / "firmware" / "data" / "lump.bin"
PARTITIONS_CSV = REPO / "firmware" / "partitions_lump.csv"

# A deliberately odd little panel, so code that assumes the real one fails the contract tests.
SMALL: Mapping[str, Any] = {
    "display.width": 20,
    "display.height": 16,
    "display.fps": 12,
    "display.background": "#102030",
    "display.safe_area": {"left": 2, "top": 1, "right": 2, "bottom": 3},
    "display.prism_footprint": {"shape": "rounded", "corner_radius": 3},
    "art.palette_ladder": [8, 4],
    "art.budget_bytes": 200000,
    "art.black_threshold": 4,
}


def real_display_dict() -> dict[str, Any]:
    data = yaml.safe_load(REAL_DISPLAY_YAML.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def write_display_yaml(folder: Path, overrides: Optional[Mapping[str, Any]] = None) -> Path:
    """Copy the real display.yaml into `folder` with dotted-key overrides applied."""
    data = real_display_dict()
    for dotted, value in (overrides or {}).items():
        node = data
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "display.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8", newline="\n")
    return path


def small_config(folder: Path, extra: Optional[Mapping[str, Any]] = None) -> AppConfig:
    overrides = dict(SMALL)
    overrides.update(extra or {})
    return load_app_config(write_display_yaml(folder, overrides))


def real_config() -> AppConfig:
    return load_app_config(config_dir() / "display.yaml")


Colour = tuple[int, int, int, int]


def write_png_sequence(
    folder: Path,
    colours: Sequence[Colour],
    size: tuple[int, int] = (40, 32),
    names: Optional[Sequence[str]] = None,
    gradient: bool = False,
) -> None:
    """One flat RGBA frame per colour (or a left-to-right gradient towards it)."""
    from PIL import Image

    folder.mkdir(parents=True, exist_ok=True)
    for index, colour in enumerate(colours):
        image = Image.new("RGBA", size, colour)
        if gradient:
            pixels = image.load()
            assert pixels is not None
            for x in range(size[0]):
                for y in range(size[1]):
                    k = (x + 1) / size[0]
                    pixels[x, y] = (int(colour[0] * k), int(colour[1] * k), int(colour[2] * (1 - k / 2)), 255)
        name = names[index] if names is not None else f"frame_{index + 1:04d}.png"
        image.save(folder / name)


def write_manifest(folder: Path, animations: Sequence[Mapping[str, Any]], body_tint: bool = False) -> Path:
    path = folder / "manifest.yaml"
    data = {"name": "test", "body_tint": body_tint, "animations": list(animations)}
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8", newline="\n")
    return path


def write_silent_wav(path: Path, seconds: float = 3.0, rate: int = 8000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(b"\x00\x00" * int(seconds * rate))


def wait_until(condition: Callable[[], bool], timeout: float = 3.0, step: float = 0.01) -> bool:
    """Poll `condition` until it is true or `timeout` seconds pass. Returns its final value."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(step)
    return condition()
