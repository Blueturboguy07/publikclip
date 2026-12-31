"""Unit and stage tests for Sections 3 and 4: opening pause threshold, rule order,
curve-based partial cuts, and Pause.to_json() cut field.

Written from ROUND-SPEC.md only.
"""

from __future__ import annotations

import importlib
import json

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_tighten_stage import (
    BRIEF_TEXT,
    CLEAN_FOLLOW,
    CLEAN_FOURTH,
    CLEAN_HOOK,
    CLEAN_THIRD,
    _FakeSpokenClient,
    _score_clip,
    make_sentence,
)


def _tighten():
    return importlib.import_module("publikclip_pipeline.autoclip_profile.tighten")


def _make_words(spans: list[tuple[str, float, float]], **extra) -> list[dict]:
    return [{"word": w, "start": s, "end": e, **extra} for w, s, e in spans]


def _make_curve(
    duration: float,
    *,
    grid_sec: float = 0.1,
    default_rms: float = 0.0,
    spans: list[tuple[float, float, float]] = (),
) -> dict:
    n = int(round(duration / grid_sec))
    rms = [default_rms] * n
    for s, e, val in spans:
        lo = max(0, int(s / grid_sec) - 1)
        hi = min(n, int(e / grid_sec) + 2)
        for i in range(lo, hi):
            mid = (i + 0.5) * grid_sec
            if s <= mid < e:
                rms[i] = val
    return {"grid_sec": grid_sec, "rms": rms}


def _pf(pause_obj, field: str):
    if isinstance(pause_obj, dict):
        return pause_obj[field]
    return getattr(pause_obj, field)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


def test_section3_and_4_constants():
    t = _tighten()
    assert t.OPENING_MIN_CUT_GAP_S == 0.3
    assert t.EDGE_PAD_S == 0.05


# ---------------------------------------------------------------------------
# Section 3: find_pauses opening threshold (0.3 s) vs later (0.55 s)
# ---------------------------------------------------------------------------


def test_find_pauses_opening_03_boundary_and_2s_cutoff():
    t = _tighten()

    # Inside opening (gap starts at 0.2 < 2.0):
    # - 0.29 s (0.20..0.49) -> NOT found.
    below_open = _make_words([("a", 0.0, 0.2), ("b", 0.49, 0.8)])
    assert t.find_pauses(below_open, 0.0, 5.0) == []

    # - Exact 0.30 s (0.20..0.50) -> FOUND.
    exact_open = _make_words([("a", 0.0, 0.2), ("b", 0.5, 0.8)])
    p_exact = t.find_pauses(exact_open, 0.0, 5.0)
    assert len(p_exact) == 1
    assert p_exact[0].id == "p1"
    assert p_exact[0].dur == pytest.approx(0.3)

    # - 0.40 s and 0.54 s inside opening -> FOUND.
    w_040 = _make_words([("a", 10.0, 10.4), ("b", 10.8, 11.2)])
    p_040 = t.find_pauses(w_040, 10.0, 15.0)
    assert len(p_040) == 1 and p_040[0].dur == pytest.approx(0.4)

    # Exact OPENING_S boundary (window start = 10.0, threshold at 12.0):
    # - 0.45 s starting at 11.99 (< 12.0) -> FOUND.
    w_before_cutoff = _make_words([("a", 10.0, 11.99), ("b", 12.44, 13.0)])
    assert len(t.find_pauses(w_before_cutoff, 10.0, 15.0)) == 1

    # - 0.45 s starting at 12.00 (== start + OPENING_S, NOT < OPENING_S) -> NOT found.
    w_at_cutoff = _make_words([("a", 10.0, 12.0), ("b", 12.45, 13.0)])
    assert t.find_pauses(w_at_cutoff, 10.0, 15.0) == []

    # - 0.54 s starting at 12.50 -> NOT found.
    w_late_054 = _make_words([("a", 10.0, 12.5), ("b", 13.04, 14.0)])
    assert t.find_pauses(w_late_054, 10.0, 15.0) == []

    # Sequential ids across opening short pauses and later normal pauses.
    mixed = _make_words([
        ("w0", 10.0, 10.3),
        ("w1", 10.65, 11.0),   # gap 0.35 s at 10.3 (< 12.0) -> p1
        ("w2", 11.50, 12.1),   # gap 0.50 s at 11.0 (< 12.0) -> p2
        ("w3", 12.55, 13.0),   # gap 0.45 s at 12.1 (>= 12.0) -> ignored
        ("w4", 13.80, 14.5),   # gap 0.80 s at 13.0 (>= 12.0) -> p3
    ])
    p_mixed = t.find_pauses(mixed, 10.0, 15.0)
    assert [p.id for p in p_mixed] == ["p1", "p2", "p3"]
    assert [round(p.dur, 2) for p in p_mixed] == [0.35, 0.50, 0.80]


