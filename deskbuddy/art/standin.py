"""Stand-in PNG sequences so the art pipeline can run before the real deer renders exist.

    python -m deskbuddy.art.standin

Draws an original, deliberately plain geometric quadruped (flat browns and creams, no pink,
magenta or purple) and stamps every frame "STAND-IN". Writes build/standin/idle (48 frames,
gentle bob), build/standin/run (16 frames, swinging legs) and build/standin/manifest.yaml.
Never writes into art/deer.
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path
from typing import Optional, Sequence

from deskbuddy.art.preview import PilDraw, PilImage, pil_draw, pil_font, pil_image
from deskbuddy.config import repo_root

__all__ = ["IDLE_FRAMES", "RUN_FRAMES", "CANVAS", "draw_frame", "write_standin", "main"]

IDLE_FRAMES = 48
RUN_FRAMES = 16
CANVAS = 480                  # source render size; the baker fits it to the panel

BODY = (150, 98, 52, 255)
BODY_FAR = (112, 72, 38, 255)
CREAM = (228, 214, 184, 255)
ANTLER = (205, 180, 110, 255)
EYE = (30, 25, 20, 255)
LABEL = (255, 255, 255, 255)

Point = tuple[float, float]


def _leg(draw: PilDraw, hip: Point, swing: float, knee: float, colour: tuple[int, int, int, int]) -> None:
    """Two-segment leg from `hip`; angles in radians from straight down."""
    thigh, shin, width = 72.0, 66.0, 15.0
    knee_point = (hip[0] + thigh * math.sin(swing), hip[1] + thigh * math.cos(swing))
    lower = swing + knee
    foot = (knee_point[0] + shin * math.sin(lower), knee_point[1] + shin * math.cos(lower))
    for start, end, half in ((hip, knee_point, width / 2), (knee_point, foot, width / 2 - 2)):
        dx, dy = end[0] - start[0], end[1] - start[1]
        length = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / length * half, dx / length * half
        draw.polygon([(start[0] + nx, start[1] + ny), (end[0] + nx, end[1] + ny),
                      (end[0] - nx, end[1] - ny), (start[0] - nx, start[1] - ny)], fill=colour)
        draw.ellipse((end[0] - half, end[1] - half, end[0] + half, end[1] + half), fill=colour)
    draw.rectangle((foot[0] - 8, foot[1] - 2, foot[0] + 8, foot[1] + 6), fill=EYE)


def draw_frame(kind: str, index: int, count: int) -> PilImage:
    """One RGBA frame (a PIL image) of the "idle" or "run" cycle."""
    phase = 2.0 * math.pi * index / count
    if kind == "run":
        bob = -6.0 * abs(math.sin(phase))
        swings = (0.5 * math.sin(phase), 0.5 * math.sin(phase + math.pi))
        knees = (-0.35 * max(0.0, math.sin(phase)), -0.35 * max(0.0, math.sin(phase + math.pi)))
        nod = 0.0
    else:
        bob = 4.0 * math.sin(phase)
        swings = (0.0, 0.0)
        knees = (0.0, 0.0)
        nod = 5.0 * math.sin(phase + 0.6)
    image = pil_image().new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    draw = pil_draw(image)
    cx, cy = 232.0, 250.0 + bob
    hip_y = cy + 22
    front, back = cx + 70, cx - 72
    # Far legs first (darker), opposite phase to the near ones.
    _leg(draw, (front + 12, hip_y), swings[1], knees[1], BODY_FAR)
    _leg(draw, (back + 12, hip_y), swings[0], knees[0], BODY_FAR)
    # Tail, body, belly.
    draw.ellipse((cx - 118, cy - 40, cx - 84, cy - 8), fill=CREAM)
    draw.ellipse((cx - 105, cy - 46, cx + 105, cy + 44), fill=BODY)
    draw.ellipse((cx - 70, cy + 6, cx + 70, cy + 40), fill=CREAM)
    # Neck and head.
    head_x, head_y = cx + 128, cy - 112 + nod
    draw.polygon([(cx + 62, cy - 34), (cx + 98, cy - 10), (head_x + 4, head_y + 26), (head_x - 22, head_y + 6)],
                 fill=BODY)
    draw.ellipse((head_x - 30, head_y - 20, head_x + 22, head_y + 26), fill=BODY)
    draw.polygon([(head_x + 8, head_y - 8), (head_x + 50, head_y + 10), (head_x + 44, head_y + 23),
                  (head_x + 6, head_y + 22)], fill=BODY)
    draw.ellipse((head_x + 40, head_y + 8, head_x + 52, head_y + 20), fill=EYE)
    draw.ellipse((head_x + 2, head_y - 6, head_x + 12, head_y + 4), fill=EYE)
    draw.polygon([(head_x - 22, head_y - 12), (head_x - 44, head_y - 34), (head_x - 12, head_y - 22)], fill=BODY)
    # Antlers: two simple forks.
    for offset in (-14.0, 2.0):
        base = (head_x + offset, head_y - 16)
        tip = (base[0] - 10, base[1] - 58)
        draw.line([base, tip], fill=ANTLER, width=6)
        draw.line([(base[0] - 5, base[1] - 30), (base[0] + 14, base[1] - 50)], fill=ANTLER, width=5)
        draw.line([(base[0] - 8, base[1] - 46), (base[0] - 28, base[1] - 62)], fill=ANTLER, width=5)
    # Near legs.
    _leg(draw, (front, hip_y + 4), swings[0], knees[0], BODY)
    _leg(draw, (back, hip_y + 4), swings[1], knees[1], BODY)
    draw.text((14, 12), f"STAND-IN  {kind} {index + 1}/{count}", fill=LABEL, font=pil_font(18))
    return image


def write_standin(root: Path) -> Path:
    """Write both cycles and the manifest under `root` (normally <repo>/build/standin).
    Returns the manifest path. Old PNGs in the two folders are removed first."""
    import yaml

    for kind, count in (("idle", IDLE_FRAMES), ("run", RUN_FRAMES)):
        folder = root / kind
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.glob("*.png"):
            old.unlink()
        for index in range(count):
            draw_frame(kind, index, count).save(folder / f"frame_{index + 1:04d}.png", format="PNG")
    manifest = root / "manifest.yaml"
    data = {
        "name": "standin",
        "body_tint": False,
        "animations": [
            {"name": "idle", "source_dir": "idle", "loop": True},
            {"name": "run", "source_dir": "run", "loop": True},
        ],
    }
    header = ("# STAND-IN art generated by python -m deskbuddy.art.standin. Not the deer.\n"
              "# fps is left out, so each cycle plays at display.fps.\n")
    with open(manifest, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(header)
        yaml.safe_dump(data, stream, sort_keys=False)
    return manifest


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m deskbuddy.art.standin",
                                     description="Write stand-in PNG cycles to build/standin.")
    parser.add_argument("--output", type=Path, help="folder to write (default: <repo>/build/standin)")
    args = parser.parse_args(argv)
    root: Path = args.output if args.output is not None else repo_root() / "build" / "standin"
    deer = (repo_root() / "art" / "deer").resolve()
    if root.resolve() == deer or deer in root.resolve().parents:
        print(f"standin refuses to write into {deer}; that folder is for the real deer art", file=sys.stderr)
        return 1
    manifest = write_standin(root)
    print(f"stand-in cycles: {root / 'idle'} ({IDLE_FRAMES} frames), {root / 'run'} ({RUN_FRAMES} frames)")
    print(f"manifest: {manifest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
