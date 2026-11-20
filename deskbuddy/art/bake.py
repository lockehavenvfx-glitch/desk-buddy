"""PngArtBaker: PNG sequences -> LUMP v3 blob, plus the `python -m deskbuddy.art.bake` command.

Order of operations per frame (see ArtBaker in deskbuddy/contracts.py): composite over the
background, fit into the safe box, pad to the panel, snap near-black, resample in time, apply
the mood's effect. Then one shared palette for every frame of every mood (median cut, no
dithering, the background always an exact entry), deduplication, run-length encoding, and the
palette ladder until the blob fits.

    python -m deskbuddy.art.bake [--set deer] [--manifest PATH] [--output PATH]
                                 [--preview PATH] [--no-preview] [--no-herd]

With config/herd.yaml enabled, the herd sprites (deskbuddy.art.herd_bake) are joined after the
blob in the same file, and the budget applies to the whole file.
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Sequence

from deskbuddy.art.effects import apply_effect
from deskbuddy.art.herdbin import HerdBlobInfo, join_art, parse_herd, split_art
from deskbuddy.art.lumpbin import build_blob, parse_blob, rgb565, tint_would_recolour
from deskbuddy.art.preview import PilImage, pil_image, write_contact_sheet
from deskbuddy.config import (
    REQUIRED_MOODS,
    AnimationSpec,
    AppConfig,
    ArtConfig,
    ArtManifest,
    DisplayConfig,
    HerdConfig,
    Rgb,
    StatesConfig,
    config_dir,
    load_app_config,
    load_art_manifest,
    load_herd,
    load_states,
    read_partition,
    repo_root,
)
from deskbuddy.contracts import BakeAttempt, BakeReport, SequenceInfo, SequenceKind
from deskbuddy.errors import ArtBudgetExceeded, ArtError, DeskBuddyError

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

    from deskbuddy.art.herd_bake import PreparedHerd

    Frame = NDArray[np.uint8]
    Pixels = NDArray[np.uint16]

__all__ = [
    "PngArtBaker",
    "HerdBakeResult",
    "natural_key",
    "tick_count",
    "source_index",
    "encode_frame_fast",
    "png_paths",
    "read_rgba",
    "fit_image",
    "nearest_index",
    "palette_entries",
    "main",
]

log = logging.getLogger("deskbuddy.art.bake")

# Most pixels fed to median cut when building the palette (an even stride keeps it
# deterministic). A speed knob, not a display value.
_PALETTE_SAMPLE_PIXELS = 1 << 22
_MAX_RUN = 255                # u8 run length in the blob format (lumpbin.MAX_RUN)
_NEAREST_CHUNK = 1 << 15


# ---------------------------------------------------------------- helpers

def natural_key(name: str) -> tuple[tuple[int, int, str], ...]:
    """Sort key putting frame_2 before frame_10 (digit runs compare as numbers)."""
    parts: list[tuple[int, int, str]] = []
    for chunk in re.split(r"(\d+)", name.lower()):
        if not chunk:
            continue
        parts.append((0, int(chunk), "") if chunk.isdigit() else (1, 0, chunk))
    return tuple(parts)


def encode_frame_fast(pixels: Pixels) -> bytes:
    """numpy version of lumpbin.encode_frame; byte-identical (proven in tests/port/test_bake.py)."""
    import numpy as np

    flat = np.ascontiguousarray(pixels, dtype=np.uint16).reshape(-1)
    if flat.size == 0:
        return b""
    starts = np.concatenate(([0], np.flatnonzero(flat[1:] != flat[:-1]) + 1))
    lengths = np.diff(np.concatenate((starts, [flat.size])))
    values = flat[starts]
    chunks = (lengths + (_MAX_RUN - 1)) // _MAX_RUN
    total = int(np.add.reduce(chunks))
    counts = np.full(total, _MAX_RUN, dtype=np.int64)
    last = np.cumsum(chunks) - 1
    counts[last] = lengths - _MAX_RUN * (chunks - 1)
    chunk_values = np.repeat(values, chunks)
    out = np.empty((total, 3), dtype=np.uint8)
    out[:, 0] = counts.astype(np.uint8)
    out[:, 1] = (chunk_values >> 8).astype(np.uint8)
    out[:, 2] = (chunk_values & 0xFF).astype(np.uint8)
    return out.tobytes()


def png_paths(spec: AnimationSpec) -> list[Path]:
    """An animation's PNG files in natural filename order (ArtError if none)."""
    folder = spec.source_dir
    if not folder.is_dir():
        raise ArtError(f"animation {spec.name!r}: source folder {folder} does not exist; "
                       f"render the PNGs there or fix source_dir in the manifest")
    paths = [path for path in folder.iterdir() if path.is_file() and path.suffix.lower() == ".png"]
    if not paths:
        raise ArtError(f"animation {spec.name!r}: source folder {folder} has no PNG files")
    return sorted(paths, key=lambda path: (natural_key(path.name), path.name))