def test_real_case_c_find_pauses_and_plan_cuts_unit():
    t = _tighten()
    words = _make_words([
        ("This", 1038.38, 1038.60),
        ("is", 1038.78, 1039.10),
        ("unbelievable.", 1039.64, 1040.52),
        ("Can", 1041.64, 1041.80),
        ("tail", 1041.90, 1052.00),
    ])
    curve = _make_curve(
        1055.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[
            (1038.3, 1039.1, 0.1),
            (1039.6, 1040.5, 0.1),
            (1041.6, 1052.0, 0.1),
        ],
    )
    pauses = t.find_pauses(words, 1038.375, 1052.0)
    assert [p.id for p in pauses] == ["p1", "p2"]
    assert pauses[0].dur == pytest.approx(0.54)
    assert pauses[1].dur == pytest.approx(1.12)

    plan = t.plan_cuts(pauses, 1038.375, 1052.0, curve=curve)
    assert [(_pf(p, "id"), _pf(p, "kept"), _pf(p, "why")) for p in plan.pauses] == [
        ("p1", False, "cut"),
        ("p2", False, "cut"),
    ]
    assert list(plan.cuts[0]) == pytest.approx([1039.22, 1039.52])
    assert plan.cuts[0][1] - plan.cuts[0][0] == pytest.approx(0.30)
    assert list(plan.cuts[1]) == pytest.approx([1040.64, 1041.52])
    assert plan.cuts[1][1] - plan.cuts[1][0] == pytest.approx(0.88)


# ---------------------------------------------------------------------------
# Section 4: rule order (event > planned > curve / loudness)
# ---------------------------------------------------------------------------


def test_plan_cuts_rule_order_event_over_planned_over_curve_and_loudness():
    t = _tighten()
    words = _make_words([
        ("open_a", 0.0, 0.5),
        ("open_b", 1.5, 2.5),  # p1: [0.5, 1.5] inside opening (< 2.0)
        ("late", 3.5, 8.0),    # p2: [2.5, 3.5] after opening (>= 2.0)
    ])
    pauses = t.find_pauses(words, 0.0, 8.0)
    loud_curve = _make_curve(10.0, default_rms=0.1)
    silent_curve = _make_curve(10.0, default_rms=0.0)

    # Rule 1 (event) beats Rule 2 (planned) and Rule 3 (loud curve).
    p_ev = t.plan_cuts(
        pauses,
        0.0,
        8.0,
        events=[{"type": "laugh", "start": 2.5, "end": 3.4}],
        keep_ids=("p2",),
        curve=loud_curve,
    )
    assert _pf(p_ev.pauses[1], "why") == "event"

    # Rule 2 (planned, >= OPENING_S) beats Rule 3 (loud curve -> not_silent).
    p_plan_curve = t.plan_cuts(pauses, 0.0, 8.0, keep_ids=("p1", "p2"), curve=loud_curve)
    # p1 starts inside opening -> NOT kept as planned -> falls through to curve -> not_silent.
    assert _pf(p_plan_curve.pauses[0], "why") == "not_silent"
    # p2 starts >= OPENING_S -> kept as planned even though curve is loud!
    assert _pf(p_plan_curve.pauses[1], "why") == "planned"

    # Rule 2 (planned, >= OPENING_S) beats Rule 4 (loudness callable -> not_silent).
    p_plan_loud = t.plan_cuts(
        pauses,
        0.0,
        8.0,
        keep_ids=("p2",),
        loudness=lambda _a, _b: -20.0,
    )
    assert _pf(p_plan_loud.pauses[1], "why") == "planned"

    # Inside opening: keep_ids cannot keep p1 when curve is silent -> cut.
    p_open_silent = t.plan_cuts(pauses, 0.0, 8.0, keep_ids=("p1",), curve=silent_curve)
    assert _pf(p_open_silent.pauses[0], "kept") is False
    assert _pf(p_open_silent.pauses[0], "why") == "cut"


