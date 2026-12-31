"""Pure unit tests for Section 1: autoclip_profile/tighten.py.

Written from ROUND-SPEC.md only.
"""

from __future__ import annotations

import importlib
import json

import pytest


def _tighten():
    return importlib.import_module("publikclip_pipeline.autoclip_profile.tighten")


def _pf(pause_obj, field: str):
    if isinstance(pause_obj, dict):
        return pause_obj[field]
    return getattr(pause_obj, field)


def _pairs(items) -> list[list[float]]:
    return [[float(a), float(b)] for a, b in items]


def _assert_pairs_approx(actual, expected) -> None:
    """Pair by pair approx compare (pytest.approx refuses nested lists)."""
    got = _pairs(actual)
    assert len(got) == len(expected), (got, expected)
    for g, e in zip(got, expected):
        assert g == pytest.approx(list(e)), (got, expected)


def _make_words(spans: list[tuple[str, float, float]], **extra) -> list[dict]:
    return [{"word": w, "start": s, "end": e, **extra} for w, s, e in spans]


# ---------------------------------------------------------------------------
# Constants and public exports
# ---------------------------------------------------------------------------


def test_constants_exact_values():
    t = _tighten()
    assert t.MIN_CUT_GAP_S == 0.55
    assert t.WORD_PAD_S == 0.12
    assert t.GAP_SILENCE_DBFS == -40.0
    assert t.MIN_KEEP_RANGE_S == 0.4
    assert t.MAX_REMOVED_SHARE == 0.35
    assert t.OPENING_S == 2.0


def test_public_symbols_present():
    t = _tighten()
    for name in (
        "Pause",
        "TightenPlan",
        "find_pauses",
        "plan_cuts",
        "to_output_time",
        "remap_words",
    ):
        assert hasattr(t, name), f"missing {name} on tighten module"


# ---------------------------------------------------------------------------
# find_pauses: filtering, boundaries, leading/trailing silence, sequential ids
# ---------------------------------------------------------------------------


def test_find_pauses_empty_and_single_word():
    t = _tighten()
    assert t.find_pauses([], 0.0, 10.0) == []
    assert t.find_pauses(_make_words([("solo", 2.0, 2.4)]), 0.0, 10.0) == []


def test_find_pauses_ignores_leading_and_trailing_silence():
    t = _tighten()
    # 3.0 s silence before first word and 4.0 s silence after last word: neither is a pause.
    words = _make_words([
        ("hello", 3.0, 3.4),
        ("there", 3.5, 3.9),
        ("friend", 5.0, 5.4),
    ])
    pauses = t.find_pauses(words, 0.0, 9.4)
    assert len(pauses) == 1
    p = pauses[0]
    assert isinstance(p, t.Pause)
    assert p.id == "p1"
    assert p.start == pytest.approx(3.9)
    assert p.end == pytest.approx(5.0)
    assert p.dur == pytest.approx(1.1)


def test_find_pauses_window_filtering_inclusive_and_straddling():
    t = _tighten()
    # Window is [10.0, 20.0].
    # - "before" (8.0..8.4) is outside.
    # - "straddle_in" (9.8..10.2) has start < 10.0 -> excluded; silence 10.0..11.5 is before
    #   the first counting word so NOT a pause.
    # - "at_start" (10.0..10.3) in a separate check below tests exact start == 10.0.
    # - "straddle_out" (19.8..20.2) has end > 20.0 -> excluded; silence after last counting
    #   word up to 20.0 is NOT a pause.
    words_straddle = _make_words([
        ("before", 8.0, 8.4),
        ("straddle_in", 9.8, 10.2),
        ("first", 11.5, 11.9),
        ("second", 12.8, 13.2),
        ("straddle_out", 19.8, 20.2),
        ("after", 21.0, 21.4),
    ])
    pauses = t.find_pauses(words_straddle, 10.0, 20.0)
    assert len(pauses) == 1
    assert pauses[0].id == "p1"
    assert pauses[0].start == pytest.approx(11.9)
    assert pauses[0].end == pytest.approx(12.8)
    assert pauses[0].dur == pytest.approx(0.9)

    # Exact boundary words (start == window_start and end == window_end) DO count.
    words_exact = _make_words([
        ("edge_left", 10.0, 10.5),
        ("mid", 11.5, 12.0),
        ("edge_right", 19.5, 20.0),
    ])
    pauses_exact = t.find_pauses(words_exact, 10.0, 20.0)
    assert [p.id for p in pauses_exact] == ["p1", "p2"]
    assert (pauses_exact[0].start, pauses_exact[0].end) == pytest.approx((10.5, 11.5))
    assert (pauses_exact[1].start, pauses_exact[1].end) == pytest.approx((12.0, 19.5))


