"""Contact sheets and loop GIFs decoded back from a baked blob, masked to the prism footprint.

Frames are decoded from the blob itself, so what you see is the quantized result the board
will show. Each cell is the full panel; pixels outside the visible footprint (safe area with
prism_footprint's rounded corners) are faded into a dark neutral surround, so art that leaks
outside the glass is still noticeable but clearly out of bounds.

Two views: "art" shows frames upright, as baked (and as a correctly calibrated prism shows
them); "panel" applies display.orientation, showing what the bare LCD displays without the
prism.

    python -m deskbuddy.art.preview [--blob PATH] [--output PATH] [--mood NAME] [--gif]
                                    [--view art|panel]
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Protocol, Sequence, Tuple, TypeVar, Union, cast

from deskbuddy.art.effects import footprint_mask
from deskbuddy.art.lumpbin import decode_frame, frame_offsets, parse_blob, rgb565_to_rgb
from deskbuddy.config import DisplayConfig, Orientation, load_app_config, repo_root
from deskbuddy.contracts import BlobInfo
from deskbuddy.errors import ArtError, DeskBuddyError

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

    Frame = NDArray[np.uint8]

__all__ = [
    "PilImage",
    "PilDraw",
    "PilImageModule",
    "pil_image",
    "pil_draw",
    "pil_font",
    "save_atomic",
    "VIEWS",
    "orient_frame",
    "describe_orientation",
    "write_contact_sheet",
    "write_loop_gif",
    "main",
]

# ---------------------------------------------------------------- typed view of Pillow
#
# The few Pillow calls the art tools make, as Protocols. Pillow releases before 10.1 ship no
# type information, so pyright strict cannot check calls on the module directly; going through
# these keeps the art code checked whichever Pillow pyright resolves. Enum members are ints.

Colour = Union[Tuple[int, int, int], Tuple[int, int, int, int]]
Point = Tuple[float, float]


class PilImage(Protocol):
    @property
    def width(self) -> int: ...
    @property
    def height(self) -> int: ...
    @property
    def size(self) -> tuple[int, int]: ...
    def __enter__(self) -> PilImage: ...
    def __exit__(self, *args: object) -> None: ...
    def convert(self, mode: str) -> PilImage: ...
    def resize(self, size: tuple[int, int], resample: int) -> PilImage: ...
    def crop(self, box: tuple[int, int, int, int]) -> PilImage: ...
    def paste(self, im: PilImage, box: tuple[int, int]) -> None: ...
    def quantize(self, colors: int, method: int, dither: int) -> PilImage: ...
    def getpalette(self) -> Optional[list[int]]: ...
    def save(self, fp: Path, format: str, **params: object) -> None: ...


class PilDraw(Protocol):
    def text(self, xy: Point, text: str, fill: Colour, font: object = None) -> None: ...
    def polygon(self, xy: Sequence[Point], fill: Colour) -> None: ...
    def ellipse(self, xy: tuple[float, float, float, float], fill: Colour) -> None: ...
    def rectangle(self, xy: tuple[float, float, float, float], fill: Colour) -> None: ...
    def line(self, xy: Sequence[Point], fill: Colour, width: int = 1) -> None: ...


class _Enum(Protocol):
    LANCZOS: int
    BICUBIC: int
    NEAREST: int
    MEDIANCUT: int
    NONE: int


class PilImageModule(Protocol):
    Resampling: _Enum
    Quantize: _Enum
    Dither: _Enum

    def new(self, mode: str, size: tuple[int, int], color: Colour) -> PilImage: ...
    def open(self, fp: Path) -> PilImage: ...
    def fromarray(self, obj: object, mode: str) -> PilImage: ...
    def alpha_composite(self, im1: PilImage, im2: PilImage) -> PilImage: ...


def pil_image() -> PilImageModule:
    """PIL.Image, typed."""
    import importlib

    return cast(PilImageModule, importlib.import_module("PIL.Image"))


def pil_draw(image: PilImage) -> PilDraw:
    """ImageDraw.Draw(image), typed."""
    import importlib

    module = importlib.import_module("PIL.ImageDraw")
    draw: object = module.Draw(image)
    return cast(PilDraw, draw)


def pil_font(size: int) -> object:
    """Pillow's built-in font at `size` px (an opaque object for PilDraw.text)."""
    import importlib

    module = importlib.import_module("PIL.ImageFont")
    font: object = module.load_default(size=size)
    return font