# ---------------------------------------------------------------------------
# Section 4: full coverage vs partial cuts, padding, thresholds, real cases
# ---------------------------------------------------------------------------


def test_plan_cuts_full_coverage_within_one_frame_vs_mid_gap_sound():
    t = _tighten()
    # Pause [3.05, 4.95] (dur 1.90 s).
    words = _make_words([("a", 0.0, 3.05), ("b", 4.95, 10.0)])
    pauses = t.find_pauses(words, 0.0, 10.0)

    # Frame [3.0, 3.1) and [4.9, 5.0) are loud (word bleed), plus a 0.1 s blip at [4.0, 4.1):
    # silent_runs returns [[3.1, 4.9]], within 0.05 <= 0.1 (one frame) of both pause edges
    # -> full cut [3.05 + 0.12, 4.95 - 0.12], why="cut".
    c_full = _make_curve(
        10.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[(3.0, 3.1, 0.1), (4.0, 4.1, 0.1), (4.9, 5.0, 0.1)],
    )
    plan_full = t.plan_cuts(pauses, 0.0, 10.0, curve=c_full)
    assert _pf(plan_full.pauses[0], "why") == "cut"
    assert list(plan_full.cuts[0]) == pytest.approx([3.17, 4.83])

    # Sound of 0.5 s in the middle ([3.5, 4.0]): two silent runs [3.05, 3.5] (0.45 s) and
    # [4.0, 4.95] (0.95 s). Does NOT cover the whole pause -> cut_partial on longest run [4.0, 4.95]!
    c_mid = _make_curve(10.0, grid_sec=0.1, default_rms=0.0, spans=[(3.5, 4.0, 0.1)])
    plan_mid = t.plan_cuts(pauses, 0.0, 10.0, curve=c_mid)
    assert _pf(plan_mid.pauses[0], "why") == "cut_partial"
    assert list(plan_mid.cuts[0]) == pytest.approx([4.05, 4.83])


def test_plan_cuts_real_case_b_partial_cut_with_blip():
    t = _tighten()
    # Real case B: gap 1049.119 to 1051.941 with sound for the first 1.1 s (1049.1..1050.2),
    # then silent to the end except one loud frame (1051.0..1051.1).
    words = _make_words([
        ("before", 1040.0, 1049.119),
        ("after", 1051.941, 1060.0),
    ])
    curve = _make_curve(
        1062.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[
            (1040.0, 1050.2, 0.1),
            (1051.0, 1051.1, 0.05),
            (1052.0, 1060.0, 0.1),
        ],
    )
    pauses = t.find_pauses(words, 1040.0, 1060.0)
    plan = t.plan_cuts(pauses, 1040.0, 1060.0, curve=curve)

    assert len(plan.pauses) == 1
    p0 = plan.pauses[0]
    assert _pf(p0, "kept") is False
    assert _pf(p0, "why") == "cut_partial"
    assert len(plan.cuts) == 1
    # Run is [1050.2, 1051.941]: left borders sound (+0.05 -> 1050.25), right at pause edge (-0.12 -> 1051.821).
    assert list(plan.cuts[0]) == pytest.approx([1050.25, 1051.821], abs=0.01)
    assert list(plan.cuts[0]) == pytest.approx([1050.27, 1051.82], abs=0.05)
    p0_j = p0.to_json()
    assert "cut" not in p0_j
    assert p0_j.get("cuts") == [[1050.25, 1051.821]]


