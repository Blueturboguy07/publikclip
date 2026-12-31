"""Hypothesis property tests for tightening plans and wordless measures (T1-T9, W1-W3).

Written against ROUND-SPEC.md and earlier round specifications only.
"""

from __future__ import annotations

import copy
from typing import Any

from hypothesis import given, settings, strategies as st

from publikclip_pipeline.autoclip_profile import tighten


EPS = 1e-6

DOCUMENTED_PAUSE_WHYS = frozenset(
    {
        "cut",
        "cut_partial",
        "event",
        "planned",
        "planned_trimmed",
        "not_silent",
        "wordless_trimmed",
        "short_island",
        "share_cap",
    }
)

AMP_SILENT_ZERO = 0.0
AMP_SILENT_LOW = 10.0 ** (-55.0 / 20.0)
AMP_SILENT_EDGE = 10.0 ** (-40.0 / 20.0)
AMP_LOUD_EDGE = 10.0 ** (-39.8 / 20.0)
AMP_LOUD_SPEECH = 10.0 ** (-22.0 / 20.0)

SAMPLE_GAP_CHOICES = [
    0.0,
    0.02,
    0.08,
    0.15,
    0.29,
    0.30,
    0.31,
    0.45,
    0.54,
    0.55,
    0.56,
    0.79,
    0.80,
    1.05,
    1.10,
    1.15,
    1.80,
    2.95,
    3.00,
    3.05,
    4.20,
    8.50,
    12.00,
]

SAMPLE_WORD_DURS = [
    0.06,
    0.12,
    0.25,
    0.30,
    0.45,
    0.95,
    1.00,
    1.05,
    1.60,
    3.20,
    5.60,
]


@st.composite
def windows_st(draw: st.DrawFn) -> tuple[float, float]:
    start = draw(
        st.one_of(
            st.just(0.0),
            st.floats(min_value=0.0, max_value=1100.0, allow_nan=False, allow_infinity=False).map(
                lambda x: round(x, 3)
            ),
        )
    )
    dur = draw(
        st.floats(min_value=5.0, max_value=90.0, allow_nan=False, allow_infinity=False).map(
            lambda x: round(x, 3)
        )
    )
    return start, round(start + dur, 3)


@st.composite
def words_in_window_st(
    draw: st.DrawFn,
    start: float,
    end: float,
    *,
    min_words: int = 0,
    max_words: int = 18,
) -> list[dict[str, Any]]:
    target_n = draw(st.integers(min_value=min_words, max_value=max_words))
    if target_n == 0:
        return []

    lead = draw(
        st.one_of(
            st.just(0.0),
            st.sampled_from([0.0, 0.05, 0.25, 0.50, 1.20, 2.40]),
            st.floats(min_value=0.0, max_value=3.0, allow_nan=False, allow_infinity=False),
        )
    )
    cur = round(start + min(lead, max(0.0, (end - start) * 0.25)), 4)
    words: list[dict[str, Any]] = []
    tokens = ["alpha", "bravo", "seconds?", "wait.", "go!", "now", "turn", "left,"]

    for i in range(target_n):
        remaining = round(end - cur, 4)
        if remaining < 0.06:
            break
        if i == target_n - 1 and draw(st.booleans()) and remaining <= 5.6:
            w_end = end
        else:
            raw_dur = draw(
                st.one_of(
                    st.sampled_from(SAMPLE_WORD_DURS),
                    st.floats(min_value=0.06, max_value=4.5, allow_nan=False, allow_infinity=False),
                )
            )
            dur = min(round(raw_dur, 4), remaining)
            if dur < 0.05:
                break
            w_end = round(cur + dur, 4)
        tok = tokens[i % len(tokens)]
        words.append({"word": tok, "start": cur, "end": w_end})
        cur = w_end
        if i + 1 < target_n:
            gap = draw(
                st.one_of(
                    st.sampled_from(SAMPLE_GAP_CHOICES),
                    st.floats(min_value=0.0, max_value=8.0, allow_nan=False, allow_infinity=False),
                )
            )
            cur = round(cur + gap, 4)
            if cur >= end - 0.06:
                break

    return words


