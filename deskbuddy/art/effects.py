"""Placeholder treatments for moods that have no cycle of their own: pulse_border, brighten_pulse, dim.

Pure functions over one fitted panel frame (an H x W x 3 uint8 array). Parameters come from
an EffectSpec (config/states.yaml), geometry from DisplayConfig. Nothing outside the safe box
is ever changed. Timing: an effect's period is stretched so it divides the loop evenly
(period = ticks / max(1, round(ticks / period_frames))), and the phase is continuous over it.
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING

from deskbuddy.config import DisplayConfig, EffectSpec, Rgb, parse_colour
from deskbuddy.errors import ArtError, ConfigError

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

    Frame = NDArray[np.uint8]
    Mask = NDArray[np.bool_]

__all__ = [
    "stretched_cycles",
    "effect_phase",
    "raised_cosine",
    "footprint_mask",
    "pulse_border",
    "brighten_pulse",
    "dim",
    "apply_effect",
]


# ---------------------------------------------------------------- parameters

def _number(spec: EffectSpec, name: str, minimum: float, inclusive: bool = True) -> float:
    value = spec.params.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ArtError(f"effect {spec.type}: {name} must be a number, got {value!r} (fix config/states.yaml)")
    if value < minimum or (not inclusive and value == minimum):
        relation = "at least" if inclusive else "more than"
        raise ArtError(f"effect {spec.type}: {name} must be {relation} {minimum}, got {value} (fix config/states.yaml)")
    return float(value)


def _colour(spec: EffectSpec, name: str) -> Rgb:
    try:
        return parse_colour(spec.params.get(name), f"effect {spec.type}: {name}")
    except ConfigError as exc:
        raise ArtError(f"{exc} (fix config/states.yaml)") from None


# ---------------------------------------------------------------- timing

def stretched_cycles(ticks: int, period_frames: float) -> int:
    """How many whole effect cycles fit the loop: max(1, round(ticks / period_frames))."""
    return max(1, round(ticks / period_frames))


def effect_phase(spec: EffectSpec, tick: int, ticks: int) -> float:
    """Phase 0..1 of `tick` within the stretched period. Exact: (tick * cycles mod ticks) / ticks."""
    if ticks < 1:
        raise ArtError(f"effect {spec.type}: a loop needs at least one tick, got {ticks}")
    cycles = stretched_cycles(ticks, _number(spec, "period_frames", 0.0, inclusive=False))
    return ((tick * cycles) % ticks) / ticks


def raised_cosine(phase: float) -> float:
    """0 at phase 0, 1 at phase 0.5, back to 0 at phase 1."""
    return 0.5 - 0.5 * math.cos(2.0 * math.pi * phase)


# ---------------------------------------------------------------- geometry

def footprint_mask(display: DisplayConfig, box: tuple[int, int, int, int], radius: int) -> Mask:
    """True for panel pixels whose centre lies inside `box` (right/bottom exclusive) with
    corners rounded by `radius` pixels."""
    import numpy as np

    left, top, right, bottom = box
    ys = np.linspace(0.5, display.height - 0.5, display.height, dtype=np.float64)[:, None]
    xs = np.linspace(0.5, display.width - 0.5, display.width, dtype=np.float64)[None, :]
    inside = (xs >= left) & (xs < right) & (ys >= top) & (ys < bottom)
    limit = max(0, min(radius, (right - left) // 2, (bottom - top) // 2))
    if limit == 0:
        return inside
    dx = np.maximum(np.maximum(left + limit - xs, xs - (right - limit)), 0.0)
    dy = np.maximum(np.maximum(top + limit - ys, ys - (bottom - limit)), 0.0)
    return inside & (dx * dx + dy * dy <= float(limit * limit))


def _safe_box_mask(display: DisplayConfig) -> Mask:
    return footprint_mask(display, display.safe_box, 0)


def _content_mask(frame: Frame, display: DisplayConfig) -> Mask:
    """Safe-box pixels that are not exactly the background (multiplying "empty" would show a seam
    on a non-black background)."""
    import numpy as np

    background = np.array(display.background, dtype=np.uint8)
    return _safe_box_mask(display) & np.any(frame != background, axis=2)


def _check(frame: Frame, display: DisplayConfig) -> None:
    if frame.shape != (display.height, display.width, 3):
        raise ArtError(f"effect got a frame of shape {frame.shape}, expected the panel's "
                       f"({display.height}, {display.width}, 3)")


# ---------------------------------------------------------------- effects

def pulse_border(frame: Frame, spec: EffectSpec, display: DisplayConfig, phase: float) -> Frame:
    """Blend a band `width` px wide, just inside the safe box (corners follow prism_footprint),
    towards `color` by raised_cosine(phase)."""
    import numpy as np

    _check(frame, display)
    colour = _colour(spec, "color")
    width = int(_number(spec, "width", 1.0))
    left, top, right, bottom = display.safe_box
    radius = display.prism_footprint.corner_radius
    outer = footprint_mask(display, (left, top, right, bottom), radius)
    inner_box = (left + width, top + width, right - width, bottom - width)
    if inner_box[0] < inner_box[2] and inner_box[1] < inner_box[3]:
        band = outer & ~footprint_mask(display, inner_box, max(0, radius - width))
    else:
        band = outer
    strength = raised_cosine(phase)
    out = frame.copy()
    target = np.array(colour, dtype=np.float32)
    mixed = frame[band].astype(np.float32) * (1.0 - strength) + target * strength
    out[band] = np.clip(np.rint(mixed), 0, 255).astype(np.uint8)
    return out


def _multiply(frame: Frame, display: DisplayConfig, gain: float) -> Frame:
    import numpy as np

    mask = _content_mask(frame, display)
    out = frame.copy()
    scaled = frame[mask].astype(np.float32) * gain
    out[mask] = np.clip(np.rint(scaled), 0, 255).astype(np.uint8)
    return out


def brighten_pulse(frame: Frame, spec: EffectSpec, display: DisplayConfig, phase: float) -> Frame:
    """Multiply RGB inside the safe box by a gain rising from 1 to `gain` and back
    (raised cosine over the period)."""
    _check(frame, display)
    peak = _number(spec, "gain", 0.0, inclusive=False)
    return _multiply(frame, display, 1.0 + (peak - 1.0) * raised_cosine(phase))


def dim(frame: Frame, spec: EffectSpec, display: DisplayConfig) -> Frame:
    """Multiply RGB inside the safe box by `factor`."""
    _check(frame, display)
    return _multiply(frame, display, _number(spec, "factor", 0.0))


def apply_effect(frame: Frame, spec: EffectSpec, display: DisplayConfig, tick: int, ticks: int) -> Frame:
    """The effect's look at `tick` of a loop `ticks` long. Returns a new array."""
    if spec.type == "pulse_border":
        return pulse_border(frame, spec, display, effect_phase(spec, tick, ticks))
    if spec.type == "brighten_pulse":
        return brighten_pulse(frame, spec, display, effect_phase(spec, tick, ticks))
    if spec.type == "dim":
        return dim(frame, spec, display)
    raise ArtError(f"unknown effect type {spec.type!r}; valid types are pulse_border, brighten_pulse, dim")
