"""Where a head is while the face detector does not see it (docs/INVARIANTS.md, HS10).

A turned head, a cap pulled down or a hand in front of the face ends a face track although the person is still in the
picture. From the last sighting on, and back from the next one, the head is followed by its own picture (optical flow),
helped by the detections that were too unsure to count as a face. No randomness (HS8)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

import numpy as np

WIDTH = 480                # the pictures are small: a head moves by whole pixels even here
OPEN_S = 4.0               # a face that never comes back in this shot is followed this long
JOIN_FACES = 2.5           # a face that shows up within this many face widths may be the same head
WEAK_TRUST = 0.5
MIN_POINTS = 6

Box = tuple[float, float, float, float]     # x1, y1, x2, y2 as shares of the picture


@dataclass(frozen=True)
class Gap:
    """Frames first..last without a sighting; `before` and `after` are the boxes next to them, if any."""

    before_track: int | None
    after_track: int | None
    first: int
    last: int
    before: Box | None
    after: Box | None


def find_gaps(tracks: Sequence, shots: Sequence[tuple[int, int]], fps: int) -> list[Gap]:
    """`tracks` have `start` and `boxes` (x1, y1, x2, y2 as attributes)."""
    def box(b) -> Box:
        return (b.x1, b.y1, b.x2, b.y2)

    out: list[Gap] = []
    reach = int(OPEN_S * fps)
    for s0, s1 in shots:
        mine = sorted((t.start, i) for i, t in enumerate(tracks) if t.boxes and s0 <= t.start < s1)
        came_back: set[int] = set()
        for _, i in mine:
            t = tracks[i]
            end = t.start + len(t.boxes)
            last = box(t.boxes[-1])
            width = last[2] - last[0]
            follow = None
            for start, k in mine:
                if start < end or k in came_back:
                    continue
                b = box(tracks[k].boxes[0])
                size = (b[2] - b[0]) / max(width, 1e-6)
                near = abs((b[0] + b[2]) - (last[0] + last[2])) / 2 <= JOIN_FACES * max(width, b[2] - b[0])
                # somebody else who was in the picture all the time is not this head
                if near and 0.5 <= size <= 2.0:
                    follow = k
                    break
            if follow is not None:
                came_back.add(follow)
                if tracks[follow].start > end:
                    out.append(Gap(i, follow, end, tracks[follow].start - 1, last, box(tracks[follow].boxes[0])))
            elif end < s1:
                out.append(Gap(i, None, end, min(s1, end + reach) - 1, last, None))
        for start, i in mine:
            if i not in came_back and start > s0:
                out.append(Gap(None, i, max(s0, start - reach), start - 1, None, box(tracks[i].boxes[0])))
    return sorted(out, key=lambda g: (g.first, g.last, -1 if g.before_track is None else g.before_track))


def _step(prev: np.ndarray, cur: np.ndarray, box: Box) -> tuple[float, float]:
    """How far the head in `box` moved from one picture to the next, as shares of the picture."""
    import cv2

    h, w = prev.shape
    x1, x2 = box[0] + 0.12 * (box[2] - box[0]), box[2] - 0.12 * (box[2] - box[0])
    y1, y2 = box[1] - 0.15 * (box[3] - box[1]), box[3] - 0.1 * (box[3] - box[1])
    mask = np.zeros_like(prev)
    cv2.rectangle(mask, (int(x1 * w), int(y1 * h)), (int(x2 * w), int(y2 * h)), 255, -1)
    points = cv2.goodFeaturesToTrack(prev, 60, 0.01, 3, mask=mask)
    if points is None or len(points) < MIN_POINTS:
        return 0.0, 0.0
    options = {"winSize": (17, 17), "maxLevel": 3}
    there, ok1, _ = cv2.calcOpticalFlowPyrLK(prev, cur, points, None, **options)
    back, ok2, _ = cv2.calcOpticalFlowPyrLK(cur, prev, there, None, **options)
    good = (ok1.ravel() == 1) & (ok2.ravel() == 1) & (np.abs(back - points).reshape(-1, 2).max(axis=1) < 1.0)
    if good.sum() < MIN_POINTS:
        return 0.0, 0.0
    move = (there - points).reshape(-1, 2)[good]
    # the still wall beside a moving head must not hold it back
    moving = move[np.hypot(move[:, 0], move[:, 1]) > 0.35]
    if len(moving) >= max(MIN_POINTS, 0.35 * len(move)):
        move = moving
    dx, dy = np.median(move, axis=0)
    return float(dx) / w, float(dy) / h


def _overlap(p: Box, q: Box) -> float:
    ix, iy = min(p[2], q[2]) - max(p[0], q[0]), min(p[3], q[3]) - max(p[1], q[1])
    if ix <= 0 or iy <= 0:
        return 0.0
    both = (p[2] - p[0]) * (p[3] - p[1]) + (q[2] - q[0]) * (q[3] - q[1])
    return ix * iy / max(1e-9, both - ix * iy)


def follow(pictures: Sequence[np.ndarray], box: Box, unsure: Sequence[Sequence[Box]]) -> list[Box]:
    """The box in every picture. pictures[0] is the one where `box` was seen; `unsure` are the weak detections of each."""
    out = [box]
    for k in range(1, len(pictures)):
        dx, dy = _step(pictures[k - 1], pictures[k], out[-1])
        b = out[-1]
        w, h = b[2] - b[0], b[3] - b[1]
        cx = min(max((b[0] + b[2]) / 2 + dx, 0.0), 1.0)
        cy = min(max((b[1] + b[3]) / 2 + dy, 0.0), 1.0)
        now = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
        best = max(unsure[k], key=lambda u: _overlap(u, now), default=None)
        if best is not None and _overlap(best, now) >= 0.25:
            now = tuple(a + (c - a) * WEAK_TRUST for a, c in zip(now, best))
        out.append(now)
    return out


def fill(gap: Gap, pictures: Sequence[np.ndarray], unsure: Sequence[Sequence[Box]], offset: int) -> list[Box]:
    """The head in the frames gap.first..gap.last. pictures[k] is frame offset + k and `unsure` is indexed alike."""
    n = gap.last - gap.first + 1
    a, b = gap.first - offset, gap.last - offset
    if a < 0 or b >= len(pictures):
        return []
    ahead = behind = None
    if gap.before is not None and a >= 1:
        ahead = follow(pictures[a - 1 : b + 1], gap.before, unsure[a - 1 : b + 1])[1:]
    if gap.after is not None and b + 1 < len(pictures):
        behind = follow(pictures[a : b + 2][::-1], gap.after, unsure[a : b + 2][::-1])[1:][::-1]
    if ahead is None or behind is None:
        return ahead or behind or []
    mix = [(k + 1) / (n + 1) for k in range(n)]
    return [tuple(p + (q - p) * t for p, q in zip(ahead[k], behind[k])) for k, t in enumerate(mix)]


def lost_heads(gaps: Sequence[Gap], unsure: dict[int, list[Box]], frame_count: int,
               read: Callable[[int, int], list[np.ndarray]]) -> list[tuple[int, int, list[Box]]]:
    """(track the head belongs to, first frame, boxes). `read(first, last)` gives the small grey pictures of a stretch."""
    out = []
    for gap in gaps:
        lo, hi = max(0, gap.first - 1), min(frame_count - 1, gap.last + 1)
        pictures = read(lo, hi)
        if len(pictures) < hi - lo + 1:       # the end of a file may be a frame short
            pictures = [*pictures, *([pictures[-1]] * (hi - lo + 1 - len(pictures)))] if pictures else []
        if not pictures:
            continue
        boxes = fill(gap, pictures, [unsure.get(f, []) for f in range(lo, hi + 1)], lo)
        if boxes:
            out.append((gap.before_track if gap.before_track is not None else gap.after_track, gap.first, boxes))
    return out
