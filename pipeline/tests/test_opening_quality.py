"""Spec tests for Sections 1 to 4 of ROUND-SPEC.md:
- Section 1: Slivers inside a mixed gap (SLIVER_MIN_S = 0.6)
- Section 2: Choppy opening gate (OPENING_CUT_WINDOW_S = 5.0, OPENING_MAX_CUTS = 1,
  opening_cut_count, choppy_opening, hook.opening_cuts, WORDLESS_MAX_S = 1.8)
- Section 3: Join ease lookahead (JOIN_LOOKAHEAD_S = 0.25)
- Section 4: Storyline prompt states STORY_SEG_MAX_S limit

Written from ROUND-SPEC.md and existing test helpers only.
"""

from __future__ import annotations

import copy
import re

import pytest

from publikclip_pipeline.autoclip_profile import hook as hook_mod
from publikclip_pipeline.autoclip_profile import originality
from publikclip_pipeline.autoclip_profile import render as ac_render
from publikclip_pipeline.autoclip_profile import stage as stage_mod

from tests.test_crop_ease_joins import (
    _const_source_for_ranges,
    _import_ease,
    _smoothstep,
)
from tests.test_storyline_edits_record import (
    _clean_moment,
    _storyline_planner_calls,
    _storyline_units,
)
from tests.test_tighten_fourth_pass import (
    _run_stage,
    _two_second_clean_opener,
)
from tests.test_tighten_partial import _make_curve, _make_words, _pf, _tighten
from tests.test_tighten_stage import (
    CLEAN_FOLLOW,
    CLEAN_FOURTH,
    CLEAN_HOOK,
    CLEAN_THIRD,
    SECOND_FOLLOW,
    SECOND_HOOK,
    SECOND_THIRD,
    _clean_four_sentences,
    _score_clip,
    make_sentence,
)


# ---------------------------------------------------------------------------
# Section 1: Slivers inside a mixed gap (SLIVER_MIN_S = 0.6)
# ---------------------------------------------------------------------------


def test_section1_sliver_min_constant():
    t = _tighten()
    assert getattr(t, "SLIVER_MIN_S", None) == pytest.approx(0.6)


def test_section1_expected_real_case_merges_040s_sliver_and_keeps_140s():
    t = _tighten()
    # Pause 1044.0 to 1051.941 with silent runs 1044.0..1046.5, 1046.8..1048.3, 1049.6..1051.9.
    # Raw padded cuts would be [1044.12, 1046.45], [1046.85, 1048.25], [1049.65, 1051.78].
    # Kept stretch [1046.45, 1046.85] = 0.40 s (< 0.6) is removed -> merged to [1044.12, 1048.25].
    # Kept stretch [1048.25, 1049.65] = 1.40 s (>= 0.6) stays.
    # Word-edge stretches [1044.0, 1044.12] (0.12 s) and [1051.78, 1051.941] (0.161 s) stay.
    words = _make_words([
        ("seconds?", 1043.517, 1044.0),
        ("Guys,", 1051.941, 1068.0),
    ])
    curve = _make_curve(
        1070.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (1044.0, 1046.5, 0.0),
            (1046.8, 1048.3, 0.0),
            (1049.6, 1051.9, 0.0),
        ],
    )
    pauses = t.find_pauses(words, 1038.0, 1068.0)
    assert len(pauses) == 1
    assert pauses[0].start == pytest.approx(1044.0)
    assert pauses[0].end == pytest.approx(1051.941)

    plan = t.plan_cuts(pauses, 1038.0, 1068.0, curve=curve)
    p0 = plan.pauses[0]
    assert _pf(p0, "kept") is False
    assert _pf(p0, "why") == "cut_partial"
    assert len(plan.cuts) == 2
    assert list(plan.cuts[0]) == pytest.approx([1044.12, 1048.25])
    assert list(plan.cuts[1]) == pytest.approx([1049.65, 1051.78])
    assert p0.to_json()["cuts"] == [[1044.12, 1048.25], [1049.65, 1051.78]]
    assert "cut" not in p0.to_json()

    # Kept stretches next to the words are never removed.
    assert len(plan.keep_ranges) == 3
    assert list(plan.keep_ranges[0]) == pytest.approx([1038.0, 1044.12])
    assert list(plan.keep_ranges[1]) == pytest.approx([1048.25, 1049.65])
    assert list(plan.keep_ranges[2]) == pytest.approx([1051.78, 1068.0])