def test_find_pauses_min_cut_gap_boundary_055():
    t = _tighten()
    # Gap starts at 2.01 (>= OPENING_S = 2.0), where MIN_CUT_GAP_S = 0.55 applies.
    # 2.56 - 2.01 >= 0.55 in IEEE-754 float: boundary must be included.
    exact = _make_words([("one", 0.0, 2.01), ("two", 2.56, 3.05)])
    p_exact = t.find_pauses(exact, 0.0, 5.0)
    assert len(p_exact) == 1
    assert p_exact[0].id == "p1"
    assert p_exact[0].dur == pytest.approx(0.55)

    # Just below 0.55 (2.559 - 2.01 = 0.549): must NOT be a pause after OPENING_S.
    below = _make_words([("one", 0.0, 2.01), ("two", 2.559, 3.05)])
    assert t.find_pauses(below, 0.0, 5.0) == []

    # Just past 0.55 (2.561 - 2.01 = 0.551): included.
    above = _make_words([("one", 0.0, 2.01), ("two", 2.561, 3.05)])
    p_above = t.find_pauses(above, 0.0, 5.0)
    assert len(p_above) == 1
    assert p_above[0].dur == pytest.approx(0.551)


def test_find_pauses_sequential_ids_past_ten():
    t = _tighten()
    spans: list[tuple[str, float, float]] = []
    cur = 0.0
    for i in range(12):
        spans.append((f"w{i}", cur, cur + 0.25))
        cur += 0.25 + 0.75  # 0.75 s gap between each pair -> 11 pauses
    pauses = t.find_pauses(_make_words(spans), 0.0, cur)
    assert [p.id for p in pauses] == [f"p{i}" for i in range(1, 12)]
    for a, b in zip(pauses, pauses[1:]):
        assert a.end < b.start


# ---------------------------------------------------------------------------
# plan_cuts: basic cuts, WORD_PAD_S, empty pauses, non-mutation
# ---------------------------------------------------------------------------


def test_plan_cuts_no_pauses_identity_plan():
    t = _tighten()
    plan = t.plan_cuts([], 5.0, 17.5)
    assert isinstance(plan, t.TightenPlan)
    assert plan.pauses == []
    assert plan.cuts == []
    assert _pairs(plan.keep_ranges) == [[5.0, 17.5]]
    assert plan.removed_s == pytest.approx(0.0)
    assert plan.duration == pytest.approx(12.5)
    j = plan.to_json()
    assert j["cuts_n"] == 0
    assert j["removed_s"] == 0.0
    assert j["removed_share"] == 0.0
    assert j["duration"] == 12.5
    assert j["keep_ranges"] == [[5.0, 17.5]]


def test_plan_cuts_word_pad_012_and_complement_keep_ranges():
    t = _tighten()
    # Window [0.0, 10.0], one 1.0 s pause [2.0, 3.0].
    # Cut is [2.12, 2.88] -> removes 0.76 s, keep_ranges [[0.0, 2.12], [2.88, 10.0]].
    words = _make_words([("start", 0.0, 2.0), ("next", 3.0, 5.0), ("end", 5.2, 10.0)])
    pauses = t.find_pauses(words, 0.0, 10.0)
    plan = t.plan_cuts(pauses, 0.0, 10.0)

    assert len(plan.pauses) == 1
    assert _pf(plan.pauses[0], "id") == "p1"
    assert _pf(plan.pauses[0], "kept") is False
    assert _pf(plan.pauses[0], "why") == "cut"

    assert len(plan.cuts) == 1
    assert plan.cuts[0][0] == pytest.approx(2.12)
    assert plan.cuts[0][1] == pytest.approx(2.88)
    assert len(plan.keep_ranges) == 2
    assert list(plan.keep_ranges[0]) == pytest.approx([0.0, 2.12])
    assert list(plan.keep_ranges[1]) == pytest.approx([2.88, 10.0])
    assert plan.removed_s == pytest.approx(0.76)
    assert plan.duration == pytest.approx(9.24)


def test_plan_cuts_minimum_pause_055_leaves_positive_cut_with_012_pad():
    t = _tighten()
    # 0.55 s pause [0.25, 0.80]: cut is [0.37, 0.68], width 0.31 s.
    words = _make_words([("a", 0.0, 0.25), ("b", 0.80, 4.0)])
    pauses = t.find_pauses(words, 0.0, 4.0)
    plan = t.plan_cuts(pauses, 0.0, 4.0)
    assert len(plan.cuts) == 1
    assert list(plan.cuts[0]) == pytest.approx([0.37, 0.68])
    assert plan.removed_s == pytest.approx(0.31)
    assert plan.duration == pytest.approx(3.69)


def test_plan_cuts_does_not_corrupt_reused_pauses_input():
    t = _tighten()
    words = _make_words([("a", 0.0, 2.5), ("b", 3.5, 6.0)])
    pauses = t.find_pauses(words, 0.0, 6.0)
    plan_cut = t.plan_cuts(pauses, 0.0, 6.0, keep_ids=())
    plan_kept = t.plan_cuts(pauses, 0.0, 6.0, keep_ids=("p1",))
    assert _pf(plan_cut.pauses[0], "kept") is False
    assert _pf(plan_cut.pauses[0], "why") == "cut"
    assert _pf(plan_kept.pauses[0], "kept") is True
    assert _pf(plan_kept.pauses[0], "why") == "planned"


