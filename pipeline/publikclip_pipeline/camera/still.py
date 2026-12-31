"""The still camera of a speech clip (docs/INVARIANTS.md, HS3 to HS5 and HS10).

Within one shot the crop does not move. It changes in one frame, and only
  - at a picture cut of the source,
  - when another person starts to speak and keeps on for SPEAK_MIN_S or more,
  - when the framed face would otherwise leave the middle 80 % of the picture or be cut by its edge (HS10) for longer than a lean,
  - as a rare zoom step on a stressed word or on the punch line.

A zoom step holds until the next change of the crop, or until a stressed word at least ZOOM_GAP_S later,
where it steps back: so no two steps, in or out, are closer than ZOOM_GAP_S.

All distances are measured on the finished clip: pauses that tightening cuts out (`keep_ranges`) do not count.
Pure functions of their input, no randomness (HS8).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np

from . import layouts, marks as marks_mod
from .tiles import Window

SPEAK_MIN_S = 1.0
SPEECH_GAP_S = 0.32       # a break between two words this short does not end the speech
CENTRAL = (0.25, 0.75)    # another speaker whose face is here already needs no new crop
CHANGE_GAP_S = 2.5        # between two changes that are not picture cuts
ZOOM_GAP_S = 8.0
ZOOM = 1.13               # with the crop rounded to even pixels this stays under the allowed 1.14
ZOOM_HOLD_MIN_S = 1.5
ZOOM_AFTER_CUT_S = 1.0    # a new picture is seen this long before a zoom step
ZOOM_PICK_S = 3.0         # the strongest stressed word of this window takes the step
MIDDLE = (0.10, 0.90)     # the middle 80 % of the picture
PLACE = (0.15, 0.85)      # a new crop is placed with some room to that border
EDGE_MARGIN = 0.03
CUT_FRAMES = 10           # 0.4 s: a face may be cut by the edge of the picture this long, not longer (HS10)
HIDDEN_ROOM = 0.25        # of its width, to both sides of a head that is followed and not seen: its place is an estimate
TURNED = 0.90             # a face box this much narrower than usual for this person is a head turned to the side
TURN_MIN_S = 0.4          # a speaker turn this short needs no framing of its own, nor one for both
VOICE_FRAMES = 13         # so long a face must talk alone before its voice is known
VOICE_SHARE = 0.6         # and so much of that must be one voice
MEND_STEP = 5             # frames between two moments at which `mend` may put a cut
MEND_PLACES = 80          # crops it tries, from the left to the right end of the source
EARLY_S = 1.5             # a cut for a moving face comes at most this long before the face would leave the old crop (HS4)
DRAWN = -3.0              # pixels: a crop is looked for that holds the face with this room, for it is drawn in even pixels
MEND_CHANGE = 8.0         # one more cut must save this many frames with a cut face
LEAN_FRAMES = 63          # a face that is back in the crop within CHANGE_GAP_S only leaned aside: the camera stays (HS10)
OPENING_S = 2.5           # who a shot opens on is judged on this much of it
SMALL_FACE = 0.25         # of the area of the largest face in the shot
FROZEN = 0.0004           # of the source width: a face that moves less than this is a picture on the wall
SAME_CROP = 0.05          # share of the crop width under which a "new" crop would only be a jolt
DARK_LUMA = 20            # pixel brightness below which a pixel counts as black
DARK_HOLD_SHARE = 0.60    # share of black pixels above which a crop hold is mostly black
DARK_TARGET_MAX = 0.50    # a replacement crop must keep black pixels below this share
DARK_DROP_MIN = 0.25      # a replacement crop must lower the black share by at least this much
DARK_MIN_S = 0.5          # only replace mostly-black holds lasting at least this long on the finished clip
SHORT_HOLD_MIN_S = 1.0    # a crop hold lasting under 1 s must not start unless keeping a neighbour cuts a face


@dataclass
class Person:
    """One face inside one shot, in source pixels per clip frame (NaN where it is not seen)."""

    tracks: list[int]
    cx: np.ndarray
    cy: np.ndarray
    x1: np.ndarray
    x2: np.ndarray
    y1: np.ndarray
    y2: np.ndarray
    score: np.ndarray
    speech: list[tuple[int, int]] = field(default_factory=list)
    window: Window | None = None        # the tile of a video call they are in: all places are then in its size
    room: np.ndarray | None = None      # what x1 and x2 were widened by: a head in profile, or one whose place is an estimate
    smaller: bool = False               # the crop was made smaller to leave a mark outside (HS19)


@dataclass
class Hold:
    start: int
    end: int
    crop: tuple[float, float]     # x, y of the unzoomed crop
    person: Person | None
    why: str                      # 'picture' | 'speaker' | 'leave' | 'start'
    locked: bool = False          # a crop that was chosen for a whole group
    whole: bool = False           # the whole width of the source is shown, there is no crop
    quick: bool = False           # a turn that HS4 gives no cut lies in it: one still framing, no zoom step (HS10)
    frame_window: Window | None = None
    use_frame_window: bool = False

    @property
    def window(self) -> Window | None:
        if self.use_frame_window:
            return self.frame_window
        return self.person.window if self.person is not None else None


@dataclass
class ZoomStep:
    start: int
    end: int
    trigger: str                  # 'stress' | 'punch_line'


def _limits(p: Person, src_w: float, src_h: float) -> tuple[float, float]:
    """How far a crop may reach for this person: to the end of the source, or of their tile."""
    return p.window.limits if p.window is not None else (src_w, src_h)


def _track_arrays(track, n: int, src_w: int, src_h: int) -> dict[str, np.ndarray]:
    size = min(len(track.centres), len(track.centres_y), len(track.scores), max(0, n - track.start))
    out = {k: np.full(n, np.nan) for k in ("cx", "cy", "x1", "x2", "y1", "y2", "score")}
    if size <= 0:
        return out
    at = slice(track.start, track.start + size)
    cx = np.asarray(track.centres[:size], dtype=float) * src_w
    cy = np.asarray(track.centres_y[:size], dtype=float) * src_h
    area = np.asarray(track.areas[:size], dtype=float) if len(track.areas) >= size else np.zeros(size)
    if min(len(track.x1s), len(track.x2s)) >= size:
        x1 = np.asarray(track.x1s[:size], dtype=float) * src_w
        x2 = np.asarray(track.x2s[:size], dtype=float) * src_w
    else:
        half = np.sqrt(np.maximum(area, 0.0) * src_w * src_h) / 2.0
        x1, x2 = cx - half, cx + half
    height = np.maximum(area, 0.0) * src_w * src_h / np.maximum(x2 - x1, 1.0)
    out["cx"][at], out["cy"][at], out["x1"][at], out["x2"][at] = cx, cy, x1, x2
    out["y1"][at], out["y2"][at] = cy - height / 2.0, cy + height / 2.0
    out["score"][at] = np.asarray(track.scores[:size], dtype=float)
    return out


def _speech_runs(score: np.ndarray, fps: int) -> list[tuple[int, int]]:
    talking = np.flatnonzero(np.nan_to_num(score, nan=-1.0) > 0.0)
    runs: list[list[int]] = []
    gap = int(round(SPEECH_GAP_S * fps))
    for f in talking:
        if runs and f - runs[-1][1] <= gap:
            runs[-1][1] = int(f) + 1
        else:
            runs.append([int(f), int(f) + 1])
    return [(a, b) for a, b in runs]


def people_in_shot(analysis, s0: int, s1: int, n: int, src_w: int, src_h: int, fps: int) -> list[Person]:
    """The faces of one shot. A face that is lost and found again near the same place is the same person."""
    people: list[Person] = []
    order = sorted(range(len(analysis.tracks)), key=lambda t: (analysis.tracks[t].start, t))
    for ti in order:
        arr = _track_arrays(analysis.tracks[ti], n, src_w, src_h)
        for a in arr.values():
            a[:s0] = np.nan
            a[s1:] = np.nan
        seen = np.flatnonzero(~np.isnan(arr["cx"]))
        if not len(seen):
            continue
        width = float(np.nanmedian(arr["x2"] - arr["x1"]))
        home = None
        for p in people:
            theirs = np.flatnonzero(~np.isnan(p.cx))
            if len(np.intersect1d(theirs, seen, assume_unique=True)) > 3:
                continue
            before = theirs[theirs < seen[0]]
            near = p.cx[before[-1]] if len(before) else p.cx[theirs[0]]
            if abs(near - arr["cx"][seen[0]]) <= max(width, 0.04 * src_w):
                home = p
                break
        if home is None:
            people.append(Person([ti], **arr))
            continue
        home.tracks.append(ti)
        for k, a in arr.items():
            mine = getattr(home, k)
            fill = np.isnan(mine)
            mine[fill] = a[fill]
    largest = max((_area(p) for p in people), default=0.0)
    people = [p for p in people if not (_area(p) < SMALL_FACE * largest and _frozen(p, src_w))]
    for p in people:
        p.speech = _speech_runs(p.score, fps)
        p.room = _turned_room(p)
        p.x1, p.x2 = p.x1 - p.room, p.x2 + p.room
    for ti, track in getattr(analysis, "hidden", ()):     # where the head was while no face was seen
        p = next((q for q in people if ti in q.tracks), None)
        if p is None:
            continue
        arr = _track_arrays(track, n, src_w, src_h)
        room = HIDDEN_ROOM * (arr["x2"] - arr["x1"])
        arr["x1"], arr["x2"] = arr["x1"] - room, arr["x2"] + room
        new = np.isnan(p.x1) & ~np.isnan(room)
        new[:s0] = new[s1:] = False
        p.room[new] = room[new]
        for k in ("cx", "cy", "x1", "x2", "y1", "y2"):
            mine, a = getattr(p, k), arr[k]
            fill = np.isnan(mine)
            fill[:s0] = fill[s1:] = False
            mine[fill] = a[fill]
    return people


def _turned_room(p: Person) -> np.ndarray:
    """The detector's box of a head in profile ends at the cheek: the nose is outside. How much width it lacks against the
    usual shape of this face, per frame, for both sides (the box does not tell which way the head looks)."""
    width, height = p.x2 - p.x1, p.y2 - p.y1
    out = np.zeros(len(width))
    ok = np.flatnonzero(~np.isnan(width) & (np.nan_to_num(height) > 0))
    if not len(ok):
        return out
    shape = width[ok] / height[ok]
    calm = np.array([np.median(shape[max(0, i - 4) : i + 5]) for i in range(len(shape))])     # not one odd box
    usual = float(np.percentile(calm, 75))
    lacks = np.where(calm < TURNED * usual, usual - calm, 0.0) * height[ok]
    out[ok] = np.minimum(lacks, HIDDEN_ROOM * width[ok])
    return out


def _area(p: Person) -> float:
    return float(np.nanmedian((p.x2 - p.x1) * (p.y2 - p.y1)))


def _frozen(p: Person, src_w: int) -> bool:
    """A poster or a photo behind the speakers, which the face detector reports as a person."""
    return max(float(np.nanstd(p.cx)), float(np.nanstd(p.cy))) < FROZEN * src_w


def _opening_person(people: list[Person], s0: int, s1: int, fps: int) -> Person | None:
    if not people:
        return None
    long_run = int(round(SPEAK_MIN_S * fps))
    first = [(max(a, s0), i) for i, p in enumerate(people) for a, b in p.speech
             if b - max(a, s0) >= long_run and a - s0 <= long_run]
    if first:
        return people[min(first)[1]]
    largest = max(_area(p) for p in people)
    near = [i for i, p in enumerate(people) if _area(p) >= SMALL_FACE * largest]   # nobody speaks: not a face far behind
    end = min(s1, s0 + int(round(OPENING_S * fps)))

    def weight(i: int) -> tuple[float, float, int]:
        p = people[i]
        talk = float(np.nansum(np.nan_to_num(p.score[s0:end], nan=-1.0) > 0.0))
        size = np.nansum((p.x2[s0:s1] - p.x1[s0:s1]) * (p.y2[s0:s1] - p.y1[s0:s1]))
        return talk, float(size), -i

    return people[max(near, key=weight)]


def _need(c: np.ndarray, e0: np.ndarray, e1: np.ndarray, size: float) -> tuple[np.ndarray, np.ndarray]:
    """Per frame what the crop must hold of one axis: the whole face, and its centre in the middle 80 %. A face that is
    larger than the crop counts with its centre only."""
    big = e1 - e0 > (1 - 2 * 0.01) * size
    room = MIDDLE[0] * size
    return np.where(big, c - room, np.fmin(e0, c - room)), np.where(big, c + room, np.fmax(e1, c + room))


def _lasting(top: np.ndarray) -> np.ndarray:
    """`top` without the peaks that are over within CUT_FRAMES frames."""
    k = CUT_FRAMES + 1
    if len(top) < k:
        return np.full(len(top), float(top.min())) if len(top) else top
    windows = np.lib.stride_tricks.sliding_window_view
    lows = windows(top, k).min(axis=1)
    padded = np.concatenate([np.full(k - 1, -np.inf), lows, np.full(k - 1, -np.inf)])
    return windows(padded, k).max(axis=1)


def _known(path: np.ndarray) -> np.ndarray | None:
    """`path` with straight lines over the frames where the face is not known; None without any."""
    ok = np.flatnonzero(~np.isnan(path))
    return np.interp(np.arange(len(path)), ok, path[ok]) if len(ok) else None


def _needs(c: np.ndarray, e0: np.ndarray, e1: np.ndarray, size: float, *, lasting: bool) -> tuple[np.ndarray, np.ndarray] | None:
    known = _known(c), _known(e0), _known(e1)
    if any(k is None for k in known):
        return None
    lo, hi = _need(*known, size)
    return (-_lasting(-lo), _lasting(hi)) if lasting else (lo, hi)


def _holding(at: float, c: np.ndarray, e0: np.ndarray, e1: np.ndarray, size: float, limit: float) -> float | None:
    """`at`, moved as little as needed so that one crop holds the whole face in all these frames, or None."""
    for lasting in (False, True):
        need = _needs(c, e0, e1, size, lasting=lasting)
        if need is None:
            return at
        lo, hi = float(need[0].min()), float(need[1].max())
        lo, hi = max(0.0, lo), min(limit, hi)            # nobody can show more than the source has
        for margin in (EDGE_MARGIN * size, 0.01 * size, min(2.0, max(0.0, (size - hi + lo) / 2))):
            if hi - lo + 2 * margin <= size + 1e-6:
                return min(max(0.0, min(max(at, hi + margin - size), lo - margin)), max(0.0, limit - size))
    return None


def _place_axis(centre: np.ndarray, lo: np.ndarray, hi: np.ndarray, size: float, limit: float) -> float | None:
    """Where one crop of `size` must start to keep a face in the picture for all these frames."""
    ok = ~np.isnan(centre)
    if not ok.any():
        return None
    c = centre[ok]
    at = float(np.median(c)) - size / 2.0
    low, high = float(np.percentile(c, 98)) - PLACE[1] * size, float(np.percentile(c, 2)) - PLACE[0] * size
    if low <= high:
        at = min(max(at, low), high)
    at = min(max(0.0, at), max(0.0, limit - size))
    held = _holding(at, centre, lo, hi, size, limit)
    return at if held is None else held


def _fits(centre: np.ndarray, lo: np.ndarray, hi: np.ndarray, size: float, limit: float) -> int:
    """How many of these frames one crop can hold with the whole face in it."""
    need = _needs(centre, lo, hi, size, lasting=True)
    if need is None:
        return len(centre)
    low, high = np.minimum.accumulate(np.maximum(need[0], 0.0)), np.maximum.accumulate(np.minimum(need[1], limit))
    wide = np.flatnonzero(high - low > size - 4.0)       # the crop is rounded to even pixels later
    return int(wide[0]) if len(wide) else len(centre)


def _hold_axis(at: float, centre: np.ndarray, lo: np.ndarray, hi: np.ndarray, size: float, limit: float) -> float:
    """`at`, moved so that a fast walker stays in this crop for all these frames, in which it may not change: the whole
    face in the picture and its centre in the middle of it, else its centre there, else the whole face, else its centre."""
    ok = ~np.isnan(centre)
    if not ok.any():
        return at
    held = _holding(at, centre, lo, hi, size, limit)
    if held is not None:
        return held
    c, e0, e1 = centre[ok], lo[ok], hi[ok]
    if np.all((c >= at + MIDDLE[0] * size) & (c <= at + MIDDLE[1] * size)):
        return at
    for low, high in (
        (float(c.max()) - MIDDLE[1] * size, float(c.min()) - MIDDLE[0] * size),
        (float(e1.max()) - size, float(e0.min())),
        (float(c.max()) - size, float(c.min())),
    ):
        if low <= high:
            inset = min(2.0, (high - low) / 2.0)     # the crop is rounded to even pixels later
            return min(max(0.0, min(max(at, low + inset), high - inset)), max(0.0, limit - size))
    return at


def _one_crop(at: float, c: np.ndarray, e0: np.ndarray, e1: np.ndarray, size: float, limit: float) -> float | None:
    """`at`, moved as little as needed so that one crop holds the whole face in every one of these frames, with its middle in
    15 to 85 % of the width (HS4, a slow walk); None when there is none."""
    known = _known(c), _known(e0), _known(e1)
    if any(k is None for k in known):
        return None
    c, e0, e1 = known
    low = max(float(np.minimum(e1, limit).max()) - size, float(c.max()) - PLACE[1] * size)
    high = min(float(np.maximum(e0, 0.0).min()), float(c.min()) - PLACE[0] * size)
    end = max(0.0, limit - size)
    if low > high or low > end or high < 0.0:
        return None
    if not low <= at <= high:
        margin = min(EDGE_MARGIN * size, (high - low) / 2)
        at = min(max(at, low + margin), high - margin)
    return min(max(0.0, at), end)


def _place(p: Person | None, a: int, b: int, w: float, h: float, src_w: int, src_h: int, free: int) -> tuple[float, float] | None:
    """Where the crop goes for this person from frame a on. Before frame `free` it may not change again."""
    if p is None or b <= a:
        return None
    src_w, src_h = _limits(p, src_w, src_h)
    s = slice(a, b)
    whole = _place_axis(p.cx[s], p.x1[s], p.x2[s], w, src_w)
    whole = None if whole is None else _one_crop(whole, p.cx[s], p.x1[s], p.x2[s], w, src_w)
    n = max(1, min(_fits(p.cx[s], p.x1[s], p.x2[s], w, src_w), _fits(p.cy[s], p.y1[s], p.y2[s], h, src_h)))
    s = slice(a, a + n)
    x = _place_axis(p.cx[s], p.x1[s], p.x2[s], w, src_w)
    y = _place_axis(p.cy[s], p.y1[s], p.y2[s], h, src_h)
    if x is None or y is None:
        return None
    s = slice(a, max(a + 1, min(b, free)))
    return whole if whole is not None else _hold_axis(x, p.cx[s], p.x1[s], p.x2[s], w, src_w), _hold_axis(y, p.cy[s], p.y1[s], p.y2[s], h, src_h)


def face_cut(p: Person, crop: tuple[float, float, float, float], a: int, b: int, src_w: int, src_h: int,
             *, with_room: bool = True, slack: float = 2.0) -> np.ndarray:
    """Per frame of a..b: is a part of the face outside the crop although the source shows it?"""
    x, y, w, h = crop
    src_w, src_h = _limits(p, src_w, src_h)
    room = np.zeros(b - a) if with_room or p.room is None else p.room[a:b]
    out = np.zeros(b - a, dtype=bool)
    for e0, e1, at, size, limit in ((p.x1[a:b] + room, p.x2[a:b] - room, x, w, src_w), (p.y1[a:b], p.y2[a:b], y, h, src_h)):
        lo, hi = np.maximum(e0, 0.0), np.minimum(e1, float(limit))
        with np.errstate(invalid="ignore"):
            # a crop at the end of the source cuts nothing there
            out |= (((lo < at - slack) & (at > 0.01)) | ((hi > at + size + slack) & (at + size < limit - 0.01))) & (e1 - e0 <= 0.98 * size)
    return out


def _outside(p: Person, crop: tuple[float, float], w: float, h: float,
             room: tuple[float, float] = MIDDLE, *, slack: float = 0.0) -> np.ndarray:
    """Per frame: 1 the face centre is outside the middle of the picture (beyond `slack` pixels), 0 inside, NaN not seen."""
    u, v = (p.cx - crop[0]) / w, (p.cy - crop[1]) / h
    sx, sy = slack / w, slack / h
    out = ((u < room[0] - sx) | (u > room[1] + sx) | (v < room[0] - sy) | (v > room[1] + sy)).astype(float)
    out[np.isnan(p.cx)] = np.nan
    return out


def _leave_gone(
    p: Person, crop: tuple[float, float], a: int, b: int, w: float, h: float, src_w: int, src_h: int,
    *, with_room: bool = True,
) -> np.ndarray:
    """Per frame of a..b: is the face outside the middle 80 % (beyond 1 px) or cut by the crop edge?"""
    out = _outside(p, crop, w, h, slack=1.0)[a:b] == 1.0
    return out | face_cut(p, (*crop, w, h), a, b, src_w, src_h, with_room=with_room)


def _leave_stretch_end(holds: Sequence[Hold], index: int) -> int:
    """End of the stretch of consecutive 'leave' holds following `holds[index]` for the same person."""
    hold = holds[index]
    end = holds[index + 1].end
    for nxt in holds[index + 2 :]:
        if nxt.why == "leave" and nxt.person is hold.person:
            end = nxt.end
        else:
            break
    return end


def _has_leave_reason(
    p: Person, crop: tuple[float, float], start: int, cut_frame: int, end: int,
    kept: np.ndarray, tout: np.ndarray, w: float, h: float, src_w: int, src_h: int,
) -> bool:
    """True when cutting away from `crop` at `cut_frame` has a real HS4 reason: on the kept frames of `start..end`,
    the face is outside its allowed area in `crop` for longer than CUT_FRAMES, in a run that reaches `cut_frame`
    or later and begins at most EARLY_S after `cut_frame`."""
    frames = np.flatnonzero(kept[start:end]) + start
    if not len(frames):
        return False
    for with_room in (False, True):
        gone = _leave_gone(p, crop, start, end, w, h, src_w, src_h, with_room=with_room)[frames - start]
        runs = [(s, e) for s, e in _runs(gone) if e - s > CUT_FRAMES]
        if runs:
            for s, e in runs:
                if frames[e - 1] >= cut_frame:
                    return float(tout[frames[s]] - tout[cut_frame]) <= EARLY_S + 1e-6
            return False
    return False


def _keeps_leave_reason(
    holds: Sequence[Hold], index: int, crop: tuple[float, float],
    kept: np.ndarray | None, tout: np.ndarray | None, w: float, h: float, src_w: int, src_h: int,
) -> bool:
    """True when moving `holds[index].crop` to `crop` does not take away the HS4 reason of a following 'leave' cut."""
    if kept is None or tout is None or index + 1 >= len(holds):
        return True
    hold, nxt = holds[index], holds[index + 1]
    if nxt.why != "leave" or hold.person is None or nxt.person is not hold.person:
        return True
    return _has_leave_reason(
        hold.person, crop, hold.start, nxt.start, _leave_stretch_end(holds, index),
        kept, tout, w, h, src_w, src_h,
    )


def _drawn_box(crop: tuple[float, float], w: float, h: float, src_w: int, src_h: int) -> tuple[float, float, float, float]:
    """The even-pixel (x, y, w, h) that renderer.crop_boxes draws for `crop`."""
    wi = max(2, min(int(w) - int(w) % 2, src_w))
    hi = max(2, min(int(h) - int(h) % 2, src_h))
    xi = max(0, min(int(round(crop[0])), src_w - wi))
    yi = max(0, min(int(round(crop[1])), src_h - hi))
    if crop[0] > 0 and crop[0] + w >= src_w - 0.5:
        xi = src_w - wi
    return float(xi - xi % 2), float(yi - yi % 2), float(wi), float(hi)


def _next_leave_at(
    p: Person, crop: tuple[float, float], start: int, a: int, b: int, kept: np.ndarray,
    tout: np.ndarray, w: float, h: float, src_w: int, src_h: int,
) -> tuple[int | None, bool]:
    """First frame in `a..b` where a 'leave' cut away from `crop` is allowed by HS4 (the face stays outside the
    middle 80 % or cut by the edge for longer than CUT_FRAMES on kept frames of `start..b`), and whether the run
    cuts the face."""
    frames = np.flatnonzero(kept[start:b]) + start
    if not len(frames):
        return None, False
    drawn = _drawn_box(crop, w, h, src_w, src_h) if p.window is None else (*crop, w, h)
    for with_room in (False, True):
        gone = _leave_gone(p, crop, start, b, w, h, src_w, src_h, with_room=with_room)[frames - start]
        runs = [(s, e) for s, e in _runs(gone) if e - s > CUT_FRAMES]
        if runs:
            for s, e in runs:
                if frames[e - 1] >= a:
                    g = max(a, int(frames[s]))
                    # If the even-rounded drawn box already cuts the face just before `frames[s]` (within EARLY_S),
                    # cut when the drawn edge cut starts so the drawn box is never cut for > CUT_FRAMES.
                    dcut = face_cut(p, drawn, start, b, src_w, src_h, with_room=with_room)[frames - start]
                    for ds, de in _runs(dcut):
                        if de - ds > CUT_FRAMES and frames[de - 1] >= a and frames[ds] < g:
                            cand = max(a, int(frames[ds]))
                            if float(tout[frames[s]] - tout[cand]) <= EARLY_S - 1e-6:
                                g = cand
                                break
                    cut = bool(face_cut(p, (*crop, w, h), int(frames[s]), int(frames[e - 1]) + 1,
                                        src_w, src_h, with_room=with_room).any()
                               or face_cut(p, drawn, g, int(frames[e - 1]) + 1, src_w, src_h, with_room=with_room).any())
                    return g, cut
            return None, False
    return None, False


def _seat(p: Person, windows: Sequence[Window | None]) -> bool:
    """Puts a person into the tile that holds their face, and all their places into its size. False without such a tile."""
    x, y = float(np.nanmedian(p.cx)), float(np.nanmedian(p.cy))
    for win in windows:
        if win is None or not (0 <= (x - win.x) * win.scale <= win.limits[0] and 0 <= (y - win.y) * win.scale <= win.limits[1]):
            continue
        _into(p, win)
        return True
    return False


def _into(p: Person, win: Window) -> None:
    """All places of a person in the size of this window."""
    old = p.window or Window(0.0, 0.0, 1.0, (0.0, 0.0))
    for keys, start, new in ((("cx", "x1", "x2"), old.x, win.x), (("cy", "y1", "y2"), old.y, win.y)):
        for k in keys:
            setattr(p, k, (getattr(p, k) / old.scale + start - new) * win.scale)
    if p.room is not None:
        p.room = p.room / old.scale * win.scale
    p.window = win


def _clear_of_marks(p: Person, marks: Sequence[Sequence[float]], w: float, h: float, src_w: int, src_h: int) -> None:
    """Puts a person into the part of the source, or of their tile, in which no crop shows a mark (HS19), if there is one."""
    old = p.window or Window(0.0, 0.0, 1.0, (0.0, 0.0))
    room = np.zeros(len(p.x1)) if p.room is None else p.room
    win = marks_mod.window(
        (p.x1 + room) / old.scale + old.x, p.y1 / old.scale + old.y, (p.x2 - room) / old.scale + old.x, p.y2 / old.scale + old.y,
        marks, w, h, src_w, src_h, p.window)
    if win is not None:
        p.smaller = win.scale > old.scale
        _into(p, win)


def _marks_in(win: Window | None, marks: Sequence[Sequence[float]]) -> list[list[float]]:
    """The marks in the size of this window."""
    if win is None:
        return [list(m) for m in marks]
    return [[(m[0] - win.x) * win.scale, (m[1] - win.y) * win.scale, (m[2] - win.x) * win.scale, (m[3] - win.y) * win.scale] for m in marks]


def step_beside_marks(holds: list[Hold], faces: dict[int, list[Person]], marks: Sequence[Sequence[float]], w: float, h: float,
                      src_w: int, src_h: int, *, kept: np.ndarray | None = None, tout: np.ndarray | None = None) -> None:
    """A crop that cuts a mark is moved, inside the source or the tile, until the mark is outside, or else whole, as far as
    every face that must be in it stays as well in the picture as before (HS19). Changes the holds."""
    for i, hold in enumerate(holds):
        here = _marks_in(hold.window, marks)
        if hold.whole or not marks_mod.cuts((*hold.crop, w, h), here):
            continue
        limits = hold.window.limits if hold.window is not None else (src_w, src_h)
        a, b = hold.start, hold.end
        people = faces[max(s for s in faces if s <= a)] if hold.locked else [hold.person] if hold.person is not None else []

        def worse(crop: tuple[float, float]) -> list[float]:
            out = []
            for p in people:
                out.append(float(face_cut(p, (*crop, w, h), a, b, src_w, src_h).sum()))
                out.append(float(np.nansum(_outside(p, crop, w, h)[a:b])))
            return out

        now = worse(hold.crop)
        moved = marks_mod.beside(
            hold.crop, w, h, here, *limits,
            lambda c: all(n <= o for n, o in zip(worse(c), now))
            and _keeps_leave_reason(holds, i, c, kept, tout, w, h, src_w, src_h),
        )
        if moved is not None:
            hold.crop = moved


def _same_window(hold: Hold, person: Person | None) -> bool:
    return not hold.whole and (person is None or hold.window == person.window)


def plan_holds(
    analysis, winners: Sequence[int | None], shots: list[tuple[int, int]], locked: dict[int, tuple[float, float]],
    fallback: dict[int, tuple[float, float]], tout: np.ndarray, w: float, h: float, src_w: int, src_h: int, fps: int,
    *, prior_change_s: float = float("inf"), switch_people: bool = True, windows: dict[int, list[Window | None]] | None = None,
    marks: Sequence[Sequence[float]] = (), kept: np.ndarray | None = None,
) -> tuple[list[Hold], dict[int, list[Person]]]:
    """The still crops of the clip, in order. `locked`: shot start -> centre of a group that fits in one crop.
    `fallback`: shot start -> centre to show when the shot has no face. `windows`: shot start -> the tiles of a video call;
    whoever is framed is framed inside their tile, and without one the whole width is shown. `marks`: what is burned into the
    source and may not be cut."""
    n = len(tout)
    kept_mask = np.ones(n, dtype=bool) if kept is None else kept
    last_change = -float(prior_change_s)   # output time of the last change that was not a picture cut
    holds: list[Hold] = []
    faces: dict[int, list[Person]] = {}

    def at_centre(cx: float, cy: float) -> tuple[float, float]:
        return min(max(0.0, cx - w / 2), max(0.0, src_w - w)), min(max(0.0, cy - h / 2), max(0.0, src_h - h))

    def free_from(f: int, changed: float) -> int:
        """The first frame after f at which the crop may change again without a picture cut."""
        f += 1
        while f < n and tout[f] - changed < CHANGE_GAP_S - 1e-6:
            f += 1
        return f

    def add(start: int, end: int, crop, person, why: str) -> None:
        if why not in ("picture", "start") and holds[-1].crop == crop and _same_window(holds[-1], person):   # nothing changes on screen
            holds[-1].end = end
            return
        holds.append(Hold(start, end, crop, person, why))

    for s0, s1 in shots:
        people = people_in_shot(analysis, s0, s1, n, src_w, src_h, fps)
        opening = "picture" if s0 else "start"
        if windows and s0 in windows:
            size = [_area(p) for p in people]
            seated = [_seat(p, windows[s0]) for p in people]
            matter = [ok or (a < SMALL_FACE * max(size) and not any(e - b >= SPEAK_MIN_S * fps for b, e in p.speech))
                      for p, a, ok in zip(people, size, seated)]
            people = [p for p, ok in zip(people, seated) if ok]
            if not people or not all(matter):
                faces[s0] = []
                holds.append(Hold(s0, s1, (0.0, 0.0), None, opening, whole=True))
                continue
        faces[s0] = people
        if marks and s0 not in locked:
            for p in people:
                _clear_of_marks(p, marks, w, h, src_w, src_h)
        if s0 in locked:
            add(s0, s1, at_centre(*locked[s0]), people[0] if people else None, opening)
            holds[-1].locked = True
            continue
        who_of = {t: p for p in people for t in p.tracks}
        person = _opening_person(people, s0, s1, fps)
        t, why = s0, opening
        while t < s1:
            # the next person who starts to speak, keeps on, and is far enough from the last change
            nxt, u = None, s1
            if switch_people:
                changed = float(tout[t]) if why in ("speaker", "leave") else last_change
                for f in range(t + 1, s1):
                    q = who_of.get(winners[f]) if winners[f] is not None else None
                    if q is None or q is person or tout[f] - changed < CHANGE_GAP_S - 1e-6:
                        continue
                    if any(a <= f and tout[min(b, n - 1)] - tout[f] >= SPEAK_MIN_S - 1e-6 for a, b in q.speech if f < b):
                        nxt, u = q, f
                        break
            free = free_from(t, float(tout[t]) if why in ("speaker", "leave") else last_change)
            crop = holds[-1].crop if why == "stay" else _place(person, t, u, w, h, src_w, src_h, free)
            if crop is None and person is not None and person.window is not None:
                crop = _place(person, s0, s1, w, h, src_w, src_h, s0)
            if crop is None:
                crop = holds[-1].crop if holds and why != "picture" else at_centre(*fallback.get(s0, (src_w / 2, src_h / 2)))
            elif holds and why == "picture" and _same_window(holds[-1], person):
                old = holds[-1].crop
                near = abs(old[0] - crop[0]) < SAME_CROP * w and abs(old[1] - crop[1]) < SAME_CROP * h
                if near and person is not None and _next_leave_at(
                        person, old, t, t, u, kept_mask, tout, w, h, src_w, src_h)[0] is None:
                    crop = old
            if why in ("speaker", "leave") and holds and (holds[-1].crop != crop or not _same_window(holds[-1], person)):
                last_change = float(tout[t])
            add(t, u, crop, person, why)
            # does the face walk out of this crop before that?
            g, is_cut = None, False
            if person is not None:
                a = min(u, free_from(t, last_change))
                if a < u:
                    g, is_cut = _next_leave_at(person, crop, t, a, u, kept_mask, tout, w, h, src_w, src_h)
            if g is not None:
                moved = _place(person, g, u, w, h, src_w, src_h, free_from(g, float(tout[g])))
                worth = moved is not None and max(abs(moved[0] - crop[0]) / w, abs(moved[1] - crop[1]) / h) >= (
                    0.02 if is_cut else SAME_CROP)
                if worth and (nxt is None or tout[u] - tout[g] >= 1.5):
                    holds[-1].end = g
                    t, why = g, "leave"
                    continue
            if nxt is None:
                break
            if _same_window(holds[-1], nxt) and _well_inside(nxt, holds[-1].crop, u, s1, w, h):
                # they are in the picture already: no need to touch the camera
                person, t, why = nxt, u, "stay"
                continue
            person, t, why = nxt, u, "speaker"
    return holds, faces


def followed(holds: Sequence[Hold]) -> dict[int, list[int]]:
    """The face box, in source pixels, of the person whom the camera frames, for every frame in which it is known."""
    out: dict[int, list[int]] = {}
    for hold in holds:
        p = hold.person
        if p is None:
            continue
        for f in range(hold.start, min(hold.end, len(p.cx))):
            room = 0.0 if p.room is None or np.isnan(p.room[f]) else float(p.room[f])
            box = (p.x1[f] + room, p.y1[f], p.x2[f] - room, p.y2[f])
            if any(np.isnan(v) for v in box):
                continue
            if p.window is not None:             # planned in the size of a window
                x, y, w, h = p.window.out((box[0], box[1], box[2] - box[0], box[3] - box[1]))
                box = (x, y, x + w, y + h)
            out[f] = [int(round(float(v))) for v in box]
    return out


def _hold_box(p: Person, crop: tuple[float, float], w: float, h: float, src_w: int, src_h: int) -> tuple[float, float, float, float]:
    """The crop box as it will be drawn (even pixels for full-frame crops, unchanged inside a video-call window)."""
    return (*crop, w, h) if p.window is not None else _drawn_box(crop, w, h, src_w, src_h)


def _leaving_runs(gone: np.ndarray) -> list[tuple[int, int, bool]]:
    """Every > CUT_FRAMES run of `gone` as (start, end, leaves). A run is a short lean (leaves=False) only when the face
    returns inside the crop within LEAN_FRAMES and stays back; repeated sway crests walking out of the crop belong to one
    movement lasting >= LEAN_FRAMES."""
    size = len(gone)
    long_runs = [(s, e) for s, e in _runs(gone) if e - s > CUT_FRAMES]
    out: list[tuple[int, int, bool]] = []
    i = 0
    while i < len(long_runs):
        j = i
        while j + 1 < len(long_runs) and long_runs[j + 1][0] - long_runs[j][1] < 2 * LEAN_FRAMES:
            j += 1
        leaves = long_runs[j][1] == size or long_runs[j][1] - long_runs[i][0] >= LEAN_FRAMES
        for k in range(i, j + 1):
            out.append((*long_runs[k], leaves))
        i = j + 1
    return out


def _cut_runs(holds: Sequence[Hold], kept: np.ndarray, w: float, h: float, src_w: int, src_h: int) -> tuple[int, int]:
    """The longest runs of finished frames with a cut face on the drawn picture: more than CUT_FRAMES of them, and the same
    with the room that an estimated place gets."""
    out = []
    for with_room in (False, True):
        longest = run = 0
        for x in holds:
            box = _hold_box(x.person, x.crop, w, h, src_w, src_h) if x.person else None
            cut = face_cut(x.person, box, x.start, x.end, src_w, src_h, with_room=with_room) if x.person else None
            for f in range(x.start, x.end):
                if kept[f]:
                    run = run + 1 if cut is not None and cut[f - x.start] else 0
                    longest = max(longest, run)
        out.append(max(0, longest - CUT_FRAMES))
    return out[0], out[1]


def _runs(flags: np.ndarray) -> list[tuple[int, int]]:
    """(start, end) of the stretches of True."""
    edge = np.flatnonzero(np.diff(np.concatenate([[0], flags.astype(np.int8), [0]])))
    return list(zip(edge[::2].tolist(), edge[1::2].tolist()))


def _exact_places(p: Person, frames: np.ndarray, w: float, src_w: int, shares: Sequence[float]) -> list[float]:
    """The crops whose edge lies exactly at an edge of the face, for these shares of the frames: between the places of an even
    grid the only crop that holds a face can be missed (HS10)."""
    limit = _limits(p, src_w, 0)[0]
    x1, x2 = p.x1[frames], p.x2[frames]
    if p.room is not None:
        x1, x2 = np.concatenate([x1, x1 + p.room[frames]]), np.concatenate([x2, x2 - p.room[frames]])
    x1, x2 = x1[~np.isnan(x1)], x2[~np.isnan(x2)]
    end = max(0.0, limit - w)
    out = {0.0, end}
    for edge, sign in ((np.maximum(x1, 0.0), 0.0), (np.minimum(x2, limit), w)):
        if len(edge):
            out |= {min(end, max(0.0, float(v) - sign)) for v in np.percentile(edge, shares)}
    return sorted(out)


def _starts_to_leave(p: Person, crop: tuple[float, float, float, float], frames: np.ndarray, tout: np.ndarray, src_w: int, src_h: int) -> np.ndarray:
    """For each of these frames (and one more): may a cut away from this crop come here, at most EARLY_S before the face leaves
    its allowed area for longer than CUT_FRAMES (HS4)?"""
    a, b = int(frames[0]), int(frames[-1]) + 1
    out = np.zeros(len(frames) + 1, dtype=bool)
    times = tout[frames]
    for with_room in (False, True):           # an estimated place counts only where the seen one never leaves
        gone = _leave_gone(p, crop[:2], a, b, crop[2], crop[3], src_w, src_h, with_room=with_room)[frames - a]
        for s, e in _runs(gone):
            if e - s > CUT_FRAMES:
                out[int(np.searchsorted(times, times[s] - EARLY_S - 1e-6)) : e] = True
        if out.any():
            break
    return out


def _best_cuts(p: Person, y: float, frames: np.ndarray, tout: np.ndarray, first_free: float, last_free: float, w: float,
               h: float, src_w: int, src_h: int) -> list[tuple[int, float]]:
    """(first frame, x) of the crops that show this face over these frames of one shot: of all plans whose cuts are at least
    CHANGE_GAP_S apart and lie between the times `first_free` and `last_free`, the one with the shortest longest run of a cut
    face, and of those the one with the fewest cut frames. A crop is left only when the face stays out of it: not for a lean."""
    a, b = int(frames[0]), int(frames[-1]) + 1
    src_w, src_h = _limits(p, src_w, src_h)
    end = max(0.0, src_w - w)
    exact = [min(end, max(0.0, x + d)) for x in _exact_places(p, frames, w, src_w, range(0, 101, 10)) for d in (-DRAWN, 0.0, DRAWN)]
    places = np.union1d(np.linspace(0.0, end, MEND_PLACES), exact)
    size, count = len(frames), len(places)
    at = np.append(np.arange(0, size, MEND_STEP), size)          # moments, as places in `frames`
    n = len(at) - 1
    cost = np.zeros((count, n + 1))
    since = np.zeros((count, size + 1), dtype=int)               # cut frames in a row that end here
    ahead = np.zeros((count, size + 1), dtype=int)               # and that start here
    leave = np.zeros((count, n + 1), dtype=bool)
    runs: list[list[tuple[int, int]]] = []
    for i, x in enumerate(places):
        crop = (float(x), y, w, h)
        box = _hold_box(p, (float(x), y), w, h, src_w, src_h)
        u = np.nan_to_num((p.cx[a:b] - x) / w, nan=0.5)[frames - a]
        cut = face_cut(p, box, a, b, src_w, src_h, with_room=False)[frames - a]
        roomy = face_cut(p, box, a, b, src_w, src_h)[frames - a]
        bad = cut + 0.3 * roomy + 0.1 * ((u < MIDDLE[0]) | (u > MIDDLE[1])) + 0.005 * np.abs(u - 0.5)
        cost[i] = np.concatenate([[0.0], np.cumsum(bad)])[at]
        runs.append(_runs(cut))
        for s, e in runs[-1]:
            since[i, s + 1 : e + 1] = np.arange(1, e - s + 1)
            ahead[i, s:e] = np.arange(e - s, 0, -1)
        gone = _leave_gone(p, (float(x), y), a, b, w, h, src_w, src_h)[frames - a]
        done = 0
        for s, e, leaves in _leaving_runs(gone):                 # from the end of one long run to the end of the next
            leave[i, (at >= done) & (at < e)] = leaves
            done = e
        if leave[i].any():
            leave[i] &= _starts_to_leave(p, crop, frames, tout, src_w, src_h)[at]
    times = np.append(tout[frames[at[:-1]]], np.inf)
    free = (times >= first_free - 1e-6) & (times <= last_free + 1e-6)
    free[n] = True
    rows = np.arange(count)

    def plan(longest: int) -> list[tuple[int, float]] | None:
        """The cheapest plan without a longer run than this."""
        breaks = np.full((count, size + 1), size + longest + 1)  # where the first run from here on gets too long
        for i in range(count):
            for s, e in reversed(runs[i]):
                if e - s > longest:
                    breaks[i, : s + 1] = s + longest + 1
                    into = np.arange(s + 1, e - longest)         # starting inside this run
                    breaks[i, into] = into + longest + 1
        # per moment: (cut frames before it, cost, how it was reached); the cheapest way and the one with the shortest run
        ways: list[list[tuple[int, float, tuple | None]]] = [[] for _ in range(n + 1)]
        ways[0] = [(0, 0.0, None)]
        for j in range(n):
            here = at[j]
            later = np.arange(j + 1, n + 1)
            later = later[free[later] & (np.ones(len(later), bool) if j == 0 else times[later] - times[j] >= CHANGE_GAP_S - 1e-6)]
            if not len(later):
                continue
            for before, spent, _ in ways[j]:
                stop = breaks[:, here].copy()
                joins = before + ahead[:, here] > longest
                stop[joins] = np.minimum(stop[joins], here + max(0, longest - before) + 1)
                ok = (at[later][None, :] < stop[:, None]) & (leave[:, later] | (later == n)[None, :])
                whole = at[later] - here
                tail = np.minimum(since[:, at[later]], whole[None, :])
                tail = np.where(tail == whole[None, :], tail + before, tail)
                price = np.where(ok, spent + cost[:, later] - cost[rows, j][:, None] + (MEND_CHANGE if j else 0.0), np.inf)
                short = np.where(ok, tail + 1e-6 * price, np.inf)
                for pick in (np.argmin(price, axis=0), np.argmin(short, axis=0)):
                    for m, i in enumerate(later):
                        k = int(pick[m])
                        if not np.isfinite(price[k, m]):
                            continue
                        way = (int(tail[k, m]), float(price[k, m]), (j, before, spent, k))
                        if any(o[0] <= way[0] and o[1] <= way[1] + 1e-9 for o in ways[i]):
                            continue
                        kept = [o for o in ways[i] if not (way[0] <= o[0] and way[1] <= o[1])] + [way]
                        ways[i] = kept if len(kept) <= 3 else [min(kept, key=lambda o: o[:2]), min(kept, key=lambda o: (o[1], o[0]))]
        if not ways[n]:
            return None
        out, i, way = [], n, min(ways[n], key=lambda o: (o[1], o[0]))
        while way[2] is not None:
            j, before, spent, k = way[2]
            out.append((int(frames[at[j]]), float(places[k])))
            i, way = j, next((o for o in ways[j] if o[0] == before and o[1] == spent), (0, 0.0, None))
        return out[::-1]

    low, high, best = CUT_FRAMES, size, None
    while low < high:                                            # the shortest longest run that some plan has
        middle = (low + high) // 2
        got = plan(middle)
        if got is None:
            low = middle + 1
        else:
            high, best = middle, got
    return best if best is not None and high < size else plan(high) or [(int(frames[0]), float(places[count // 2]))]


def _refined(cuts: list[tuple[int, float]], p: Person, y: float, frames: np.ndarray, tout: np.ndarray, first_free: float,
             last_free: float, w: float, h: float, src_w: int, src_h: int) -> list[tuple[int, float]]:
    """`_best_cuts` looks at every MEND_STEP-th frame and at MEND_PLACES places: here its plan is moved by less than that."""
    a, b = int(frames[0]), int(frames[-1]) + 1
    right = max(0.0, _limits(p, src_w, src_h)[0] - w)
    seen: dict[float, tuple[np.ndarray, np.ndarray]] = {}
    may_leave: dict[float, np.ndarray] = {}

    def flags(x: float) -> tuple[np.ndarray, np.ndarray]:
        if x not in seen:
            box = _hold_box(p, (x, y), w, h, src_w, src_h)
            seen[x] = tuple(face_cut(p, box, a, b, src_w, src_h, with_room=room)[frames - a] for room in (False, True))
        return seen[x]

    def in_time(x: float, k: int) -> bool:
        if x not in may_leave:
            may_leave[x] = _starts_to_leave(p, (x, y, w, h), frames, tout, src_w, src_h)
        return bool(may_leave[x][k])

    def worth(at: list[int], xs: list[float]) -> tuple[int, int, int] | None:
        """The longest runs, without and with the room, and all cut frames; None when HS4 does not allow it."""
        times = [float(tout[frames[k]]) for k in at[1:]]
        if any(k <= j for j, k in zip(at, at[1:])) or any(t < first_free - 1e-6 or t > last_free + 1e-6 for t in times) or any(
                t - s < CHANGE_GAP_S - 1e-6 for s, t in zip(times, times[1:])) or not all(in_time(x, k) for x, k in zip(xs, at[1:])):
            return None
        own, room = (np.concatenate([flags(x)[n][j:k] for x, j, k in zip(xs, at, [*at[1:], len(frames)])]) for n in (0, 1))
        longest = [max((e - s for s, e in _runs(f)), default=0) for f in (own, room)]
        return max(CUT_FRAMES, longest[0]), max(CUT_FRAMES, longest[1]), int(own.sum())

    at, xs = [int(np.searchsorted(frames, f)) for f, _ in cuts], [x for _, x in cuts]
    best = worth(at, xs)
    if best is None:
        return cuts
    grid, moves = right / max(1, MEND_PLACES - 1), [d for d in range(-MEND_STEP + 1, MEND_STEP) if d]
    for _ in range(3):
        start = best
        tries = [("all", 0, d) for d in moves] + [("from", i, d) for i in range(1, len(at)) for d in moves] + [
            ("one", i, d) for i in range(1, len(at)) for d in moves] + [("x", i, d) for i in range(len(at)) for d in (-0.75, -0.5, -0.25, 0.25, 0.5, 0.75)] + [
            ("exact", i, min(right, max(0.0, x + d))) for i, (j, k) in enumerate(zip(at, [*at[1:], len(frames)]))
            for x in _exact_places(p, frames[j:k], w, src_w, (0, 1, 2, 5, 10, 90, 95, 98, 99, 100)) for d in (-DRAWN, 0.0, DRAWN)]
        for what, i, d in tries:
            new_at, new_xs = list(at), list(xs)
            if what == "exact":
                new_xs[i] = d
            elif what == "x":
                new_xs[i] = min(right, max(0.0, xs[i] + d * grid))
            else:
                chosen = range(1, len(at)) if what == "all" else range(i, len(at)) if what == "from" else (i,)
                for k in chosen:
                    new_at[k] = min(len(frames) - 1, max(1, at[k] + d))
            got = worth(new_at, new_xs)
            if got is not None and got < best:
                best, at, xs = got, new_at, new_xs
        if best == start:
            break
    return [(int(frames[k]), x) for k, x in zip(at, xs)]


def _stretches(holds: Sequence[Hold], s0: int, s1: int) -> list[list[Hold]]:
    """The holds of one shot, those of the same person in a row together."""
    out: list[list[Hold]] = []
    for x in holds:
        if s0 <= x.start < s1:
            if out and out[-1][-1].person is x.person:
                out[-1].append(x)
            else:
                out.append([x])
    return out


def _leans(holds: Sequence[Hold], kept: np.ndarray, w: float, h: float, src_w: int, src_h: int) -> bool:
    """Is there a cut away from a crop to which the face came back by itself soon after?"""
    end = holds[-1].end
    for x, new in zip(holds, holds[1:]):
        frames = np.flatnonzero(kept[x.start : end]) + x.start
        cut = _leave_gone(x.person, x.crop, x.start, end, w, h, src_w, src_h)[frames - x.start]
        run = next(((s, e, leaves) for s, e, leaves in _leaving_runs(cut) if frames[e - 1] >= new.start), None)
        if run is not None and not run[2]:
            return True
    return False


def mend(holds: list[Hold], faces: dict[int, list[Person]], shots: list[tuple[int, int]], tout: np.ndarray,
         kept: np.ndarray, w: float, h: float, src_w: int, src_h: int, *, prior_change_s: float = float("inf")) -> list[Hold]:
    """Looking from change to change can miss the better plan. Where a face stays cut for more than CUT_FRAMES while one
    person is framed, or the camera follows a short lean, all plans for that time are compared, and a better one is taken (HS10)."""
    for s0, s1 in shots:
        for mine in _stretches(holds, s0, s1):
            person = mine[0].person
            if person is None or any(x.locked or x.whole for x in mine):
                continue
            before = _cut_runs(mine, kept, w, h, src_w, src_h)
            start, end = mine[0].start, mine[-1].end
            frames = np.flatnonzero(kept[start:end]) + start
            leans = len(frames) > 0 and _leans(mine, kept, w, h, src_w, src_h)
            if not len(frames) or (before == (0, 0) and not leans):
                continue
            rest = [x for x in holds if all(x is not m for m in mine)]
            own = [float(tout[x.start]) for x in rest if x.why in ("speaker", "leave") and x.start < start]
            opened = [float(tout[start])] if mine[0].why in ("speaker", "leave") else []
            free = max([-float(prior_change_s), *opened, *own])
            until = min((float(tout[x.start]) for x in rest if x.why in ("speaker", "leave") and x.start >= end), default=float("inf"))
            ways = person, mine[0].crop[1], frames, tout, free + CHANGE_GAP_S, until - CHANGE_GAP_S, w, h, src_w, src_h
            cuts = _refined(_best_cuts(*ways), *ways)
            ends = [f for f, _ in cuts[1:]] + [end]
            new = [Hold(start if i == 0 else f, e, (x, mine[0].crop[1]), person, mine[0].why if i == 0 else "leave")
                   for i, ((f, x), e) in enumerate(zip(cuts, ends))]
            after = _cut_runs(new, kept, w, h, src_w, src_h)
            if after < before or (leans and len(new) < len(mine) and not _leans(new, kept, w, h, src_w, src_h)):
                holds = sorted([*rest, *new], key=lambda x: x.start)
    return holds


def settle(holds: list[Hold], kept: np.ndarray, w: float, h: float, src_w: int, src_h: int,
           *, tout: np.ndarray | None = None) -> None:
    """A crop whose edge lies a few pixels inside a face for longer than CUT_FRAMES, although one at another place holds it as
    well as that or better, goes there (HS10). Changes the holds, never the moments of the cuts."""
    def flags(hold: Hold, crop: tuple[float, float], drawn: bool = False, **how) -> np.ndarray:
        if hold.person is None or hold.whole:
            return np.zeros(int(kept[hold.start : hold.end].sum()), dtype=bool)
        box = _drawn_box(crop, w, h, src_w, src_h) if drawn and hold.person.window is None else (*crop, w, h)
        return face_cut(hold.person, box, hold.start, hold.end, src_w, src_h, **how)[kept[hold.start : hold.end]]

    def longest(f: np.ndarray) -> int:
        return max(CUT_FRAMES, max((e - s for s, e in _runs(f)), default=0))

    for i, hold in enumerate(holds):
        p = hold.person
        frames = np.flatnonzero(kept[hold.start : hold.end]) + hold.start
        if p is None or hold.locked or hold.whole or not len(frames) or longest(flags(hold, hold.crop, slack=DRAWN)) <= CUT_FRAMES:
            continue
        beside = [holds[j] if 0 <= j < len(holds) else None for j in (i - 1, i + 1)]
        # What the drawn picture really cuts comes before the spare room (DRAWN): a crop never cuts a face on one side to
        # have more room on the other.
        ways = ({"with_room": False}, {}, {"with_room": False, "slack": 0.5, "drawn": True}, {"with_room": False, "slack": DRAWN})
        sides = [[np.zeros(0, dtype=bool) if x is None else flags(x, x.crop, **how) for x in beside] for how in ways]

        def worth(x: float) -> tuple:
            crop = (x, hold.crop[1])
            own = [flags(hold, crop, **how) for how in ways]
            out = float(np.nansum(_outside(p, crop, w, h)[frames]))
            return (*(longest(np.concatenate([a, f, b])) for f, (a, b) in zip(own, sides)), out, int(own[-1].sum()))

        now = worth(hold.crop[0])
        end = max(0.0, _limits(p, src_w, src_h)[0] - w)
        places = {min(end, max(0.0, x + d)) for x in _exact_places(p, frames, w, src_w, (0, 1, 2, 5, 10, 25, 50, 75, 90, 95, 98, 99, 100))
                  for d in (DRAWN, 0.0, -DRAWN)}
        valid = [x for x in sorted(places) if _keeps_leave_reason(holds, i, (x, hold.crop[1]), kept, tout, w, h, src_w, src_h)]
        tries = [(worth(x), abs(x - hold.crop[0]), x) for x in valid]
        if tries:
            best = min(tries)
            if best[0][:4] < now[:4]:
                hold.crop = (best[2], hold.crop[1])


def _loudest(q: Person, others: Sequence[Person], a: int, b: int) -> bool:
    mine = np.nan_to_num(q.score[a:b], nan=-1.0).mean()
    return all(np.nan_to_num(p.score[a:b], nan=-1.0).mean() < mine for p in others if p is not q)


def hold_short_turns(
    holds: list[Hold], faces: dict[int, list[Person]], tout: np.ndarray, w: float, h: float, src_w: int, src_h: int,
    voices: np.ndarray | None = None, *, kept: np.ndarray | None = None,
) -> list[dict]:
    """A turn that brings no cut (HS4) shows a speaker the crop may not hold. Then the crop of that hold is moved so that it
    holds both faces, if one can; else it stays. Changes the holds, returns every such turn with what became of it. `voices`:
    who is heard in every frame (-1: nobody), or None when that is not known."""
    out: list[dict] = []
    source = src_w, src_h

    def extent(p: Person, a: int, b: int, *, centred: bool) -> list[tuple[float, float]] | None:
        """What must be in the picture, for x and y; short peaks do not count."""
        got = []
        for c, e0, e1, size, limit in ((p.cx, p.x1, p.x2, w, src_w), (p.cy, p.y1, p.y2, h, src_h)):
            need = _needs(c[a:b], e0[a:b], e1[a:b], size, lasting=True)
            known = _known(e0[a:b]), _known(e1[a:b])
            if need is None or known[0] is None or known[1] is None:
                return None
            lo, hi = need if centred else (-_lasting(-known[0]), _lasting(known[1]))
            got.append((max(0.0, float(lo.min())), min(float(limit), float(hi.max()))))
        return got

    frame = float(np.diff(tout).max()) if len(tout) > 1 else 0.0      # the last frame of a turn is on screen this long too

    def lasts(a: int, b: int) -> bool:
        return a < b and tout[b - 1] - tout[a] + frame > TURN_MIN_S + 1e-6

    def usual_voice(p: Person) -> int | None:
        """The voice that is heard while this face talks louder than all others; None when that is not clear."""
        rest = [np.nan_to_num(q.score, nan=-1.0) for q in {id(q): q for s in faces.values() for q in s if q is not p}.values()]
        mine = np.nan_to_num(p.score, nan=-1.0)
        heard = voices[(mine > 0) & (voices >= 0) & np.all([mine > r for r in rest] or [mine > 0], axis=0)]
        votes = np.bincount(heard) if len(heard) >= VOICE_FRAMES else np.zeros(1)
        return int(votes.argmax()) if votes.max() >= VOICE_SHARE * max(1, votes.sum()) else None

    own = {id(hold.person): None if voices is None else usual_voice(hold.person) for hold in holds if hold.person is not None}

    def speaks(parts: Sequence[tuple[Hold, int, int, Person, Sequence[Person]]]) -> bool:
        """This is a turn, not only a mouth that moves while the framed person talks on: somebody else is heard in it."""
        if not lasts(parts[0][1], parts[-1][2]):
            return False
        shown = np.diff(tout, append=tout[-1] + frame)
        heard = 0.0
        for hold, x, y, q, people in parts:   # on each side of a camera cut against the people as they talk there
            alone = _loudest(q, people, x, y)
            voice = own.get(id(hold.person))
            if hold.person is not None and voice is None and not alone:
                return True                   # no voices, or not clear whose they are: the mouth alone decides
            if alone:
                heard += float(shown[x:y].sum())
            elif voice is not None:
                heard += float(shown[x:y][(voices[x:y] >= 0) & (voices[x:y] != voice)].sum())
        return heard > TURN_MIN_S + 1e-6

    # A turn without a cut to its speaker, or the part of it before that cut. It may lie across another cut: then it counts
    # for the stretch on each side. The face in the next shot is another Person, so runs that follow each other are joined.
    Run = tuple[Person, Sequence[Person], int, int]
    runs: list[Run] = sorted(((q, people, s, e) for people in faces.values() for q in people for s, e in q.speech), key=lambda r: r[2:])
    starts, gap = sorted(faces), SPEECH_GAP_S + frame + 1e-6
    theirs = {id(q): None if voices is None else usual_voice(q) for q, *_ in runs}

    def after(run: Run) -> list[Run]:
        """What may be the same turn behind the next cut of the source."""
        q, _, _, e = run
        return [r for r in runs if any(e <= c <= r[2] for c in starts) and tout[r[2]] - tout[e - 1] <= gap
                and (theirs[id(q)] is None or theirs[id(r[0])] is None or theirs[id(q)] == theirs[id(r[0])])]

    follows = [after(r) for r in runs]
    later = {id(r) for f in follows for r in f}
    place = {id(r): k for k, r in enumerate(runs)}
    chains = [[r] for r in runs if id(r) not in later]
    while chains:
        chain = chains.pop()
        more = follows[place[id(chain[-1])]]
        if more:
            chains += [[*chain, r] for r in more]
            continue
        parts: list[tuple[Hold, int, int, Person, Sequence[Person]]] = []
        for q, people, s, e in [*chain, (None, (), 0, 0)]:
            for hold in holds if q is not None else [None]:
                x, y = (0, 0) if hold is None else (max(s, hold.start), min(e, hold.end))
                if hold is not None and x < y and hold.person is not q:
                    parts.append((hold, x, y, q, people))
                elif parts and (hold is None or x < y):
                    if speaks(parts):
                        for part in parts:
                            part[0].quick = True
                    parts = []
    for hold_i, hold in enumerate(holds):
        if hold.person is None:
            continue
        people = faces[max(s for s in faces if s <= hold.start)]
        if hold.locked:
            continue
        src_w, src_h = _limits(hold.person, *source)
        must = extent(hold.person, hold.start, hold.end, centred=True)
        turns = sorted((max(a, hold.start), min(b, hold.end), i) for i, q in enumerate(people) if q is not hold.person
                       for a, b in q.speech if a < hold.end and b > hold.start)
        for a, b, i in turns:
            q = people[i]
            if not lasts(a, b) or not _loudest(q, people, a, b):
                continue
            together = q.window == hold.window
            if together and face_cut(q, (*hold.crop, w, h), a, b, src_w, src_h).sum() <= CUT_FRAMES:
                continue
            theirs = extent(q, a, b, centred=False) if together else None      # another tile is never in the same crop
            both = [(min(m[0], t[0]), max(m[1], t[1])) for m, t in zip(must, theirs)] if must and theirs else None
            fits = both is not None and all(hi - lo <= size + 1e-6 for (lo, hi), size in zip(both, (w, h)))
            if fits:
                crop = []
                for at, (lo, hi), size, limit in zip(hold.crop, both, (w, h), (src_w, src_h)):
                    margin = min(EDGE_MARGIN * size, (size - hi + lo) / 2)
                    crop.append(min(max(0.0, min(max(at, hi + margin - size), lo - margin)), max(0.0, limit - size)))
                end_x = max(0.0, src_w - w)
                lo_x, hi_x = both[0]
                cands = [
                    (crop[0], crop[1]),
                    (min(max(0.0, lo_x), end_x), crop[1]),
                    (min(max(0.0, hi_x - w), end_x), crop[1]),
                ]
                chosen = next((c for c in cands if _keeps_leave_reason(holds, hold_i, c, kept, tout, w, h, src_w, src_h)), None)
                if chosen is not None:
                    must, hold.crop = both, chosen
                else:
                    fits = False
            out.append({"start": round(float(tout[a]), 3), "end": round(float(tout[b - 1]), 3),
                        "framing": "both" if fits else "no framing for both"})
    return sorted(out, key=lambda t: (t["start"], t["end"]))


def _well_inside(p: Person, crop: tuple[float, float], a: int, b: int, w: float, h: float) -> bool:
    """This face is whole and near the middle of the picture already."""
    s, margin = slice(a, b), EDGE_MARGIN
    if np.isnan(p.cx[s]).all():
        return False
    u = (float(np.nanmedian(p.cx[s])) - crop[0]) / w
    return bool(
        CENTRAL[0] <= u <= CENTRAL[1] and np.nanpercentile(p.x1[s], 2) >= crop[0] + margin * w and np.nanpercentile(p.x2[s], 98) <= crop[0] + (1 - margin) * w
        and np.nanpercentile(p.y1[s], 2) >= crop[1] and np.nanpercentile(p.y2[s], 98) <= crop[1] + h
    )


def zoomed(crop: tuple[float, float], person: Person, a: int, b: int, w: float, h: float) -> tuple[float, float, float, float]:
    """The tighter crop inside `crop` that keeps the face where it is in the picture."""
    s = slice(a, b)
    fx, fy = float(np.nanmedian(person.cx[s])), float(np.nanmedian(person.cy[s]))
    fx = min(max(fx, crop[0]), crop[0] + w)
    fy = min(max(fy, crop[1]), crop[1] + h)
    return fx - (fx - crop[0]) / ZOOM, fy - (fy - crop[1]) / ZOOM, w / ZOOM, h / ZOOM


def _zoom_ok(hold: Hold, people: list[Person], a: int, b: int, w: float, h: float, marks: Sequence[Sequence[float]] = ()) -> bool:
    p = hold.person
    if p is None or b <= a or np.isnan(p.cx[a:b]).mean() > 0.2:
        return False
    zx, zy, zw, zh = zoomed(hold.crop, p, a, b, w, h)
    here = _marks_in(hold.window, marks)
    if marks_mod.cuts((zx, zy, zw, zh), here) or marks_mod.cuts((*hold.crop, w, h), here):
        return False                          # HS19
    if p.smaller and layouts.WIDTH * p.window.scale / zw > marks_mod.BLOW_UP:
        return False                          # HS19: the step would enlarge the picture too much
    if np.nansum(_outside(p, (zx, zy), zw, zh)[a:b]) > 0:
        return False
    with np.errstate(invalid="ignore"):       # the framed face stays whole, with its room
        if bool(((p.x1[a:b] < zx) | (p.x2[a:b] > zx + zw) | (p.y1[a:b] < zy) | (p.y2[a:b] > zy + zh)).any()):
            return False
    for q in (q for q in people if q.window == p.window):  # no face that is whole in the wide picture is cut by the tight one
        x1, x2, y1, y2 = q.x1[a:b], q.x2[a:b], q.y1[a:b], q.y2[a:b]
        with np.errstate(invalid="ignore"):
            whole = (x1 >= hold.crop[0]) & (x2 <= hold.crop[0] + w) & (y1 >= hold.crop[1]) & (y2 <= hold.crop[1] + h)
            cut = (x1 < zx) | (x2 > zx + zw) | (y1 < zy) | (y2 > zy + zh)
        if bool((whole & cut).any()):
            return False
    return True


def plan_zooms(
    holds: list[Hold], faces: dict[int, list[Person]], stressed: Sequence[tuple[int, float]], punch_line: int | None,
    tout: np.ndarray, kept: np.ndarray, w: float, h: float, *, prior_zoom_s: float = float("inf"),
    prior_change_s: float = float("inf"), marks: Sequence[Sequence[float]] = (),
) -> list[ZoomStep]:
    n = len(tout)
    words = sorted((int(f), float(s)) for f, s in stressed if 0 <= f < n and kept[f])
    shot_starts = sorted(faces)

    def people_at(f: int) -> list[Person]:
        return faces[max(s for s in shot_starts if s <= f)] if shot_starts else []

    own_changes = [-float(prior_change_s)] + [float(tout[x.start]) for x in holds if x.why in ("speaker", "leave")]

    def near_change(f: int) -> bool:
        return any(abs(tout[f] - m) < CHANGE_GAP_S - 1e-6 for m in own_changes)

    dt = _frame_dt(tout)

    def end_of(hold: Hold, f: int) -> int:
        """Where a step at `f` ends: the first stressed word far enough on that still leaves >= SHORT_HOLD_MIN_S
        to the end of the hold (HS21), else the end of the hold."""
        hold_end_t = float(tout[hold.end]) if hold.end < n else float(tout[n - 1]) + dt
        return next(
            (g for g, _ in words
             if f < g < hold.end and tout[g] - tout[f] >= ZOOM_GAP_S
             and hold_end_t - tout[g] >= SHORT_HOLD_MIN_S - 1e-6 and not near_change(g)),
            hold.end,
        )

    def allowed(f: int) -> tuple[Hold, int] | None:
        hold = next((x for x in holds if x.start <= f < x.end), None)
        if hold is None or f == hold.start or hold.quick:      # HS10 before HS5
            return None
        if tout[f] - tout[hold.start] < ZOOM_AFTER_CUT_S or near_change(f):
            return None
        e = end_of(hold, f)
        if tout[min(e, n - 1)] - tout[f] < ZOOM_HOLD_MIN_S or not _zoom_ok(hold, people_at(f), f, e, w, h, marks):
            return None
        return hold, e

    steps: list[ZoomStep] = []

    def moments(step: ZoomStep) -> list[float]:
        """The output times at which this zoom moves the picture by itself: in, and back when no new crop follows there."""
        back = [float(tout[step.end])] if all(step.end != x.end for x in holds) else []
        return [float(tout[step.start]), *back]

    def add(f: int, trigger: str) -> bool:
        got = allowed(f)
        if got is None:
            return False
        step = ZoomStep(f, got[1], trigger)
        mine = moments(step)
        if any(m + prior_zoom_s < ZOOM_GAP_S for m in mine):
            return False
        for s in steps:
            if step.start < s.end and s.start < step.end:
                return False
            if any(abs(m - o) < ZOOM_GAP_S - 1e-6 for m in mine for o in moments(s)):
                return False
        steps.append(step)
        return True

    if punch_line is not None and 0 <= punch_line < n and kept[punch_line]:
        add(int(punch_line), "punch_line")        # the punch line comes first, the other steps go around it
    i = 0
    while i < len(words):
        # of the stressed words that come soon, the strongest one that is allowed
        near = sorted((-s, g) for g, s in words[i:] if tout[g] - tout[words[i][0]] <= ZOOM_PICK_S)
        took = next((g for _, g in near if add(g, "stress")), None)
        i += 1
        while took is not None and i < len(words) and words[i][0] <= took:
            i += 1
    return sorted(steps, key=lambda s: s.start)


def _frame_dt(tout: np.ndarray) -> float:
    """Duration of one kept frame on the finished clip (ignoring zero diffs across removed pauses)."""
    if len(tout) <= 1:
        return 0.0
    diffs = np.diff(tout)
    pos = diffs[diffs > 1e-9]
    return float(np.median(pos)) if len(pos) else 0.0


def _hold_dur_s(hold: Hold, tout: np.ndarray, kept: np.ndarray) -> float:
    """Duration of `hold` on the finished clip in seconds (after removed pauses)."""
    frames = np.flatnonzero(kept[hold.start : hold.end]) + hold.start
    if not len(frames):
        return 0.0
    return float(tout[frames[-1]] - tout[frames[0]]) + _frame_dt(tout)


def _dark_share(gray: np.ndarray, box: tuple[float, float, float, float], src_w: int, src_h: int) -> float:
    """Share of pixels in `box` (source coords) whose grayscale brightness is below DARK_LUMA."""
    gh, gw = gray.shape[:2]
    x, y, bw, bh = box
    x0 = max(0, min(gw - 1, int(round(x * gw / max(1, src_w)))))
    x1 = max(x0 + 1, min(gw, int(round((x + bw) * gw / max(1, src_w)))))
    y0 = max(0, min(gh - 1, int(round(y * gh / max(1, src_h)))))
    y1 = max(y0 + 1, min(gh, int(round((y + bh) * gh / max(1, src_h)))))
    patch = gray[y0:y1, x0:x1]
    return float((patch < DARK_LUMA).mean()) if patch.size else 0.0


def _raw_face_cut(box: tuple[float, float, float, float], faces_by_frame: dict | None, start: int, end: int,
                  kept: np.ndarray, src_w: int, src_h: int, *, slack: float = 2.0) -> bool:
    """True when `box` slices through a detected face edge on any kept frame in `start..end` (HS10).
    A face wholly inside or wholly outside `box` is not cut."""
    if not faces_by_frame:
        return False
    bx, by, bw, bh = box
    bx2, by2 = bx + bw, by + bh
    min_w = 0.04 * src_w
    for f in range(start, end):
        if not kept[f]:
            continue
        fs = faces_by_frame.get(f) or faces_by_frame.get(str(f)) or ()
        for fb in fs:
            fx1, fy1, fx2, fy2 = float(fb[0]), float(fb[1]), float(fb[2]), float(fb[3])
            if fx2 - fx1 < min_w or fx2 - fx1 > 0.98 * bw:
                continue
            if fx2 <= bx + slack or fx1 >= bx2 - slack or fy2 <= by + slack or fy1 >= by2 - slack:
                continue  # wholly outside
            left_cut = fx1 < bx - slack and bx > 0.01
            right_cut = fx2 > bx2 + slack and bx2 < src_w - 0.01
            top_cut = fy1 < by - slack and by > 0.01
            bot_cut = fy2 > by2 + slack and by2 < src_h - 0.01
            if left_cut or right_cut or top_cut or bot_cut:
                return True
    return False


def _person_outside(p: Person, box: tuple[float, float, float, float], start: int, end: int, kept: np.ndarray) -> bool:
    """True when `p` lies wholly outside `box` on all seen kept frames of `start..end`."""
    bx, by, bw, bh = box
    frames = np.flatnonzero(kept[start:end]) + start
    if not len(frames):
        return False
    x1, x2 = p.x1[frames], p.x2[frames]
    ok = ~np.isnan(x1) & ~np.isnan(x2)
    if not ok.any():
        return False
    return bool(np.all((x2[ok] <= bx + 2.0) | (x1[ok] >= bx + bw - 2.0)))


def _person_inside(p: Person, box: tuple[float, float, float, float], start: int, end: int, kept: np.ndarray,
                   src_w: int, src_h: int) -> bool:
    """True when `p` stays inside `box` (not outside and not cut) on every seen kept frame of `start..end`."""
    any_cut, any_out = _person_cut_in_source(p, box, start, end, kept, src_w, src_h)
    return not any_cut and not any_out


def avoid_black_holds(
    holds: list[Hold], dark_samples: dict[int, np.ndarray] | None, faces_by_frame: dict | None,
    marks: Sequence[Sequence[float]], tout: np.ndarray, kept: np.ndarray, w: float, h: float, src_w: int, src_h: int,
) -> list[Hold]:
    """Replace any shot-bounded crop hold lasting >= DARK_MIN_S on the finished clip whose picture is mostly black
    (>= DARK_HOLD_SHARE) with a much less dark crop of the same shot (< DARK_TARGET_MAX and at least DARK_DROP_MIN
    less black), without cutting any face (HS10) or burned-in mark (HS19) and without adding any non-picture cut (HS4).
    Places that keep the framed person in the picture come before places that do not (HS20)."""
    if not dark_samples or src_w <= w + 1.0:
        return holds
    end_x = max(0.0, src_w - w)
    mid_x = end_x / 2.0
    xs = sorted({*np.linspace(0.0, end_x, 65).tolist(), mid_x})
    for i, hold in enumerate(holds):
        if hold.whole or hold.window is not None:
            continue
        if hold.why not in ("start", "picture"):
            continue
        if i + 1 < len(holds) and holds[i + 1].why != "picture":
            continue
        if _hold_dur_s(hold, tout, kept) < DARK_MIN_S - 1e-6:
            continue
        grays = [g for f, g in dark_samples.items() if hold.start <= f < hold.end and kept[f]]
        if not grays:
            continue
        cur_box = (*hold.crop, w, h)
        cur_dark = float(np.median([_dark_share(g, cur_box, src_w, src_h) for g in grays]))
        if cur_dark < DARK_HOLD_SHARE - 1e-9:
            continue
        y = hold.crop[1]
        with_face: list[tuple[float, float, float]] = []
        any_place: list[tuple[float, float, float]] = []
        for cx in xs:
            cand = (float(cx), y, w, h)
            drawn = _drawn_box((float(cx), y), w, h, src_w, src_h)
            if marks and (marks_mod.cuts(cand, marks) or marks_mod.cuts(drawn, marks)):
                continue
            if _raw_face_cut(cand, faces_by_frame, hold.start, hold.end, kept, src_w, src_h):
                continue
            if _raw_face_cut(drawn, faces_by_frame, hold.start, hold.end, kept, src_w, src_h):
                continue
            if hold.person is not None and not _person_outside(hold.person, cand, hold.start, hold.end, kept):
                if (
                    face_cut(hold.person, cand, hold.start, hold.end, src_w, src_h, with_room=False)[kept[hold.start : hold.end]].any()
                    or face_cut(hold.person, drawn, hold.start, hold.end, src_w, src_h, with_room=False)[kept[hold.start : hold.end]].any()
                ):
                    continue
            d = float(np.median([_dark_share(g, cand, src_w, src_h) for g in grays]))
            if d >= DARK_TARGET_MAX - 1e-9 or cur_dark - d < DARK_DROP_MIN - 1e-9:
                continue
            entry = (d, abs(cx - mid_x), float(cx))
            if hold.person is not None and _person_inside(hold.person, cand, hold.start, hold.end, kept, src_w, src_h):
                with_face.append(entry)
            else:
                any_place.append(entry)
        chosen = min(with_face) if with_face else (min(any_place) if any_place else None)
        if chosen is not None:
            best_x = chosen[2]
            hold.crop = (best_x, y)
            if hold.person is not None and not _person_inside(hold.person, (best_x, y, w, h), hold.start, hold.end, kept, src_w, src_h):
                hold.person = None
                hold.locked = False
    return holds


def _rendered_box(hold: Hold, w: float, h: float) -> tuple[float, float, float, float]:
    """Rendered crop box of `hold` in source pixels."""
    box = (hold.crop[0], hold.crop[1], w, h)
    return hold.window.out(box) if hold.window is not None else box


def _same_rendered(a: Hold, b: Hold, w: float, h: float) -> bool:
    if a.whole != b.whole:
        return False
    if a.whole:
        return True
    ra, rb = _rendered_box(a, w, h), _rendered_box(b, w, h)
    return all(abs(x - y) <= 0.05 for x, y in zip(ra, rb))


def _person_cut_in_source(
    p: Person, box: tuple[float, float, float, float], start: int, end: int, kept: np.ndarray,
    src_w: int, src_h: int, *, slack: float = 2.0,
) -> tuple[bool, bool]:
    """Return `(any_cut, any_outside)` for `p` against `box` (both in source pixels) over kept frames of `start..end`."""
    bx, by, bw, bh = box
    bx2, by2 = bx + bw, by + bh
    frames = np.flatnonzero(kept[start:end]) + start
    if not len(frames):
        return False, False
    room = np.zeros(len(p.x1)) if p.room is None else np.nan_to_num(p.room, nan=0.0)
    x1, x2 = p.x1[frames] + room[frames], p.x2[frames] - room[frames]
    y1, y2 = p.y1[frames], p.y2[frames]
    if p.window is not None:
        win = p.window
        x1, x2 = win.x + x1 / win.scale, win.x + x2 / win.scale
        y1, y2 = win.y + y1 / win.scale, win.y + y2 / win.scale
    ok = ~(np.isnan(x1) | np.isnan(x2) | np.isnan(y1) | np.isnan(y2))
    if not ok.any():
        return False, False
    x1, x2, y1, y2 = x1[ok], x2[ok], y1[ok], y2[ok]
    outside = bool(np.any((x2 <= bx + slack) | (x1 >= bx2 - slack) | (y2 <= by + slack) | (y1 >= by2 - slack)))
    lo_x, hi_x = np.maximum(x1, 0.0), np.minimum(x2, float(src_w))
    lo_y, hi_y = np.maximum(y1, 0.0), np.minimum(y2, float(src_h))
    cut_x = (((lo_x < bx - slack) & (bx > 0.01)) | ((hi_x > bx2 + slack) & (bx2 < src_w - 0.01))) & (x2 - x1 <= 0.98 * bw)
    cut_y = (((lo_y < by - slack) & (by > 0.01)) | ((hi_y > by2 + slack) & (by2 < src_h - 0.01))) & (y2 - y1 <= 0.98 * bh)
    return bool(np.any(cut_x | cut_y)), outside


def _crop_runs(holds: Sequence[Hold], w: float, h: float, kept: np.ndarray | None = None) -> list[tuple[int, int]]:
    """Contiguous index ranges `[i0, i1)` of holds sharing the same rendered crop on the finished clip.
    When `kept` is given, holds with zero kept frames (removed pauses) do not split an adjacent matching crop run."""
    runs: list[tuple[int, int]] = []
    n = len(holds)
    has_kept = [True] * n if kept is None else [bool(kept[x.start : x.end].any()) for x in holds]
    i = 0
    while i < n:
        if not has_kept[i]:
            i += 1
            continue
        j = i + 1
        while j < n:
            if not has_kept[j]:
                # Only absorb an unkept hold if a later kept hold shares the same rendered crop.
                k = j + 1
                while k < n and not has_kept[k]:
                    k += 1
                if k < n and _same_rendered(holds[i], holds[k], w, h):
                    j = k + 1
                    continue
                break
            if _same_rendered(holds[i], holds[j], w, h):
                j += 1
            else:
                break
        runs.append((i, j))
        i = j
    return runs


def drop_short_holds(
    holds: list[Hold], faces_by_frame: dict | None, marks: Sequence[Sequence[float]],
    tout: np.ndarray, kept: np.ndarray, w: float, h: float, src_w: int, src_h: int,
    *, dark_samples: dict[int, np.ndarray] | None = None,
) -> list[Hold]:
    """HS21: No crop stands for less than SHORT_HOLD_MIN_S (1.0 s) of the finished clip (after removed pauses) when
    the crop before it or after it can stand there instead: cuts no face (HS10) and no mark (HS19), loses no framed
    person, does not undo an HS20 non-black move, and leaves no camera cut that HS4 does not allow."""
    if len(holds) < 2:
        return holds
    dt = _frame_dt(tout)

    def run_dur_s(i0: int, i1: int) -> float:
        frames = np.flatnonzero(kept[holds[i0].start : holds[i1 - 1].end]) + holds[i0].start
        if not len(frames):
            return 0.0
        return float(tout[frames[-1]] - tout[frames[0]]) + dt

    def prev_visible(i0: int) -> int | None:
        for k in range(i0 - 1, -1, -1):
            if kept[holds[k].start : holds[k].end].any():
                return k
        return None

    def next_visible(i1: int) -> int | None:
        for k in range(i1, len(holds)):
            if kept[holds[k].start : holds[k].end].any():
                return k
        return None

    def can_adopt(i0: int, i1: int, cand_idx: int, from_prev: bool) -> bool:
        cand = holds[cand_idx]
        if cand.whole:
            return False
        # HS4: verify the remaining boundary after eliminating the short run has a valid HS4 reason.
        if from_prev:
            nxt_idx = next_visible(i1)
            if nxt_idx is not None and not _same_rendered(cand, holds[nxt_idx], w, h):
                nxt_why = holds[nxt_idx].why
                if nxt_why == "leave":
                    last_h = holds[i1 - 1]
                    if last_h.person is None or cand.window != last_h.person.window:
                        return False
                    if not _has_leave_reason(
                        last_h.person, cand.crop, holds[cand_idx].start, holds[nxt_idx].start,
                        holds[nxt_idx].end, kept, tout, w, h, src_w, src_h,
                    ):
                        return False
                elif nxt_why not in ("picture", "speaker"):
                    return False
        else:
            prv_idx = prev_visible(i0)
            if prv_idx is not None and not _same_rendered(holds[prv_idx], cand, w, h):
                cur_why = holds[i0].why
                if cur_why == "picture":
                    pass  # cutting to cand at the picture cut at i0 is HS4-legal
                elif cur_why == "leave" and holds[cand_idx].why in ("speaker", "leave"):
                    pass  # person in prev was already leaving at i0, and the later cut at cand_idx disappears
                elif cur_why == "speaker" and holds[cand_idx].why in ("speaker", "leave") and cand.person is holds[i0].person:
                    pass  # same speaker who started at i0
                else:
                    return False
        cand_box = _rendered_box(cand, w, h)
        drawn_box = _drawn_box(cand.crop, w, h, src_w, src_h) if cand.window is None else cand_box
        if marks and (marks_mod.cuts(cand_box, marks) or marks_mod.cuts(drawn_box, marks)):
            return False
        for k in range(i0, i1):
            cur = holds[k]
            if not kept[cur.start : cur.end].any():
                continue
            if _raw_face_cut(cand_box, faces_by_frame, cur.start, cur.end, kept, src_w, src_h):
                return False
            if drawn_box != cand_box and _raw_face_cut(drawn_box, faces_by_frame, cur.start, cur.end, kept, src_w, src_h):
                return False
            if cur.person is not None:
                any_cut, any_out = _person_cut_in_source(cur.person, cand_box, cur.start, cur.end, kept, src_w, src_h)
                if any_cut or any_out:
                    return False
                if drawn_box != cand_box:
                    d_cut, d_out = _person_cut_in_source(cur.person, drawn_box, cur.start, cur.end, kept, src_w, src_h)
                    if d_cut or d_out:
                        return False
        # Preserve HS20: do not overwrite a >= 0.5 s shot-bounded visible hold with a >= 60% black neighbour crop.
        if (
            dark_samples
            and run_dur_s(i0, i1) >= DARK_MIN_S - 1e-6
            and holds[i0].why in ("start", "picture")
            and (i1 >= len(holds) or holds[i1].why == "picture")
        ):
            grays = [g for f, g in dark_samples.items() if holds[i0].start <= f < holds[i1 - 1].end and kept[f]]
            if grays:
                cur_box = _rendered_box(holds[i0], w, h)
                cur_dark = float(np.median([_dark_share(g, cur_box, src_w, src_h) for g in grays]))
                cand_dark = float(np.median([_dark_share(g, cand_box, src_w, src_h) for g in grays]))
                if cur_dark < DARK_HOLD_SHARE and cand_dark >= DARK_HOLD_SHARE:
                    return False
        return True

    for _ in range(len(holds)):
        changed = False
        for i0, i1 in _crop_runs(holds, w, h, kept):
            if holds[i0].whole or run_dur_s(i0, i1) >= SHORT_HOLD_MIN_S - 1e-6:
                continue
            prv_idx = prev_visible(i0)
            nxt_idx = next_visible(i1)
            chosen: tuple[int, bool] | None = None
            if prv_idx is not None and can_adopt(i0, i1, prv_idx, True):
                chosen = (prv_idx, True)
            elif nxt_idx is not None and can_adopt(i0, i1, nxt_idx, False):
                chosen = (nxt_idx, False)
            if chosen is not None:
                cand_idx, from_prev = chosen
                cand = holds[cand_idx]
                for k in range(i0, i1):
                    holds[k].crop = cand.crop
                    holds[k].frame_window = cand.window
                    holds[k].use_frame_window = True
                    if from_prev and holds[k].why in ("speaker", "leave"):
                        holds[k].why = "stay"
                if from_prev and nxt_idx is not None and _same_rendered(cand, holds[nxt_idx], w, h) and holds[nxt_idx].why in ("speaker", "leave"):
                    holds[nxt_idx].why = "stay"
                if not from_prev:
                    if holds[cand_idx].why in ("speaker", "leave"):
                        holds[cand_idx].why = "stay"
                    if prv_idx is not None and _same_rendered(holds[prv_idx], cand, w, h) and holds[i0].why in ("speaker", "leave"):
                        holds[i0].why = "stay"
                changed = True
                break
        if not changed:
            break
    return holds


def longest_cut(holds: list[Hold], frames: Sequence[Sequence[float]], kept: np.ndarray, fps: int,
                src_w: int, src_h: int) -> float:
    """The longest time of the finished clip, in seconds, in which the edge of the picture cuts the framed face (HS10)."""
    longest, run = 0, 0
    for hold in holds:
        for f in range(hold.start, hold.end):
            if not kept[f]:
                continue
            if hold.person is None:
                cut = False
            elif hold.use_frame_window and hold.window != hold.person.window:
                box = hold.window.out(frames[f][:4]) if hold.window is not None else tuple(frames[f][:4])
                cut = _person_cut_in_source(hold.person, box, f, f + 1, kept, src_w, src_h)[0]
            else:
                cut = bool(face_cut(hold.person, tuple(frames[f][:4]), f, f + 1, src_w, src_h, with_room=False)[0])
            run = run + 1 if cut else 0
            longest = max(longest, run)
    return round(longest / fps, 2)