def test_section1_sliver_boundary_055s_merged_and_exact_060s_stays():
    t = _tighten()
    # Case A: kept stretch between two cuts is 0.55 s (< 0.6) -> merged into one cut.
    # Pause [3.0, 8.0], grid_sec=0.05:
    # run 1 [3.0, 4.0] -> [3.12, 3.95]; loud [4.0, 4.45]; run 2 [4.45, 5.8] -> [4.50, 5.75].
    # Kept stretch [3.95, 4.50] = 0.55 s < 0.6 -> merged to [3.12, 5.75].
    w_under = _make_words([("a", 0.0, 3.0), ("b", 8.0, 20.0)])
    c_under = _make_curve(
        22.0,
        grid_sec=0.05,
        default_rms=0.1,
        spans=[(3.0, 4.0, 0.0), (4.45, 5.8, 0.0)],
    )
    plan_under = t.plan_cuts(t.find_pauses(w_under, 0.0, 20.0), 0.0, 20.0, curve=c_under)
    assert _pf(plan_under.pauses[0], "why") == "cut_partial"
    assert len(plan_under.cuts) == 1
    assert list(plan_under.cuts[0]) == pytest.approx([3.12, 5.75])

    # Case B: kept stretch between two cuts is exact 0.60 s (4.60 to 5.20, not < 0.6) -> stays separate.
    # run 1 [3.0, 4.65] -> [3.12, 4.60]; loud [4.65, 5.15]; run 2 [5.15, 7.0] -> [5.20, 6.95].
    # Kept stretch [4.60, 5.20] = 0.60 s (>= 0.6) -> stays two cuts.
    w_exact = _make_words([("a", 0.0, 3.0), ("b", 8.0, 20.0)])
    c_exact = _make_curve(
        22.0,
        grid_sec=0.05,
        default_rms=0.1,
        spans=[(3.0, 4.65, 0.0), (5.15, 7.0, 0.0)],
    )
    plan_exact = t.plan_cuts(t.find_pauses(w_exact, 0.0, 20.0), 0.0, 20.0, curve=c_exact)
    assert _pf(plan_exact.pauses[0], "why") == "cut_partial"
    assert len(plan_exact.cuts) == 2
    assert list(plan_exact.cuts[0]) == pytest.approx([3.12, 4.60])
    assert list(plan_exact.cuts[1]) == pytest.approx([5.20, 6.95])


def test_section1_control_07s_sliver_stays():
    t = _tighten()
    # Control: a 0.7 s kept stretch between two cuts stays separate (must pass now and after).
    # Pause [3.0, 8.0]: run 1 [3.0, 4.0] -> [3.12, 3.95], loud [4.0, 4.6], run 2 [4.6, 8.0] -> [4.65, 7.88].
    # Kept stretch [3.95, 4.65] = 0.70 s >= 0.6 -> stays two cuts.
    words = _make_words([("a", 0.0, 3.0), ("b", 8.0, 20.0)])
    curve = _make_curve(
        22.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(3.0, 4.0, 0.0), (4.6, 8.0, 0.0)],
    )
    plan = t.plan_cuts(t.find_pauses(words, 0.0, 20.0), 0.0, 20.0, curve=curve)
    assert _pf(plan.pauses[0], "kept") is False
    assert _pf(plan.pauses[0], "why") == "cut_partial"
    assert len(plan.cuts) == 2
    assert list(plan.cuts[0]) == pytest.approx([3.12, 3.95])
    assert list(plan.cuts[1]) == pytest.approx([4.65, 7.88])


def test_section1_chained_slivers_merge_and_word_edges_never_removed():
    t = _tighten()
    # Pause [3.0, 10.0]:
    # - loud [3.0, 3.2] (0.20 s before first cut -> kept stretch [3.0, 3.25] = 0.25 s < 0.6 next to word)
    # - run 1 [3.2, 4.4] -> [3.25, 4.35]
    # - loud [4.4, 4.7] -> kept stretch [4.35, 4.75] = 0.40 s (< 0.6)
    # - run 2 [4.7, 5.9] -> [4.75, 5.85]
    # - loud [5.9, 6.3] -> kept stretch [5.85, 6.35] = 0.50 s (< 0.6)
    # - run 3 [6.3, 9.7] -> [6.35, 9.65]
    # - loud [9.7, 10.0] (0.30 s after last cut -> kept stretch [9.65, 10.0] = 0.35 s < 0.6 next to word)
    # All three runs merge into [3.25, 9.65], while word-edge stretches [3.0, 3.25] and [9.65, 10.0] stay.
    words = _make_words([("a", 0.0, 3.0), ("b", 10.0, 26.0)])
    curve = _make_curve(
        28.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(3.2, 4.4, 0.0), (4.7, 5.9, 0.0), (6.3, 9.7, 0.0)],
    )
    plan = t.plan_cuts(t.find_pauses(words, 0.0, 26.0), 0.0, 26.0, curve=curve)
    assert _pf(plan.pauses[0], "why") == "cut_partial"
    assert len(plan.cuts) == 1
    assert list(plan.cuts[0]) == pytest.approx([3.25, 9.65])
    assert list(plan.keep_ranges[0]) == pytest.approx([0.0, 3.25])
    assert list(plan.keep_ranges[1]) == pytest.approx([9.65, 26.0])