# ---------------------------------------------------------------------------
# Per-pause keep rules: event, not_silent, planned, and priority order
# ---------------------------------------------------------------------------


def test_event_keep_boundary_more_than_half_and_pause_type_ignored():
    t = _tighten()
    # Pause p1 is [2.0, 3.0] (dur = 1.0, half = 0.5).
    words = _make_words([("setup", 0.0, 2.0), ("punch", 3.0, 6.0)])
    pauses = t.find_pauses(words, 0.0, 6.0)

    # Exact half (0.50 s overlap): NOT more than half -> cut.
    p_half = t.plan_cuts(pauses, 0.0, 6.0, events=[{"type": "laugh", "start": 2.0, "end": 2.5}])
    assert _pf(p_half.pauses[0], "kept") is False
    assert _pf(p_half.pauses[0], "why") == "cut"

    # Just past half (0.501 s overlap): kept with why="event".
    p_over = t.plan_cuts(pauses, 0.0, 6.0, events=[{"type": "laugh", "start": 2.0, "end": 2.501}])
    assert _pf(p_over.pauses[0], "kept") is True
    assert _pf(p_over.pauses[0], "why") == "event"
    assert p_over.cuts == []

    # Event of type "pause" covering 100% of the pause does NOT keep it.
    p_pause_ev = t.plan_cuts(pauses, 0.0, 6.0, events=[{"type": "pause", "start": 1.5, "end": 3.5}])
    assert _pf(p_pause_ev.pauses[0], "kept") is False
    assert _pf(p_pause_ev.pauses[0], "why") == "cut"


def test_event_coverage_clips_to_pause_and_unions_overlapping_events():
    t = _tighten()
    # Pause p1 is [2.0, 3.0] (dur = 1.0).
    words = _make_words([("a", 0.0, 2.0), ("b", 3.0, 6.0)])
    pauses = t.find_pauses(words, 0.0, 6.0)

    # Event [0.5, 2.4] is 1.9 s long overall, but only 0.4 s inside [2.0, 3.0] -> cut.
    p_clipped = t.plan_cuts(pauses, 0.0, 6.0, events=[{"type": "applause", "start": 0.5, "end": 2.4}])
    assert _pf(p_clipped.pauses[0], "kept") is False

    # Two disjoint non-pause events covering 0.3 + 0.3 = 0.6 > 0.5 -> kept ("event").
    p_disjoint = t.plan_cuts(
        pauses,
        0.0,
        6.0,
        events=[
            {"type": "laugh", "start": 2.0, "end": 2.3},
            {"type": "applause", "start": 2.6, "end": 2.9},
        ],
    )
    assert _pf(p_disjoint.pauses[0], "kept") is True
    assert _pf(p_disjoint.pauses[0], "why") == "event"

    # Two overlapping events [2.0, 2.4] and [2.1, 2.45]: raw sum is 0.75 > 0.5,
    # but actual union covered inside the pause is [2.0, 2.45] = 0.45 <= 0.5 -> cut.
    p_overlap = t.plan_cuts(
        pauses,
        0.0,
        6.0,
        events=[
            {"type": "laugh", "start": 2.0, "end": 2.4},
            {"type": "gasp", "start": 2.1, "end": 2.45},
        ],
    )
    assert _pf(p_overlap.pauses[0], "kept") is False
    assert _pf(p_overlap.pauses[0], "why") == "cut"


def test_loudness_boundary_minus_40_dbfs_and_none():
    t = _tighten()
    words = _make_words([("a", 0.0, 1.0), ("b", 2.0, 5.0)])
    pauses = t.find_pauses(words, 0.0, 5.0)
    seen_args: list[tuple[float, float]] = []

    def loud_exact(a: float, b: float) -> float:
        seen_args.append((a, b))
        return -40.0

    # Exactly -40.0 dBFS is NOT greater than GAP_SILENCE_DBFS -> cut.
    p_exact = t.plan_cuts(pauses, 0.0, 5.0, loudness=loud_exact)
    assert seen_args == [(1.0, 2.0)]
    assert _pf(p_exact.pauses[0], "kept") is False
    assert _pf(p_exact.pauses[0], "why") == "cut"

    # Just above -40.0 dBFS (-39.99): kept with why="not_silent".
    p_above = t.plan_cuts(pauses, 0.0, 5.0, loudness=lambda a, b: -39.99)
    assert _pf(p_above.pauses[0], "kept") is True
    assert _pf(p_above.pauses[0], "why") == "not_silent"
    assert p_above.cuts == []

    # loudness returning None means unknown and does NOT keep.
    p_unknown = t.plan_cuts(pauses, 0.0, 5.0, loudness=lambda a, b: None)
    assert _pf(p_unknown.pauses[0], "kept") is False
    assert _pf(p_unknown.pauses[0], "why") == "cut"


