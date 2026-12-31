"""Video calls in the source (docs/INVARIANTS.md, HS9): a picture that is put together from several smaller ones.

A crop of such a picture must stay inside one tile, else it shows a slice of the neighbour. Per shot, a few frames say
where the tiles are, in one of two ways:
  - tiles on a plain background of one colour: the frame is taken apart along the rows and columns that show nothing but
    this colour, again and again, until each part is one tile,
  - pictures that touch: a straight, sharp, unmoving line over the whole height or width, with a face on both sides.
A tile counts only when its four sides are straight and filled, so a person in front of a black wall is none, and there
are at least two of them. A background with a pattern, a gradient or a video in it is not recognised.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from ..render import ffmpeg_bin

LOOK_W = 960              # the frames are looked at in this width
LOOK_FPS = 4
LOOKS = 5                 # frames per shot
AWAY_S = 0.12             # from a picture cut
SAME = 6.0                # grey levels (of 255, largest of the three colours) that still count as the background colour
MOVES = 3.0               # a pixel that changes this much (standard deviation) is part of a picture
PLAIN = 9.0               # a row or column whose pixels stay this near to each other shows one colour
NOISE = 4.0               # times the noise of the background itself: both limits above are at least this
CLEAR = 0.985             # of a row or column in one colour: it shows the background
GAP = 0.90                # of a row or column: this much background makes it a gap, compression smears the edge of a tile
STRAIGHT = 0.8            # of the side of a tile must differ from the background
HALF_STRAIGHT = 0.45      # a side like this may be a tile whose edge cannot be seen well
SMALLEST = 0.02           # of the frame: anything smaller is a logo or a label
SEAM = 0.85               # of the height (or width) over which the line between two touching pictures must be sharp
SEAM_STEP = 10.0
SEAM_BESIDE = 0.65         # its neighbours may be busy, but never as sharp as that
SEAM_AT = (0.3, 0.7)
INSET = .025  # also takes off a drawn frame line and most of a round corner
MAX_BLOW_UP = 3.0         # a tile that has to be enlarged more than this is shown with the rest of the picture instead


@dataclass(frozen=True)
class Tile:
    """The part of the source that a crop may show, in source pixels."""

    x: float
    y: float
    w: float
    h: float

    def holds(self, cx: float, cy: float) -> bool:
        return self.x <= cx <= self.x + self.w and self.y <= cy <= self.y + self.h


@dataclass(frozen=True)
class Tiling:
    """What one shot is put together from. `unclear`: parts that look like tiles but whose sides are not straight."""

    tiles: tuple[Tile, ...]
    unclear: tuple[Tile, ...] = ()


@dataclass(frozen=True)
class Window:
    """Where a crop may lie: a whole source picture, or one tile of it. The camera plans every window in a size in which
    the crop measures w x h; `scale` turns source pixels into that size, `limits` is the window in it."""

    x: float
    y: float
    scale: float
    limits: tuple[float, float]

    def out(self, box: Sequence[float]) -> tuple[float, float, float, float]:
        """A crop of the plan, in source pixels."""
        x, y, w, h = box
        return self.x + x / self.scale, self.y + y / self.scale, w / self.scale, h / self.scale


def window(tile: Tile, w: float, h: float, picture_w: int) -> Window | None:
    """The window of a tile in which the largest crop that fits measures w x h. None when that crop, shown `picture_w`
    wide, would be enlarged too much."""
    scale = max(w / tile.w, h / tile.h)
    if picture_w * scale / w > MAX_BLOW_UP:
        return None
    return Window(tile.x, tile.y, scale, (tile.w * scale, tile.h * scale))


def whole(src_w: int, src_h: int, aspect: float) -> list[float]:
    """The crop that stands for the whole width of the source: higher than the source, which lies in its middle."""
    h = src_w / aspect
    return [0.0, round((src_h - h) / 2, 2), float(src_w), round(h, 2)]


def is_whole(crop: Sequence[float], src_h: int) -> bool:
    return crop[3] > src_h + 2.0


def _runs(gap: np.ndarray) -> list[tuple[int, int]]:
    """The stretches between the gaps."""
    edge = np.flatnonzero(np.diff(np.concatenate([[True], gap, [True]]).astype(int)))
    return [(int(a), int(b)) for a, b in zip(edge[::2], edge[1::2])]


def _parts(ink: np.ndarray, box: tuple[int, int, int, int], smallest: float) -> list[tuple[int, int, int, int]]:
    """`ink`: True where the picture is not background. The rectangles (x0, y0, x1, y1) between full gaps."""
    x0, y0, x1, y1 = box
    if (x1 - x0) * (y1 - y0) < smallest:
        return []
    part = ink[y0:y1, x0:x1]
    for axis in (0, 1):       # columns first, then rows
        runs = _runs(part.mean(axis=axis) < 1 - GAP)
        if not runs:
            return []
        length = part.shape[1 - axis]
        if runs != [(0, length)]:
            out = []
            for a, b in runs:
                out += _parts(ink, (x0 + a, y0, x0 + b, y1) if axis == 0 else (x0, y0 + a, x1, y0 + b), smallest)
            return out
    return [box]


def _side(ink: np.ndarray, box: tuple[int, int, int, int]) -> float:
    """How well filled the worst side of this part is. A side at the edge of the frame needs no line."""
    x0, y0, x1, y1 = box
    height, width = ink.shape
    d = 3
    sides = []
    if x0 > 0:
        sides.append(ink[y0:y1, x0 : x0 + d].any(axis=1).mean())
    if x1 < width:
        sides.append(ink[y0:y1, x1 - d : x1].any(axis=1).mean())
    if y0 > 0:
        sides.append(ink[y0 : y0 + d, x0:x1].any(axis=0).mean())
    if y1 < height:
        sides.append(ink[y1 - d : y1, x0:x1].any(axis=0).mean())
    return float(min(sides)) if sides else 0.0


def _background(frames: np.ndarray) -> tuple[np.ndarray, float] | None:
    """The one colour of the rows and columns that show nothing else, and its noise, or None. `frames`: time, y, x, colour."""
    mean = frames.mean(axis=0)
    spread = frames.std(axis=0).max(axis=2)
    lines = []
    for img, move in ((mean, spread), (mean.transpose(1, 0, 2), spread.T)):
        middle = np.median(img, axis=1, keepdims=True)
        plain = (np.abs(img - middle).max(axis=2) < PLAIN).mean(axis=1) >= CLEAR
        noise = np.median(move, axis=1)
        for i in np.flatnonzero(plain & (np.percentile(move, 95, axis=1) < PLAIN)):
            lines.append((middle[i, 0], img.shape[1], noise[i]))
    if not lines:
        return None
    colours = np.array([c for c, _, _ in lines])
    weight = np.array([n for _, n, _ in lines], dtype=float)
    best = max(range(len(colours)), key=lambda i: weight[np.abs(colours - colours[i]).max(axis=1) < SAME].sum())
    same = np.abs(colours - colours[best]).max(axis=1) < SAME
    return np.median(colours[same], axis=0), float(np.median([lines[i][2] for i in np.flatnonzero(same)]))


def _seam(frames: np.ndarray) -> int | None:
    """The column at which two pictures touch over the whole height (the row, when x and y are swapped)."""
    width = frames.shape[2]
    step = np.abs(np.diff(frames, axis=2)).max(axis=3)       # time, y, x
    a, b = int(SEAM_AT[0] * width), int(SEAM_AT[1] * width)
    two = np.maximum(step[:, :, :-1], step[:, :, 1:])        # a line between two pixels falls into one step or the next
    sharp = (two > SEAM_STEP).mean(axis=1).min(axis=0)
    x = a + int(np.argmax(sharp[a:b]))
    beside = np.concatenate([sharp[max(0, x - 12) : x - 3], sharp[x + 4 : x + 13]])
    return x + 1 if sharp[x] >= SEAM and float(np.median(beside)) < SEAM_BESIDE else None


def find(frames: np.ndarray, src_w: int, src_h: int, centres: Sequence[tuple[float, float]] = ()) -> Tiling | None:
    """The tiles in these frames of one shot (time, y, x, colour), or None when it is one ordinary picture. `centres`: of
    the faces seen in the shot, in source pixels."""
    frames = frames.astype(np.float32)
    _, height, width, _ = frames.shape
    fx, fy = src_w / width, src_h / height

    def tile(box: tuple[float, float, float, float]) -> Tile:
        x0, y0, x1, y1 = box
        inset = INSET * min((x1 - x0) * fx, (y1 - y0) * fy)
        left, right = (inset if x0 > 0 else 0.0), (inset if x1 < width else 0.0)
        up, down = (inset if y0 > 0 else 0.0), (inset if y1 < height else 0.0)
        return Tile(round(x0 * fx + left, 1), round(y0 * fy + up, 1), round((x1 - x0) * fx - left - right, 1),
                    round((y1 - y0) * fy - up - down, 1))

    found = _background(frames)
    if found is not None:
        colour, noise = found
        ink = (np.abs(frames.mean(axis=0) - colour).max(axis=2) > max(SAME, NOISE * noise)) | (
            frames.std(axis=0).max(axis=2) > max(MOVES, NOISE * noise))
        parts = _parts(ink, (0, 0, width, height), SMALLEST * width * height)
        sides = [_side(ink, p) for p in parts]
        clean = [tile(p) for p, s in zip(parts, sides) if s >= STRAIGHT]
        unclear = [tile(p) for p, s in zip(parts, sides) if HALF_STRAIGHT <= s < STRAIGHT]
        if len(parts) > 1 and len(clean) + len(unclear) > 1 and any(t.holds(*c) for t in (*clean, *unclear) for c in centres):
            return Tiling(tuple(clean), tuple(unclear))
    x, y = _seam(frames), _seam(frames.transpose(0, 2, 1, 3))
    for at, axis, limit in ((x, 0, src_w / width), (y, 1, src_h / height)):
        if at is not None and not all(any((c[axis] < at * limit) == low for c in centres) for low in (True, False)):
            return None           # a line in one picture: a door, a pillar
    xs, ys = [0, *([x] if x is not None else []), width], [0, *([y] if y is not None else []), height]
    parts = [(x0, y0, x1, y1) for y0, y1 in zip(ys, ys[1:]) for x0, x1 in zip(xs, xs[1:])]
    return Tiling(tuple(tile(p) for p in parts)) if len(parts) > 1 else None


def _look(media: str, start: float, end: float, shots: Sequence[tuple[int, int]], fps: int, src_w: int, src_h: int) -> dict[int, np.ndarray]:
    """A few frames of every shot, by its first frame."""
    height = max(2, int(round(LOOK_W * src_h / src_w / 2)) * 2)
    size = LOOK_W * height * 3
    wanted: dict[int, list[int]] = {}         # number of the looked-at frame -> shots
    for a, b in shots:
        lo, hi = a / fps + AWAY_S, b / fps - AWAY_S
        k = [i for i in range(int(np.ceil(lo * LOOK_FPS)), int(hi * LOOK_FPS) + 1)] if hi > lo else []
        for i in sorted({k[round(j * (len(k) - 1) / max(1, LOOKS - 1))] for j in range(LOOKS)}) if k else []:
            wanted.setdefault(i, []).append(a)
    out: dict[int, list[np.ndarray]] = {}
    if not wanted:
        return {}
    proc = subprocess.Popen(
        [ffmpeg_bin.ffmpeg(), "-v", "error", "-ss", f"{start:.3f}", "-t", f"{max(0.1, end - start):.3f}", "-i", media, "-an",
         "-vf", f"fps={LOOK_FPS}:round=near,scale={LOOK_W}:{height}:flags=area", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    limit = ffmpeg_bin.ReadLimit(proc, 300.0, "Looking for tiles in the source")
    try:
        for i in range(max(wanted) + 1):
            raw = limit.read(size)
            if len(raw) < size:
                break
            for a in wanted.get(i, ()):
                out.setdefault(a, []).append(np.frombuffer(raw, dtype=np.uint8).reshape(height, LOOK_W, 3))
    finally:
        limit.close()
    return {a: np.stack(got) for a, got in out.items()}


def look(media: str, start: float, end: float, analysis, shots: Sequence[tuple[int, int]], src_w: int, src_h: int) -> dict[int, Tiling]:
    """The shots of this part of the source that are put together from tiles, by their first frame."""
    out: dict[int, Tiling] = {}
    if src_w <= src_h:
        return out
    for a, frames in _look(media, start, end, shots, analysis.fps, src_w, src_h).items():
        b = next(e for s, e in shots if s == a)
        centres = [((x1 + x2) / 2, (y1 + y2) / 2) for f in range(a, b) for x1, y1, x2, y2 in analysis.faces.get(f, ())]
        found = find(frames, src_w, src_h, centres)
        if found is not None:
            out[a] = found
    return out