@st.composite
def curve_spec_st(draw: st.DrawFn, end: float) -> dict[str, Any]:
    grid_sec = 0.1
    n_frames = int(end / grid_sec) + 15
    base = round(
        draw(
            st.sampled_from(
                [AMP_SILENT_ZERO, AMP_LOUD_SPEECH, AMP_SILENT_LOW, AMP_SILENT_EDGE, AMP_LOUD_EDGE]
            )
        ),
        6,
    )
    n_spans = draw(st.integers(min_value=0, max_value=8))
    spans: list[tuple[int, int, float]] = []
    for _ in range(n_spans):
        idx0 = draw(st.integers(min_value=0, max_value=max(0, n_frames - 1)))
        run_frames = draw(st.sampled_from([1, 2, 3, 4, 5, 6, 8, 11, 12, 20, 31, 45]))
        amp = round(
            draw(
                st.sampled_from(
                    [AMP_SILENT_ZERO, AMP_SILENT_EDGE, AMP_LOUD_EDGE, AMP_LOUD_SPEECH]
                )
            ),
            6,
        )
        spans.append((idx0, run_frames, amp))
    return {"grid_sec": grid_sec, "n_frames": n_frames, "base": base, "spans": spans}


def _materialize_curve(curve_spec: dict[str, Any] | None) -> dict[str, Any] | None:
    if curve_spec is None:
        return None
    n_frames = curve_spec["n_frames"]
    rms = [curve_spec["base"]] * n_frames
    for idx0, run_frames, amp in curve_spec["spans"]:
        for k in range(idx0, min(n_frames, idx0 + run_frames)):
            rms[k] = amp
    return {"grid_sec": curve_spec["grid_sec"], "rms": rms}


@st.composite
def events_in_window_st(draw: st.DrawFn, start: float, end: float) -> list[dict[str, Any]]:
    n_ev = draw(st.integers(min_value=0, max_value=4))
    out: list[dict[str, Any]] = []
    win = end - start
    for _ in range(n_ev):
        ev_type = draw(st.sampled_from(["laugh", "applause", "music", "pause"]))
        rel_s = draw(
            st.floats(
                min_value=0.0,
                max_value=max(0.1, win - 0.1),
                allow_nan=False,
                allow_infinity=False,
            )
        )
        ev_dur = draw(st.sampled_from([0.2, 0.49, 0.50, 0.51, 1.2, 3.0]))
        a = round(start + rel_s, 3)
        b = round(min(end, a + ev_dur), 3)
        if b > a:
            out.append({"type": ev_type, "start": a, "end": b})
    return out


def _make_step_loudness(spans: list[tuple[float, float, float]], default_db: float):
    def _loudness(a: float, b: float) -> float:
        mid = 0.5 * (a + b)
        for s0, s1, db in spans:
            if s0 <= mid <= s1:
                return db
        return default_db

    return _loudness


@st.composite
def tighten_bundle_st(
    draw: st.DrawFn,
    *,
    require_curve: bool = False,
    min_words: int = 0,
) -> dict[str, Any]:
    start, end = draw(windows_st())
    words = draw(words_in_window_st(start, end, min_words=min_words))
    if require_curve or draw(st.booleans()):
        curve_spec = draw(curve_spec_st(end))
    else:
        curve_spec = None

    events = draw(events_in_window_st(start, end))
    keep_ids = sorted(draw(st.sets(st.sampled_from(["p1", "p2", "p3", "p4", "p5"]), max_size=3)))

    loud_spans: list[tuple[float, float, float]] = []
    default_db = -50.0
    use_loudness = False
    if curve_spec is None and draw(st.booleans()):
        use_loudness = True
        default_db = draw(st.sampled_from([-55.0, -40.0, -39.9, -22.0]))
        for _ in range(draw(st.integers(min_value=0, max_value=3))):
            r0 = draw(
                st.floats(
                    min_value=0.0,
                    max_value=end - start - 0.1,
                    allow_nan=False,
                    allow_infinity=False,
                )
            )
            r1 = min(end - start, r0 + draw(st.sampled_from([0.5, 1.5, 4.0, 10.0])))
            db = draw(st.sampled_from([-55.0, -40.0, -39.5, -20.0]))
            loud_spans.append((round(start + r0, 3), round(start + r1, 3), db))

    return {
        "start": start,
        "end": end,
        "words": words,
        "curve_spec": curve_spec,
        "events": events,
        "keep_ids": keep_ids,
        "use_loudness": use_loudness,
        "loud_spans": loud_spans,
        "default_db": default_db,
    }