def test_planned_keep_opening_2s_boundary_and_unknown_ids():
    t = _tighten()
    # Window [10.0, 22.0], OPENING_S = 2.0 -> threshold is pause.start >= 12.0.
    # p1 starts at 11.99 (1.99 s after start -> inside opening 2.0 s, NEVER kept as planned).
    # p2 starts at 12.00 (2.00 s after start -> exact boundary, kept as planned).
    words_199 = _make_words([("w1", 10.0, 11.99), ("w2", 12.80, 16.0)])
    p_199 = t.plan_cuts(
        t.find_pauses(words_199, 10.0, 16.0),
        10.0,
        16.0,
        keep_ids=("p1", "p99"),
    )
    assert _pf(p_199.pauses[0], "kept") is False
    assert _pf(p_199.pauses[0], "why") == "cut"

    words_200 = _make_words([("w1", 10.0, 12.0), ("w2", 12.80, 16.0)])
    p_200 = t.plan_cuts(
        t.find_pauses(words_200, 10.0, 16.0),
        10.0,
        16.0,
        keep_ids=("p1", "unknown_id"),
    )
    assert _pf(p_200.pauses[0], "kept") is True
    assert _pf(p_200.pauses[0], "why") == "planned"
    assert p_200.cuts == []


def test_reason_precedence_event_over_planned_over_not_silent():
    t = _tighten()
    words = _make_words([("w1", 0.0, 2.5), ("w2", 3.5, 6.0)])
    pauses = t.find_pauses(words, 0.0, 6.0)

    # All three match -> "event" wins (rule 1).
    plan_all = t.plan_cuts(
        pauses,
        0.0,
        6.0,
        events=[{"type": "laugh", "start": 2.5, "end": 3.3}],
        loudness=lambda a, b: -20.0,
        keep_ids=("p1",),
    )
    assert _pf(plan_all.pauses[0], "kept") is True
    assert _pf(plan_all.pauses[0], "why") == "event"

    # Loudness + planned match (no event) -> "planned" wins (rule 2 precedes rules 3 and 4).
    plan_two = t.plan_cuts(
        pauses,
        0.0,
        6.0,
        loudness=lambda a, b: -25.0,
        keep_ids=("p1",),
    )
    assert _pf(plan_two.pauses[0], "kept") is True
    assert _pf(plan_two.pauses[0], "why") == "planned"


# ---------------------------------------------------------------------------
# Guard 1 (short_island), Guard 2 (share_cap), and exact guard ordering
# ---------------------------------------------------------------------------


def test_short_island_boundary_04_exact_vs_just_below():
    t = _tighten()
    # Window [0.0, 10.0].
    # p1 = [3.12, 4.12] (dur 1.00, cut [3.24, 4.00], len 0.76).
    # At exact 0.40 island: middle word is [4.12, 4.28], p2 starts at 4.28 -> cut2 starts at 4.40.
    # Kept stretch [4.00, 4.40] has length 0.40 >= MIN_KEEP_RANGE_S -> BOTH cuts stay.
    words_exact = _make_words([
        ("a", 0.0, 3.12),
        ("uh", 4.12, 4.28),
        ("b", 5.48, 10.0),
    ])
    plan_exact = t.plan_cuts(t.find_pauses(words_exact, 0.0, 10.0), 0.0, 10.0)
    assert [_pf(p, "why") for p in plan_exact.pauses] == ["cut", "cut"]
    assert len(plan_exact.cuts) == 2

    # Just below 0.40: middle word is [4.12, 4.27], p2 = [4.27, 5.47] (dur 1.20, cut len 0.96).
    # Kept stretch [4.00, 4.39] is 0.39 < 0.40 -> shorter cut (p1, 0.76 < 0.96) undone as short_island.
    words_below_left = _make_words([
        ("a", 0.0, 3.12),
        ("uh", 4.12, 4.27),
        ("b", 5.47, 10.0),
    ])
    plan_left = t.plan_cuts(t.find_pauses(words_below_left, 0.0, 10.0), 0.0, 10.0)
    assert _pf(plan_left.pauses[0], "kept") is True
    assert _pf(plan_left.pauses[0], "why") == "short_island"
    assert _pf(plan_left.pauses[1], "kept") is False
    assert _pf(plan_left.pauses[1], "why") == "cut"

    # Symmetric case where p2 is shorter than p1 -> p2 is undone as short_island.
    words_below_right = _make_words([
        ("a", 0.0, 2.72),      # p1 = [2.72, 4.12] (dur 1.40, cut len 1.16)
        ("uh", 4.12, 4.27),     # island = 0.39 < 0.40
        ("b", 5.17, 10.0),      # p2 = [4.27, 5.17] (dur 0.90, cut len 0.66)
    ])
    plan_right = t.plan_cuts(t.find_pauses(words_below_right, 0.0, 10.0), 0.0, 10.0)
    assert _pf(plan_right.pauses[0], "kept") is False
    assert _pf(plan_right.pauses[0], "why") == "cut"
    assert _pf(plan_right.pauses[1], "kept") is True
    assert _pf(plan_right.pauses[1], "why") == "short_island"


