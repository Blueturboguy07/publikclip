"""Gap tightening for single-window clips: remove dead-air pauses while keeping
deliberate comedic or dramatic beats, audience reactions, and audible background sound.

Pure module (no I/O). Times in `Pause`, `cuts`, and `keep_ranges` are source seconds;
`to_output_time` and `remap_words` map onto the tightened clip's 0-based timeline.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

MIN_CUT_GAP_S = 0.55
WORD_PAD_S = 0.12
GAP_SILENCE_DBFS = -40.0
MIN_KEEP_RANGE_S = 0.4
MAX_REMOVED_SHARE = 0.35
OPENING_S = 2.0
OPENING_MIN_CUT_GAP_S = 0.3
BLIP_MAX_S = 0.2
MIN_SILENT_RUN_S = 0.3
LONG_WORD_S = 1.0
MIN_WORD_S = 0.3
EDGE_PAD_S = 0.05
SLIVER_MIN_S = 0.6
PLANNED_KEEP_MAX_S = 0.8
WORDLESS_WINDOW_S = 5.0
WORDLESS_MAX_S = 1.8
WORDLESS_EVENT_MIN_S = 0.5
OPENING_CUT_WINDOW_S = 5.0
OPENING_MAX_CUTS = 1
MID_WORDLESS_MAX_S = 3.0
MID_WORDLESS_KEEP_S = 1.0
WORDLESS_EXTEND_MAX_S = 12.0
WORDLESS_EXTEND_TRIES = 4
_EPS = 1e-9


@dataclass
class Pause:
    id: str
    start: float
    end: float
    dur: float
    kept: bool = False
    why: str = ""
    cuts: list[list[float]] = field(default_factory=list)

    def __getitem__(self, key: str):
        return getattr(self, key)

    def get(self, key: str, default=None):
        return getattr(self, key, default)

    def to_json(self) -> dict:
        out = {
            "id": str(self.id),
            "start": round(float(self.start), 3),
            "end": round(float(self.end), 3),
            "dur": round(float(self.dur), 3),
            "kept": bool(self.kept),
            "why": str(self.why),
        }
        if self.cuts:
            out["cuts"] = [[round(float(a), 3), round(float(b), 3)] for a, b in self.cuts]
        return out


@dataclass
class TightenPlan:
    pauses: list[Pause]
    cuts: list[list[float]]
    keep_ranges: list[list[float]]
    removed_s: float
    duration: float

    def to_json(self) -> dict:
        raw = float(self.duration) + float(self.removed_s)
        share = float(self.removed_s) / raw if raw > 0 else 0.0
        return {
            "pauses": [p.to_json() for p in self.pauses],
            "cuts": [[round(float(a), 3), round(float(b), 3)] for a, b in self.cuts],
            "keep_ranges": [[round(float(a), 3), round(float(b), 3)] for a, b in self.keep_ranges],
            "removed_s": round(float(self.removed_s), 3),
            "duration": round(float(self.duration), 3),
            "cuts_n": len(self.cuts),
            "removed_share": round(share, 3),
        }


def _curve_grid(curve: dict | None) -> tuple[list[float], float] | None:
    """`(rms, grid_sec)` of a usable level curve, or None (missing, empty, or grid <= 0)."""
    if not curve:
        return None
    try:
        rms = curve.get("rms") or []
        grid = float(curve.get("grid_sec") or 0.0)
    except (AttributeError, TypeError, ValueError):
        return None
    if len(rms) == 0 or grid <= 0.0:
        return None
    return rms, grid


def _frame_silent(value: float) -> bool:
    r = float(value)
    return r <= 0.0 or 20.0 * math.log10(r) <= GAP_SILENCE_DBFS


def silent_runs(curve: dict | None, a: float, b: float) -> list[list[float]]:
    """Silent stretches inside `[a, b]` as `[t0, t1]`, clamped to `[a, b]`.

    A loud stretch of at most `BLIP_MAX_S` between two silent runs counts as silent. Only
    stretches of at least `MIN_SILENT_RUN_S` are returned. No curve returns `[]`.
    """
    return _runs(curve, a, b, MIN_SILENT_RUN_S)


def _runs(curve: dict | None, a: float, b: float, min_run: float) -> list[list[float]]:
    cg = _curve_grid(curve)
    lo, hi = float(a), float(b)
    if cg is None or hi <= lo:
        return []
    rms, grid = cg
    first = max(0, int(math.floor(lo / grid + _EPS)))
    last = min(len(rms) - 1, int(math.ceil(hi / grid - _EPS)) - 1)
    runs: list[list[float]] = []
    cur: list[int] | None = None
    for i in range(first, last + 1):
        if _frame_silent(rms[i]):
            if cur is not None and cur[1] == i - 1:
                cur[1] = i
            else:
                cur = [i, i]
                runs.append(cur)  # type: ignore[arg-type]
    spans = [[max(lo, r[0] * grid), min(hi, (r[1] + 1) * grid)] for r in runs]
    merged: list[list[float]] = []
    for sp in spans:
        if merged and sp[0] - merged[-1][1] <= BLIP_MAX_S + _EPS:
            merged[-1][1] = sp[1]
        else:
            merged.append(sp)
    return [sp for sp in merged if sp[1] - sp[0] >= min_run - _EPS]


def clamp_long_words(words: Sequence[dict], curve: dict | None) -> list[dict]:
    """Copies of `words`; a word over `LONG_WORD_S` ends at the start of its first silent stretch
    that ends after `start + MIN_WORD_S` (never before `start + MIN_WORD_S`), and records
    `clamped_from`."""
    out = [dict(w) for w in words]
    if _curve_grid(curve) is None:
        return out
    for w in out:
        if "start" not in w or "end" not in w:
            continue
        ws, we = float(w["start"]), float(w["end"])
        if we - ws <= LONG_WORD_S + _EPS:
            continue
        first = next((r for r in silent_runs(curve, ws, we) if r[1] > ws + MIN_WORD_S + _EPS), None)
        if first is None:
            continue
        new_end = max(first[0], ws + MIN_WORD_S)
        if new_end < we - _EPS:
            w["end"] = new_end
            w["clamped_from"] = we
    return out


def find_pauses(words: Sequence[dict], start: float, end: float) -> list[Pause]:
    """In-window inter-word gaps of at least `MIN_CUT_GAP_S` seconds (`OPENING_MIN_CUT_GAP_S`
    for a gap that starts inside the first `OPENING_S`)."""
    s, e = float(start), float(end)
    inside = [
        w for w in words
        if "start" in w and "end" in w and float(w["start"]) >= s and float(w["end"]) <= e
    ]
    inside.sort(key=lambda w: (float(w["start"]), float(w["end"])))
    pauses: list[Pause] = []
    for prev, cur in zip(inside, inside[1:]):
        a, b = float(prev["end"]), float(cur["start"])
        dur = b - a
        floor = OPENING_MIN_CUT_GAP_S if (a - s) < OPENING_S - _EPS else MIN_CUT_GAP_S
        if dur >= floor - _EPS:
            pauses.append(Pause(id=f"p{len(pauses) + 1}", start=a, end=b, dur=dur))
    return pauses


def _event_covered_s(a: float, b: float, events: Sequence[dict]) -> float:
    spans = sorted(
        (max(a, float(ev["start"])), min(b, float(ev["end"])))
        for ev in events
        if ev.get("type") != "pause" and min(b, float(ev["end"])) > max(a, float(ev["start"]))
    )
    merged: list[list[float]] = []
    for lo, hi in spans:
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return sum(hi - lo for lo, hi in merged)


def _complement_ranges(cuts: list[list[float]], start: float, end: float) -> list[list[float]]:
    if not cuts:
        return [[start, end]]
    ranges: list[list[float]] = []
    cursor = start
    for ca, cb in cuts:
        if ca > cursor + _EPS:
            ranges.append([cursor, ca])
        cursor = cb
    if end > cursor + _EPS or not ranges:
        ranges.append([cursor, end])
    return ranges


def plan_cuts(
    pauses: Sequence[Pause | dict],
    start: float,
    end: float,
    *,
    events: Sequence[dict] = (),
    loudness: Callable[[float, float], float | None] | None = None,
    keep_ids: Iterable[str] = (),
    curve: dict | None = None,
) -> TightenPlan:
    """Decide which pauses to keep and which to cut, then apply island and share guards.

    With a level `curve` the silent stretches inside each pause decide the cuts (the whole gap,
    or every long silent run as `cut_partial`); without one the `loudness` callable decides.
    A planned pause keeps a beat: its silent runs over `PLANNED_KEEP_MAX_S + 0.3` are cut in the
    middle (`planned_trimmed`)."""
    s, e = float(start), float(end)
    keep_set = set(keep_ids or ())
    items: list[Pause] = []
    cut_bounds: dict[tuple[int, int], tuple[float, float]] = {}

    def add_cuts(idx: int, pause: Pause, spans: list[list[float]]) -> bool:
        k = 0
        for ca, cb in spans:
            if cb > ca + _EPS:
                cut_bounds[(idx, k)] = (ca, cb)
                pause.cuts.append([ca, cb])
                k += 1
        return k > 0

    for idx, raw in enumerate(pauses):
        pid = str(raw.id if isinstance(raw, Pause) else raw["id"])
        pa = float(raw.start if isinstance(raw, Pause) else raw["start"])
        pb = float(raw.end if isinstance(raw, Pause) else raw["end"])
        pdur = float(raw.dur if isinstance(raw, Pause) else raw.get("dur", pb - pa))
        item = Pause(id=pid, start=pa, end=pb, dur=pdur)
        items.append(item)

        if pdur > 0 and _event_covered_s(pa, pb, events) > 0.5 * pdur:
            item.kept, item.why = True, "event"
            continue

        grid = _curve_grid(curve)
        if pid in keep_set and (pa - s) >= OPENING_S - _EPS:
            item.kept, item.why = True, "planned"
            if grid is not None:
                trims = [
                    [max(s, r[0] + 0.4), min(e, r[1] - 0.4)]
                    for r in silent_runs(curve, pa, pb)
                    if r[1] - r[0] > PLANNED_KEEP_MAX_S + 0.3 + _EPS
                ]
                if add_cuts(idx, item, trims):
                    item.why = "planned_trimmed"
            continue

        if grid is not None:
            g = grid[1]
            # A pause shorter than MIN_SILENT_RUN_S whose frames are all silent counts as covered.
            runs = _runs(curve, pa, pb, 0.0 if (pb - pa) < MIN_SILENT_RUN_S - _EPS else MIN_SILENT_RUN_S)
            in_opening = (pa - s) < OPENING_S - _EPS
            if len(runs) == 1 and runs[0][0] - pa <= g + _EPS and pb - runs[0][1] <= g + _EPS:
                spans = [[max(s, pa + WORD_PAD_S), min(e, pb - WORD_PAD_S)]]
                why = "cut"
            else:
                floor = OPENING_MIN_CUT_GAP_S if in_opening else MIN_CUT_GAP_S
                long_runs = [r for r in runs if r[1] - r[0] >= floor - _EPS]
                if not long_runs:
                    item.kept, item.why = True, "not_silent"
                    continue
                raw_spans = []
                for r in long_runs:
                    pad_l = WORD_PAD_S if r[0] - pa <= g + _EPS else EDGE_PAD_S
                    pad_r = WORD_PAD_S if pb - r[1] <= g + _EPS else EDGE_PAD_S
                    ca, cb = max(s, r[0] + pad_l), min(e, r[1] - pad_r)
                    if cb > ca + _EPS:
                        raw_spans.append([ca, cb])
                spans = []
                for ca, cb in raw_spans:
                    if spans and ca - spans[-1][1] < SLIVER_MIN_S - _EPS:
                        spans[-1][1] = cb
                    else:
                        spans.append([ca, cb])
                why = "cut_partial"
        else:
            if loudness is not None:
                lvl = loudness(pa, pb)
                if lvl is not None and float(lvl) > GAP_SILENCE_DBFS:
                    item.kept, item.why = True, "not_silent"
                    continue
            spans = [[max(s, pa + WORD_PAD_S), min(e, pb - WORD_PAD_S)]]
            why = "cut"
        if add_cuts(idx, item, spans):
            item.kept, item.why = False, why
        else:
            item.kept, item.why = True, "short_island"

    half_keep = 0.5 * MID_WORDLESS_KEEP_S
    for idx, item in enumerate(items):
        if not item.kept or item.why not in ("not_silent", "planned", "planned_trimmed"):
            continue
        own_cut_s = sum(cb - ca for ca, cb in item.cuts)
        if item.dur - own_cut_s <= MID_WORDLESS_MAX_S + _EPS:
            continue
        for k in [k for i, k in cut_bounds if i == idx]:
            del cut_bounds[(idx, k)]
        item.cuts.clear()
        ca, cb = max(s, item.start + half_keep), min(e, item.end - half_keep)
        if add_cuts(idx, item, [[ca, cb]]):
            item.kept, item.why = False, "wordless_trimmed"

    def undo(key: tuple[int, int], why: str) -> None:
        ca, cb = cut_bounds.pop(key)
        item = items[key[0]]
        item.cuts = [c for c in item.cuts if not (abs(c[0] - ca) < _EPS and abs(c[1] - cb) < _EPS)]
        if not item.cuts:
            item.kept = True
            item.why = "planned" if item.why == "planned_trimmed" else why

    # Guard 1: short island between two cuts.
    while True:
        active = sorted(cut_bounds)
        undone = False
        for k in range(len(active) - 1):
            i0, i1 = active[k], active[k + 1]
            a0, b0 = cut_bounds[i0]
            a1, b1 = cut_bounds[i1]
            if a1 - b0 < MIN_KEEP_RANGE_S - _EPS:
                undo(i0 if (b0 - a0) < (b1 - a1) else i1, "short_island")
                undone = True
                break
        if not undone:
            break

    # Guard 2: share cap (undo shortest cuts first; cuts in the first OPENING_S undone last).
    raw_dur = max(0.0, e - s)
    cap = MAX_REMOVED_SHARE * raw_dur
    while cut_bounds:
        removed_now = sum(cb - ca for ca, cb in cut_bounds.values())
        if removed_now <= cap + _EPS:
            break
        drop_key = min(
            cut_bounds,
            key=lambda key: (
                1 if (cut_bounds[key][0] - s) < OPENING_S - _EPS else 0,
                cut_bounds[key][1] - cut_bounds[key][0],
                cut_bounds[key][0],
            ),
        )
        undo(drop_key, "share_cap")

    cuts = [[cut_bounds[key][0], cut_bounds[key][1]] for key in sorted(cut_bounds)]
    keep_ranges = _complement_ranges(cuts, s, e)
    removed_s = sum(cb - ca for ca, cb in cuts)
    duration = max(0.0, (e - s) - removed_s)
    return TightenPlan(
        pauses=items,
        cuts=cuts,
        keep_ranges=keep_ranges,
        removed_s=removed_s,
        duration=duration,
    )


def plan_from_keep_ranges(
    keep_ranges: Sequence[Sequence[float]],
    start: float | None = None,
    end: float | None = None,
) -> TightenPlan:
    """Reconstruct a `TightenPlan` from serialized `keep_ranges` for output-time mapping."""
    kr = [[float(a), float(b)] for a, b in keep_ranges]
    s = float(start) if start is not None else kr[0][0]
    e = float(end) if end is not None else kr[-1][1]
    cuts: list[list[float]] = []
    cursor = s
    for a, b in kr:
        if a > cursor + _EPS:
            cuts.append([cursor, a])
        cursor = b
    if e > cursor + _EPS:
        cuts.append([cursor, e])
    removed_s = sum(cb - ca for ca, cb in cuts)
    return TightenPlan(
        pauses=[],
        cuts=cuts,
        keep_ranges=kr,
        removed_s=removed_s,
        duration=max(0.0, (e - s) - removed_s),
    )


def _window_bounds(plan: TightenPlan) -> tuple[float, float]:
    s = min(plan.keep_ranges[0][0], plan.cuts[0][0]) if plan.cuts else plan.keep_ranges[0][0]
    e = max(plan.keep_ranges[-1][1], plan.cuts[-1][1]) if plan.cuts else plan.keep_ranges[-1][1]
    return float(s), float(e)


def to_output_time(t: float, plan: TightenPlan) -> float:
    """Map source time `t` inside `[start, end]` onto the tightened 0-based timeline."""
    win_start, win_end = _window_bounds(plan)
    x = min(max(float(t), win_start), win_end)
    removed_before = 0.0
    for ca, cb in plan.cuts:
        if x <= ca:
            break
        removed_before += min(x, cb) - ca
    return max(0.0, (x - win_start) - removed_before)


def remap_words(words: Sequence[dict], plan: TightenPlan) -> list[dict]:
    """Copies of the in-window words with `start` and `end` mapped to output time."""
    win_start, win_end = _window_bounds(plan)
    inside = [
        w for w in words
        if "start" in w and "end" in w and float(w["start"]) >= win_start and float(w["end"]) <= win_end
    ]
    inside.sort(key=lambda w: (float(w["start"]), float(w["end"])))
    out: list[dict] = []
    for w in inside:
        item = dict(w)
        item["start"] = to_output_time(float(w["start"]), plan)
        item["end"] = to_output_time(float(w["end"]), plan)
        out.append(item)
    return out


def wordless_opening(words: Sequence[dict], plan: TightenPlan, events: Sequence[dict] = ()) -> float:
    """Longest stretch of output time without a word that begins less than `WORDLESS_WINDOW_S`
    after the output start. `words` are in source time (already shortened). Stretches run from the
    output start to the first word and between one word's end and the next word's start; one that
    a non-speech event overlaps (in source time) by at least `WORDLESS_EVENT_MIN_S` is not counted.
    No words returns the plan's duration."""
    ws = sorted(
        (w for w in words if "start" in w and "end" in w),
        key=lambda w: (float(w["start"]), float(w["end"])),
    )
    if not ws:
        return float(plan.duration)
    win_start, _ = _window_bounds(plan)
    cursor_src = win_start
    cursor_out = 0.0
    longest = 0.0
    for w in ws:
        a_src, b_src = float(w["start"]), float(w["end"])
        a_out = to_output_time(a_src, plan)
        gap = a_out - cursor_out
        if (
            gap > _EPS
            and cursor_out < WORDLESS_WINDOW_S - _EPS
            and _event_covered_s(cursor_src, a_src, events) < WORDLESS_EVENT_MIN_S - _EPS
        ):
            longest = max(longest, gap)
        b_out = to_output_time(b_src, plan)
        if b_out > cursor_out:
            cursor_out, cursor_src = b_out, b_src
    return longest