def test_plan_cuts_partial_padding_all_geometries_and_longest_run():
    t = _tighten()
    # Window [0.0, 30.0] with 4 pauses after OPENING_S:
    # - p1 [3.0, 6.0]: silent [3.0, 4.2], loud [4.2, 6.0] -> WORD_PAD left, EDGE_PAD right: [3.12, 4.15]
    # - p2 [8.0, 11.0]: loud [8.0, 9.5], silent [9.5, 11.0] -> EDGE_PAD left, WORD_PAD right: [9.55, 10.88]
    # - p3 [13.0, 17.0]: loud [13.0, 14.0], silent [14.0, 15.5], loud [15.5, 17.0] -> EDGE_PAD both: [14.05, 15.45]
    # - p4 [19.0, 24.0]: silent [19.0, 19.8] (0.8s), loud [19.8, 20.5], silent [20.5, 22.5] (2.0s), loud [22.5, 24.0]
    #   -> every run >= MIN_CUT_GAP_S is cut: [19.12, 19.75] and [20.55, 22.45]
    words = _make_words([
        ("w0", 0.0, 3.0),
        ("w1", 6.0, 8.0),
        ("w2", 11.0, 13.0),
        ("w3", 17.0, 19.0),
        ("w4", 24.0, 30.0),
    ])
    curve = _make_curve(
        32.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[
            (0.0, 3.0, 0.1),
            (4.2, 9.5, 0.1),
            (11.0, 14.0, 0.1),
            (15.5, 19.0, 0.1),
            (19.8, 20.5, 0.1),
            (22.5, 30.0, 0.1),
        ],
    )
    plan = t.plan_cuts(t.find_pauses(words, 0.0, 30.0), 0.0, 30.0, curve=curve)
    assert [_pf(p, "why") for p in plan.pauses] == [
        "cut_partial",
        "cut_partial",
        "cut_partial",
        "cut_partial",
    ]
    expected_cuts = [
        [3.12, 4.15],
        [9.55, 10.88],
        [14.05, 15.45],
        [19.12, 19.75],
        [20.55, 22.45],
    ]
    assert len(plan.cuts) == len(expected_cuts)
    for got, exp in zip(plan.cuts, expected_cuts):
        assert list(got) == pytest.approx(exp)
    assert plan.pauses[3].to_json()["cuts"] == [[19.12, 19.75], [20.55, 22.45]]


def test_plan_cuts_partial_one_frame_edge_tolerance_uses_word_pad():
    t = _tighten()
    # Pause [5.05, 8.0]: frame [5.0, 5.1) is loud, [5.1, 6.5) is silent, [6.5, 8.0) is loud.
    # Run is [5.1, 6.5]: left edge 5.1 is 0.05 <= 0.1 (one frame) from pause.start 5.05
    # -> shortened by WORD_PAD_S (0.12) to 5.22, right edge by EDGE_PAD_S (0.05) to 6.45.
    words = _make_words([("a", 0.0, 5.05), ("b", 8.0, 12.0)])
    curve = _make_curve(
        13.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[(0.0, 5.1, 0.1), (6.5, 12.0, 0.1)],
    )
    plan = t.plan_cuts(t.find_pauses(words, 0.0, 12.0), 0.0, 12.0, curve=curve)
    assert _pf(plan.pauses[0], "why") == "cut_partial"
    assert list(plan.cuts[0]) == pytest.approx([5.22, 6.45])