def _build_plan(
    bundle: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[tighten.Pause], tighten.TightenPlan, dict[str, Any] | None]:
    start = bundle["start"]
    end = bundle["end"]
    curve = _materialize_curve(bundle["curve_spec"])
    clamped = tighten.clamp_long_words(bundle["words"], curve)
    pauses = tighten.find_pauses(clamped, start, end)
    loudness = (
        _make_step_loudness(bundle["loud_spans"], bundle["default_db"])
        if bundle["use_loudness"]
        else None
    )
    plan = tighten.plan_cuts(
        pauses,
        start,
        end,
        events=bundle["events"],
        loudness=loudness,
        keep_ids=bundle["keep_ids"],
        curve=curve,
    )
    return clamped, pauses, plan, curve


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=tighten_bundle_st())
def test_T1_partition(bundle: dict[str, Any]) -> None:
    start, end = bundle["start"], bundle["end"]
    _, _, plan, _ = _build_plan(bundle)
    keeps = plan.keep_ranges
    cuts = plan.cuts

    for a, b in keeps:
        assert a < b
        assert start - EPS <= a and b <= end + EPS
    for a, b in cuts:
        assert a < b
        assert start - EPS <= a and b <= end + EPS

    for i in range(len(keeps) - 1):
        assert keeps[i][1] <= keeps[i + 1][0] + EPS
    for i in range(len(cuts) - 1):
        assert cuts[i][1] <= cuts[i + 1][0] + EPS

    for ka, kb in keeps:
        for ca, cb in cuts:
            assert min(kb, cb) - max(ka, ca) <= EPS

    total_keep = sum(b - a for a, b in keeps)
    total_cut = sum(b - a for a, b in cuts)
    assert abs((total_keep + total_cut) - (end - start)) <= EPS


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=tighten_bundle_st())
def test_T2_duration(bundle: dict[str, Any]) -> None:
    _, _, plan, _ = _build_plan(bundle)
    total_keep = sum(b - a for a, b in plan.keep_ranges)
    total_cut = sum(b - a for a, b in plan.cuts)
    assert abs(plan.duration - total_keep) <= EPS
    assert abs(plan.removed_s - total_cut) <= EPS


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=tighten_bundle_st())
def test_T3_share_cap(bundle: dict[str, Any]) -> None:
    start, end = bundle["start"], bundle["end"]
    _, _, plan, _ = _build_plan(bundle)
    total_cut = sum(b - a for a, b in plan.cuts)
    assert total_cut / (end - start) <= tighten.MAX_REMOVED_SHARE + EPS


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=tighten_bundle_st(min_words=1))
def test_T4_words_survive(bundle: dict[str, Any]) -> None:
    clamped, _, plan, _ = _build_plan(bundle)
    for w in clamped:
        ws, we = float(w["start"]), float(w["end"])
        for ca, cb in plan.cuts:
            assert min(we, cb) - max(ws, ca) <= EPS
        assert any(ka - EPS <= ws and we <= kb + EPS for ka, kb in plan.keep_ranges)


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=tighten_bundle_st(require_curve=True, min_words=2))
def test_T5_cuts_are_silence(bundle: dict[str, Any]) -> None:
    start, end = bundle["start"], bundle["end"]
    _, _, plan, curve = _build_plan(bundle)
    assert curve is not None
    runs = tighten.silent_runs(curve, start, end)
    half_keep = tighten.MID_WORDLESS_KEEP_S / 2.0
    max_merged_gap = tighten.SLIVER_MIN_S - 2.0 * tighten.EDGE_PAD_S + EPS
    checked_cuts = 0
    for p in plan.pauses:
        if p.why == "wordless_trimmed":
            assert len(p.cuts) == 1
            ca, cb = p.cuts[0]
            assert abs(ca - (p.start + half_keep)) <= EPS
            assert abs(cb - (p.end - half_keep)) <= EPS
            assert abs(((p.end - p.start) - (cb - ca)) - tighten.MID_WORDLESS_KEEP_S) <= EPS
            checked_cuts += 1
        elif p.why == "cut_partial":
            pause_runs = [
                (r0, r1) for r0, r1 in runs if r1 > p.start + EPS and r0 < p.end - EPS
            ]
            for ca, cb in p.cuts:
                if not any(r0 - EPS <= ca and cb <= r1 + EPS for r0, r1 in runs):
                    first_idx = next(
                        (
                            i
                            for i, (r0, r1) in enumerate(pause_runs)
                            if r0 - EPS <= ca <= r1 + EPS
                        ),
                        None,
                    )
                    last_idx = next(
                        (
                            i
                            for i, (r0, r1) in enumerate(pause_runs)
                            if r0 - EPS <= cb <= r1 + EPS
                        ),
                        None,
                    )
                    assert first_idx is not None and last_idx is not None
                    assert first_idx < last_idx
                    assert ca >= pause_runs[first_idx][0] - EPS
                    assert cb <= pause_runs[last_idx][1] + EPS
                    for k in range(first_idx, last_idx):
                        assert pause_runs[k + 1][0] - pause_runs[k][1] < max_merged_gap
                checked_cuts += 1
        else:
            for ca, cb in p.cuts:
                assert any(r0 - EPS <= ca and cb <= r1 + EPS for r0, r1 in runs)
                checked_cuts += 1
    assert checked_cuts == len(plan.cuts)


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=tighten_bundle_st())
def test_T6_pauses_accounted_for(bundle: dict[str, Any]) -> None:
    _, pauses, plan, _ = _build_plan(bundle)
    assert len(plan.pauses) == len(pauses)
    for p in plan.pauses:
        assert isinstance(p.why, str)
        assert p.why in DOCUMENTED_PAUSE_WHYS

    flat_pause_cuts = [[float(a), float(b)] for p in plan.pauses for a, b in p.cuts]
    assert len(flat_pause_cuts) == len(plan.cuts)
    for (pa, pb), (ca, cb) in zip(flat_pause_cuts, plan.cuts):
        assert abs(pa - ca) <= EPS
        assert abs(pb - cb) <= EPS


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=tighten_bundle_st())
def test_T7_determinism(bundle: dict[str, Any]) -> None:
    _, _, plan1, _ = _build_plan(copy.deepcopy(bundle))
    _, _, plan2, _ = _build_plan(copy.deepcopy(bundle))
    assert plan1 == plan2
    assert plan1.to_json() == plan2.to_json()