def longest_wordless(
    words: Sequence[dict], plan: TightenPlan, events: Sequence[dict] = ()
) -> tuple[float, float]:
    """Longest inter-word stretch of output time without a word anywhere in the unit, paired with
    the source time where that stretch begins (the end of the word before it). `words` are in
    source time (already shortened). Stretches before the first word, after the last word, or
    overlapped in source time by at least `WORDLESS_EVENT_MIN_S` of a non-speech event are not
    counted. Fewer than two words returns `(0.0, plan window start)`."""
    win_start, win_end = _window_bounds(plan)
    ws = sorted(
        (
            w for w in words
            if "start" in w
            and "end" in w
            and (float(w["end"]) > win_start or float(w["start"]) >= win_start)
            and float(w["start"]) < win_end
        ),
        key=lambda w: (float(w["start"]), float(w["end"])),
    )
    if len(ws) < 2:
        return 0.0, win_start
    cursor_src = float(ws[0]["end"])
    cursor_out = to_output_time(cursor_src, plan)
    longest = 0.0
    longest_start = win_start
    for w in ws[1:]:
        a_src, b_src = float(w["start"]), float(w["end"])
        a_out = to_output_time(a_src, plan)
        gap = a_out - cursor_out
        if (
            gap > longest
            and gap > _EPS
            and _event_covered_s(cursor_src, a_src, events) < WORDLESS_EVENT_MIN_S - _EPS
        ):
            longest = gap
            longest_start = cursor_src
        b_out = to_output_time(b_src, plan)
        if b_src > cursor_src:
            cursor_out, cursor_src = b_out, b_src
    return float(longest), float(longest_start)


def opening_cut_count(plan: TightenPlan) -> int:
    """Number of `plan`'s cuts whose start lands less than `OPENING_CUT_WINDOW_S` in output time."""
    if not plan.cuts:
        return 0
    return sum(
        1 for ca, _ in plan.cuts if to_output_time(float(ca), plan) < OPENING_CUT_WINDOW_S - _EPS
    )
