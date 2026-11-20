"""Orientation calibration pattern: a LUMP v3 blob that shows an arrow and labels in every mood.

    python -m deskbuddy.art.calibrate [--output PATH] [--preview PATH] [--view art|panel]

Flash the blob (default build/art/calibrate.bin) and look through the prism. The pattern is
drawn upright at display width x height; the panel hardware applies display.orientation, so
when the YAML is right you read: a big arrow pointing up with "UP" at its tip, "TOP" along
the top edge, a cyan "L" on the left, an orange "R" on the right, a red triangle in the
top-left corner only, and a yellow dot running clockwise round a grey ring (one lap every
LAP_SECONDS). A grey line marks the panel edge, a green one the configured safe area.

Each of the eight rotate/flip combinations shows a different picture, so the wrong one can
be named at a glance: arrow pointing down means a half turn or a top-bottom flip is off; the
dot running anticlockwise or the letters mirrored means exactly one flip too many.

Every mood loops over the same frames, so whatever mood the bridge or the offline firmware
picks shows the pattern. Colours avoid pink, magenta and purple, which the firmware's body
tint would recolour.
"""
from __future__ import annotations

import argparse
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Protocol, Sequence, cast

from deskbuddy.art.lumpbin import build_blob, encode_frame, parse_blob
from deskbuddy.art.preview import VIEWS, PilImage, pil_font, pil_image, write_contact_sheet
from deskbuddy.config import REQUIRED_MOODS, AppConfig, DisplayConfig, load_app_config, repo_root
from deskbuddy.contracts import SequenceInfo, SequenceKind
from deskbuddy.errors import ArtBudgetExceeded, ArtError, DeskBuddyError

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

__all__ = [
    "LAP_SECONDS",
    "CalibrationResult",
    "lap_ticks",
    "draw_calibration_frame",
    "calibration_pixels",
    "build_calibration_blob",
    "write_calibration",
    "default_output",
    "main",
]

LAP_SECONDS = 2                 # one clockwise lap of the dot

Colour = tuple[int, int, int]

# Flat pattern colours (test-pattern styling, not panel values). None is pink/magenta/purple.
EDGE = (128, 128, 128)
SAFE = (60, 200, 90)
TRACK = (70, 70, 70)
ARROW = (235, 235, 235)
TOP_TEXT = (250, 210, 40)
LEFT_TEXT = (40, 200, 230)
RIGHT_TEXT = (250, 140, 30)
CORNER = (230, 40, 30)
DOT = (250, 210, 40)
TAIL = (150, 120, 20)
PATTERN_COLOURS: tuple[Colour, ...] = (EDGE, SAFE, TRACK, ARROW, TOP_TEXT, LEFT_TEXT, RIGHT_TEXT, CORNER, DOT, TAIL)

# Layout as fractions of the panel's shorter side (u), measured from the centre or the safe box.
_TEXT = 0.09
_SIDE_TEXT = 0.11
_PAD = 0.02
_RING = 0.29
_DOT = 0.035
_TAIL_STEPS = 3
_TIP = 0.14                     # arrow tip above centre
_HEAD_BASE = 0.02               # arrowhead base above centre
_HEAD_HALF = 0.125
_SHAFT_HALF = 0.033
_SHAFT_END = 0.25               # shaft bottom below centre
_CORNER = 0.17


class _Draw(Protocol):
    def text(self, xy: tuple[float, float], text: str, fill: Colour, font: object = None,
             anchor: Optional[str] = None) -> None: ...
    def polygon(self, xy: Sequence[tuple[float, float]], fill: Colour) -> None: ...
    def ellipse(self, xy: tuple[float, float, float, float], fill: Optional[Colour] = None,
                outline: Optional[Colour] = None, width: int = 1) -> None: ...
    def rectangle(self, xy: tuple[float, float, float, float], fill: Optional[Colour] = None,
                  outline: Optional[Colour] = None, width: int = 1) -> None: ...