def test_section1_sliver_merge_applies_before_island_guard_and_share_cap():
    t = _tighten()

    # Subcase A: applies before the island guard.
    # Two runs inside one cut_partial pause separated by 0.35 s kept stretch (< 0.40 MIN_ISLAND_S
    # and < 0.60 SLIVER_MIN_S). Sliver merge turns them into one cut [3.12, 5.88] before the
    # island guard runs, so nothing is undone as short_island.
    w_isl = _make_words([("a", 0.0, 3.0), ("b", 6.0, 12.0)])
    c_isl = _make_curve(
        14.0,
        grid_sec=0.05,
        default_rms=0.1,
        spans=[(3.0, 4.0, 0.0), (4.25, 6.0, 0.0)],
    )
    plan_isl = t.plan_cuts(t.find_pauses(w_isl, 0.0, 12.0), 0.0, 12.0, curve=c_isl)
    assert _pf(plan_isl.pauses[0], "kept") is False
    assert _pf(plan_isl.pauses[0], "why") == "cut_partial"
    assert len(plan_isl.cuts) == 1
    assert list(plan_isl.cuts[0]) == pytest.approx([3.12, 5.88])

    # Subcase B: applies before the share cap.
    # Window [0.0, 10.0], 35% cap = 3.50 s.
    # p1 [2.0, 5.5]: run 1 [2.0, 3.2] -> [2.12, 3.15] (1.03 s), loud [3.2, 3.5],
    #   run 2 [3.5, 4.7] -> [3.55, 4.65] (1.10 s), loud [4.7, 5.5].
    #   Kept stretch [3.15, 3.55] = 0.40 s < 0.6 -> merged into ONE cut [2.12, 4.65] (2.53 s).
    # p2 [6.5, 8.2]: fully silent -> cut [6.62, 8.08] (1.46 s).
    # Total = 2.53 + 1.46 = 3.99 s > 3.50 s.
    # Because sliver merge runs BEFORE share cap, p1's single merged cut (2.53 s) is LONGER
    # than p2's cut (1.46 s), so share cap undoes p2 and keeps p1's merged cut [2.12, 4.65].
    w_cap = _make_words([("a", 0.0, 2.0), ("mid", 5.5, 6.5), ("b", 8.2, 10.0)])
    c_cap = _make_curve(
        12.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(2.0, 3.2, 0.0), (3.5, 4.7, 0.0), (6.5, 8.2, 0.0)],
    )
    plan_cap = t.plan_cuts(t.find_pauses(w_cap, 0.0, 10.0), 0.0, 10.0, curve=c_cap)
    assert [_pf(p, "why") for p in plan_cap.pauses] == ["cut_partial", "share_cap"]
    assert len(plan_cap.cuts) == 1
    assert list(plan_cap.cuts[0]) == pytest.approx([2.12, 4.65])
    assert plan_cap.pauses[0].to_json()["cuts"] == [[2.12, 4.65]]
    assert "cuts" not in plan_cap.pauses[1].to_json()


# ---------------------------------------------------------------------------
# Section 2: Choppy opening gate and WORDLESS_MAX_S = 1.8
# ---------------------------------------------------------------------------


def test_section2_constants_and_opening_cut_count_unit():
    t = _tighten()
    assert getattr(t, "OPENING_CUT_WINDOW_S", None) == pytest.approx(5.0)
    assert getattr(t, "OPENING_MAX_CUTS", None) == 1
    assert getattr(t, "WORDLESS_MAX_S", None) == pytest.approx(1.8)
    assert callable(getattr(t, "opening_cut_count", None))

    # 0 cuts -> 0.
    assert t.opening_cut_count(t.plan_from_keep_ranges([[10.0, 25.0]])) == 0

    # 1 cut landing at output 2.0 (< 5.0) -> 1.
    assert t.opening_cut_count(
        t.plan_from_keep_ranges([[10.0, 12.0], [13.0, 25.0]])
    ) == 1

    # 2 cuts landing at output 1.0 and 4.99 (< 5.0) -> 2.
    # Cut 1 [11.0, 12.0] lands at output 1.0 (removes 1.0 s).
    # Cut 2 [15.99, 17.0] lands at output (15.99 - 10.0) - 1.0 = 4.99 (< 5.0).
    assert t.opening_cut_count(
        t.plan_from_keep_ranges([[10.0, 11.0], [12.0, 15.99], [17.0, 25.0]])
    ) == 2

    # Cut landing at exact output 5.0 (not < 5.0) -> 0.
    assert t.opening_cut_count(
        t.plan_from_keep_ranges([[10.0, 15.0], [16.5, 25.0]])
    ) == 0

    # Cut landing at output 5.01 -> 0.
    assert t.opening_cut_count(
        t.plan_from_keep_ranges([[10.0, 15.01], [16.5, 25.0]])
    ) == 0

    # Output time vs source time:
    # Cut 1 [11.0, 14.0] lands at output 1.0 (removes 3.0 s).
    # Cut 2 [17.5, 19.0] has source offset 7.5 s (>= 5.0), but lands at output 4.5 s (< 5.0) -> 2.
    assert t.opening_cut_count(
        t.plan_from_keep_ranges([[10.0, 11.0], [14.0, 17.5], [19.0, 30.0]])
    ) == 2

    # Cut 1 [11.0, 13.0] lands at output 1.0 (removes 2.0 s).
    # Cut 2 [17.0, 18.0] lands at exact output 5.0 (not < 5.0) -> 1.
    assert t.opening_cut_count(
        t.plan_from_keep_ranges([[10.0, 11.0], [13.0, 17.0], [18.0, 30.0]])
    ) == 1