def test_plan_cuts_partial_thresholds_opening_vs_later():
    t = _tighten()
    # Window [0.0, 15.0]:
    # - p1 [0.5, 1.5] (opening): loud [0.5, 1.1], silent [1.1, 1.5] (0.40 s >= 0.30, < 0.55) -> cut_partial!
    # - p2 [3.0, 5.0] (later): loud [3.0, 4.5], silent [4.5, 5.0] (0.50 s < 0.55) -> not_silent!
    # - p3 [7.0, 9.0] (later): loud [7.0, 8.4], silent [8.4, 9.0] (0.60 s >= 0.55) -> cut_partial!
    words = _make_words([
        ("w0", 0.0, 0.5),
        ("w1", 1.5, 3.0),
        ("w2", 5.0, 7.0),
        ("w3", 9.0, 15.0),
    ])
    curve = _make_curve(
        16.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[
            (0.0, 1.1, 0.1),
            (1.5, 4.5, 0.1),
            (5.0, 8.4, 0.1),
            (9.0, 15.0, 0.1),
        ],
    )
    plan = t.plan_cuts(t.find_pauses(words, 0.0, 15.0), 0.0, 15.0, curve=curve)
    assert [_pf(p, "why") for p in plan.pauses] == ["cut_partial", "not_silent", "cut_partial"]
    assert list(plan.cuts[0]) == pytest.approx([1.15, 1.38])
    assert list(plan.cuts[1]) == pytest.approx([8.45, 8.88])


def test_plan_cuts_real_case_loud_gap_with_short_dips_not_silent():
    t = _tighten()
    # Real case: loud throughout (~ -22 dB) with silent dips shorter than 0.3 s -> kept, not_silent.
    amp_minus_22 = 10.0 ** (-22.0 / 20.0)
    words = _make_words([("a", 0.0, 3.0), ("b", 6.0, 12.0)])
    curve = _make_curve(
        13.0,
        grid_sec=0.1,
        default_rms=amp_minus_22,
        spans=[(3.4, 3.5, 0.0), (4.2, 4.4, 0.0), (5.1, 5.2, 0.0)],
    )
    plan = t.plan_cuts(t.find_pauses(words, 0.0, 12.0), 0.0, 12.0, curve=curve)
    assert _pf(plan.pauses[0], "kept") is True
    assert _pf(plan.pauses[0], "why") == "not_silent"
    assert plan.cuts == []
    assert "cuts" not in plan.pauses[0].to_json()
    assert "cut" not in plan.pauses[0].to_json()


# ---------------------------------------------------------------------------
# Controls: curve vs loudness, no curve falls back to today's behaviour
# ---------------------------------------------------------------------------


def test_plan_cuts_curve_takes_rule3_over_loudness():
    t = _tighten()
    words = _make_words([("a", 0.0, 3.0), ("b", 5.0, 10.0)])
    pauses = t.find_pauses(words, 0.0, 10.0)
    silent_curve = _make_curve(11.0, default_rms=0.0)

    # With a valid curve, rule 3 applies and loudness callable does not block the cut.
    plan = t.plan_cuts(
        pauses,
        0.0,
        10.0,
        loudness=lambda _a, _b: -10.0,
        curve=silent_curve,
    )
    assert _pf(plan.pauses[0], "kept") is False
    assert _pf(plan.pauses[0], "why") == "cut"


def test_control_plan_cuts_without_curve_arg_behaves_as_before():
    t = _tighten()
    words = _make_words([("a", 0.0, 3.0), ("b", 5.0, 10.0)])
    pauses = t.find_pauses(words, 0.0, 10.0)

    p_loud = t.plan_cuts(pauses, 0.0, 10.0, loudness=lambda _a, _b: -25.0)
    assert _pf(p_loud.pauses[0], "kept") is True
    assert _pf(p_loud.pauses[0], "why") == "not_silent"

    p_quiet = t.plan_cuts(pauses, 0.0, 10.0, loudness=lambda _a, _b: -50.0)
    assert _pf(p_quiet.pauses[0], "kept") is False
    assert _pf(p_quiet.pauses[0], "why") == "cut"
    assert list(p_quiet.cuts[0]) == pytest.approx([3.12, 4.88])