@st.composite
def no_qualifying_pause_bundle_st(draw: st.DrawFn) -> dict[str, Any]:
    start, end = draw(windows_st())
    n_words = draw(st.integers(min_value=0, max_value=20))
    words: list[dict[str, Any]] = []
    cur = round(
        start
        + draw(
            st.one_of(
                st.just(0.0),
                st.floats(min_value=0.0, max_value=2.0, allow_nan=False, allow_infinity=False),
            )
        ),
        4,
    )
    for i in range(n_words):
        if cur >= end - 0.06:
            break
        dur = min(
            round(
                draw(
                    st.floats(
                        min_value=0.06,
                        max_value=tighten.LONG_WORD_S,
                        allow_nan=False,
                        allow_infinity=False,
                    )
                ),
                4,
            ),
            round(end - cur, 4),
        )
        if dur < 0.05:
            break
        w_end = round(cur + dur, 4)
        words.append({"word": f"w{i}", "start": cur, "end": w_end})
        cur = w_end
        if i + 1 < n_words:
            in_opening = (cur - start) < tighten.OPENING_S - 1e-9
            max_gap = (
                tighten.OPENING_MIN_CUT_GAP_S - 0.002
                if in_opening
                else tighten.MIN_CUT_GAP_S - 0.002
            )
            gap = round(
                draw(
                    st.one_of(
                        st.just(0.0),
                        st.just(max_gap),
                        st.floats(
                            min_value=0.0,
                            max_value=max_gap,
                            allow_nan=False,
                            allow_infinity=False,
                        ),
                    )
                ),
                4,
            )
            cur = round(cur + gap, 4)

    curve_spec = draw(curve_spec_st(end)) if draw(st.booleans()) else None
    events = draw(events_in_window_st(start, end))
    return {
        "start": start,
        "end": end,
        "words": words,
        "curve_spec": curve_spec,
        "events": events,
        "keep_ids": [],
        "use_loudness": False,
        "loud_spans": [],
        "default_db": -50.0,
    }


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=no_qualifying_pause_bundle_st())
def test_T8_no_silence_no_change(bundle: dict[str, Any]) -> None:
    start, end = bundle["start"], bundle["end"]
    _, pauses, plan, _ = _build_plan(bundle)
    assert pauses == []
    assert plan.cuts == []
    assert len(plan.keep_ranges) == 1
    assert abs(plan.keep_ranges[0][0] - start) <= EPS
    assert abs(plan.keep_ranges[0][1] - end) <= EPS


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(
    bundle=tighten_bundle_st(),
    fracs=st.lists(
        st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
        min_size=2,
        max_size=15,
    ),
)
def test_T9_time_map(bundle: dict[str, Any], fracs: list[float]) -> None:
    start, end = bundle["start"], bundle["end"]
    _, _, plan, _ = _build_plan(bundle)

    assert abs(tighten.to_output_time(start, plan) - 0.0) <= EPS
    assert abs(tighten.to_output_time(end, plan) - plan.duration) <= EPS

    probe_times = {start, end}
    for f in fracs:
        probe_times.add(start + f * (end - start))
    for a, b in plan.keep_ranges:
        probe_times.update((a, b, 0.5 * (a + b)))
    for a, b in plan.cuts:
        probe_times.update((a, b, 0.5 * (a + b)))

    ordered = sorted(t for t in probe_times if start <= t <= end)
    mapped = [tighten.to_output_time(t, plan) for t in ordered]
    for i in range(len(ordered)):
        for j in range(i, len(ordered)):
            dt = ordered[j] - ordered[i]
            do = mapped[j] - mapped[i]
            assert do >= -EPS
            assert do <= dt + EPS


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=tighten_bundle_st())
def test_W1_longest_wordless_bounds(bundle: dict[str, Any]) -> None:
    clamped, _, plan, _ = _build_plan(bundle)
    lw, _ = tighten.longest_wordless(clamped, plan, events=bundle["events"])
    assert 0.0 <= lw <= plan.duration + EPS

    non_speech_events = [
        (float(ev["start"]), float(ev["end"]))
        for ev in bundle["events"]
        if ev.get("type") != "pause"
    ]
    tagged = [
        {**w, "_src_start": float(w["start"]), "_src_end": float(w["end"])}
        for w in clamped
    ]
    kept_words = tighten.remap_words(tagged, plan)
    max_kept_gap = max(
        (
            float(kept_words[i + 1]["start"]) - float(kept_words[i]["end"])
            for i in range(len(kept_words) - 1)
            if not any(
                min(kept_words[i + 1]["_src_start"], ev_end)
                > max(kept_words[i]["_src_end"], ev_start)
                for ev_start, ev_end in non_speech_events
            )
        ),
        default=0.0,
    )
    assert lw + EPS >= max_kept_gap