def test_section2_expected_real_case_rejected_with_choppy_opening(tmp_path, monkeypatch):
    # Exact spec real-footage case: "Can you give me 20 seconds?" starting at 1041.636,
    # pause 1044.0..1051.941 with silent runs 1044.0..1046.5, 1046.8..1048.3, 1049.6..1051.9.
    # After rule 1 (sliver merge), cuts are [1044.12, 1048.25] and [1049.65, 1051.78]:
    # - cut 1 lands at output 2.484 s (< 5.0)
    # - cut 2 lands at output 3.884 s (< 5.0) -> opening_cut_count == 2 > 1
    # - wordless_opening is 1.681 s (<= 1.8 s), so wordless_opening passes!
    # "Guys," at 1051.941 is > 5.0 s away (exceeds re-anchor shift cap) -> rejected with choppy_opening.
    clean_w, clean_end = _clean_four_sentences(1000.0)
    opening = [
        {"word": "Can", "start": 1041.64, "end": 1041.80, "_seg": 0},
        {"word": "you", "start": 1041.80, "end": 1041.95, "_seg": 0},
        {"word": "give", "start": 1041.95, "end": 1042.20, "_seg": 0},
        {"word": "me", "start": 1042.20, "end": 1042.40, "_seg": 0},
        {"word": "20", "start": 1042.40, "end": 1043.50, "_seg": 0},
        {"word": "seconds?", "start": 1043.517, "end": 1049.119, "_seg": 0},
    ]
    guys = [{"word": "Guys,", "start": 1051.941, "end": 1052.341, "_seg": 0}]
    s1, t1 = make_sentence(CLEAN_HOOK, 1052.391)
    s2, t2 = make_sentence(CLEAN_FOLLOW, round(t1 + 0.10, 4))
    s3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 0.10, 4))
    real_words = opening + guys + s1 + s2 + s3
    clip_end = max(1063.976, round(t3 + 0.20, 4))

    curve = _make_curve(
        clip_end + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (1044.0, 1046.5, 0.0),
            (1046.8, 1048.3, 0.0),
            (1049.6, 1051.9, 0.0),
        ],
    )
    clips = [
        _score_clip(1000.0, round(clean_end + 0.2, 4), score=0.9),
        _score_clip(1041.636, clip_end, score=0.85),
    ]

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        clean_w + real_words,
        clips,
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec2_expected_choppy",
    )
    assert "1" in out["rejected"]
    assert "choppy_opening" in out["rejected"]["1"]["reasons"]
    assert "wordless_opening" not in out["rejected"]["1"]["reasons"]


def test_section2_choppy_opening_reanchors_and_candidate_must_pass_choppy_opening(
    tmp_path, monkeypatch
):
    clean_w, clean_end = _clean_four_sentences(2.0)

    # Part A: Original start 40.0 has 2 silent cuts in the first 5 s of output
    # (cut 1 at ~1.12 s, cut 2 at ~2.36 s), then a strong clean hook at 44.0 (shift 4.0 <= 5.0).
    # Wordless opening is ~0.24 s (<= 1.8 s), so ONLY choppy_opening triggers -> re-anchors to 44.0.
    a0 = [
        {"word": "Wait", "start": 40.00, "end": 40.45, "_seg": 0},
        {"word": "here", "start": 40.50, "end": 41.00, "_seg": 0},
        {"word": "Look", "start": 42.00, "end": 42.45, "_seg": 0},
        {"word": "now.", "start": 42.50, "end": 43.00, "_seg": 0},
    ]
    a_rest, a_end = _clean_four_sentences(44.00)
    a_words = a0 + a_rest
    a_clip_end = round(a_end + 0.2, 4)
    curve_a = _make_curve(
        a_clip_end + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(41.0, 42.0, 0.0), (43.0, 44.0, 0.0)],
    )

    out_a, _ = _run_stage(
        tmp_path,
        monkeypatch,
        clean_w + a_words,
        [_score_clip(2.0, round(clean_end + 0.2, 4), score=0.9), _score_clip(40.0, a_clip_end, score=0.8)],
        curve_a,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec2_reanchor_pass",
    )
    assert "1" not in out_a["rejected"]
    u1 = out_a["units"]["1"]
    assert u1["hook"]["reanchored"] is True
    assert u1["hook"]["reanchor_reason"] == "choppy_opening"
    assert u1["hook"]["original_start"] == pytest.approx(40.0, abs=0.05)
    assert u1["start"] == pytest.approx(44.0, abs=0.05)
    assert u1["hook"]["opening_cuts"] == 0

    # Part B: Re-anchor candidate at 44.0 ALSO has 2 silent cuts in its own first 5 s
    # (45.0..46.0 and 47.0..48.0) -> candidate fails choppy_opening too -> rejected with choppy_opening.
    b_cand_head = [
        {"word": "Nobody", "start": 44.00, "end": 44.45, "_seg": 0},
        {"word": "guessed", "start": 44.50, "end": 45.00, "_seg": 0},
        {"word": "box", "start": 46.00, "end": 46.45, "_seg": 0},
        {"word": "seven!", "start": 46.50, "end": 47.00, "_seg": 0},
    ]
    b_tail, b_end = _clean_four_sentences(48.00)
    # Place b_tail starting at 48.00 (shift 8.0 > 5.0 from 40.0, so 48.00 is outside shift cap).
    b_words = a0 + b_cand_head + b_tail
    b_clip_end = round(b_end + 0.2, 4)
    curve_b = _make_curve(
        b_clip_end + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(41.0, 42.0, 0.0), (43.0, 44.0, 0.0), (45.0, 46.0, 0.0), (47.0, 48.0, 0.0)],
    )

    out_b, _ = _run_stage(
        tmp_path,
        monkeypatch,
        clean_w + b_words,
        [_score_clip(2.0, round(clean_end + 0.2, 4), score=0.9), _score_clip(40.0, b_clip_end, score=0.8)],
        curve_b,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec2_reanchor_fail",
    )
    assert "1" in out_b["rejected"]
    assert "choppy_opening" in out_b["rejected"]["1"]["reasons"]


