"""Where the headline stands so that it covers no face (docs/INVARIANTS.md, HS9, HS15). Pure functions, no randomness (HS8)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from . import cards, places
from .accents import Box

SMALLER = (1.0, 0.9, 0.8, 0.7, 0.6)
STEP = 8
TEXT_TOP, TEXT_BOTTOM, SIDE = places.TOP, places.BOTTOM, places.SIDE
LOWER_HALF = 960
CAPTION_CLEAR = 20
BROWS = 0.28               # above this part of a face box, from its top, is only forehead and hair
EYES = (0.36, 0.50)        # the part in which the eyes lie


@dataclass(frozen=True)
class Placed:
    center_y: int
    size: int | None       # None: the usual size and lines
    rows: int | None
    why: str               # 'usual' | 'moved' | 'smaller' | 'least_overlap'


def boxes_of(hook: dict) -> list[Box]:
    """The labels of a headline, its emoji included."""
    return [tuple(float(v) for v in b) for b in cards.layout_of(hook)["labels"]]


def area(p: Box, q: Box) -> float:
    return max(0.0, min(p[2], q[2]) - max(p[0], q[0])) * max(0.0, min(p[3], q[3]) - max(p[1], q[1]))


def eyes(f: Box) -> Box:
    return f[0], f[1] + EYES[0] * (f[3] - f[1]), f[2], f[1] + EYES[1] * (f[3] - f[1])


def brows_to_chin(f: Box) -> Box:
    return f[0], f[1] + BROWS * (f[3] - f[1]), f[2], f[3]


def on_face(hook: dict, faces: Sequence[Sequence[Box]]) -> tuple[float, bool]:
    """(share of the frames in which the headline lies on a face, brows to chin, and whether it ever touches eyes)."""
    if not faces:
        return 0.0, False
    boxes = boxes_of(hook)
    hit = [any(area(b, brows_to_chin(f)) > 0 for b in boxes for f in frame) for frame in faces]
    return round(sum(hit) / len(hit), 4), any(area(b, eyes(f)) > 0 for b in boxes for frame in faces for f in frame)


def in_safe_area(b: Box) -> bool:
    return SIDE <= b[0] and b[2] <= 1080 - SIDE and places.inside(b)


def counted(faces: Sequence[Sequence[Box]]) -> list[tuple[Box, int]]:
    """The different places of the faces and in how many frames each is seen. Boxes that hardly differ are one, grown to
    hold them all: the frames of a still head would otherwise be compared one by one."""
    seen: dict[Box, int] = {}
    for frame in faces:
        for x1, y1, x2, y2 in frame:
            key = (float(x1 // 4 * 4), float(y1 // 4 * 4), float(-(-x2 // 4) * 4), float(-(-y2 // 4) * 4))
            seen[key] = seen.get(key, 0) + 1
    return sorted(seen.items())


def _shapes(hook: dict, scale: float, rows: int | None = None) -> dict:
    """The headline at this share of its usual size, around the height 0."""
    usual = cards.layout_of({**hook, "center_y": cards.HOOK_CENTER_Y, "size": None, "rows": None})
    more = {} if scale == 1.0 else {"size": max(1, int(usual["size"] * scale)), "rows": rows}
    geo = cards.layout_of({**hook, "center_y": 1000, "size": None, "rows": None, **more})
    return {**geo, "boxes": [(b[0], b[1] - 1000.0, b[2], b[3] - 1000.0) for b in geo["labels"]], "usual_size": usual["size"]}


def _heights(geo: dict, usual_y: int, taken: Sequence[Box], bottom: float = TEXT_BOTTOM, lower: bool = True) -> list[int]:
    """Every centre at which the labels stand in the safe area and off `taken`, nearest to the usual one first: on top with
    the middle between 0.18 and 0.20 of the height, or wholly in the lower half (HS15)."""
    half = geo["h"] / 2
    on_top, below = range(places.TITLE[0], places.TITLE[1] + 1), range(int(LOWER_HALF + half) + 1, int(bottom - half) + 1, STEP)
    ys = {*([usual_y] if usual_y in on_top else []), *on_top[::4], on_top[-1], *(below if lower else ())}
    out = []
    for y in sorted(ys, key=lambda v: (abs(v - usual_y), v)):
        boxes = [(b[0], b[1] + y, b[2], b[3] + y) for b in geo["boxes"]]
        if all(in_safe_area(b) and b[3] <= bottom for b in boxes) and not any(area(b, t) > 0 for b in boxes for t in taken):
            out.append(y)
    return out


def _at(geo: dict, y: int) -> list[Box]:
    return [(b[0], b[1] + y, b[2], b[3] + y) for b in geo["boxes"]]


HAIR_SHARE = 0.24
HEAD_CLEAR_MIN = 24.0


def with_headroom(f: Box) -> Box:
    """Face box extended upward by hair/crown headroom so the headline leaves a gap above hair inside places.TITLE."""
    pad = max(HEAD_CLEAR_MIN, HAIR_SHARE * (f[3] - f[1]))
    return f[0], max(0.0, f[1] - pad), f[2], f[3]


def _head_overlap(boxes: Sequence[Box], found: Sequence[tuple[Box, int]]) -> float:
    return sum(n * area(b, with_headroom(f)) for b in boxes for f, n in found)


def clear_place(hook: dict, faces: Sequence[Sequence[Box]], taken: Sequence[Box], ok: Callable[[list[Box]], bool]) -> Placed | None:
    """The place on top in the usual size, clear of every face box (preferring a gap above hair/crown inside places.TITLE)
    and leaving room for the captions (`ok`). None: there is none, the clip needs another layout."""
    usual_y = cards.HOOK_CENTER_Y
    geo = _shapes(hook, 1.0)
    found = counted(faces)
    best: tuple[float, int, int] | None = None
    for y in _heights(geo, usual_y, taken, lower=False):
        boxes = _at(geo, y)
        if not any(area(b, f) > 0 for b in boxes for f, _ in found) and ok(boxes):
            key = (_head_overlap(boxes, found), abs(y - usual_y), y)
            if best is None or key < best:
                best = key
                if key[0] == 0.0 and y == usual_y:
                    break
    if best is None:
        return None
    y = best[2]
    return Placed(y, None, None, "usual" if y == usual_y else "moved")


def place_hook(hook: dict, faces: Sequence[Sequence[Box]], bottom: float = TEXT_BOTTOM, taken: Sequence[Box] = (),
               lower: bool = True) -> Placed:
    """For a clip whose layout is settled: the largest size that has a place clear of the faces, preferring a gap above
    hair/crown inside places.TITLE and nearest to the usual height; else the place with the smallest overlap, eyes last.
    `bottom`: top edge of the captions, if any; `lower`: also in the lower half."""
    usual_y = cards.HOOK_CENTER_Y
    floor = min(TEXT_BOTTOM, bottom - CAPTION_CLEAR) if bottom < TEXT_BOTTOM else TEXT_BOTTOM
    found = counted(faces)
    least: tuple[float, int, int, Placed] | None = None
    for k, scale in enumerate(SMALLER):
        for rows in ((None,) if scale == 1.0 else (1, 2, 3)):
            geo = _shapes(hook, scale, rows)
            if rows is not None and (len(geo["lines"]) != rows or geo["size"] < int(SMALLER[-1] * geo["usual_size"])):
                continue
            clear_best: tuple[int, float, int, int, Placed] | None = None
            for y in _heights(geo, usual_y, taken, floor, lower):
                boxes = _at(geo, y)
                cost = sum(n * (area(b, brows_to_chin(f)) + 1e4 * area(b, eyes(f))) for b in boxes for f, n in found
                           if area(b, f) > 0)
                why = "smaller" if scale < 1.0 else "usual" if y == usual_y else "moved"
                size, lines = (None, None) if scale == 1.0 else (geo["size"], rows)
                if cost == 0:
                    in_top = places.TITLE[0] <= y <= places.TITLE[1]
                    hc = _head_overlap(boxes, found)
                    cand = (0 if in_top else 1, hc, abs(y - usual_y), y, Placed(y, size, lines, why))
                    if clear_best is None or cand[:4] < clear_best[:4]:
                        clear_best = cand
                        if in_top and hc == 0.0 and y == usual_y:
                            break
                elif least is None or (cost, k, abs(y - usual_y)) < least[:3]:
                    least = (cost, k, abs(y - usual_y), Placed(y, size, lines, "least_overlap"))
            if clear_best is not None:
                return clear_best[4]
    if least is not None:
        return least[3]
    if taken:                                  # better over another text than not shown
        return place_hook(hook, faces, bottom, (), lower)
    return Placed(cards.HOOK_CENTER_Y, None, None, "least_overlap" if found else "usual")


def place_on_top(hook: dict, faces: Sequence[Sequence[Box]], bottom: float = TEXT_BOTTOM, taken: Sequence[Box] = ()) -> Placed:
    """For a speech clip: on top, there smaller if need be; only when no size is clear on top, a clear place in the lower half;
    else the place on top with the smallest overlap (HS15)."""
    top = place_hook(hook, faces, bottom, taken, lower=False)
    if top.why != "least_overlap":
        return top
    other = place_hook(hook, faces, bottom, taken)
    return top if other.why == "least_overlap" else other


def with_place(hook: dict, spot: Placed) -> dict:
    """The headline overlay with its place, for drawing and for the record."""
    more = {"center_y": spot.center_y, "size": spot.size, "rows": spot.rows}
    return {**{k: v for k, v in hook.items() if k not in more}, **{k: v for k, v in more.items() if v is not None}}