def test_short_island_repeats_across_chain_of_cuts():
    t = _tighten()
    # Three pauses separated by two tiny 0.10 s words (0.34 s islands if adjacent cuts survive):
    # p1 dur=0.80 (cut 0.56), word 0.10, p2 dur=1.20 (cut 0.96), word 0.10, p3 dur=0.90 (cut 0.66).
    # Iteration 1 undoes p1 (0.56 vs 0.96). Still an island between p2 (0.96) and p3 (0.66),
    # so iteration 2 undoes p3 (0.66 vs 0.96). Only p2 remains cut; no kept stretch < 0.4 remains.
    words = _make_words([
        ("lead", 0.0, 3.0),
        ("um", 3.80, 3.90),
        ("er", 5.10, 5.20),
        ("tail", 6.10, 12.0),
    ])
    plan = t.plan_cuts(t.find_pauses(words, 0.0, 12.0), 0.0, 12.0)
    assert [_pf(p, "why") for p in plan.pauses] == ["short_island", "cut", "short_island"]
    assert len(plan.cuts) == 1
    for a, b in plan.keep_ranges:
        assert (b - a) >= t.MIN_KEEP_RANGE_S


def test_share_cap_boundary_035_exact_vs_just_past():
    t = _tighten()
    # Window [0.0, 20.0] -> MAX_REMOVED_SHARE * 20.0 == 7.0 exact.
    # Pause [3.88, 11.12] -> cut [4.0, 11.0], removed_s == 7.0 exact -> NOT undone.
    words_exact = _make_words([("a", 0.0, 3.88), ("b", 11.12, 20.0)])
    plan_exact = t.plan_cuts(t.find_pauses(words_exact, 0.0, 20.0), 0.0, 20.0)
    assert _pf(plan_exact.pauses[0], "kept") is False
    assert _pf(plan_exact.pauses[0], "why") == "cut"
    assert plan_exact.removed_s == pytest.approx(7.0)

    # Pause [3.88, 11.13] -> cut [4.0, 11.01], removed_s == 7.01 > 7.0 -> undone as share_cap.
    words_over = _make_words([("a", 0.0, 3.88), ("b", 11.13, 20.0)])
    plan_over = t.plan_cuts(t.find_pauses(words_over, 0.0, 20.0), 0.0, 20.0)
    assert _pf(plan_over.pauses[0], "kept") is True
    assert _pf(plan_over.pauses[0], "why") == "share_cap"
    assert plan_over.cuts == []
    assert plan_over.removed_s == pytest.approx(0.0)


def test_share_cap_shortest_first_and_opening_cuts_undone_last():
    t = _tighten()
    # Window [0.0, 10.0], cap = 3.50 s.
    # p1 (opening, starts at 0.40 < 2.0): dur 0.90 -> cut removes 0.66 s (SHORTEST overall!).
    # p2 (at 3.00 >= 2.0): dur 1.74 -> cut removes 1.50 s.
    # p3 (at 6.00 >= 2.0): dur 2.24 -> cut removes 2.00 s.
    # Total = 0.66 + 1.50 + 2.00 = 4.16 > 3.50.
    # Even though p1 is shortest (0.66), opening cuts are undone LAST, so p2 (1.50, shortest
    # non-opening cut) is undone first, leaving 0.66 + 2.00 = 2.66 <= 3.50.
    words = _make_words([
        ("hey", 0.0, 0.40),
        ("folks", 1.30, 3.00),
        ("watch", 4.74, 6.00),
        ("this", 8.24, 10.0),
    ])
    plan = t.plan_cuts(t.find_pauses(words, 0.0, 10.0), 0.0, 10.0)
    assert [_pf(p, "why") for p in plan.pauses] == ["cut", "share_cap", "cut"]
    assert plan.removed_s == pytest.approx(2.66)

    # If ONLY an opening cut exists and it alone exceeds 0.35 * (end - start), it IS undone last.
    # Window [0.0, 4.0], cap = 1.40 s; opening pause [0.40, 2.50] removes 1.86 s > 1.40 s.
    words_open_only = _make_words([("yo", 0.0, 0.40), ("go", 2.50, 4.0)])
    plan_open = t.plan_cuts(t.find_pauses(words_open_only, 0.0, 4.0), 0.0, 4.0)
    assert _pf(plan_open.pauses[0], "kept") is True
    assert _pf(plan_open.pauses[0], "why") == "share_cap"
    assert plan_open.removed_s == pytest.approx(0.0)