def test_section2_wordless_max_18s_rejects_20s_gap_on_single_and_storyline(
    tmp_path, monkeypatch
):
    # Verify WORDLESS_MAX_S is 1.8 on both single units and storylines (2.0 s gap between old 2.5
    # and new 1.8 is now rejected, while exact 1.8 s passes).
    t = _tighten()
    assert 1.8 in (
        getattr(t, "WORDLESS_MAX_S", None),
        getattr(hook_mod, "WORDLESS_MAX_S", None),
        getattr(stage_mod, "WORDLESS_MAX_S", None),
    )

    # Single units:
    # Clip 0: 2.0 s speech (2.0..4.0) + exact 1.80 s loud gap (4.0..5.8) -> PASSES.
    c0_head, c0_t = make_sentence(
        "The contestants walked onto the main studio stage.",
        2.0,
        word_dur=0.25,
        word_gap=0.0,
    )
    assert c0_t == 4.0
    c0_tail, c0_end = _clean_four_sentences(5.8)
    clip0_end = round(c0_end + 0.2, 4)

    # Clip 1: 2.0 s speech (60.0..62.0) + 2.00 s loud gap (62.0..64.0, > 1.8 and <= 2.5),
    # tail too short to re-anchor -> REJECTED with wordless_opening.
    c1_head, c1_t = make_sentence(
        "The contestants walked onto the main studio stage.",
        60.0,
        word_dur=0.25,
        word_gap=0.0,
    )
    c1_tail, c1_end = make_sentence(CLEAN_HOOK, 64.0)
    clip1_end = round(c1_end + 0.2, 4)

    curve = _make_curve(clip1_end + 5.0, grid_sec=0.1, default_rms=0.1)
    out_single, _ = _run_stage(
        tmp_path,
        monkeypatch,
        c0_head + c0_tail + c1_head + c1_tail,
        [_score_clip(2.0, clip0_end, score=0.9), _score_clip(60.0, clip1_end, score=0.8)],
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 8.0},
        run_tag="sec2_wordless_single",
    )
    assert "0" not in out_single["rejected"]
    assert out_single["units"]["0"]["hook"]["wordless_opening_s"] == pytest.approx(1.8, abs=0.01)
    assert "1" in out_single["rejected"]
    assert "wordless_opening" in out_single["rejected"]["1"]["reasons"]

    # Storyline edit: first segment with 2.0 s gap (between 1.8 and 2.5) is dropped.
    m0_a, t0a = make_sentence(
        "The contestants walked onto the main studio stage.",
        2.0,
        word_dur=0.25,
        word_gap=0.0,
    )
    m0_b, t0b = make_sentence(CLEAN_FOLLOW, round(t0a + 2.0, 4))
    m0_c, t0c = make_sentence(CLEAN_THIRD, round(t0b + 0.10, 4))
    sc0 = _score_clip(2.0, round(t0c + 0.20, 4), score=0.92, summary="two second gap")
    sw1, sc1 = _clean_moment(
        40.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="clean payoff",
    )
    edits = [{
        "relation": "setup_payoff",
        "reason": "Two second wordless gap exceeds 1.8 s limit.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    scurve = _make_curve(sc1["end"] + 5.0, grid_sec=0.1, default_rms=0.1)
    out_story, _ = _run_stage(
        tmp_path,
        monkeypatch,
        m0_a + m0_b + m0_c + sw1,
        [sc0, sc1],
        scurve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec2_wordless_story",
    )
    assert _storyline_units(out_story) == []
    assert out_story["storyline_edits"][0]["kept"] is False
    assert out_story["storyline_edits"][0]["why"] == "wordless_opening"


def test_section2_hook_json_carries_opening_cuts_when_tightening_on(tmp_path, monkeypatch):
    # Clip 0: clean (0 opening cuts).
    w0, end0 = _clean_four_sentences(2.0)

    # Clip 1: 1 opening cut at ~2.16 s + 3 cuts after 5.0 s -> opening_cuts == 1, cuts_n == 4.
    s1_0, t0 = _two_second_clean_opener(40.0)
    s1_1, t1 = make_sentence(CLEAN_HOOK, round(t0 + 1.20, 4))  # silent gap 1 at output ~2.04 s
    s1_2, t2 = make_sentence(CLEAN_FOLLOW, round(t1 + 1.20, 4))  # silent gap 2 after 5 s
    s1_3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 1.20, 4))  # silent gap 3 after 5 s
    s1_4, t4 = make_sentence(CLEAN_FOURTH, round(t3 + 1.20, 4))  # silent gap 4 after 5 s
    w1 = s1_0 + s1_1 + s1_2 + s1_3 + s1_4
    end1 = round(t4 + 0.2, 4)

    curve = _make_curve(
        end1 + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (t0, round(t0 + 1.20, 4), 0.0),
            (t1, round(t1 + 1.20, 4), 0.0),
            (t2, round(t2 + 1.20, 4), 0.0),
            (t3, round(t3 + 1.20, 4), 0.0),
        ],
    )
    clips = [
        _score_clip(2.0, round(end0 + 0.2, 4), score=0.9),
        _score_clip(40.0, end1, score=0.85),
    ]

    out_on, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(w0 + w1),
        copy.deepcopy(clips),
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec2_hook_on",
    )
    assert "opening_cuts" in out_on["units"]["0"]["hook"]
    assert out_on["units"]["0"]["hook"]["opening_cuts"] == 0
    assert "opening_cuts" in out_on["units"]["1"]["hook"]
    assert out_on["units"]["1"]["hook"]["opening_cuts"] == 1
    assert out_on["units"]["1"]["tightening"]["cuts_n"] == 4

    out_off, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(w0 + w1),
        copy.deepcopy(clips),
        curve,
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        run_tag="sec2_hook_off",
    )
    assert "opening_cuts" not in out_off["units"]["0"]["hook"]
    assert "opening_cuts" not in out_off["units"]["1"]["hook"]