def _resample_filter(name: str) -> int:
    resampling = pil_image().Resampling
    filters = {
        "lanczos": resampling.LANCZOS,
        "bicubic": resampling.BICUBIC,
        "nearest": resampling.NEAREST,
    }
    try:
        return filters[name]
    except KeyError:
        raise ArtError(f"art.resample {name!r} is not one of {', '.join(filters)}") from None


def read_rgba(path: Path) -> PilImage:
    """One source PNG as an RGBA image (ArtError if it cannot be read)."""
    pil = pil_image()
    try:
        with pil.open(path) as opened:
            return opened.convert("RGBA")
    except OSError as exc:  # includes PIL.UnidentifiedImageError
        raise ArtError(f"cannot read {path} as an image ({exc}); re-export it as PNG") from None


def fit_image(
    image: PilImage, box: tuple[int, int], art: ArtConfig, offset: tuple[float, float] = (0.0, 0.0)
) -> tuple[PilImage, tuple[int, int]]:
    """Fit `image` into a box of `box` (width, height) pixels per art.fit and art.resample.

    Returns the resized (for "cover" also cropped) image and its top-left inside the box:
    centred, then moved by the manifest offset (source pixels, scaled like the art). The
    position may be partly outside the box; the caller's paste clips.
    """
    box_w, box_h = box
    source_w, source_h = image.size
    if art.fit == "contain":
        scale = min(box_w / source_w, box_h / source_h)
        size = (min(box_w, max(1, round(source_w * scale))), min(box_h, max(1, round(source_h * scale))))
    else:
        scale = max(box_w / source_w, box_h / source_h)
        size = (max(box_w, round(source_w * scale)), max(box_h, round(source_h * scale)))
    fitted = image if size == image.size else image.resize(size, _resample_filter(art.resample))
    if art.fit == "cover":
        crop_x, crop_y = (size[0] - box_w) // 2, (size[1] - box_h) // 2
        fitted = fitted.crop((crop_x, crop_y, crop_x + box_w, crop_y + box_h))
    shift_x, shift_y = round(offset[0] * scale), round(offset[1] * scale)
    return fitted, ((box_w - fitted.width) // 2 + shift_x, (box_h - fitted.height) // 2 + shift_y)


def _fit(path: Path, display: DisplayConfig, art: ArtConfig, offset: tuple[float, float] = (0.0, 0.0)) -> Frame:
    """One source PNG as a full-panel RGB frame, per the contract's geometry rules."""
    import numpy as np

    pil = pil_image()
    rgba = read_rgba(path)
    backdrop = pil.new("RGBA", rgba.size, (*display.background, 255))
    flat = pil.alpha_composite(backdrop, rgba).convert("RGB")
    left, top, right, bottom = display.safe_box
    fitted, (place_x, place_y) = fit_image(flat, (right - left, bottom - top), art, offset)
    panel = pil.new("RGB", (display.width, display.height), display.background)
    panel.paste(fitted, (left + place_x, top + place_y))
    frame = np.array(panel, dtype=np.uint8)
    near_black = np.maximum.reduce(frame, axis=2) <= art.black_threshold
    frame[near_black] = np.array(display.background, dtype=np.uint8)
    return frame


def _exact(fps: float) -> Fraction:
    # The decimal the manifest said (23.976 stays 23.976), so the tick formula is exact.
    return Fraction(repr(fps))


def tick_count(source_frames: int, source_fps: float, display_fps: int) -> int:
    """max(1, round(source_frames * display.fps / source_fps))."""
    return max(1, round(source_frames * Fraction(display_fps) / _exact(source_fps)))


def source_index(tick: int, source_frames: int, source_fps: float, display_fps: int) -> int:
    """floor(tick * source_fps / display.fps), kept inside the sequence."""
    return min(source_frames - 1, int(tick * _exact(source_fps) / display_fps))


def _palette(sample: Frame, size: int, background: Rgb) -> Frame:
    """At most `size` colours: median cut over the non-background sample to size - 1 colours,
    plus the background as an exact entry. Returns a (colours, 3) uint8 array."""
    import numpy as np

    pil = pil_image()
    entries: list[tuple[int, int, int]] = []
    if sample.shape[0] > 0:
        image = pil.fromarray(sample.reshape(sample.shape[0], 1, 3), "RGB")
        quantized = image.quantize(colors=size - 1, method=pil.Quantize.MEDIANCUT, dither=pil.Dither.NONE)
        palette = quantized.getpalette() or []
        indices = np.array(quantized, dtype=np.uint8)
        for index in np.unique(indices).tolist():
            red, green, blue = palette[index * 3:index * 3 + 3]
            entry = (red, green, blue)
            if entry not in entries and entry != background:
                entries.append(entry)
    entries.append(background)
    return np.array(entries, dtype=np.uint8)


def nearest_index(colours: NDArray[np.int32], palette: Frame) -> NDArray[np.intp]:
    """Index of the nearest palette entry (squared RGB distance, lowest index on ties)."""
    import numpy as np

    entries = palette.astype(np.int32)
    result = np.empty(colours.shape[0], dtype=np.intp)
    for start in range(0, colours.shape[0], _NEAREST_CHUNK):
        block = colours[start:start + _NEAREST_CHUNK]
        distance = np.add.reduce((block[:, None, :] - entries[None, :, :]) ** 2, axis=2)
        result[start:start + _NEAREST_CHUNK] = np.argmin(distance, axis=1)
    return result


def palette_entries(palette: Frame) -> tuple[Rgb, ...]:
    """A (colours, 3) palette array as RGB tuples."""
    rows: list[list[int]] = palette.tolist()
    return tuple((row[0], row[1], row[2]) for row in rows)


def _write_atomic(output: Path, data: bytes, pixel_count: int) -> bytes:
    """Write `data` to a temp file beside `output`, read it back, validate, then os.replace.
    Returns the bytes as written."""
    output.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=output.name + ".", suffix=".tmp", dir=output.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        written = temp.read_bytes()
        lump, herd = split_art(written, pixel_count)
        parse_blob(lump, pixel_count)
        if herd is not None:
            parse_herd(herd)
        os.replace(temp, output)
    except OSError as exc:
        raise ArtError(f"cannot write {output} ({exc.strerror or exc})") from None
    finally:
        if temp.exists():
            temp.unlink()
    return written


# ---------------------------------------------------------------- the baker

class _Quantized:
    """One ladder step: the deduplicated encoded frames and each mood's tick indices."""

    def __init__(self, palette_size: int, palette: Frame, frames: list[bytes], pixels: list[Pixels],
                 loops: dict[str, list[int]], blob: bytes) -> None:
        self.palette_size = palette_size
        self.palette = palette
        self.frames = frames
        self.pixels = pixels
        self.loops = loops
        self.blob = blob


@dataclass(frozen=True)
class HerdBakeResult:
    """bake_with_herd's result. `report.blob` describes the LUMP part only; `total_bytes` is
    the whole file (LUMP, padding, herd), which is what the budget and partition limit."""

    report: BakeReport
    herd: Optional[HerdBlobInfo]
    total_bytes: int


class PngArtBaker:
    """ArtBaker over folders of PNGs. Stateless; safe to reuse."""

    def bake(
        self,
        manifest: ArtManifest,
        states: StatesConfig,
        config: AppConfig,
        output: Path,
        partition_size: int,
        preview: Optional[Path] = None,
    ) -> BakeReport:
        """The ArtBaker contract: a plain LUMP blob, no herd section."""
        return self.bake_with_herd(manifest, states, config, output, partition_size, preview).report

    def bake_with_herd(
        self,
        manifest: ArtManifest,
        states: StatesConfig,
        config: AppConfig,
        output: Path,
        partition_size: int,
        preview: Optional[Path] = None,
        herd: Optional[HerdConfig] = None,
    ) -> HerdBakeResult:
        """Like bake, plus (when `herd` is given) a HERD section joined after the blob.

        The herd is quantized to the palette each ladder step keeps, and the ladder steps down
        until LUMP + herd together fit the budget and the partition. With herd None the file
        is byte-identical to bake's.
        """
        import numpy as np

        display, art = config.display, config.art
        started = time.monotonic()
        self._check_mapping(manifest, states)
        prepared: Optional[PreparedHerd] = None
        if herd is not None:
            from deskbuddy.art.herd_bake import prepare_herd

            prepared = prepare_herd(manifest, herd, config)

        sources: dict[str, list[Frame]] = {}
        for name in states.animations_used:
            spec = manifest.animation(name)
            sources[name] = [_fit(path, display, art, spec.offset) for path in png_paths(spec)]
            log.debug("read %d frames for %s from %s", len(sources[name]), name, spec.source_dir)

        unique: list[Frame] = []
        keys: dict[bytes, int] = {}
        mood_ticks: dict[str, list[int]] = {}
        for mood in REQUIRED_MOODS:
            spec = states.mood(mood)
            animation = manifest.animation(spec.animation)
            frames = sources[spec.animation]
            ticks = tick_count(len(frames), animation.fps, display.fps)
            indices: list[int] = []
            for tick in range(ticks):
                frame = frames[source_index(tick, len(frames), animation.fps, display.fps)]
                if spec.effect is not None:
                    frame = apply_effect(frame, spec.effect, display, tick, ticks)
                key = hashlib.blake2b(frame.tobytes(), digest_size=20).digest()
                if key not in keys:
                    keys[key] = len(unique)
                    unique.append(frame)
                indices.append(keys[key])
            mood_ticks[mood] = indices

        stack = np.stack(unique).reshape(-1, 3)
        packed = (stack[:, 0].astype(np.uint32) << 16) | (stack[:, 1].astype(np.uint32) << 8) | stack[:, 2]
        colour_values, inverse = np.unique(packed, return_inverse=True)
        inverse = inverse.reshape(-1)
        colours = np.stack(
            ((colour_values >> 16) & 0xFF, (colour_values >> 8) & 0xFF, colour_values & 0xFF), axis=1
        ).astype(np.int32)
        bg = display.background
        background_value = (bg[0] << 16) | (bg[1] << 8) | bg[2]
        content = stack[packed != background_value]
        stride = max(1, -(-content.shape[0] // _PALETTE_SAMPLE_PIXELS))
        sample = np.ascontiguousarray(content[::stride])

        limit = min(art.budget_bytes, partition_size)
        attempts: list[BakeAttempt] = []
        kept: Optional[_Quantized] = None
        kept_file = b""
        for size in art.palette_ladder:
            step = self._quantize(size, unique, mood_ticks, states, display, sample, colours, inverse)
            herd_section = None if prepared is None else prepared.encode(palette_entries(step.palette))
            whole = join_art(step.blob, herd_section)
            fits = len(whole) <= limit
            attempts.append(BakeAttempt(palette_size=size, total_bytes=len(whole), fits=fits))
            log.info("palette %d: %d bytes (%s)", size, len(whole), "fits" if fits else "too big")
            if fits:
                kept = step
                kept_file = whole
                break
        if kept is None:
            smallest = min(attempt.total_bytes for attempt in attempts)
            which = "art.budget_bytes" if limit == art.budget_bytes else "the art partition"
            what = "art blob" if prepared is None else "art blob with its herd section"
            raise ArtBudgetExceeded(
                f"{what} is {smallest} bytes even at {min(art.palette_ladder)} colours; the limit "
                f"({which}) is {limit} bytes, over by {smallest - limit}. Shorten or simplify the "
                f"cycles, or add a smaller size to art.palette_ladder",
                actual_bytes=smallest,
                budget_bytes=limit,
            )

        written = _write_atomic(output, kept_file, display.pixel_count)
        lump, herd_section = split_art(written, display.pixel_count)
        info = parse_blob(lump, display.pixel_count)
        herd_info = None if herd_section is None else parse_herd(herd_section)
        stored = np.concatenate(kept.pixels)
        values, counts = np.unique(stored, return_counts=True)
        hazard = int(sum(int(count) for value, count in zip(values, counts) if tint_would_recolour(int(value))))
        preview_path: Optional[Path] = None
        if preview is not None:
            preview_path = write_contact_sheet(written, display, preview, title=f"{manifest.name}: {output.name}")
        log.info("baked %s: %d bytes, %d frames, palette %d, %.1f s",
                 output, len(written), info.frame_count, kept.palette_size, time.monotonic() - started)
        report = BakeReport(
            output=output,
            blob=info,
            palette_size=kept.palette_size,
            attempts=tuple(attempts),
            budget_bytes=art.budget_bytes,
            source_frames={name: len(frames) for name, frames in sources.items()},
            placeholders=states.placeholders,
            tint_hazard_pixels=hazard,
            preview=preview_path,
        )
        return HerdBakeResult(report=report, herd=herd_info, total_bytes=len(written))

    @staticmethod
    def _check_mapping(manifest: ArtManifest, states: StatesConfig) -> None:
        defined = {spec.name for spec in manifest.animations}
        for spec in states.moods:
            if spec.animation not in defined:
                raise ArtError(
                    f"{states.source}: mood {spec.name!r} plays animation {spec.animation!r}, but "
                    f"{manifest.source} defines only {', '.join(sorted(defined))}; add it to the "
                    f"manifest or map the mood to another animation"
                )

    @staticmethod
    def _quantize(
        size: int,
        unique: list[Frame],
        mood_ticks: dict[str, list[int]],
        states: StatesConfig,
        display: DisplayConfig,
        sample: Frame,
        colours: NDArray[np.int32],
        inverse: NDArray[np.intp],
    ) -> _Quantized:
        import numpy as np

        palette = _palette(sample, size, display.background)
        lookup = np.array([rgb565(int(r), int(g), int(b)) for r, g, b in palette], dtype=np.uint16)
        mapped = lookup[nearest_index(colours, palette)][inverse].reshape(len(unique), display.pixel_count)
        frames: list[bytes] = []
        pixels: list[Pixels] = []
        remap: list[int] = []
        seen: dict[bytes, int] = {}
        for row in mapped:
            key = row.tobytes()
            if key not in seen:
                seen[key] = len(frames)
                frames.append(encode_frame_fast(row))
                pixels.append(row)
            remap.append(seen[key])
        # Unique frames were collected in mood order, so first-use order is already kept here.
        loops = {mood: [remap[index] for index in indices] for mood, indices in mood_ticks.items()}
        sequences = [
            SequenceInfo(kind=SequenceKind.LOOP, from_mood=mood, to_mood=mood, name=mood,
                         frame_indices=tuple(loops[mood]))
            for mood in REQUIRED_MOODS
        ]
        moods = [(mood, REQUIRED_MOODS.index(states.mood(mood).base)) for mood in REQUIRED_MOODS]
        blob = build_blob(display.fps, moods, sequences, frames)
        return _Quantized(size, palette, frames, pixels, loops, blob)


# ---------------------------------------------------------------- command line

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m deskbuddy.art.bake",
                                     description="Bake an art set's PNG sequences into the board's art blob.")
    parser.add_argument("--set", dest="art_set", help="art set name (default: art.active in display.yaml)")
    parser.add_argument("--manifest", type=Path, help="manifest to bake (default: art/<set>/manifest.yaml)")
    parser.add_argument("--output", type=Path, help="blob to write (default: art.outputs[<set>])")
    parser.add_argument("--preview", type=Path, help="contact sheet PNG (default: next to the output)")
    parser.add_argument("--no-preview", action="store_true", help="do not write a contact sheet")
    parser.add_argument("--no-herd", action="store_true",
                        help="do not add the herd sprites even if config/herd.yaml enables them")
    return parser


def _print_report(result: HerdBakeResult, manifest: ArtManifest, seconds: float, partition_size: int,
                  herd_note: str) -> None:
    report = result.report
    info = report.blob
    print(f"baked {manifest.name} -> {report.output} in {seconds:.1f} s")
    print("frames read:")
    for name, count in report.source_frames.items():
        print(f"  {name}: {count}")
    print(f"unique frames stored: {info.frame_count}")
    print(f"palette kept: {report.palette_size} colours")
    print("attempts:")
    for attempt in report.attempts:
        verdict = "fits" if attempt.fits else "too big"
        print(f"  {attempt.palette_size:>3} colours: {attempt.total_bytes:,} bytes ({verdict})")
    herd = result.herd
    if herd is None:
        print(f"herd: none ({herd_note})")
    else:
        cells = ", ".join(f"{width}x{height}" for width, height in herd.cells)
        print(f"herd: {herd.total_bytes:,} bytes, {herd.frame_count} unique sprites, "
              f"{len(herd.slots)} slots, cells per layer (back to front) {cells}, key 0x{herd.key:04X}")
        print(f"  LUMP {info.total_bytes:,} + padding {result.total_bytes - info.total_bytes - herd.total_bytes} "
              f"+ herd {herd.total_bytes:,} = {result.total_bytes:,} bytes")
    total = result.total_bytes
    used = total / report.budget_bytes * 100
    print(f"bytes used: {total:,} of {report.budget_bytes:,} budget ({used:.1f}%), "
          f"headroom {report.budget_bytes - total:,}; partition {partition_size:,}")
    print(f"tint-hazard pixels: {report.tint_hazard_pixels:,}")
    if manifest.body_tint and report.tint_hazard_pixels:
        print("  WARNING: body_tint is true, so the firmware will recolour these pixels")
    print("not yet created:")
    for mood in report.placeholders:
        print(f"  {mood}")
    if not report.placeholders:
        print("  (none)")
    if report.preview is not None:
        print(f"preview: {report.preview}")


def _herd_for_cli(no_herd: bool) -> tuple[Optional[HerdConfig], str]:
    """herd.yaml when it exists and is enabled, else None and why."""
    if no_herd:
        return None, "--no-herd"
    path = config_dir() / "herd.yaml"
    if not path.is_file():
        return None, f"no {path}"
    herd = load_herd(path)
    if not herd.enabled:
        return None, f"herd.enabled is false in {path}"
    return herd, ""


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    root = repo_root()
    try:
        config = load_app_config()
        art_set: str = args.art_set or config.art.active
        if art_set == "lump":
            print(f"art set 'lump': nothing to bake; the upstream blob at "
                  f"{root / config.art.output_for('lump')} is used as is")
            return 0
        manifest_path: Path = args.manifest if args.manifest is not None else root / "art" / art_set / "manifest.yaml"
        output: Path = args.output if args.output is not None else root / config.art.output_for(art_set)
        preview: Optional[Path] = None
        if not args.no_preview:
            preview = args.preview if args.preview is not None else output.with_name(f"{output.stem}_preview.png")
        states = load_states()
        manifest = load_art_manifest(manifest_path, config.display)
        partition = read_partition(root / "firmware" / "partitions_lump.csv", config.art.partition_name)
        herd, herd_note = _herd_for_cli(bool(args.no_herd))
        started = time.monotonic()
        result = PngArtBaker().bake_with_herd(manifest, states, config, output, partition.size, preview, herd)
        _print_report(result, manifest, time.monotonic() - started, partition.size, herd_note)
    except DeskBuddyError as exc:
        print(f"bake failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