log = logging.getLogger("deskbuddy.art.preview")

# Preview layout (sheet styling only; nothing here is a panel value).
SURROUND = (46, 46, 50)
SHEET_BACKGROUND = (28, 28, 30)
TEXT = (225, 225, 225)
TEXT_DIM = (150, 150, 155)
OUTSIDE_KEEP = 0.3            # how much of the panel shows through outside the footprint
LABEL_WIDTH = 170
GAP = 10
CAPTION = 16
FONT_SIZE = 13

_Scalar = TypeVar("_Scalar", bound="np.generic")

VIEWS = ("art", "panel")
_VIEW_NOTES = {
    "art": "upright, as a calibrated prism shows it",
    "panel": "orientation applied, as the bare LCD shows it",
}


def orient_frame(grid: NDArray[_Scalar], orientation: Orientation) -> NDArray[_Scalar]:
    """The pixel grid (rows first, any trailing channel axis) turned as the panel turns it.

    Rotates clockwise by orientation.rotation, then mirrors left-right, then top-bottom (the
    two flips commute). Pure: returns a new view or array, the input is untouched.
    """
    import numpy as np

    out = np.rot90(grid, k=-(orientation.rotation // 90), axes=(0, 1))   # not-display: quarter turns
    if orientation.flip_horizontal:
        out = out[:, ::-1]
    if orientation.flip_vertical:
        out = out[::-1, :]
    return out


def describe_orientation(orientation: Orientation) -> str:
    """One line such as "rotation 0, flip_h no, flip_v yes (setRotation 4)"."""
    flip_h = "yes" if orientation.flip_horizontal else "no"
    flip_v = "yes" if orientation.flip_vertical else "no"
    return (f"rotation {orientation.rotation}, flip_h {flip_h}, flip_v {flip_v} "
            f"(setRotation {orientation.lgfx_rotation})")


def _check_view(view: str) -> None:
    if view not in VIEWS:
        raise ArtError(f"view {view!r} is not known; use one of {', '.join(VIEWS)}")


def _viewed(grid: NDArray[_Scalar], display: DisplayConfig, view: str) -> NDArray[_Scalar]:
    return orient_frame(grid, display.orientation) if view == "panel" else grid


class _Decoder:
    """Decodes frames of one blob on demand, caching them as RGB arrays."""

    def __init__(self, data: bytes, display: DisplayConfig) -> None:
        self.data = data
        self.display = display
        self.info: BlobInfo = parse_blob(data, display.pixel_count)
        self.starts = frame_offsets(data)
        self._cache: dict[int, Frame] = {}

    def rgb(self, index: int) -> Frame:
        import numpy as np

        cached = self._cache.get(index)
        if cached is not None:
            return cached
        pixels, _ = decode_frame(self.data, self.starts[index], self.display.pixel_count)
        values = np.asarray(pixels, dtype=np.uint16)
        unique, inverse = np.unique(values, return_inverse=True)
        lut = np.array([rgb565_to_rgb(int(value)) for value in unique], dtype=np.uint8)
        frame = lut[inverse.reshape(-1)].reshape(self.display.height, self.display.width, 3)
        self._cache[index] = frame
        return frame


def _masked(frame: Frame, footprint: NDArray[np.bool_], scale: int) -> PilImage:
    import numpy as np

    pil = pil_image()
    out = np.array(frame, dtype=np.float32)
    surround = np.array(SURROUND, dtype=np.float32)
    outside = ~footprint
    out[outside] = out[outside] * OUTSIDE_KEEP + surround * (1.0 - OUTSIDE_KEEP)
    image = pil.fromarray(np.clip(np.rint(out), 0, 255).astype(np.uint8), "RGB")
    if scale > 1:
        image = image.resize((image.width * scale, image.height * scale), pil.Resampling.NEAREST)
    return image


def _sample(length: int, cap: int) -> list[int]:
    """Up to `cap` tick positions spread evenly over a loop of `length` ticks."""
    count = max(1, min(length, cap))
    return [position * length // count for position in range(count)]


def save_atomic(image: PilImage, output_path: Path, image_format: str, **params: object) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=output_path.name + ".", suffix=".tmp", dir=output_path.parent)
    os.close(handle)
    temp = Path(temp_name)
    try:
        image.save(temp, format=image_format, **params)
        os.replace(temp, output_path)
    finally:
        if temp.exists():
            temp.unlink()


def write_contact_sheet(
    blob_bytes: bytes,
    display: DisplayConfig,
    output_path: Path,
    moods: Optional[Sequence[str]] = None,
    max_per_row: int = 8,
    min_cell: int = 120,
    title: Optional[str] = None,
    view: str = "art",
) -> Path:
    """Write a PNG with one labelled row per mood loop (up to `max_per_row` evenly sampled ticks).

    Cells are scaled up by an integer factor until the panel is at least `min_cell` px on its
    longer side. `view` is "art" or "panel" (see the module docstring). Raises ArtFormatError
    for a bad blob, ArtError for an unknown mood or view.
    """
    return _sheet(_Decoder(blob_bytes, display), output_path, moods, max_per_row, min_cell, title, view)


def _sheet(
    decoder: _Decoder,
    output_path: Path,
    moods: Optional[Sequence[str]],
    max_per_row: int,
    min_cell: int,
    title: Optional[str],
    view: str = "art",
) -> Path:
    _check_view(view)
    pil = pil_image()
    display = decoder.display
    info = decoder.info
    chosen = tuple(moods) if moods else info.moods
    for mood in chosen:
        if mood not in info.moods:
            raise ArtError(f"mood {mood!r} is not in this blob; it has {', '.join(info.moods)}")
    scale = max(1, math.ceil(min_cell / max(display.width, display.height)))
    footprint = _viewed(footprint_mask(display, display.safe_box, display.prism_footprint.corner_radius),
                        display, view)
    cell_h, cell_w = footprint.shape[0] * scale, footprint.shape[1] * scale
    font = pil_font(FONT_SIZE)

    rows = [(mood, info.loop_for(mood).frame_indices) for mood in chosen]
    columns = max(len(_sample(len(indices), max_per_row)) for _, indices in rows)
    header = CAPTION * 3 + GAP
    row_h = cell_h + CAPTION + GAP
    width = LABEL_WIDTH + columns * (cell_w + GAP) + GAP
    height = header + len(rows) * row_h + GAP
    sheet = pil.new("RGB", (width, height), SHEET_BACKGROUND)
    draw = pil_draw(sheet)
    draw.text((GAP, GAP // 2), title or "art blob preview", fill=TEXT, font=font)
    draw.text(
        (GAP, GAP // 2 + CAPTION),
        f"{info.fps} fps, {info.frame_count} unique frames, {info.total_bytes:,} bytes; "
        f"faded area is outside the prism footprint",
        fill=TEXT_DIM,
        font=font,
    )
    draw.text(
        (GAP, GAP // 2 + CAPTION * 2),
        f"orientation: {describe_orientation(display.orientation)}; view: {view} ({_VIEW_NOTES[view]})",
        fill=TEXT_DIM,
        font=font,
    )
    for row, (mood, indices) in enumerate(rows):
        y = header + row * row_h
        draw.text((GAP, y + cell_h // 2 - CAPTION), mood, fill=TEXT, font=font)
        draw.text((GAP, y + cell_h // 2), f"{len(indices)} ticks, {len(set(indices))} frames",
                  fill=TEXT_DIM, font=font)
        for column, tick in enumerate(_sample(len(indices), max_per_row)):
            x = LABEL_WIDTH + column * (cell_w + GAP)
            frame = _viewed(decoder.rgb(indices[tick]), display, view)
            sheet.paste(_masked(frame, footprint, scale), (x, y))
            draw.text((x, y + cell_h + 1), f"t{tick}", fill=TEXT_DIM, font=font)
    save_atomic(sheet, output_path, "PNG")
    log.info("contact sheet written to %s (%dx%d)", output_path, width, height)
    return output_path


def write_loop_gif(
    blob_bytes: bytes,
    display: DisplayConfig,
    output_path: Path,
    mood: str,
    scale: int = 2,
    view: str = "art",
) -> Path:
    """Write an animated GIF of one mood's loop at the blob's fps, scaled by `scale`, masked.

    One GIF frame per tick; the GIF writer merges consecutive identical ticks into one longer
    frame, so playback time is right even when frames repeat. `view` is "art" or "panel".
    """
    return _gif(_Decoder(blob_bytes, display), output_path, mood, scale, view)


def _gif(decoder: _Decoder, output_path: Path, mood: str, scale: int, view: str = "art") -> Path:
    _check_view(view)
    pil = pil_image()
    if scale < 1:
        raise ArtError(f"GIF scale must be a whole number of at least 1, got {scale}")
    display = decoder.display
    info = decoder.info
    if mood not in info.moods:
        raise ArtError(f"mood {mood!r} is not in this blob; it has {', '.join(info.moods)}")
    footprint = _viewed(footprint_mask(display, display.safe_box, display.prism_footprint.corner_radius),
                        display, view)
    indices = info.loop_for(mood).frame_indices
    frames: list[PilImage] = []
    rendered: dict[int, PilImage] = {}
    for index in indices:
        if index not in rendered:
            frame = _viewed(decoder.rgb(index), display, view)
            rendered[index] = _masked(frame, footprint, scale).quantize(
                colors=256, method=pil.Quantize.MEDIANCUT, dither=pil.Dither.NONE
            )
        frames.append(rendered[index])
    # GIF delays are centiseconds: spread the rounding so the loop keeps its real length.
    centis = [((tick + 1) * 100) // info.fps - (tick * 100) // info.fps for tick in range(len(indices))]
    durations = [max(1, value) * 10 for value in centis]
    save_atomic(frames[0], output_path, "GIF", save_all=True, append_images=frames[1:],
                 duration=durations, loop=0, disposal=1, optimize=False)
    log.info("GIF of %s written to %s (%d ticks)", mood, output_path, len(indices))
    return output_path


# ---------------------------------------------------------------- command line

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m deskbuddy.art.preview",
                                     description="Contact sheet (and optional GIF) of a baked art blob.")
    parser.add_argument("--blob", type=Path, help="blob to show (default: the active art set's output)")
    parser.add_argument("--output", type=Path, help="PNG to write (default: build/preview/<blob>_sheet.png)")
    parser.add_argument("--mood", help="only this mood (and the mood the GIF shows)")
    parser.add_argument("--gif", action="store_true", help="also write an animated GIF of one mood")
    parser.add_argument("--scale", type=int, default=2, help="GIF scale factor (whole number, default 2)")
    parser.add_argument("--view", choices=VIEWS, default="art",
                        help="art: upright, as a calibrated prism shows it (default); "
                             "panel: display.orientation applied, as the bare LCD shows it")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config = load_app_config()
        blob: Path = args.blob if args.blob is not None else repo_root() / config.art.output_for(config.art.active)
        output: Path = (args.output if args.output is not None
                        else repo_root() / "build" / "preview" / f"{blob.stem}_sheet.png")
        try:
            data = blob.read_bytes()
        except OSError as exc:
            raise ArtError(f"cannot read blob {blob} ({exc.strerror or exc}); bake it first or pass --blob") from None
        mood: Optional[str] = args.mood
        decoder = _Decoder(data, config.display)
        view: str = args.view
        _sheet(decoder, output, [mood] if mood else None, 8, 120, str(blob), view)
        print(f"contact sheet: {output}")
        if args.gif:
            info = decoder.info
            gif_mood = mood or info.moods[0]
            gif_path = output.with_name(f"{output.stem}_{gif_mood}.gif")
            _gif(decoder, gif_path, gif_mood, args.scale, view)
            print(f"GIF ({gif_mood}, {len(info.loop_for(gif_mood).frame_indices)} ticks at {info.fps} fps): {gif_path}")
    except DeskBuddyError as exc:
        print(f"preview failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