def test_section2_control_one_cut_in_first_5s_passes(tmp_path, monkeypatch):
    # Control: one cut in the first 5 s of output passes without re-anchor or rejection.
    s0, t0 = _two_second_clean_opener(10.0)
    gap_end = round(t0 + 1.30, 4)
    rest, end_t = _clean_four_sentences(gap_end)
    words = s0 + rest
    clip_end = round(end_t + 0.2, 4)
    curve = _make_curve(clip_end + 5.0, grid_sec=0.1, default_rms=0.1, spans=[(t0, gap_end, 0.0)])

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, clip_end)],
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec2_ctrl_one_cut",
    )
    assert "0" not in out["rejected"]
    u0 = out["units"]["0"]
    assert u0["start"] == pytest.approx(10.0, abs=0.05)
    assert u0["hook"]["reanchored"] is False
    assert u0["tightening"]["cuts_n"] == 1


def test_section2_control_cuts_after_5s_do_not_count(tmp_path, monkeypatch):
    # Control: multiple cuts after 5.0 s of output do not trigger choppy_opening.
    s0, t0 = make_sentence(CLEAN_HOOK, 10.0)
    s1, t1 = make_sentence("Watch closely right now!", round(t0 + 0.05, 4))
    assert (t1 - 10.0) > 5.2
    s2, t2 = make_sentence(CLEAN_FOLLOW, round(t1 + 1.20, 4))
    s3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 1.20, 4))
    s4, t4 = make_sentence(CLEAN_FOURTH, round(t3 + 1.20, 4))
    words = s0 + s1 + s2 + s3 + s4
    clip_end = round(t4 + 0.2, 4)
    curve = _make_curve(
        clip_end + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (t1, round(t1 + 1.20, 4), 0.0),
            (t2, round(t2 + 1.20, 4), 0.0),
            (t3, round(t3 + 1.20, 4), 0.0),
        ],
    )

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, clip_end)],
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec2_ctrl_after_5s",
    )
    assert "0" not in out["rejected"]
    u0 = out["units"]["0"]
    assert u0["start"] == pytest.approx(10.0, abs=0.05)
    assert u0["hook"]["reanchored"] is False
    assert u0["tightening"]["cuts_n"] == 3


def test_section2_control_tightening_off_unchanged(tmp_path, monkeypatch):
    # Control: tightening off leaves a clip with a 2.0 s opening room-noise gap untouched,
    # with no tightening block and no opening_cuts / wordless_opening_s fields.
    s0, t0 = _two_second_clean_opener(10.0)
    rest, end_t = _clean_four_sentences(round(t0 + 2.00, 4))
    words = s0 + rest
    clip_end = round(end_t + 0.2, 4)
    curve = _make_curve(clip_end + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, clip_end)],
        curve,
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        run_tag="sec2_ctrl_off",
    )
    assert "0" not in out["rejected"]
    u0 = out["units"]["0"]
    assert u0["start"] == pytest.approx(10.0, abs=0.05)
    assert u0["hook"]["reanchored"] is False
    assert "tightening" not in u0
    assert "keep_ranges" not in u0
    assert "opening_cuts" not in u0["hook"]
    assert "wordless_opening_s" not in u0["hook"]