def test_guard_order_short_island_runs_before_share_cap():
    t = _tighten()
    # Window [0.0, 10.0], cap = 3.50 s. All pauses start >= 2.0 s.
    # p1: [2.20, 3.64] -> dur 1.44, cut removes 1.20 s.
    # tiny word [3.64, 3.74] (0.10 s) -> kept stretch between p1 and p2 is 0.34 s < 0.40 s!
    # p2: [3.74, 5.98] -> dur 2.24, cut removes 2.00 s.
    # long spoken stretch [5.98, 7.60] (1.62 s) -> no short island with p3.
    # p3: [7.60, 8.74] -> dur 1.14, cut removes 0.90 s (SHORTEST cut overall!).
    # Initial removed = 1.20 + 2.00 + 0.90 = 4.10 s > 3.50 s.
    #
    # Correct order (short_island THEN share_cap):
    #   1) short_island sees [p1, p2] island = 0.34 < 0.40, undoes shorter of (p1=1.20, p2=2.00)
    #      -> p1 kept with why="short_island".
    #   2) Remaining removed = 2.00 + 0.90 = 2.90 <= 3.50 -> share_cap does nothing, p3 stays cut!
    # Wrong order (share_cap THEN short_island) would undo p3 (0.90, shortest) for share_cap AND
    # then undo p1 (1.20) for short_island, leaving only p2 cut (removed 2.00).
    words = _make_words([
        ("intro", 0.0, 2.20),
        ("uh", 3.64, 3.74),
        ("middle", 5.98, 7.60),
        ("outro", 8.74, 10.0),
    ])
    plan = t.plan_cuts(t.find_pauses(words, 0.0, 10.0), 0.0, 10.0)
    assert [_pf(p, "why") for p in plan.pauses] == ["short_island", "cut", "cut"]
    assert [_pf(p, "kept") for p in plan.pauses] == [True, False, False]
    assert plan.removed_s == pytest.approx(2.90)
    assert plan.duration == pytest.approx(7.10)


# ---------------------------------------------------------------------------
# to_json rounding, to_output_time, and remap_words
# ---------------------------------------------------------------------------


def test_to_json_rounds_to_three_places_and_includes_summary_fields():
    t = _tighten()
    words = _make_words([
        ("alpha", 10.1234, 10.5678),
        ("beta", 11.4321, 15.9876),
    ])
    pauses = t.find_pauses(words, 10.1234, 15.9876)
    plan = t.plan_cuts(pauses, 10.1234, 15.9876)
    j = plan.to_json()

    assert set(j.keys()) >= {
        "pauses",
        "cuts",
        "keep_ranges",
        "removed_s",
        "duration",
        "cuts_n",
        "removed_share",
    }
    assert j["cuts_n"] == 1
    assert isinstance(j["cuts_n"], int)
    # Every float in to_json() must equal round(x, 3).
    assert j["removed_s"] == round(plan.removed_s, 3)
    assert j["duration"] == round(plan.duration, 3)
    expected_share = round(plan.removed_s / (15.9876 - 10.1234), 3)
    assert j["removed_share"] == pytest.approx(expected_share, abs=0.001)
    assert j["removed_share"] == round(j["removed_share"], 3)

    p0 = j["pauses"][0]
    assert isinstance(p0, dict)
    assert set(p0.keys()) == {"id", "start", "end", "dur", "kept", "why", "cuts"}
    for k in ("start", "end", "dur"):
        assert p0[k] == round(p0[k], 3)
    assert p0["cuts"] == [j["cuts"][0]]
    assert p0["cuts"][0] == [round(p0["cuts"][0][0], 3), round(p0["cuts"][0][1], 3)]
    for pair in j["cuts"] + j["keep_ranges"]:
        assert len(pair) == 2
        assert pair[0] == round(pair[0], 3)
        assert pair[1] == round(pair[1], 3)
    # Round-trips cleanly through json.dumps.
    assert json.loads(json.dumps(j)) == j


def test_to_output_time_across_keep_ranges_and_inside_cuts():
    t = _tighten()
    # Window [10.0, 20.0].
    # p1 = [10.88, 12.12] -> cut 1 = [11.00, 12.00] (removes 1.00 s, cut point = 1.00 s output).
    # p2 = [14.88, 16.62] -> cut 2 = [15.00, 16.50] (removes 1.50 s, cut point = 4.00 s output).
    words = _make_words([
        ("w1", 10.0, 10.88),
        ("w2", 12.12, 14.88),
        ("w3", 16.62, 20.0),
    ])
    plan = t.plan_cuts(t.find_pauses(words, 10.0, 20.0), 10.0, 20.0)
    _assert_pairs_approx(plan.cuts, [[11.0, 12.0], [15.0, 16.5]])
    assert plan.duration == pytest.approx(7.5)

    # First keep range [10.0, 11.0] -> [0.0, 1.0].
    assert isinstance(t.to_output_time(10.0, plan), float)
    assert t.to_output_time(10.0, plan) == pytest.approx(0.0)
    assert t.to_output_time(10.5, plan) == pytest.approx(0.5)
    assert t.to_output_time(11.0, plan) == pytest.approx(1.0)

    # Inside first cut [11.0, 12.0] -> maps to cut point 1.0.
    assert t.to_output_time(11.01, plan) == pytest.approx(1.0)
    assert t.to_output_time(11.55, plan) == pytest.approx(1.0)
    assert t.to_output_time(11.99, plan) == pytest.approx(1.0)
    assert t.to_output_time(12.0, plan) == pytest.approx(1.0)

    # Second keep range [12.0, 15.0] -> [1.0, 4.0].
    assert t.to_output_time(13.25, plan) == pytest.approx(2.25)
    assert t.to_output_time(15.0, plan) == pytest.approx(4.0)

    # Inside second cut [15.0, 16.5] -> maps to cut point 4.0.
    assert t.to_output_time(15.75, plan) == pytest.approx(4.0)
    assert t.to_output_time(16.5, plan) == pytest.approx(4.0)

    # Third keep range [16.5, 20.0] -> [4.0, 7.5].
    assert t.to_output_time(18.0, plan) == pytest.approx(5.5)
    assert t.to_output_time(20.0, plan) == pytest.approx(7.5)