def _draw(image: PilImage) -> _Draw:
    """ImageDraw.Draw with anti-aliasing off for text, so every pixel is a flat pattern colour."""
    import importlib

    module = importlib.import_module("PIL.ImageDraw")
    draw: object = module.Draw(image)
    setattr(draw, "fontmode", "1")
    return cast(_Draw, draw)


@dataclass(frozen=True)
class CalibrationResult:
    path: Path
    total_bytes: int
    frame_count: int          # unique frames stored
    ticks: int                # frames per loop (one lap)
    budget_bytes: int


def lap_ticks(display: DisplayConfig) -> int:
    """Frames in one lap of the dot at display.fps."""
    return max(1, LAP_SECONDS * display.fps)


def _size(u: float, fraction: float) -> int:
    return max(1, round(u * fraction))


def draw_calibration_frame(display: DisplayConfig, tick: int, ticks: int) -> PilImage:
    """One upright RGB frame of the pattern, at display width x height, dot at tick/ticks of a lap."""
    width, height = display.width, display.height
    u = float(min(width, height))
    cx, cy = width / 2.0, height / 2.0
    left, top, right, bottom = display.safe_box
    image = pil_image().new("RGB", (width, height), display.background)
    draw = _draw(image)

    draw.rectangle((0, 0, width - 1, height - 1), outline=EDGE, width=1)
    draw.rectangle((left, top, right - 1, bottom - 1), outline=SAFE, width=1)

    corner = _size(u, _CORNER)
    draw.polygon([(left + 1, top + 1), (left + 1 + corner, top + 1), (left + 1, top + 1 + corner)], fill=CORNER)

    ring = u * _RING
    draw.ellipse((cx - ring, cy - ring, cx + ring, cy + ring), outline=TRACK, width=1)

    tip = cy - u * _TIP
    head_base = cy - u * _HEAD_BASE
    head_half = u * _HEAD_HALF
    shaft_half = u * _SHAFT_HALF
    draw.polygon([(cx, tip), (cx + head_half, head_base), (cx - head_half, head_base)], fill=ARROW)
    draw.rectangle((cx - shaft_half, head_base, cx + shaft_half, cy + u * _SHAFT_END), fill=ARROW)

    pad = _size(u, _PAD)
    text_font = pil_font(_size(u, _TEXT))
    side_font = pil_font(_size(u, _SIDE_TEXT))
    draw.text((cx, tip - pad), "UP", fill=ARROW, font=text_font, anchor="ms")
    draw.text((cx, top + 1 + pad), "TOP", fill=TOP_TEXT, font=text_font, anchor="mt")
    draw.text((left + 1 + pad, cy), "L", fill=LEFT_TEXT, font=side_font, anchor="lm")
    draw.text((right - 1 - pad, cy), "R", fill=RIGHT_TEXT, font=side_font, anchor="rm")

    # Dot starts at twelve o'clock and runs clockwise (screen y grows downwards), with a short
    # tail behind it so the direction shows even in a still frame.
    dot = u * _DOT
    for step in range(_TAIL_STEPS, -1, -1):
        angle = 2.0 * math.pi * (tick - step * 0.6) / ticks
        x, y = cx + ring * math.sin(angle), cy - ring * math.cos(angle)
        radius = dot * (1.0 - 0.2 * step)
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=DOT if step == 0 else TAIL)
    return image


def calibration_pixels(display: DisplayConfig, tick: int, ticks: int) -> NDArray[np.uint8]:
    """draw_calibration_frame as a (height, width, 3) uint8 array."""
    import numpy as np

    return np.asarray(draw_calibration_frame(display, tick, ticks), dtype=np.uint8)


def _rgb565_values(frame: NDArray[np.uint8]) -> list[int]:
    import numpy as np

    channels = frame.astype(np.uint16)
    values = ((channels[:, :, 0] >> 3) << 11) | ((channels[:, :, 1] >> 2) << 5) | (channels[:, :, 2] >> 3)
    return [int(value) for value in values.reshape(-1).tolist()]


