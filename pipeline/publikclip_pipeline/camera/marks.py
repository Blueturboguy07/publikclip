"""Marks that are burned into the source: the logo of a show, the name of a channel (docs/INVARIANTS.md, HS19).

A mark is what stays, pixel for pixel, while the rest of the source goes on. LOOKS frames, spread evenly over the whole
source, are compared: an edge is fixed when it has the same strength in nearly all of them. In a source whose picture
changes (several cameras, cuts) only a mark can be fixed. In a source with one still camera the room is fixed too, so there
only a line of text in one plain light or dark tone counts, with its own drawing and frame, never with the wall behind it.

`place` then says for one person which part of the source a crop may show, so that no mark is cut.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from ..render import ffmpeg_bin
from . import layouts, tiles

Box = tuple[float, float, float, float]      # x0, y0, x1, y1

LOOK_W = 960              # the frames are looked at in this width
LOOKS = 24                # frames over the whole source
FEWEST = 8                # with fewer nobody can tell
EDGE = 12.0               # grey levels between two neighbours: an edge
SAME_IN = 90              # per cent of the looks in which an edge must stay as it is
SAME = 0.40               # of its own strength: so much it may differ
FAINT = (6.0, 80, 0.60)   # the same three for the paler rest of a mark that has fixed edges
CHANGES = 15.0            # grey levels: a source whose usual pixel varies more has more than one picture
RIM = 0.25                # of the height, at the top and at the bottom: marks stand there
JOIN = 0.0125             # of the width: parts nearer than this are one mark
WIDEST, HIGHEST = 0.45, 0.25     # of the width and the height
NARROWEST, LOWEST = 0.02, 0.01
FILLED = 0.08             # of the box of a mark are edges: a single line is none
LETTERS = 6               # in a row: a line of text
LETTER = (0.009, 0.065)   # of the width: how high a letter is
LETTER_STEP = 25.0        # grey levels between a letter and its ground
PLAIN = 36.0              # between the largest and the smallest of its three colours: grey, white or black
STILL = 12.0              # a letter varies less than this over the source
AROUND = (1.2, 3.0)       # in heights of a letter, beside and above or below the text: what else belongs to the mark
STANDS_OUT = 8.0          # grey levels more than the pattern of the wall: a drawing on it
INK = 0.5                 # of the strength of the letters: a line of the same mark
TOUCHED = 0.25            # of the height of a letter: room where a line of the wall runs into a drawing and hides its tip
PLATE = 12.0              # grey levels: so even is a plate behind letters
WIDE = 2.0                # times AROUND: so far a plate or frame around the letters may reach
PART = 0.4                # of the height of a letter: a smaller speck is no drawing
ROOM = 0.006              # of the width, around a mark: its soft edge
TIGHTEST = 1.35           # a crop may be made smaller by this to leave a mark outside
BLOW_UP = 3.2             # and the picture be enlarged by this, for that alone (elsewhere tiles.MAX_BLOW_UP)
HELD = 0.98               # of the frames in which the face is seen: it is whole in the part without a mark
PLACE = (0.15, 0.85)      # of the picture: there the middle of the face is


def _fixed(grey: np.ndarray, edge: float = EDGE, same_in: float = SAME_IN, same: float = SAME) -> np.ndarray:
    """The edges that are the same over the source (time, y, x)."""
    out = np.zeros(grey.shape[1:], dtype=bool)
    for axis in (1, 2):
        step = np.diff(grey, axis=axis, prepend=np.take(grey, [0], axis=axis))
        usual = np.median(step, axis=0)
        differs = np.percentile(np.abs(step - usual), same_in, axis=0)
        out |= (np.abs(usual) > edge) & (differs < same * np.abs(usual))
    return out


def _joined(mask: np.ndarray, reach: int) -> list[tuple[int, int, int, int, int]]:
    """Boxes (x0, y0, x1, y1, pixels) of the parts of `mask` that lie nearer to each other than `reach`."""
    import cv2

    wide = cv2.dilate(mask.astype(np.uint8), np.ones((reach | 1, reach | 1), np.uint8))
    count, labels = cv2.connectedComponents(wide, connectivity=8)
    ys, xs = np.nonzero(mask)
    which = labels[ys, xs]
    out = []
    for k in range(1, count):
        mine = which == k
        if mine.any():
            x, y = xs[mine], ys[mine]
            out.append((int(x.min()), int(y.min()), int(x.max()) + 1, int(y.max()) + 1, int(mine.sum())))
    return out


def _strokes(usual: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """How much lighter, and how much darker, each pixel is than what lies right around it: thin lines and letters."""
    import cv2

    grey = usual.mean(axis=2).astype(np.float32)
    kernel = np.ones((int(0.03 * grey.shape[1]) | 1,) * 2, np.uint8)
    return cv2.morphologyEx(grey, cv2.MORPH_TOPHAT, kernel), cv2.morphologyEx(grey, cv2.MORPH_BLACKHAT, kernel)


def _lines_of_text(usual: np.ndarray, varies: np.ndarray) -> list[tuple[Box, float, np.ndarray]]:
    """Rows of letters in the picture that the source usually shows (y, x, colour): (box, height of a letter, strokes of its tone)."""
    import cv2

    width = usual.shape[1]
    out: list[tuple[Box, float, np.ndarray]] = []
    for strength in _strokes(usual):
        ink = (strength > LETTER_STEP) & (varies < STILL)
        _, labels, stats, _ = cv2.connectedComponentsWithStats(ink.astype(np.uint8), connectivity=8)
        letters = []
        for k, (x, y, w, h, area) in enumerate(stats[1:], start=1):
            if not (LETTER[0] * width <= h <= LETTER[1] * width and 0.1 * h <= w <= 1.6 * h and area >= 0.15 * w * h):
                continue
            colour = usual[y : y + h, x : x + w][labels[y : y + h, x : x + w] == k].mean(axis=0)
            if float(colour.max() - colour.min()) <= PLAIN:
                letters.append((int(x), int(y), int(w), int(h)))
        letters.sort()
        rows: list[list[tuple[int, int, int, int]]] = []
        for x, y, w, h in letters:
            for row in rows:
                px, py, pw, ph = row[-1]
                if abs(h - ph) <= 0.25 * max(h, ph) and abs((y + h) - (py + ph)) <= 0.25 * h and x - (px + pw) <= 1.2 * h:
                    row.append((x, y, w, h))
                    break
            else:
                rows.append([(x, y, w, h)])
        for row in rows:
            if len(row) >= LETTERS:
                out.append(((min(r[0] for r in row), min(r[1] for r in row), max(r[0] + r[2] for r in row),
                             max(r[1] + r[3] for r in row)), float(np.median([r[3] for r in row])), strength))
    return out


def _own_parts(usual: np.ndarray, varies: np.ndarray, fixed: np.ndarray, rim: np.ndarray, box: Box, high: float,
               strokes: np.ndarray) -> Box:
    """The box of a line of text with its own drawing and frame, but without the wall behind it."""
    import cv2

    height, width = fixed.shape

    def around(by: float) -> tuple[slice, slice]:
        x, y = AROUND[0] * high * by, AROUND[1] * high * by
        return slice(max(0, int(box[1] - y)), min(height, int(box[3] + y) + 1)), slice(max(0, int(box[0] - x)), min(width, int(box[2] + x) + 1))

    near = around(1.0)
    ring = np.zeros(fixed.shape, dtype=bool)
    ring[around(2 * WIDE)] = True
    ring[around(WIDE)] = False
    top, left = near[0].start, near[1].start
    parts = [box]
    rows, columns = around(WIDE)
    sides = [np.s_[rows, : columns.start], np.s_[rows, columns.stop :], np.s_[: rows.start], np.s_[rows.stop :]]

    def pattern(strength: np.ndarray) -> float:
        """How strong the lines of the wall are: a wall goes on behind the letters, so most sides show it, not one alone."""
        return float(np.median([np.percentile(strength[k][ring[k]], 99.5) for k in sides if ring[k].any()]))

    if not fixed[ring].any():                 # a bare wall: every edge there belongs to the mark
        ys, xs = np.nonzero((fixed & rim)[near])
        if len(xs):
            parts.append((xs.min() + left, ys.min() + top, xs.max() + 1 + left, ys.max() + 1 + top))
    if ring.any():
        wall = np.median(usual[ring], axis=0)
        off = np.abs(usual - wall).max(axis=2)
        drawn = (off > max(LETTER_STEP, float(np.percentile(off[ring], 99.5)) + STANDS_OUT)) & (varies < STILL)
        letters = usual[int(box[1]) : int(box[3]), int(box[0]) : int(box[2])]
        tone = letters.mean(axis=2)
        # the ground between the letters is the tone that most of their box has
        count, edges = np.histogram(tone, bins=32)
        k = int(count.argmax())
        ground = np.median(letters[(tone >= edges[k]) & (tone <= edges[k + 1])], axis=0)
        plate = np.abs(usual - ground).max(axis=2) < PLATE
        # lines as strong as the letters, also where the ground behind them is uneven or shines through
        inside = strokes[int(box[1]) : int(box[3]), int(box[0]) : int(box[2])]
        ink = float(np.median(inside[inside > LETTER_STEP])) if (inside > LETTER_STEP).any() else 255.0
        lines = (strokes > max(LETTER_STEP, INK * ink, pattern(strokes) + STANDS_OUT)) & (varies < STILL)
        far, run_on = around(WIDE), []
        for what, least in ((drawn, PART * high), (lines, PART * high), (plate, 1.2 * high)):
            _, _, stats, _ = cv2.connectedComponentsWithStats(what[far].astype(np.uint8), connectivity=4 if what is plate else 8)
            for x, y, w, h, area in stats[1:]:
                x, y = x + far[1].start, y + far[0].start
                holds_all = x <= box[0] and y <= box[1] and x + w >= box[2] and y + h >= box[3]      # a plate or a frame
                room = far if holds_all else near
                if (x <= room[1].start > 0) or (y <= room[0].start > 0) or x + w >= room[1].stop < width or y + h >= room[0].stop < height:
                    if what is lines:
                        run_on.append((x, y, x + w, y + h))
                    continue                  # it goes on behind the space around the letters: the wall
                if max(w, h) < least or min(w, h) < 2 or (what is plate and (not holds_all or area < 0.5 * w * h)):
                    continue
                parts.append((x, y, x + w, y + h))
    x0, y0, x1, y1 = min(p[0] for p in parts), min(p[1] for p in parts), max(p[2] for p in parts), max(p[3] for p in parts)
    if ring.any() and len(parts) > 1 and any(p[0] < x1 and p[2] > x0 and p[1] < y1 and p[3] > y0 for p in run_on):
        more = TOUCHED * high
        x0, y0, x1, y1 = max(0, x0 - more), max(0, y0 - more), min(width, x1 + more), min(height, y1 + more)
    return x0, y0, x1, y1


def _is_mark(part: tuple[int, int, int, int, int], width: int, height: int) -> bool:
    """Has this part (x0, y0, x1, y1, edges) the size of a mark, and enough edges in it?"""
    w, h = part[2] - part[0], part[3] - part[1]
    return NARROWEST * width <= w <= WIDEST * width and LOWEST * height <= h <= HIGHEST * height and part[4] >= FILLED * w * h


def find(frames: np.ndarray, src_w: int, src_h: int) -> list[list[float]]:
    """The marks [x0, y0, x1, y1], in source pixels, of a source seen in these frames (time, y, x, colour)."""
    if len(frames) < FEWEST:
        return []
    frames = frames.astype(np.float32)
    grey = frames.mean(axis=3)
    _, height, width = grey.shape
    fixed, varies = _fixed(grey), grey.std(axis=0)
    rim = np.zeros((height, width), dtype=bool)
    rim[: int(RIM * height)] = rim[height - int(RIM * height) :] = True
    if float(np.median(varies)) >= CHANGES:
        parts = [p for p in _joined(fixed & rim, int(JOIN * width)) if _is_mark(p, width, height)]
        faint = _joined(_fixed(grey, *FAINT) & rim, int(JOIN * width))
        for i, (x0, y0, x1, y1, _) in enumerate(parts):
            rest = next((f for f in faint if f[0] <= x0 and f[1] <= y0 and f[2] >= x1 and f[3] >= y1), None)
            if rest is not None and _is_mark(rest, width, height):
                parts[i] = rest
    else:
        parts = []
        usual = np.median(frames, axis=0)
        for box, high, strokes in _lines_of_text(usual, varies):
            if box[1] >= RIM * height and box[3] <= height - RIM * height:
                continue
            x0, y0, x1, y1 = (int(v) for v in _own_parts(usual, varies, fixed, rim, box, high, strokes))
            parts.append((x0, y0, x1, y1, int((fixed & rim)[y0:y1, x0:x1].sum())))
    fx, fy, room = src_w / width, src_h / height, ROOM * src_w
    marks: list[list[float]] = []
    for x0, y0, x1, y1, _ in (p for p in parts if _is_mark(p, width, height)):
        marks.append([max(0.0, x0 * fx - room), max(0.0, y0 * fy - room), min(float(src_w), x1 * fx + room), min(float(src_h), y1 * fy + room)])
    joined = True
    while joined:                             # two rows of one mark
        joined = False
        for i, a in enumerate(marks):
            for b in marks[i + 1 :]:
                if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
                    marks.remove(b)
                    a[:] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    joined = True
                    break
            if joined:
                break
    return [[round(v, 1) for v in m] for m in sorted(marks)]


def look(media: str, duration: float, src_w: int, src_h: int) -> list[list[float]]:
    """The marks of this source."""
    height = max(2, int(round(LOOK_W * src_h / src_w / 2)) * 2)

    def frame(i: int) -> np.ndarray | None:
        got = ffmpeg_bin.run(
            [ffmpeg_bin.ffmpeg(), "-v", "error", "-ss", f"{duration * (i + 0.5) / LOOKS:.3f}", "-i", media, "-an", "-frames:v", "1",
             "-vf", f"scale={LOOK_W}:{height}:flags=area", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            300.0, "Looking for marks in the source", stdin=subprocess.DEVNULL, capture_output=True).stdout
        return np.frombuffer(got, dtype=np.uint8).reshape(height, LOOK_W, 3) if len(got) == LOOK_W * height * 3 else None

    with ThreadPoolExecutor(4) as pool:
        frames = [f for f in pool.map(frame, range(LOOKS)) if f is not None]
    return find(np.stack(frames), src_w, src_h) if frames else []


def cuts(crop: Sequence[float], marks: Sequence[Sequence[float]]) -> bool:
    """Does the edge of this crop (x, y, w, h) go through a mark?"""
    return any(state(crop, m) == "cut" for m in marks)


def state(crop: Sequence[float], mark: Sequence[float]) -> str:
    """'outside' | 'whole' | 'cut'"""
    x, y, w, h = crop
    if mark[2] <= x + 0.01 or mark[0] >= x + w - 0.01 or mark[3] <= y + 0.01 or mark[1] >= y + h - 0.01:
        return "outside"
    return "whole" if mark[0] >= x - 0.01 and mark[1] >= y - 0.01 and mark[2] <= x + w + 0.01 and mark[3] <= y + h + 0.01 else "cut"


def _free(marks: Sequence[Sequence[float]], bounds: Box) -> list[Box]:
    """The largest parts of `bounds` without any mark in them."""
    x0, y0, x1, y1 = bounds
    inside = [m for m in marks if m[0] < x1 and m[2] > x0 and m[1] < y1 and m[3] > y0]
    lefts, rights = [x0, *(m[2] for m in inside)], [x1, *(m[0] for m in inside)]
    tops, bottoms = [y0, *(m[3] for m in inside)], [y1, *(m[1] for m in inside)]
    out = [(a, c, b, d) for a in lefts for b in rights for c in tops for d in bottoms if b - a > 1 and d - c > 1
           and not any(m[0] < b and m[2] > a and m[1] < d and m[3] > c for m in inside)]
    return [z for z in out if not any(o != z and o[0] <= z[0] and o[1] <= z[1] and o[2] >= z[2] and o[3] >= z[3] for o in out)]


def window(x1: np.ndarray, y1: np.ndarray, x2: np.ndarray, y2: np.ndarray, marks: Sequence[Sequence[float]], w: float, h: float,
           src_w: int, src_h: int, tile: tiles.Window | None = None) -> tiles.Window | None:
    """The part of the source, or of the tile, in which the crop of w x h for a face with these places per frame (NaN: not
    seen) shows no mark at all: the one in which the crop has to be made smaller least, and of those the one that leaves the
    face nearest to where it would be. None when no mark is there, or no part holds the face."""
    seen = ~(np.isnan(x1) | np.isnan(y1) | np.isnan(x2) | np.isnan(y2))
    if not seen.any():
        return None
    x1, y1, x2, y2 = x1[seen], y1[seen], x2[seen], y2[seen]
    usual = 1.0 if tile is None else tile.scale
    bounds = (0.0, 0.0, float(src_w), float(src_h)) if tile is None else (
        tile.x, tile.y, tile.x + tile.limits[0] / tile.scale, tile.y + tile.limits[1] / tile.scale)
    free = _free(marks, bounds)
    if free == [bounds]:
        return None
    w, h = w / usual, h / usual                       # in source pixels
    cx, cy = float(np.median((x1 + x2) / 2)), float(np.median((y1 + y2) / 2))
    wide, high = float(np.median(x2 - x1)), float(np.median(y2 - y1))
    natural = min(max(cx - w / 2, bounds[0]), bounds[2] - w), min(max(cy - h / 2, bounds[1]), bounds[3] - h)
    at_x, at_y = (cx - natural[0]) / w, (cy - natural[1]) / h          # where the face would be in the picture
    best = None
    for a, c, b, d in free:
        smaller = max(1.0, w / (b - a), h / (d - c))
        if smaller > TIGHTEST or (smaller > 1.0 and layouts.WIDTH * smaller / w > BLOW_UP):
            continue
        inside = (x1 >= a - 1) & (x2 <= b + 1) & (y1 >= c - 1) & (y2 <= d + 1)
        cw, ch = w / smaller, h / smaller
        x, y = min(max(cx - at_x * cw, a), b - cw), min(max(cy - at_y * ch, c), d - ch)
        u, v = (cx - x) / cw, (cy - y) / ch
        whole = x <= cx - wide / 2 and cx + wide / 2 <= x + cw and y <= cy - high / 2 and cy + high / 2 <= y + ch
        if inside.mean() < HELD or not whole or not PLACE[0] <= u <= PLACE[1] or not PLACE[0] <= v <= PLACE[1]:
            continue
        rank = round(smaller, 2), round(abs(u - at_x) + abs(v - at_y), 3), a, c
        if best is None or rank < best[0]:
            if smaller > 1.0 and d - c > ch:          # a smaller crop keeps the face at its height in the picture
                c, d = y, y + ch
            scale = usual * smaller
            best = rank, tiles.Window(a, c, scale, ((b - a) * scale, (d - c) * scale))
    return best[1] if best is not None else None


def beside(crop: tuple[float, float], w: float, h: float, marks: Sequence[Sequence[float]], src_w: int, src_h: int,
           fits) -> tuple[float, float] | None:
    """The crop of the same size nearest to this one that cuts no mark: first of all those with every mark outside, then of
    those that show one whole. `fits`: may the crop be there? None when there is none."""
    xs, ys = {crop[0]}, {crop[1]}
    for m in marks:
        xs |= {m[0] - w, m[2], m[2] - w, m[0]}
        ys |= {m[1] - h, m[3], m[3] - h, m[1]}
    places = []
    for x in xs:
        for y in ys:
            if -0.01 <= x <= src_w - w + 0.01 and -0.01 <= y <= src_h - h + 0.01:
                x_, y_ = min(max(0.0, x), max(0.0, src_w - w)), min(max(0.0, y), max(0.0, src_h - h))
                states = [state((x_, y_, w, h), m) for m in marks]
                if "cut" not in states:
                    places.append(("whole" in states, abs(x_ - crop[0]) + abs(y_ - crop[1]), x_, y_))
    return next(((x, y) for _, _, x, y in sorted(places) if fits((x, y))), None)


def record(frames: Sequence[Sequence[float]], marks: Sequence[Sequence[float]], kept: np.ndarray, fps: int) -> list[dict]:
    """How long each mark was outside the picture, whole in it, or cut by its edge, in seconds of the finished clip."""
    out = []
    for m in marks:
        states = [state(f[:4], m) for f, k in zip(frames, kept) if k]
        out.append({"box": [round(v) for v in m], **{f"{s}_s": round(states.count(s) / fps, 2) for s in ("outside", "whole", "cut")}})
    return out