def test_remap_words_preserves_keys_copies_never_drops_and_leaves_2x_pad():
    t = _tighten()
    words = [
        {"word": "outside_pre", "start": 1.0, "end": 1.3, "speaker": 0, "_seg": 0},
        {"word": "straddle_pre", "start": 4.9, "end": 5.1, "speaker": 0, "_seg": 0},
        {"word": "first", "start": 5.2, "end": 5.6, "speaker": 1, "_seg": 1, "prob": 0.98},
        {"word": "after_cut", "start": 7.0, "end": 7.5, "speaker": 1, "_seg": 1, "prob": 0.95},
        {"word": "last", "start": 7.6, "end": 8.0, "speaker": 2, "_seg": 2, "prob": 0.99},
        {"word": "straddle_post", "start": 9.9, "end": 10.2, "speaker": 2, "_seg": 2},
        {"word": "outside_post", "start": 11.0, "end": 11.4, "speaker": 2, "_seg": 2},
    ]
    pauses = t.find_pauses(words, 5.0, 10.0)
    plan = t.plan_cuts(pauses, 5.0, 10.0)
    remapped = t.remap_words(words, plan)

    # Only the 3 in-window words appear; none are dropped.
    assert [w["word"] for w in remapped] == ["first", "after_cut", "last"]
    # Extra metadata preserved.
    assert remapped[0]["speaker"] == 1 and remapped[0]["_seg"] == 1 and remapped[0]["prob"] == 0.98
    assert remapped[2]["speaker"] == 2 and remapped[2]["_seg"] == 2 and remapped[2]["prob"] == 0.99

    # Word durations unchanged; gap around the cut [5.72, 6.88] becomes 2 * WORD_PAD_S == 0.24 s.
    assert remapped[0]["start"] == pytest.approx(0.2)
    assert remapped[0]["end"] == pytest.approx(0.6)
    assert remapped[1]["start"] - remapped[0]["end"] == pytest.approx(2 * t.WORD_PAD_S)
    assert remapped[1]["start"] == pytest.approx(0.84)
    assert remapped[1]["end"] == pytest.approx(1.34)
    assert remapped[2]["start"] == pytest.approx(1.44)
    assert remapped[2]["end"] == pytest.approx(1.84)

    # Mutating remapped output never mutates input dicts.
    remapped[0]["word"] = "mutated"
    remapped[0]["start"] = 999.0
    assert words[2]["word"] == "first"
    assert words[2]["start"] == 5.2


# ---------------------------------------------------------------------------
# Realistic transcripts
# ---------------------------------------------------------------------------


def test_realistic_host_with_hesitations_and_deliberate_dramatic_pause():
    t = _tighten()
    # Game-show host window [10.0, 26.0]:
    # - Sentence 1 [10.1..12.1] with natural 0.06 s micro-gaps, then a 0.95 s dead-air stumble (p1, starts at 12.1 >= 12.0, not in keep_ids -> cut).
    # - Sentence 2 [13.05..15.40], then a 1.30 s dramatic beat before revealing the prize (p2, starts at 15.40 >= 12.0, in keep_ids -> kept as "planned").
    # - Sentence 3 [16.70..19.20], then a 0.85 s teleprompter lag (p3 -> cut).
    # - Closing sentence [20.05..25.60].
    words = _make_words([
        ("Welcome", 10.10, 10.45),
        ("back", 10.51, 10.78),
        ("to", 10.84, 10.98),
        ("the", 11.04, 11.18),
        ("final", 11.24, 11.60),
        ("vault.", 11.66, 12.10),
        # p1: 12.10 -> 13.05 (0.95 s, cut)
        ("Inside", 13.05, 13.42),
        ("box", 13.48, 13.75),
        ("seven", 13.81, 14.18),
        ("sits", 14.24, 14.52),
        ("fifty", 14.58, 14.92),
        ("grand...", 14.98, 15.40),
        # p2: 15.40 -> 16.70 (1.30 s, kept as dramatic beat via keep_ids)
        ("or", 16.70, 16.92),
        ("an", 16.98, 17.14),
        ("empty", 17.20, 17.60),
        ("wooden", 17.66, 18.08),
        ("crate", 18.14, 18.55),
        ("tonight.", 18.61, 19.20),
        # p3: 19.20 -> 20.05 (0.85 s, cut)
        ("Lock", 20.05, 20.40),
        ("in", 20.46, 20.64),
        ("your", 20.70, 20.98),
        ("final", 21.04, 21.42),
        ("answer", 21.48, 21.95),
        ("right", 22.01, 22.35),
        ("now!", 22.41, 25.60),
    ])
    pauses = t.find_pauses(words, 10.0, 26.0)
    assert [p.id for p in pauses] == ["p1", "p2", "p3"]

    plan = t.plan_cuts(pauses, 10.0, 26.0, keep_ids=("p2",))
    assert [(_pf(p, "id"), _pf(p, "kept"), _pf(p, "why")) for p in plan.pauses] == [
        ("p1", False, "cut"),
        ("p2", True, "planned"),
        ("p3", False, "cut"),
    ]
    # Removed = (0.95 - 0.24) + (0.85 - 0.24) = 0.71 + 0.61 = 1.32 s.
    assert plan.removed_s == pytest.approx(1.32)
    assert plan.duration == pytest.approx(16.0 - 1.32)

    remapped = t.remap_words(words, plan)
    by_word = {w["word"]: w for w in remapped}
    # Around cut p1, gap shrinks to 0.24 s; around kept p2, full 1.30 s dramatic beat remains!
    assert by_word["Inside"]["start"] - by_word["vault."]["end"] == pytest.approx(0.24)
    assert by_word["or"]["start"] - by_word["grand..."]["end"] == pytest.approx(1.30)
    assert by_word["Lock"]["start"] - by_word["tonight."]["end"] == pytest.approx(0.24)