def build_calibration_blob(display: DisplayConfig) -> bytes:
    """The validated blob: one lap of frames, every required mood looping over all of them."""
    ticks = lap_ticks(display)
    frames = [encode_frame(_rgb565_values(calibration_pixels(display, tick, ticks))) for tick in range(ticks)]
    loop = tuple(range(ticks))
    sequences = [
        SequenceInfo(kind=SequenceKind.LOOP, from_mood=mood, to_mood=mood, name=mood, frame_indices=loop)
        for mood in REQUIRED_MOODS
    ]
    moods = [(mood, index) for index, mood in enumerate(REQUIRED_MOODS)]
    blob = build_blob(display.fps, moods, sequences, frames)
    parse_blob(blob, display.pixel_count)
    return blob


def default_output() -> Path:
    return repo_root() / "build" / "art" / "calibrate.bin"


def write_calibration(
    config: AppConfig,
    output: Path,
    preview: Optional[Path] = None,
    view: str = "art",
) -> CalibrationResult:
    """Build the blob, check it against art.budget_bytes, write it (and a contact sheet) atomically."""
    blob = build_calibration_blob(config.display)
    budget = config.art.budget_bytes
    if len(blob) > budget:
        raise ArtBudgetExceeded(
            f"calibration blob is {len(blob):,} bytes, art.budget_bytes is {budget:,} "
            f"({len(blob) - budget:,} over)",
            len(blob),
            budget,
        )
    _write_bytes(output, blob)
    info = parse_blob(blob, config.display.pixel_count)
    if preview is not None:
        write_contact_sheet(blob, config.display, preview, moods=[REQUIRED_MOODS[0]],
                            title=f"orientation calibration pattern ({output.name})", view=view)
    return CalibrationResult(
        path=output,
        total_bytes=len(blob),
        frame_count=info.frame_count,
        ticks=lap_ticks(config.display),
        budget_bytes=budget,
    )


def _write_bytes(output: Path, data: bytes) -> None:
    import os
    import tempfile

    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(prefix=output.name + ".", suffix=".tmp", dir=output.parent)
        temp = Path(temp_name)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
            os.replace(temp, output)
        finally:
            if temp.exists():
                temp.unlink()
    except OSError as exc:
        raise ArtError(f"cannot write {output} ({exc.strerror or exc})") from None


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m deskbuddy.art.calibrate",
                                     description="Write the orientation calibration blob (arrow + text).")
    parser.add_argument("--output", type=Path, help="blob to write (default: build/art/calibrate.bin)")
    parser.add_argument("--preview", type=Path, help="also write a contact sheet PNG here")
    parser.add_argument("--view", choices=VIEWS, default="art",
                        help="preview view: art (upright, default) or panel (orientation applied)")
    args = parser.parse_args(argv)
    output: Path = args.output if args.output is not None else default_output()
    try:
        config = load_app_config()
        result = write_calibration(config, output, args.preview, args.view)
    except DeskBuddyError as exc:
        print(f"calibrate failed: {exc}", file=sys.stderr)
        return 1
    display = config.display
    print(f"calibration blob: {result.path}")
    print(f"  {result.total_bytes:,} bytes ({100.0 * result.total_bytes / result.budget_bytes:.2f}% of the "
          f"{result.budget_bytes:,} byte budget)")
    print(f"  {result.frame_count} unique frames, {result.ticks} ticks per loop at {display.fps} fps, "
          f"{len(REQUIRED_MOODS)} moods sharing one loop")
    print(f"  panel {display.width}x{display.height}, orientation rotation {display.orientation.rotation}, "
          f"flip_h {display.orientation.flip_horizontal}, flip_v {display.orientation.flip_vertical} "
          f"(setRotation {display.orientation.lgfx_rotation}; applied by the firmware, not baked in)")
    if args.preview is not None:
        print(f"preview ({args.view} view): {args.preview}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