@pytest.mark.parametrize(
    "curve",
    [
        None,
        {},
        {"grid_sec": 0.1, "rms": []},
        {"grid_sec": 0.0, "rms": [0.0] * 100},
    ],
    ids=["none", "empty_dict", "empty_rms", "zero_grid"],
)
def test_plan_cuts_missing_or_empty_curve_falls_back_to_loudness(curve):
    t = _tighten()
    words = _make_words([("a", 0.0, 3.0), ("b", 5.0, 10.0)])
    pauses = t.find_pauses(words, 0.0, 10.0)

    p_loud = t.plan_cuts(pauses, 0.0, 10.0, loudness=lambda _a, _b: -25.0, curve=curve)
    assert _pf(p_loud.pauses[0], "kept") is True
    assert _pf(p_loud.pauses[0], "why") == "not_silent"

    p_quiet = t.plan_cuts(pauses, 0.0, 10.0, loudness=lambda _a, _b: -50.0, curve=curve)
    assert _pf(p_quiet.pauses[0], "kept") is False
    assert _pf(p_quiet.pauses[0], "why") == "cut"
    assert list(p_quiet.cuts[0]) == pytest.approx([3.12, 4.88])


# ---------------------------------------------------------------------------
# Empty cut after padding, guards on partial cuts, and Pause.to_json()
# ---------------------------------------------------------------------------


def test_plan_cuts_empty_cut_after_padding_and_guards_on_partial_cuts():
    t = _tighten()

    # 1) Pause whose cut is empty after padding -> kept with why="short_island", no "cuts" key.
    tiny = [t.Pause(id="p1", start=3.0, end=3.24, dur=0.24)]
    p_tiny = t.plan_cuts(tiny, 0.0, 10.0, curve=_make_curve(11.0, default_rms=0.0))
    assert _pf(p_tiny.pauses[0], "kept") is True
    assert _pf(p_tiny.pauses[0], "why") == "short_island"
    assert p_tiny.cuts == []
    assert "cuts" not in p_tiny.pauses[0].to_json()
    assert "cut" not in p_tiny.pauses[0].to_json()

    # 2) Island guard works on partial cuts:
    # p1 [3.0, 4.5]: loud [3.0, 3.7], silent [3.7, 4.5] -> cut [3.75, 4.38] (len 0.63).
    # tiny word [4.5, 4.6] (0.10 s).
    # p2 [4.6, 6.2]: silent [4.6, 6.2] -> cut [4.72, 6.08] (len 1.36).
    # Kept stretch [4.38, 4.72] is 0.34 s < 0.40 s -> shorter cut (p1) undone as short_island!
    w_island = _make_words([
        ("a", 0.0, 3.0),
        ("uh", 4.5, 4.6),
        ("b", 6.2, 12.0),
    ])
    c_island = _make_curve(
        13.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[(0.0, 3.7, 0.1), (4.5, 4.6, 0.1), (6.2, 12.0, 0.1)],
    )
    plan_isl = t.plan_cuts(t.find_pauses(w_island, 0.0, 12.0), 0.0, 12.0, curve=c_island)
    assert [_pf(p, "why") for p in plan_isl.pauses] == ["short_island", "cut"]
    assert "cuts" not in plan_isl.pauses[0].to_json()
    assert "cut" not in plan_isl.pauses[0].to_json()
    assert "cuts" in plan_isl.pauses[1].to_json()
    assert "cut" not in plan_isl.pauses[1].to_json()

    # 3) Share cap works on partial cuts:
    # Window [0.0, 10.0], cap = 3.50 s.
    # Pause [2.0, 7.0], loud [2.0, 3.0], silent [3.0, 7.0] -> cut [3.05, 6.88] = 3.83 s > 3.50 s.
    w_cap = _make_words([("a", 0.0, 2.0), ("b", 7.0, 10.0)])
    c_cap = _make_curve(11.0, grid_sec=0.1, default_rms=0.0, spans=[(0.0, 3.0, 0.1), (7.0, 10.0, 0.1)])
    plan_cap = t.plan_cuts(t.find_pauses(w_cap, 0.0, 10.0), 0.0, 10.0, curve=c_cap)
    assert _pf(plan_cap.pauses[0], "kept") is True
    assert _pf(plan_cap.pauses[0], "why") == "share_cap"
    assert plan_cap.cuts == []
    assert "cuts" not in plan_cap.pauses[0].to_json()
    assert "cut" not in plan_cap.pauses[0].to_json()