# ---------------------------------------------------------------------------
# Section 3: The join step looks a little ahead (JOIN_LOOKAHEAD_S = 0.25)
# ---------------------------------------------------------------------------


def test_section3_join_lookahead_constant():
    assert getattr(ac_render, "JOIN_LOOKAHEAD_S", None) == pytest.approx(0.25)


def test_section3_expected_real_case_small_join_step_then_snap_eased():
    ease_crop_at_joins, join_ease_s, min_frac = _import_ease()
    fps = 30.0
    crop_w = 405.0
    ranges = [[0.0, 2.0], [3.5, 6.0]]
    # Before join: frames 0..59 at x=480.
    # After join (join_idx = 60):
    # - frames 60, 61, 62 at x=466 (|466 - 480| = 14 <= 0.04 * 405 = 16.2)
    # - from frame 63 (3rd frame after join, 0.10 s <= 0.25 s): x=367 (|367 - 480| = 113 > 16.2)
    assert abs(466.0 - 480.0) <= min_frac * crop_w
    assert abs(367.0 - 480.0) > min_frac * crop_w

    frames_out = _const_source_for_ranges(
        ranges, [480.0, 367.0], fps, clip_start=0.0, y=0.0, w=crop_w, h=720.0
    )
    join_idx = 60
    for k in (join_idx, join_idx + 1, join_idx + 2):
        frames_out[k][0] = 466.0

    out = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=0.0)
    assert len(out) == len(frames_out)

    # Pre-join frames unchanged.
    for k in range(join_idx):
        assert out[k][0] == pytest.approx(480.0)

    # Join IS eased across the 0.5 s ease window (15 frames at 30 fps) using smoothstep from x_before=480.
    ease_frames = int(round(join_ease_s * fps))
    assert ease_frames == 15
    assert out[join_idx][0] == pytest.approx(480.0)
    for i in range(ease_frames):
        u = (i / fps) / join_ease_s
        expected_x = 480.0 + (frames_out[join_idx + i][0] - 480.0) * _smoothstep(u)
        assert out[join_idx + i][0] == pytest.approx(expected_x, abs=1e-4)

    # Frame 63 does NOT snap to 367; after the ease window finishes it reaches 367.
    assert out[join_idx + 3][0] > 450.0
    for k in range(join_idx + ease_frames, len(out)):
        assert out[k][0] == pytest.approx(367.0)


def test_section3_lookahead_window_bounds_kept_range_clamp_and_cut_exemption():
    ease_crop_at_joins, _join_ease_s, _min_frac = _import_ease()
    fps = 20.0
    crop_w = 405.0
    # At 20 fps, 0.25 s lookahead covers 5 frames after join_idx (0.00..0.25 s).
    ranges = [[0.0, 2.0], [3.5, 6.0]]
    join_idx = 40

    # Case A: snap at +0.20 s (frame join_idx + 4, inside 0.25 s) -> EASED.
    frames_in = _const_source_for_ranges(
        ranges, [480.0, 466.0], fps, clip_start=0.0, y=0.0, w=crop_w, h=720.0
    )
    for k in range(join_idx + 4, len(frames_in)):
        frames_in[k][0] = 367.0
    out_in = ease_crop_at_joins(frames_in, ranges, fps, cuts=(), clip_start=0.0)
    assert out_in[join_idx][0] == pytest.approx(480.0)
    assert out_in[join_idx + 4][0] > 400.0

    # Case B: snap at +0.30 s (frame join_idx + 6, outside 0.25 s) -> NOT eased.
    frames_out_win = _const_source_for_ranges(
        ranges, [480.0, 466.0], fps, clip_start=0.0, y=0.0, w=crop_w, h=720.0
    )
    for k in range(join_idx + 6, len(frames_out_win)):
        frames_out_win[k][0] = 367.0
    out_past = ease_crop_at_joins(frames_out_win, ranges, fps, cuts=(), clip_start=0.0)
    assert out_past == frames_out_win

    # Case C: lookahead stays within that kept range.
    # Range 1 is short (0.15 s = 3 frames at 20 fps: frames 40, 41, 42), all at x=466.
    # Range 2 starts at frame 43 (0.15 s <= 0.25 s after join 1) with x=100 (large jump).
    # Join 1 must NOT look past range 1 into range 2, so join 1 is NOT eased (frames 40..42 stay 466).
    # Join 2 at frame 43 IS eased from 466 toward 100.
    short_ranges = [[0.0, 2.0], [3.5, 3.65], [5.0, 7.0]]
    frames_short = _const_source_for_ranges(
        short_ranges, [480.0, 466.0, 100.0], fps, clip_start=0.0, y=0.0, w=crop_w, h=720.0
    )
    out_short = ease_crop_at_joins(frames_short, short_ranges, fps, cuts=(), clip_start=0.0)
    assert out_short[40][0] == pytest.approx(466.0)
    assert out_short[41][0] == pytest.approx(466.0)
    assert out_short[42][0] == pytest.approx(466.0)
    assert out_short[43][0] == pytest.approx(466.0)
    assert out_short[48][0] == pytest.approx(283.0, abs=1e-4)

    # Case D: shot change (cuts) inside removed span still exempts the join even with lookahead snap.
    # Removed span [2.0, 3.5] -> source frames 40..70 at 20 fps; cut at frame 55 exempts join.
    out_cut = ease_crop_at_joins(frames_in, ranges, fps, cuts=[55], clip_start=0.0)
    assert out_cut == frames_in