def test_realistic_comedic_beat_covered_by_laugh_event():
    t = _tighten()
    # Stand-up clip [0.0, 12.0]:
    # - Punchline lands at 3.40, followed by 1.60 s of audience laughter [3.40..5.00]
    #   with laugh event [3.50..4.85] (1.35 s > 0.80 s half) -> kept ("event").
    # - Tag line [5.00..6.60], followed by 1.10 s dead-air reset [6.60..7.70] tagged only
    #   with a "pause" event -> cut ("cut").
    words = _make_words([
        ("My", 0.20, 0.40),
        ("landlord", 0.46, 0.95),
        ("called", 1.01, 1.38),
        ("the", 1.44, 1.60),
        ("closet", 1.66, 2.10),
        ("a", 2.16, 2.28),
        ("sunroom", 2.34, 2.88),
        ("suite.", 2.94, 3.40),
        # p1: 3.40 -> 5.00 (1.60 s laugh reaction)
        ("There", 5.00, 5.30),
        ("is", 5.36, 5.52),
        ("no", 5.58, 5.78),
        ("window.", 5.84, 6.60),
        # p2: 6.60 -> 7.70 (1.10 s dead-air reset)
        ("Anyway", 7.70, 8.20),
        ("rent", 8.26, 8.58),
        ("went", 8.64, 8.94),
        ("up", 9.00, 9.20),
        ("again.", 9.26, 11.50),
    ])
    events = [
        {"type": "laugh", "start": 3.50, "end": 4.85},
        {"type": "pause", "start": 6.60, "end": 7.70},
    ]
    pauses = t.find_pauses(words, 0.0, 12.0)
    plan = t.plan_cuts(pauses, 0.0, 12.0, events=events)
    assert [(_pf(p, "id"), _pf(p, "kept"), _pf(p, "why")) for p in plan.pauses] == [
        ("p1", True, "event"),
        ("p2", False, "cut"),
    ]
    _assert_pairs_approx(plan.cuts, [[6.72, 7.58]])


def test_realistic_breath_not_silent_vs_room_tone_silence():
    t = _tighten()
    # Podcast clip [0.0, 11.0]:
    # - p1 [2.40..3.25] (0.85 s): audible sharp breath at -31.5 dBFS -> kept ("not_silent").
    # - p2 [5.60..6.80] (1.20 s): quiet room tone at -52.0 dBFS -> cut ("cut").
    words = _make_words([
        ("Nobody", 0.15, 0.55),
        ("expected", 0.61, 1.15),
        ("the", 1.21, 1.38),
        ("audit", 1.44, 1.82),
        ("results.", 1.88, 2.40),
        # p1: 2.40 -> 3.25 (audible breath)
        ("Every", 3.25, 3.60),
        ("ledger", 3.66, 4.10),
        ("page", 4.16, 4.50),
        ("was", 4.56, 4.80),
        ("blank.", 4.86, 5.60),
        # p2: 5.60 -> 6.80 (silent room tone)
        ("The", 6.80, 7.00),
        ("board", 7.06, 7.45),
        ("resigned", 7.51, 8.10),
        ("by", 8.16, 8.35),
        ("noon.", 8.41, 10.60),
    ])

    def loudness(a: float, b: float) -> float:
        if abs(a - 2.40) < 0.05:
            return -31.5
        return -52.0

    pauses = t.find_pauses(words, 0.0, 11.0)
    plan = t.plan_cuts(pauses, 0.0, 11.0, loudness=loudness)
    assert [(_pf(p, "id"), _pf(p, "kept"), _pf(p, "why")) for p in plan.pauses] == [
        ("p1", True, "not_silent"),
        ("p2", False, "cut"),
    ]
    _assert_pairs_approx(plan.cuts, [[5.72, 6.68]])