def test_pause_to_json_cut_key_present_only_when_cut_and_rounded():
    t = _tighten()
    words = _make_words([
        ("w0", 0.0, 2.1234),
        ("w1", 3.4567, 5.0),      # p1: full cut
        ("w2", 7.6543, 9.0),      # p2: partial cut
        ("w3", 10.2, 11.5),       # p3: event
        ("w4", 12.7, 14.0),       # p4: planned (1.2 s silent -> planned_trimmed with curve)
        ("w5", 15.2, 20.0),       # p5: not_silent
    ])
    curve = _make_curve(
        22.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[
            (0.0, 2.1, 0.1),
            (3.5, 6.0, 0.1),      # p2 [5.0, 7.6543] loud 5.0..6.0, silent 6.0..7.6543 -> cut [6.05, 7.5343]
            (7.7, 9.0, 0.1),
            (10.2, 11.5, 0.1),
            (12.7, 20.0, 0.1),    # p5 [14.0, 15.2] loud throughout
        ],
    )
    events = [{"type": "laugh", "start": 9.0, "end": 10.2}]
    plan = t.plan_cuts(
        t.find_pauses(words, 0.0, 20.0),
        0.0,
        20.0,
        events=events,
        keep_ids=("p4",),
        curve=curve,
    )
    j = plan.to_json()
    by_id = {p["id"]: p for p in j["pauses"]}

    assert by_id["p1"]["why"] == "cut"
    assert "cut" not in by_id["p1"]
    assert by_id["p1"].get("cuts") == [[round(2.1234 + 0.12, 3), round(3.4567 - 0.12, 3)]]
    assert plan.pauses[0].to_json().get("cuts") == by_id["p1"]["cuts"]

    assert by_id["p2"]["why"] == "cut_partial"
    assert "cut" not in by_id["p2"]
    assert by_id["p2"].get("cuts") == [[round(6.0 + 0.05, 3), round(7.6543 - 0.12, 3)]]
    assert plan.pauses[1].to_json().get("cuts") == by_id["p2"]["cuts"]

    assert by_id["p4"]["kept"] is True
    assert by_id["p4"]["why"] == "planned_trimmed"
    assert "cut" not in by_id["p4"]
    assert by_id["p4"].get("cuts") == [[11.9, 12.3]]
    assert plan.pauses[3].to_json().get("cuts") == by_id["p4"]["cuts"]

    for pid, expected_why in [("p3", "event"), ("p5", "not_silent")]:
        assert by_id[pid]["why"] == expected_why
        assert "cuts" not in by_id[pid]
        assert "cut" not in by_id[pid]
        idx = int(pid[1:]) - 1
        assert "cuts" not in plan.pauses[idx].to_json()
        assert "cut" not in plan.pauses[idx].to_json()

    assert [by_id["p1"]["cuts"][0], by_id["p2"]["cuts"][0], by_id["p4"]["cuts"][0]] == j["cuts"]


# ---------------------------------------------------------------------------
# Stage integration: stage passes curve to plan_cuts (real case B) + controls
# ---------------------------------------------------------------------------