def test_section3_control_step_staying_small_for_025s_not_eased():
    # Control: a step that stays within threshold for >= 0.25 s after the join is NOT eased
    # (must pass now and after implementation).
    ease_crop_at_joins, _join_ease_s, min_frac = _import_ease()
    fps = 30.0
    crop_w = 405.0
    ranges = [[0.0, 2.0], [3.5, 6.0]]
    join_idx = 60
    assert abs(466.0 - 480.0) <= min_frac * crop_w

    frames_out = _const_source_for_ranges(
        ranges, [480.0, 466.0], fps, clip_start=0.0, y=0.0, w=crop_w, h=720.0
    )
    # Stays at 466 for 0.50 s (15 frames, well beyond 0.25 s), then moves to 367.
    for k in range(join_idx + 15, len(frames_out)):
        frames_out[k][0] = 367.0

    out = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=0.0)
    assert out == frames_out


# ---------------------------------------------------------------------------
# Section 4: The storyline prompt states the limits
# ---------------------------------------------------------------------------


def test_section4_storyline_prompt_states_story_seg_max_s_limit(tmp_path, monkeypatch):
    assert hasattr(originality, "STORY_SEG_MAX_S")
    assert callable(getattr(originality, "storyline_prompt", None))
    raw_limit = float(originality.STORY_SEG_MAX_S)
    limit_int = int(round(raw_limit))
    assert raw_limit == float(limit_int), "STORY_SEG_MAX_S should be a whole number of seconds"

    w0, c0 = _clean_moment(2.0, score=0.92, summary="moment zero")
    w1, c1 = _clean_moment(
        30.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="moment one",
    )
    curve = _make_curve(c1["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    _out, client = _run_stage(
        tmp_path,
        monkeypatch,
        w0 + w1,
        [c0, c1],
        curve,
        edits=[],
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec4_prompt",
    )
    calls = _storyline_planner_calls(client)
    assert len(calls) == 1
    prompt_text = calls[0][0]

    # Split the prompt into sentences/lines and check the instruction sentence about segment length.
    sentences = [
        s.strip()
        for s in re.split(r"(?<=[.!?])\s+|\r?\n+", prompt_text)
        if s.strip()
    ]
    needle = re.compile(rf"\b{limit_int}\s+seconds\b")
    matching = [
        s for s in sentences
        if needle.search(s) and "segment" in s.lower()
    ]
    assert matching, (
        f"storyline_prompt instructions must contain '{limit_int} seconds' in the sentence "
        f"about segment length; got prompt without matching sentence"
    )

    # Instructions must also tell the planner that a segment longer than that is discarded.
    lower_prompt = prompt_text.lower()
    assert any(
        word in s.lower()
        for s in matching
        for word in ("discard", "drop", "reject")
    ) or any(
        word in lower_prompt
        for word in ("discard", "drop", "reject")
    ), f"storyline_prompt must state that a segment longer than {limit_int} seconds is discarded"


def test_section4_control_storyline_validation_uses_story_seg_max_s(tmp_path, monkeypatch):
    # Control: confirms STORY_SEG_MAX_S is the limit storyline validation uses
    # (a segment longer than STORY_SEG_MAX_S is discarded with why="segment_too_long",
    # while segments shorter than STORY_SEG_MAX_S are kept).
    limit_s = float(originality.STORY_SEG_MAX_S)
    pool = [CLEAN_HOOK, CLEAN_FOLLOW, CLEAN_THIRD, CLEAN_FOURTH]

    m0_words: list[dict] = []
    cur = 2.0
    n_sents = 0
    while (cur - 2.0) <= limit_s + 1.5:
        sw, cur = make_sentence(pool[n_sents % len(pool)], cur)
        m0_words.extend(sw)
        n_sents += 1
        cur = round(cur + 0.10, 4)
    assert (m0_words[-1]["end"] - 2.0) > limit_s
    c0 = _score_clip(2.0, round(m0_words[-1]["end"] + 0.20, 4), score=0.92, summary="over limit")

    m1_start = round(c0["end"] + 20.0, 1)
    w1, c1 = _clean_moment(
        m1_start,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="clean short",
    )
    edits = [{
        "relation": "setup_payoff",
        "reason": "First segment exceeds STORY_SEG_MAX_S.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": n_sents - 1},
            {"moment": 1, "first_sentence": 0, "last_sentence": 0},
        ],
    }]
    curve = _make_curve(c1["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        m0_words + w1,
        [c0, c1],
        curve,
        edits=edits,
        autoclip_opts={
            "tighten": True,
            "min_length_s": 8.0,
            "max_length_s": max(90.0, limit_s + 40.0),
            "max_clips": 3,
        },
        run_tag="sec4_ctrl_limit",
    )
    assert out["storyline_edits"][0]["kept"] is False
    assert out["storyline_edits"][0]["why"] == "segment_too_long"
