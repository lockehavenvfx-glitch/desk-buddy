"""The herd sprites: one small deer per depth layer and per-deer state, as a HERD v1 section.

Made from the same PNG sequences as the full-frame art (the animation each herd state plays
comes from config/herd.yaml). Per layer and source frame: fit into the layer's cell exactly
as the full-frame baker fits into the safe box (same art.fit, art.resample and manifest
offset), keep transparency (alpha below half, or near-black that the full-frame baker would
snap to the background), multiply by the layer's brightness, and map every opaque pixel to
the nearest entry of the palette the full-frame bake kept, so both views share one colour set.
Time is resampled like the full-frame baker. Each sprite is cropped to its opaque pixels and
identical sprites are stored once across the whole section.

Reading and fitting (slow) happens once in prepare_herd; PreparedHerd.encode quantizes for one
palette (fast), so the bake's palette ladder can re-encode the herd at every step.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Sequence

from deskbuddy.art.bake import fit_image, nearest_index, png_paths, read_rgba, source_index, tick_count
from deskbuddy.art.herdbin import build_herd, encode_sprite, parse_herd
from deskbuddy.art.lumpbin import rgb565, tint_would_recolour
from deskbuddy.art.preview import pil_image
from deskbuddy.config import HERD_STATES, AnimationSpec, AppConfig, ArtManifest, HerdConfig, Rgb
from deskbuddy.errors import ArtError, ConfigError

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

__all__ = ["PreparedHerd", "prepare_herd", "bake_herd", "choose_key"]

log = logging.getLogger("deskbuddy.art.herd_bake")

_ALPHA_HALF = 128             # source alpha below this is transparent
_CHANNEL_MAX = 255
_I16_MIN = -0x8000            # slot positions are i16 in the section
_I16_MAX = 0x7FFF
_RGB565_VALUES = 0x10000


def choose_key(palette_values: Sequence[int]) -> int:
    """The lowest rgb565 value that no palette entry maps to and the firmware tint leaves alone."""
    taken = set(palette_values)
    for value in range(_RGB565_VALUES):
        if value not in taken and not tint_would_recolour(value):
            return value
    raise ArtError("no free rgb565 value is left for the herd's transparent key")


class _Sprite:
    """One fitted, dimmed source frame for one layer: which cell pixels are opaque, and the
    index of each opaque pixel's colour (row-major) into PreparedHerd's colour table."""

    __slots__ = ("mask", "colours")

    def __init__(self, mask: NDArray[np.bool_], colours: NDArray[np.intp]) -> None:
        self.mask = mask
        self.colours = colours


class PreparedHerd:
    """Every herd sprite fitted and masked, waiting for a palette. Built by prepare_herd."""

    def __init__(
        self,
        fps: int,
        min_deer: int,
        cells: tuple[tuple[int, int], ...],
        slots: tuple[tuple[int, int, int], ...],
        sequences: tuple[tuple[tuple[int, ...], ...], ...],
        sprites: Sequence[_Sprite],
        colours: NDArray[np.int32],
    ) -> None:
        self.fps = fps
        self.min_deer = min_deer
        self.cells = cells
        self.slots = slots
        self._sequences = sequences      # [layer][state] -> sprite id per tick
        self._sprites = tuple(sprites)
        self._colours = colours          # (k, 3) distinct dimmed opaque colours

    def encode(self, palette: Sequence[Rgb]) -> bytes:
        """The HERD section for this palette (validated with parse_herd)."""
        import numpy as np

        if not palette:
            raise ArtError("the herd needs the full-frame palette, but it is empty")
        entries = np.array(palette, dtype=np.uint8).reshape(-1, 3)
        values = [rgb565(red, green, blue) for red, green, blue in palette]
        key = choose_key(values)
        mapped = np.array(values, dtype=np.uint16)[nearest_index(self._colours, entries)]
        encoded: dict[int, int] = {}          # sprite id -> stored frame index
        stored: dict[bytes, int] = {}         # encoded bytes -> stored frame index
        frames: list[bytes] = []
        sequences: list[list[list[int]]] = []
        for per_layer in self._sequences:
            layer_out: list[list[int]] = []
            for ids in per_layer:
                indices: list[int] = []
                for sprite_id in ids:
                    if sprite_id not in encoded:
                        data = self._encode(self._sprites[sprite_id], mapped, key)
                        if data not in stored:
                            stored[data] = len(frames)
                            frames.append(data)
                        encoded[sprite_id] = stored[data]
                    indices.append(encoded[sprite_id])
                layer_out.append(indices)
            sequences.append(layer_out)
        section = build_herd(self.fps, self.min_deer, key, self.cells, self.slots, HERD_STATES,
                             sequences, frames)
        parse_herd(section)
        return section

    @staticmethod
    def _encode(sprite: _Sprite, mapped: NDArray[np.uint16], key: int) -> bytes:
        import numpy as np

        mask = sprite.mask
        rows = np.flatnonzero(np.logical_or.reduce(mask, axis=1))
        if rows.size == 0:
            return encode_sprite(0, 0, 0, 0, [])
        cols = np.flatnonzero(np.logical_or.reduce(mask, axis=0))
        top, bottom = int(rows[0]), int(rows[-1]) + 1
        left, right = int(cols[0]), int(cols[-1]) + 1
        grid = np.full(mask.shape, key, dtype=np.uint16)
        grid[mask] = mapped[sprite.colours]
        box = grid[top:bottom, left:right]
        pixels: list[int] = box.reshape(-1).tolist()
        return encode_sprite(left, top, right - left, bottom - top, pixels)


def _herd_specs(manifest: ArtManifest, herd: HerdConfig) -> dict[str, AnimationSpec]:
    specs: dict[str, AnimationSpec] = {}
    for state in HERD_STATES:
        name = herd.animations[state]
        try:
            specs[state] = manifest.animation(name)
        except ConfigError:
            defined = ", ".join(sorted(spec.name for spec in manifest.animations))
            raise ArtError(
                f"{herd.source}: herd state {state!r} plays animation {name!r}, but "
                f"{manifest.source} defines only {defined}; add it to the manifest or map the "
                f"state to another animation"
            ) from None
    return specs


def _slots(herd: HerdConfig, config: AppConfig) -> tuple[tuple[int, int, int], ...]:
    slots: list[tuple[int, int, int]] = []
    for index, slot in enumerate(herd.slots):
        x, y = herd.cell_origin(index, config.display)
        if not (_I16_MIN <= x <= _I16_MAX and _I16_MIN <= y <= _I16_MAX):
            raise ArtError(f"{herd.source}: slot {index} lands at ({x}, {y}), outside the "
                           f"{_I16_MIN}..{_I16_MAX} the herd section stores; move it closer to the panel")
        slots.append((slot.layer, x, y))
    return tuple(slots)


def prepare_herd(manifest: ArtManifest, herd: HerdConfig, config: AppConfig) -> PreparedHerd:
    """Read, fit, mask and dim every source frame the herd plays, for every layer."""
    import numpy as np

    display, art = config.display, config.art
    specs = _herd_specs(manifest, herd)
    cells = tuple(herd.cell_size(layer, display) for layer in range(len(herd.layers)))
    slots = _slots(herd, config)
    paths = {spec.name: png_paths(spec) for spec in specs.values()}

    # Sprite ids in first-use order (layer, state, tick): (animation, layer, source frame) -> id.
    ids: dict[tuple[str, int, int], int] = {}
    sequences: list[tuple[tuple[int, ...], ...]] = []
    for layer in range(len(herd.layers)):
        per_layer: list[tuple[int, ...]] = []
        for state in HERD_STATES:
            spec = specs[state]
            count = len(paths[spec.name])
            ticks: list[int] = []
            for tick in range(tick_count(count, spec.fps, display.fps)):
                key = (spec.name, layer, source_index(tick, count, spec.fps, display.fps))
                ticks.append(ids.setdefault(key, len(ids)))
            per_layer.append(tuple(ticks))
        sequences.append(tuple(per_layer))

    # Read each needed PNG once and fit it for every layer that uses it.
    pil = pil_image()
    background = np.array(display.background, dtype=np.int32)
    masks: list[NDArray[np.bool_]] = [np.zeros((0, 0), dtype=np.bool_)] * len(ids)
    packed: list[NDArray[np.uint32]] = [np.zeros(0, dtype=np.uint32)] * len(ids)
    wanted: dict[tuple[str, int], list[tuple[int, int]]] = {}
    for (name, layer, index), sprite_id in ids.items():
        wanted.setdefault((name, index), []).append((layer, sprite_id))
    offsets = {spec.name: spec.offset for spec in specs.values()}
    for (name, index), users in sorted(wanted.items()):
        rgba = read_rgba(paths[name][index])
        for layer, sprite_id in users:
            cell = cells[layer]
            canvas = pil.new("RGBA", cell, (0, 0, 0, 0))
            fitted, position = fit_image(rgba, cell, art, offsets[name])
            canvas.paste(fitted, position)
            pixels = np.array(canvas, dtype=np.uint8).astype(np.int32)
            rgb, alpha = pixels[:, :, :3], pixels[:, :, 3:]
            # What the full-frame baker would see: composited over the background, then the
            # near-black snap. Those pixels show the background there, so they are transparent here.
            flat = (rgb * alpha + background * (_CHANNEL_MAX - alpha) + _CHANNEL_MAX // 2) // _CHANNEL_MAX
            opaque = (alpha[:, :, 0] >= _ALPHA_HALF) & (np.maximum.reduce(flat, axis=2) > art.black_threshold)
            scaled = np.clip(np.rint(rgb[opaque] * herd.layers[layer].brightness), 0, _CHANNEL_MAX)
            dimmed = scaled.astype(np.uint32)
            masks[sprite_id] = opaque
            packed[sprite_id] = ((dimmed[:, 0] << 16) | (dimmed[:, 1] << 8) | dimmed[:, 2]).astype(np.uint32)
        log.debug("herd: fitted %s frame %d for %d layer(s)", name, index, len(users))

    lengths = [values.size for values in packed]
    joined = np.concatenate(packed) if packed else np.zeros(0, dtype=np.uint32)
    distinct, inverse = np.unique(joined, return_inverse=True)
    inverse = inverse.reshape(-1).astype(np.intp)
    colours = np.stack(((distinct >> 16) & 0xFF, (distinct >> 8) & 0xFF, distinct & 0xFF), axis=1)
    bounds = np.cumsum([0, *lengths])
    sprites = [_Sprite(masks[index], inverse[bounds[index]:bounds[index + 1]]) for index in range(len(ids))]
    log.info("herd: %d sprites prepared for %d layers, %d distinct colours", len(sprites), len(cells),
             distinct.size)
    return PreparedHerd(display.fps, herd.min_deer, cells, slots, tuple(sequences), sprites,
                        colours.astype(np.int32))


def bake_herd(manifest: ArtManifest, herd: HerdConfig, config: AppConfig, palette: Sequence[Rgb]) -> bytes:
    """The HERD section for `palette` (the one the full-frame bake of the same blob kept)."""
    return prepare_herd(manifest, herd, config).encode(palette)