def _run_stage_custom(
    tmp_path,
    monkeypatch,
    words: list[dict],
    clips: list[dict],
    curve_data: dict | None,
    *,
    autoclip_opts: dict | None = None,
    run_tag: str = "run",
) -> dict:
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    client = _FakeSpokenClient()
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))

    media = sub / "game_show.mp4"
    media.write_bytes(b"")
    duration = max(max(c["end"] for c in clips) + 5.0, 45.0)
    events_prior: dict = {"timeline": []}
    if curve_data is not None:
        curves = sub / "curves.json"
        curves.write_text(json.dumps(curve_data))
        events_prior["curves_path"] = str(curves)

    opts = {
        "min_length_s": 8.0,
        "max_clips": 4,
        "two_layer_share": 0.0,
        "brief_text": BRIEF_TEXT,
            "paid_campaign": False,  # HS2: non-empty brief_text implies paid_campaign unless False.
        **(autoclip_opts or {}),
    }
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    word_end = float(words[-1]["end"]) if words else duration
    prior = {
        "ingest": {
            "media_path": str(media),
            "title": "Game Show Live",
            "probe": {"duration_sec": duration, "width": 1280, "height": 720},
        },
        "asr": {
            "mode": "speech",
            "segments": [{"start": 0.0, "end": word_end, "words": words}],
            "word_count": len(words),
        },
        "diarize": {"segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}]},
        "events": events_prior,
        "candidates": {
            "candidates": [
                {"start": c["start"], "end": c["end"], "curve_score": 0.8, "channel_scores": {}}
                for c in clips
            ]
        },
        "score": {"clips": clips},
    }
    ctx = queue._StageScopedContext(  # noqa: SLF001
        job=job,
        settings=settings,
        progress=lambda *_a: None,
        stage_name="autoclip",
        prior=prior,
    )
    return AutoclipStage().run(ctx)


def _build_real_case_b_stage_fixture() -> tuple[list[dict], dict, list[dict]]:
    """Build a clip containing the exact real case B gap: 1049.119 to 1051.941 (2.822 s)
    with 1.1 s of sound (1049.1..1050.2), then silent to 1051.941 except one loud frame."""
    s1, t1 = make_sentence(CLEAN_HOOK, 1040.0)
    s2, _ = make_sentence(CLEAN_FOLLOW, round(t1 + 0.10, 4))
    assert s2[-1]["end"] < 1049.1
    s2.append({"word": "Wait.", "start": 1048.85, "end": 1049.119, "_seg": 0})
    s3, t3 = make_sentence(CLEAN_THIRD, 1051.941)
    s4, t4 = make_sentence(CLEAN_FOURTH, round(t3 + 0.10, 4))
    words = s1 + s2 + s3 + s4
    clip_end = round(t4 + 0.2, 4)

    curve = _make_curve(
        clip_end + 5.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[
            (1040.0, 1050.2, 0.1),
            (1051.0, 1051.1, 0.05),
            (1051.9, clip_end, 0.1),
        ],
    )
    curve["arousal"] = list(curve["rms"])
    curve["arousal_grid_sec"] = curve["grid_sec"]
    clips = [_score_clip(1040.0, clip_end)]
    return words, curve, clips


def test_stage_passes_curve_for_partial_cut_real_case_b(tmp_path, monkeypatch):
    words, curve, clips = _build_real_case_b_stage_fixture()
    out_on = _run_stage_custom(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="partial_on",
    )
    u_on = out_on["units"]["0"]
    b_pauses = [p for p in u_on["tightening"]["pauses"] if abs(p["start"] - 1049.119) < 0.05]
    assert len(b_pauses) == 1
    assert b_pauses[0]["kept"] is False
    assert b_pauses[0]["why"] == "cut_partial"
    assert "cut" not in b_pauses[0]
    assert len(b_pauses[0]["cuts"]) == 1
    assert b_pauses[0]["cuts"][0] == pytest.approx([1050.25, 1051.821], abs=0.05)


def test_stage_control_real_case_b_tightening_off_changes_nothing(tmp_path, monkeypatch):
    words, curve, clips = _build_real_case_b_stage_fixture()
    out_off = _run_stage_custom(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        run_tag="partial_off",
    )
    u_off = out_off["units"]["0"]
    assert "tightening" not in u_off
    assert "keep_ranges" not in u_off
    assert u_off["duration"] == pytest.approx(u_off["end"] - u_off["start"], abs=0.02)


def test_stage_control_real_case_b_no_curve_behaves_as_before(tmp_path, monkeypatch):
    words, _curve, clips = _build_real_case_b_stage_fixture()
    out_noc = _run_stage_custom(
        tmp_path,
        monkeypatch,
        words,
        clips,
        {},
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="partial_no_curve",
    )
    u_noc = out_noc["units"]["0"]
    noc_pauses = [p for p in u_noc["tightening"]["pauses"] if abs(p["start"] - 1049.119) < 0.05]
    assert len(noc_pauses) == 1
    assert noc_pauses[0]["why"] == "cut"
