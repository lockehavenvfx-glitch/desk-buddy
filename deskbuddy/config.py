"""Typed loaders for config/display.yaml, config/states.yaml, art manifests and the partition table.

This is the only module that parses those files. Everything else takes the dataclasses below.
Part of the contract: field names and validation rules are fixed.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Union, cast

from deskbuddy.errors import ConfigError

__all__ = [
    "REQUIRED_MOODS",
    "FIRMWARE_MAX_MOODS",
    "FIRMWARE_MAX_SEQUENCES",
    "Rgb",
    "Insets",
    "PrismFootprint",
    "Orientation",
    "DisplayConfig",
    "ArtConfig",
    "UsbId",
    "SerialConfig",
    "WifiConfig",
    "FlashConfig",
    "DeviceConfig",
    "BridgeConfig",
    "AppConfig",
    "EffectSpec",
    "MoodSpec",
    "StatesConfig",
    "AnimationSpec",
    "ArtManifest",
    "Partition",
    "HERD_STATES",
    "HerdLayer",
    "HerdSlot",
    "HerdConfig",
    "load_herd",
    "repo_root",
    "config_dir",
    "parse_colour",
    "load_app_config",
    "load_states",
    "load_art_manifest",
    "read_partition",
]

# Mood names are protocol, not display values: the bridge sends them and the firmware looks
# several up by name. Order is the blob's mood index order (same as upstream's lump.bin).
REQUIRED_MOODS: tuple[str, ...] = (
    "idle", "working", "alert", "done", "waiting", "longhaul", "night", "meeting", "awake", "letter",
)
# Array sizes compiled into firmware/src/main.cpp (MAX_MOODS, MAX_SEQ).
FIRMWARE_MAX_MOODS = 12
FIRMWARE_MAX_SEQUENCES = 250

Rgb = tuple[int, int, int]
EffectValue = Union[int, float, str]

_PIXEL_FORMATS = ("rgb565",)
_ROTATIONS = (0, 90, 180, 270)      # not-display: the four quarter turns
_FITS = ("contain", "cover")
_RESAMPLES = ("lanczos", "bicubic", "nearest")
_FOOTPRINT_SHAPES = ("square", "rounded")
_EFFECT_TYPES = ("pulse_border", "brighten_pulse", "dim")


# ---------------------------------------------------------------- dataclasses

@dataclass(frozen=True)
class Insets:
    """Pixels to keep clear, measured in from each edge of the panel."""

    left: int
    top: int
    right: int
    bottom: int


@dataclass(frozen=True)
class PrismFootprint:
    shape: str            # "square" | "rounded"
    corner_radius: int    # pixels; 0 for square


@dataclass(frozen=True)
class Orientation:
    """How the picture is turned and flipped so it reads correctly through the prism.

    Applied by the panel hardware (the firmware's LovyanGFX setRotation), so the art, the
    corner counters and the firmware's own text all follow it. Art is always baked upright.

    The picture is first rotated clockwise by `rotation` degrees, then flipped.
    """

    rotation: int             # 0, 90, 180 or 270, clockwise
    flip_horizontal: bool     # mirror left-right
    flip_vertical: bool       # mirror top-bottom

    @property
    def lgfx_rotation(self) -> int:
        """The LovyanGFX setRotation() index, 0 to 7, for this orientation.

        LovyanGFX: 0-3 are clockwise quarter turns, 4-7 are the same turns flipped
        top-bottom. Both flips together equal a half turn; a left-right flip equals a
        top-bottom flip plus a half turn. Upstream hardcodes 4 for the prism, which is
        (rotation 0, flip_vertical). Which index reads correctly on a given cube face is
        settled with the calibration pattern, not by this arithmetic.
        """
        turns = self.rotation // 90
        if self.flip_horizontal and self.flip_vertical:
            return (turns + 2) % 4
        if self.flip_vertical:
            return 4 + turns
        if self.flip_horizontal:
            return 4 + (turns + 2) % 4
        return turns

    @property
    def swaps_axes(self) -> bool:
        """True when width and height trade places (quarter and three-quarter turns)."""
        return self.rotation in (90, 270)        # not-display: quarter-turn angles


@dataclass(frozen=True)
class DisplayConfig:
    width: int
    height: int
    pixel_format: str
    fps: int
    orientation: Orientation
    background: Rgb
    safe_area: Insets
    prism_footprint: PrismFootprint

    @property
    def pixel_count(self) -> int:
        return self.width * self.height

    @property
    def safe_box(self) -> tuple[int, int, int, int]:
        """(left, top, right, bottom) of the safe area in panel pixels; right/bottom exclusive."""
        return (
            self.safe_area.left,
            self.safe_area.top,
            self.width - self.safe_area.right,
            self.height - self.safe_area.bottom,
        )


@dataclass(frozen=True)
class ArtConfig:
    active: str
    budget_bytes: int
    partition_name: str
    fit: str
    resample: str
    palette_ladder: tuple[int, ...]
    black_threshold: int
    outputs: Mapping[str, Path]   # art set name -> blob path, relative to the repo root

    def output_for(self, art_set: str) -> Path:
        try:
            return self.outputs[art_set]
        except KeyError:
            raise ConfigError(f"display.yaml: art.outputs has no entry for art set {art_set!r}") from None


@dataclass(frozen=True)
class UsbId:
    vid: int
    pid: Optional[int]    # None matches any product id
    label: str


@dataclass(frozen=True)
class SerialConfig:
    port: Optional[str]   # forced port name, or None to auto-detect
    baud: int
    flash_baud: int
    usb_ids: tuple[UsbId, ...]
    rescan_seconds: float
    reset_settle_seconds: float


@dataclass(frozen=True)
class WifiConfig:
    host: str
    command_port: int
    ota_port: int


@dataclass(frozen=True)
class FlashConfig:
    paced: bool
    chip: str
    flash_mode: str
    flash_size: str


@dataclass(frozen=True)
class DeviceConfig:
    serial: SerialConfig
    wifi: WifiConfig
    flash: FlashConfig


@dataclass(frozen=True)
class BridgeConfig:
    http_host: str
    http_port: int
    task_name: str
    restart_count: int
    restart_interval_seconds: int

    def url(self, path: str) -> str:
        """Bridge URL for an endpoint path such as "/hook"."""
        return f"http://{self.http_host}:{self.http_port}{path}"


@dataclass(frozen=True)
class AppConfig:
    display: DisplayConfig
    art: ArtConfig
    device: DeviceConfig
    bridge: BridgeConfig
    source: Path          # the display.yaml this was read from


@dataclass(frozen=True)
class EffectSpec:
    type: str                              # one of pulse_border | brighten_pulse | dim
    params: Mapping[str, EffectValue]      # everything else from the YAML mapping


@dataclass(frozen=True)
class MoodSpec:
    name: str
    animation: str
    base: str                 # another mood name, or its own name
    effect: Optional[EffectSpec]
    placeholder: bool


@dataclass(frozen=True)
class StatesConfig:
    moods: tuple[MoodSpec, ...]   # in REQUIRED_MOODS order
    source: Path

    def mood(self, name: str) -> MoodSpec:
        for spec in self.moods:
            if spec.name == name:
                return spec
        raise ConfigError(f"{self.source}: no mood named {name!r}")

    @property
    def placeholders(self) -> tuple[str, ...]:
        return tuple(spec.name for spec in self.moods if spec.placeholder)

    @property
    def animations_used(self) -> tuple[str, ...]:
        seen: list[str] = []
        for spec in self.moods:
            if spec.animation not in seen:
                seen.append(spec.animation)
        return tuple(seen)


@dataclass(frozen=True)
class AnimationSpec:
    name: str
    source_dir: Path      # absolute
    fps: float            # rate the PNG sequence was rendered at
    loop: bool
    offset: tuple[float, float] = (0.0, 0.0)
    # (x, y) shift in source pixels, right and down positive, applied when the frame is placed
    # on the panel. Lines cycles up with each other when they were framed differently. Shifted
    # art may enter the safe-area margin and is clipped at the panel edge.


@dataclass(frozen=True)
class ArtManifest:
    name: str
    body_tint: bool       # True only for art drawn in upstream's magenta-marker convention
    animations: tuple[AnimationSpec, ...]
    source: Path

    def animation(self, name: str) -> AnimationSpec:
        for spec in self.animations:
            if spec.name == name:
                return spec
        raise ConfigError(f"{self.source}: no animation named {name!r}")


@dataclass(frozen=True)
class Partition:
    name: str
    offset: int
    size: int


# ---------------------------------------------------------------- locations

def repo_root() -> Path:
    """The checkout this package lives in (deskbuddy/ is one level below it)."""
    return Path(__file__).resolve().parent.parent


def config_dir() -> Path:
    """Folder holding display.yaml and states.yaml. DESKBUDDY_CONFIG_DIR overrides (tests use it)."""
    override = os.environ.get("DESKBUDDY_CONFIG_DIR")
    return Path(override) if override else repo_root() / "config"


# ---------------------------------------------------------------- parsing helpers

def _load_yaml(path: Path) -> Mapping[str, Any]:
    import yaml

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read ({exc.strerror or exc})") from exc
    try:
        data: Any = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: not valid YAML ({exc})") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return cast("Mapping[str, Any]", data)


class _Section:
    """A YAML mapping plus where it came from, so every complaint names file and dotted key."""

    def __init__(self, data: Any, path: Path, prefix: str) -> None:
        if not isinstance(data, dict):
            raise ConfigError(f"{path}: {prefix or 'top level'} must be a mapping")
        self._data = cast("Mapping[str, Any]", data)
        self._path = path
        self._prefix = prefix

    def key(self, name: str) -> str:
        return f"{self._prefix}.{name}" if self._prefix else name

    def fail(self, name: str, problem: str) -> ConfigError:
        return ConfigError(f"{self._path}: {self.key(name)} {problem}")

    def has(self, name: str) -> bool:
        return name in self._data

    def keys(self) -> tuple[str, ...]:
        return tuple(str(k) for k in self._data)

    def raw(self, name: str) -> Any:
        if name not in self._data:
            raise self.fail(name, "is missing")
        return self._data[name]

    def section(self, name: str) -> "_Section":
        return _Section(self.raw(name), self._path, self.key(name))

    def integer(self, name: str, minimum: Optional[int] = None, maximum: Optional[int] = None) -> int:
        value = self.raw(name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise self.fail(name, f"must be a whole number, got {value!r}")
        if minimum is not None and value < minimum:
            raise self.fail(name, f"must be at least {minimum}, got {value}")
        if maximum is not None and value > maximum:
            raise self.fail(name, f"must be at most {maximum}, got {value}")
        return value

    def number(self, name: str, minimum: Optional[float] = None) -> float:
        value = self.raw(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise self.fail(name, f"must be a number, got {value!r}")
        if minimum is not None and value < minimum:
            raise self.fail(name, f"must be at least {minimum}, got {value}")
        return float(value)

    def boolean(self, name: str) -> bool:
        value = self.raw(name)
        if not isinstance(value, bool):
            raise self.fail(name, f"must be true or false, got {value!r}")
        return value

    def text(self, name: str, choices: Optional[Sequence[str]] = None) -> str:
        value = self.raw(name)
        if not isinstance(value, str) or not value:
            raise self.fail(name, f"must be a non-empty string, got {value!r}")
        if choices is not None and value not in choices:
            raise self.fail(name, f"must be one of {', '.join(choices)}; got {value!r}")
        return value

    def optional_text(self, name: str) -> Optional[str]:
        if not self.has(name) or self._data[name] is None:
            return None
        return self.text(name)

    def colour(self, name: str) -> Rgb:
        return parse_colour(self.raw(name), f"{self._path}: {self.key(name)}")

    def items(self, name: str) -> list[Any]:
        value = self.raw(name)
        if not isinstance(value, list):
            raise self.fail(name, "must be a list")
        return cast("list[Any]", value)


def parse_colour(value: object, where: str = "colour") -> Rgb:
    """"#RRGGBB" (or "RRGGBB") to an (r, g, b) tuple."""
    if not isinstance(value, str):
        raise ConfigError(f"{where} must be a string like \"#FFB547\", got {value!r}")
    digits = value[1:] if value.startswith("#") else value
    if len(digits) != 6:
        raise ConfigError(f"{where} must be six hex digits like \"#FFB547\", got {value!r}")
    try:
        number = int(digits, 16)
    except ValueError:
        raise ConfigError(f"{where} must be six hex digits like \"#FFB547\", got {value!r}") from None
    return ((number >> 16) & 0xFF, (number >> 8) & 0xFF, number & 0xFF)


def _port(section: _Section, name: str) -> int:
    return section.integer(name, 1, 65535)


# ---------------------------------------------------------------- display.yaml

def _orientation(section: _Section) -> Orientation:
    rotation = section.integer("rotation")
    if rotation not in _ROTATIONS:
        raise section.fail("rotation", f"must be one of 0, 90, 180, 270; got {rotation}")
    return Orientation(
        rotation=rotation,
        flip_horizontal=section.boolean("flip_horizontal"),
        flip_vertical=section.boolean("flip_vertical"),
    )


def _display(section: _Section) -> DisplayConfig:
    width = section.integer("width", 1)
    height = section.integer("height", 1)
    safe = section.section("safe_area")
    insets = Insets(
        left=safe.integer("left", 0),
        top=safe.integer("top", 0),
        right=safe.integer("right", 0),
        bottom=safe.integer("bottom", 0),
    )
    if insets.left + insets.right >= width or insets.top + insets.bottom >= height:
        raise section.fail("safe_area", f"leaves no room inside a {width}x{height} panel")
    footprint = section.section("prism_footprint")
    shape = footprint.text("shape", _FOOTPRINT_SHAPES)
    radius = footprint.integer("corner_radius", 0, min(width, height) // 2)
    return DisplayConfig(
        width=width,
        height=height,
        pixel_format=section.text("pixel_format", _PIXEL_FORMATS),
        fps=section.integer("fps", 1, 255),          # u8 in the blob header
        orientation=_orientation(section.section("orientation")),
        background=section.colour("background"),
        safe_area=insets,
        prism_footprint=PrismFootprint(shape=shape, corner_radius=radius if shape == "rounded" else 0),
    )


def _art(section: _Section) -> ArtConfig:
    ladder_raw = section.items("palette_ladder")
    ladder: list[int] = []
    for entry in ladder_raw:
        if isinstance(entry, bool) or not isinstance(entry, int) or not 2 <= entry <= 256:
            raise section.fail("palette_ladder", f"entries must be whole numbers from 2 to 256, got {entry!r}")
        if ladder and entry >= ladder[-1]:
            raise section.fail("palette_ladder", "must go from larger to smaller with no repeats")
        ladder.append(entry)
    if not ladder:
        raise section.fail("palette_ladder", "must list at least one palette size")
    outputs_section = section.section("outputs")
    outputs: dict[str, Path] = {}
    for name in outputs_section.keys():
        relative = Path(outputs_section.text(name))
        if relative.is_absolute():
            raise outputs_section.fail(name, "must be relative to the repo root")
        outputs[name] = relative
    active = section.text("active")
    if active not in outputs:
        raise section.fail("active", f"is {active!r} but art.outputs only has {', '.join(outputs) or 'nothing'}")
    return ArtConfig(
        active=active,
        budget_bytes=section.integer("budget_bytes", 1),
        partition_name=section.text("partition_name"),
        fit=section.text("fit", _FITS),
        resample=section.text("resample", _RESAMPLES),
        palette_ladder=tuple(ladder),
        black_threshold=section.integer("black_threshold", 0, 255),
        outputs=outputs,
    )


def _device(section: _Section, path: Path) -> DeviceConfig:
    serial = section.section("serial")
    ids: list[UsbId] = []
    for index, entry in enumerate(serial.items("usb_ids")):
        item = _Section(entry, path, f"{serial.key('usb_ids')}[{index}]")
        pid: Optional[int] = None
        if item.has("pid") and item.raw("pid") is not None:
            pid = item.integer("pid", 0, 0xFFFF)
        ids.append(UsbId(vid=item.integer("vid", 0, 0xFFFF), pid=pid, label=item.text("label")))
    if not ids:
        raise serial.fail("usb_ids", "must list at least one USB id")
    wifi = section.section("wifi")
    flash = section.section("flash")
    return DeviceConfig(
        serial=SerialConfig(
            port=serial.optional_text("port"),
            baud=serial.integer("baud", 1),
            flash_baud=serial.integer("flash_baud", 1),
            usb_ids=tuple(ids),
            rescan_seconds=serial.number("rescan_seconds", 0.1),
            reset_settle_seconds=serial.number("reset_settle_seconds", 0.0),
        ),
        wifi=WifiConfig(
            host=wifi.text("host"),
            command_port=_port(wifi, "command_port"),
            ota_port=_port(wifi, "ota_port"),
        ),
        flash=FlashConfig(
            paced=flash.boolean("paced"),
            chip=flash.text("chip"),
            flash_mode=flash.text("flash_mode"),
            flash_size=flash.text("flash_size"),
        ),
    )


def _bridge(section: _Section) -> BridgeConfig:
    return BridgeConfig(
        http_host=section.text("http_host"),
        http_port=_port(section, "http_port"),
        task_name=section.text("task_name"),
        restart_count=section.integer("restart_count", 0),
        restart_interval_seconds=section.integer("restart_interval_seconds", 60),   # Task Scheduler's minimum
    )


def load_app_config(path: Optional[Path] = None) -> AppConfig:
    """Read and validate display.yaml (default: config_dir()/display.yaml)."""
    source = path if path is not None else config_dir() / "display.yaml"
    top = _Section(_load_yaml(source), source, "")
    return AppConfig(
        display=_display(top.section("display")),
        art=_art(top.section("art")),
        device=_device(top.section("device"), source),
        bridge=_bridge(top.section("bridge")),
        source=source,
    )


# ---------------------------------------------------------------- states.yaml

def _effect(section: _Section) -> EffectSpec:
    effect_type = section.text("type", _EFFECT_TYPES)
    params: dict[str, EffectValue] = {}
    for name in section.keys():
        if name == "type":
            continue
        value = section.raw(name)
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise section.fail(name, f"must be a number or a string, got {value!r}")
        params[name] = value
    required = {
        "pulse_border": ("color", "period_frames", "width"),
        "brighten_pulse": ("period_frames", "gain"),
        "dim": ("factor",),
    }[effect_type]
    for name in required:
        if name not in params:
            raise section.fail(name, f"is required for effect type {effect_type}")
    if "color" in params:
        section.colour("color")
    return EffectSpec(type=effect_type, params=params)


def load_states(path: Optional[Path] = None) -> StatesConfig:
    """Read and validate states.yaml. Every mood in REQUIRED_MOODS must be mapped, and no others."""
    source = path if path is not None else config_dir() / "states.yaml"
    moods = _Section(_load_yaml(source), source, "").section("moods")
    names = moods.keys()
    missing = [name for name in REQUIRED_MOODS if name not in names]
    if missing:
        raise ConfigError(f"{source}: moods is missing {', '.join(missing)} (the firmware needs all ten)")
    extra = [name for name in names if name not in REQUIRED_MOODS]
    if extra:
        raise ConfigError(
            f"{source}: moods has unknown name(s) {', '.join(extra)}; valid names are {', '.join(REQUIRED_MOODS)}"
        )
    specs: list[MoodSpec] = []
    for name in REQUIRED_MOODS:
        entry = moods.section(name)
        base = entry.optional_text("base") or name
        if base not in REQUIRED_MOODS:
            raise entry.fail("base", f"is {base!r}, which is not a mood name")
        effect = _effect(entry.section("effect")) if entry.has("effect") and entry.raw("effect") is not None else None
        specs.append(
            MoodSpec(
                name=name,
                animation=entry.text("animation"),
                base=base,
                effect=effect,
                placeholder=entry.boolean("placeholder") if entry.has("placeholder") else False,
            )
        )
    by_name = {spec.name: spec for spec in specs}
    for spec in specs:
        if by_name[spec.base].base != spec.base:
            raise ConfigError(
                f"{source}: moods.{spec.name}.base is {spec.base!r}, which is itself a variant of "
                f"{by_name[spec.base].base!r}; a base mood must be its own base"
            )
    return StatesConfig(moods=tuple(specs), source=source)


# ---------------------------------------------------------------- art manifest

def _offset(item: _Section) -> tuple[float, float]:
    if not item.has("offset") or item.raw("offset") is None:
        return (0.0, 0.0)
    values = item.items("offset")
    if len(values) != 2 or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in values):
        raise item.fail("offset", f"must be two numbers [x, y] in source pixels, got {values!r}")
    return (float(values[0]), float(values[1]))


def load_art_manifest(path: Path, display: DisplayConfig) -> ArtManifest:
    """Read art/<set>/manifest.yaml. An animation without `fps` takes the display's fps.

    Source directories are resolved against the manifest's folder unless absolute. They are
    not required to exist here; the baker reports missing or empty ones.
    """
    top = _Section(_load_yaml(path), path, "")
    animations: list[AnimationSpec] = []
    seen: set[str] = set()
    for index, entry in enumerate(top.items("animations")):
        item = _Section(entry, path, f"animations[{index}]")
        name = item.text("name")
        if name in seen:
            raise item.fail("name", f"{name!r} is used twice")
        seen.add(name)
        folder = Path(item.text("source_dir"))
        animations.append(
            AnimationSpec(
                name=name,
                source_dir=folder if folder.is_absolute() else (path.parent / folder).resolve(),
                fps=item.number("fps", 0.1) if item.has("fps") and item.raw("fps") is not None else float(display.fps),
                loop=item.boolean("loop") if item.has("loop") else True,
                offset=_offset(item),
            )
        )
    if not animations:
        raise ConfigError(f"{path}: animations must list at least one animation")
    return ArtManifest(
        name=top.text("name"),
        body_tint=top.boolean("body_tint") if top.has("body_tint") else False,
        animations=tuple(animations),
        source=path,
    )


# ---------------------------------------------------------------- herd.yaml

# Per-deer state names: protocol between bridge and firmware (the "g" command), fixed order.
HERD_STATES: tuple[str, ...] = ("idle", "working", "alert", "done", "night")


@dataclass(frozen=True)
class HerdLayer:
    name: str
    scale: float          # of the full-size fitted frame, 0 < scale <= 1
    brightness: float     # 0 < brightness <= 1


@dataclass(frozen=True)
class HerdSlot:
    layer: int            # index into HerdConfig.layers
    x: float              # centre of the deer's cell, fraction of panel width
    y: float              # bottom of the deer's cell, fraction of panel height


@dataclass(frozen=True)
class HerdConfig:
    enabled: bool
    min_deer: int
    layers: tuple[HerdLayer, ...]        # back to front
    slots: tuple[HerdSlot, ...]          # in assignment order
    animations: Mapping[str, str]        # HERD_STATES name -> manifest animation name
    source: Path
    fill_to: int = 0                     # always show at least this many deer; extras are quiet ones with no session
    busy_timeout_minutes: float = 60.0   # forget an unfinished subagent or tool call after this long

    def cell_size(self, layer: int, display: DisplayConfig) -> tuple[int, int]:
        """Pixel size of a layer's cell: the safe box scaled by the layer's scale (at least 1x1)."""
        left, top, right, bottom = display.safe_box
        scale = self.layers[layer].scale
        return (max(1, round((right - left) * scale)), max(1, round((bottom - top) * scale)))

    def cell_origin(self, slot: int, display: DisplayConfig) -> tuple[int, int]:
        """Top-left panel pixel of a slot's cell. May be negative or beyond the panel: the
        compositor clips."""
        spec = self.slots[slot]
        width, height = self.cell_size(spec.layer, display)
        return (round(spec.x * display.width - width / 2), round(spec.y * display.height) - height)

    @property
    def draw_order(self) -> tuple[int, ...]:
        """Slot indices back to front (by layer, then slot index)."""
        return tuple(sorted(range(len(self.slots)), key=lambda index: (self.slots[index].layer, index)))


_HERD_MAX_SLOTS = 12      # firmware array size (HERD_MAX_SLOTS)
_HERD_MAX_LAYERS = 4      # firmware array size (HERD_MAX_LAYERS)


def load_herd(path: Optional[Path] = None) -> HerdConfig:
    """Read and validate herd.yaml (default: config_dir()/herd.yaml)."""
    source = path if path is not None else config_dir() / "herd.yaml"
    herd = _Section(_load_yaml(source), source, "").section("herd")
    layers: list[HerdLayer] = []
    for index, entry in enumerate(herd.items("layers")):
        item = _Section(entry, source, f"herd.layers[{index}]")
        scale, brightness = item.number("scale"), item.number("brightness")
        if not 0 < scale <= 1:
            raise item.fail("scale", f"must be above 0 and at most 1, got {scale}")
        if not 0 < brightness <= 1:
            raise item.fail("brightness", f"must be above 0 and at most 1, got {brightness}")
        name = item.text("name")
        if any(layer.name == name for layer in layers):
            raise item.fail("name", f"{name!r} is used twice")
        layers.append(HerdLayer(name=name, scale=scale, brightness=brightness))
    if not 1 <= len(layers) <= _HERD_MAX_LAYERS:
        raise herd.fail("layers", f"must list 1 to {_HERD_MAX_LAYERS} layers, got {len(layers)}")
    names = [layer.name for layer in layers]
    slots: list[HerdSlot] = []
    for index, entry in enumerate(herd.items("slots")):
        item = _Section(entry, source, f"herd.slots[{index}]")
        layer_name = item.text("layer")
        if layer_name not in names:
            raise item.fail("layer", f"is {layer_name!r}; layers are {', '.join(names)}")
        slots.append(HerdSlot(layer=names.index(layer_name), x=item.number("x"), y=item.number("y")))
    if not 1 <= len(slots) <= _HERD_MAX_SLOTS:
        raise herd.fail("slots", f"must list 1 to {_HERD_MAX_SLOTS} slots, got {len(slots)}")
    states = herd.section("states")
    missing = [name for name in HERD_STATES if not states.has(name)]
    extra = [name for name in states.keys() if name not in HERD_STATES]
    if missing or extra:
        raise herd.fail("states", f"must map exactly {', '.join(HERD_STATES)}"
                        + (f"; missing {', '.join(missing)}" if missing else "")
                        + (f"; unknown {', '.join(extra)}" if extra else ""))
    return HerdConfig(
        enabled=herd.boolean("enabled"),
        min_deer=herd.integer("min_deer", 1, len(slots)),
        layers=tuple(layers),
        slots=tuple(slots),
        animations={name: states.text(name) for name in HERD_STATES},
        source=source,
        fill_to=herd.integer("fill_to", 0, len(slots)) if herd.has("fill_to") else 0,
        busy_timeout_minutes=herd.number("busy_timeout_minutes", 1.0) if herd.has("busy_timeout_minutes") else 60.0,
    )


# ---------------------------------------------------------------- partition table

def read_partition(csv_path: Path, name: str) -> Partition:
    """Offset and size of a named partition from a PlatformIO partitions CSV."""
    try:
        lines = csv_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ConfigError(f"{csv_path}: cannot read ({exc.strerror or exc})") from exc
    for line in lines:
        fields = [field.strip() for field in line.split("#", 1)[0].split(",")]
        if len(fields) >= 5 and fields[0] == name:
            try:
                return Partition(name=name, offset=int(fields[3], 0), size=int(fields[4], 0))
            except ValueError:
                raise ConfigError(f"{csv_path}: partition {name!r} has an unreadable offset or size") from None
    raise ConfigError(f"{csv_path}: no partition named {name!r}")