@st.composite
def bundle_with_wordless_stretch_st(draw: st.DrawFn) -> tuple[dict[str, Any], float, float]:
    start, end = draw(windows_st())
    mid_a = round(
        start
        + draw(st.floats(min_value=0.3, max_value=1.5, allow_nan=False, allow_infinity=False)),
        3,
    )
    gap_len = round(
        draw(
            st.floats(
                min_value=0.4,
                max_value=min(15.0, end - start - 2.2),
                allow_nan=False,
                allow_infinity=False,
            )
        ),
        3,
    )
    w0 = {"word": "first", "start": round(start + 0.05, 3), "end": mid_a}
    w1_start = round(mid_a + gap_len, 3)
    w1 = {"word": "second", "start": w1_start, "end": round(min(end, w1_start + 0.35), 3)}
    extra = draw(words_in_window_st(w1["end"], end, min_words=0, max_words=6))
    words = [w0, w1] + [w for w in extra if float(w["start"]) >= w1["end"]]
    curve_spec = draw(curve_spec_st(end)) if draw(st.booleans()) else None
    f1 = draw(st.floats(min_value=0.05, max_value=0.55, allow_nan=False, allow_infinity=False))
    f2 = draw(
        st.floats(min_value=f1 + 0.05, max_value=0.95, allow_nan=False, allow_infinity=False)
    )
    bundle = {
        "start": start,
        "end": end,
        "words": words,
        "curve_spec": curve_spec,
        "events": [],
        "keep_ids": sorted(draw(st.sets(st.sampled_from(["p1", "p2"]), max_size=2))),
        "use_loudness": False,
        "loud_spans": [],
        "default_db": -50.0,
    }
    return bundle, f1, f2


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(item=bundle_with_wordless_stretch_st())
def test_W2_adding_word_never_increases_longest_wordless(
    item: tuple[dict[str, Any], float, float],
) -> None:
    bundle, f1, f2 = item
    clamped, _, plan, _ = _build_plan(bundle)
    lw_before, src_start = tighten.longest_wordless(clamped, plan, events=bundle["events"])
    if lw_before <= EPS:
        return

    stretch_pair: tuple[float, float] | None = None
    for i in range(len(clamped) - 1):
        a = float(clamped[i]["end"])
        b = float(clamped[i + 1]["start"])
        if abs(a - src_start) <= 1e-6 and b > a:
            stretch_pair = (a, b)
            break
    assert stretch_pair is not None
    sa, sb = stretch_pair
    new_word = {
        "word": "inserted",
        "start": sa + f1 * (sb - sa),
        "end": sa + f2 * (sb - sa),
    }
    updated_words = sorted(
        [*clamped, new_word], key=lambda w: (float(w["start"]), float(w["end"]))
    )
    lw_after, _ = tighten.longest_wordless(updated_words, plan, events=bundle["events"])
    assert lw_after <= lw_before + EPS


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=tighten_bundle_st())
def test_W3_opening_cut_count_bounds(bundle: dict[str, Any]) -> None:
    _, _, plan, _ = _build_plan(bundle)
    count = tighten.opening_cut_count(plan)
    assert isinstance(count, int) and not isinstance(count, bool)
    assert 0 <= count <= len(plan.cuts)
