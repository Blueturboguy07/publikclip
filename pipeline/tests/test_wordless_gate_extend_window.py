"""Spec tests for wider wordless-gate extension window and truthful gate rejection records (ROUND-SPEC.md).

Covers every rule and Expected line in ROUND-SPEC.md with the spec's real numbers:
- Rule 1: WORDLESS_EXTEND_MAX_S == 12.0, WORDLESS_EXTEND_TRIES == 4, MID_WORDLESS_MAX_S == 3.0.
  Candidate selection remains nearest-first within (cur_end, cur_end + 12.0]; every check on
  the extended unit still applies (question end, wordless <= 3.0 s, max_length_s, neighbour limit).
- Rule 2: A wordless_mid rejection made by the gate records as `end` the unit end the gate
  judged before any extension attempt (e.g. 1055.242, 3 decimals), never a candidate's end
  (neither the scored clip's end such as 1058.74 nor a tried extension candidate's end).
  When candidates were tried, the rejection record also carries `extend_candidates`: the list
  of candidate ends tried, in order, 3 decimals each (len == extend_tried). When no candidates
  were tried, `extend_candidates` is omitted.
- Rule 3: Nothing else changes.
- Expected #1: Real-footage unit (planner end 1055.242, 3.811 s wordless stretch, question end
  after shortening; scored clip end 1058.74): candidate 1 at 1058.743 fails (stretch still over
  limit), candidate 2 ("... left turn lane.") at 1063.726 (+8.48 s) passes -> kept with
  wordless_extended_end at 1064.076 (1063.726 + 0.35 s pad). Also verified for payoff_lost.
- Expected #2: Nearest passing sentence finishes 12.5 s after unit end -> rejected;
  extend_tried counts candidates within 12.0 s; end is the unit's own end (1055.242);
  extend_candidates lists them (or omitted when 0 candidates within 12.0 s).
- Expected #3: Five sentences finish within 12.0 s and only the fifth would pass -> rejected,
  extend_tried == 4, extend_candidates lists the first 4. Plus control where the 4th passes.
- Expected #4: Exact 12.0 s boundary is included and passes; 12.05 s is excluded (extend_tried == 0).

Written from ROUND-SPEC.md and existing test helpers only.
"""

from __future__ import annotations

import pytest

from publikclip_pipeline.autoclip_profile.text import sentences_of

from tests.test_rejection_records import _NeighbourStageClient, _run_stage_to_disk
from tests.test_tighten_partial import _make_curve, _pf, _tighten
from tests.test_tighten_stage import _score_clip
from tests.test_wordless_gate import AMP_MINUS_25
from tests.test_wordless_gate_extend import _span_sentence


# ---------------------------------------------------------------------------
# Real-footage constants from ROUND-SPEC.md (2026-12-15)
# ---------------------------------------------------------------------------

UNIT_START = 1012.0
PLANNER_UNIT_END = 1055.242
SCORED_CLIP_END = 1058.74
WORDLESS_STRETCH_S = 3.811
CAND1_SENT_END = 1058.743
CAND2_SENT_END = 1063.726
END_PAD_S = 0.35
CAND2_PADDED_END = round(CAND2_SENT_END + END_PAD_S, 3)  # 1064.076

STRONG_HOOK = (
    "Nobody guessed the final box yet and ten thousand dollars is still on the table!"
)


# ---------------------------------------------------------------------------
# Shared fixture builders and assertion helpers
# ---------------------------------------------------------------------------


def _clean_survivor_words() -> list[dict]:
    """Clean passing clip (2.0..28.35) so AutoclipStage always produces a finalist."""
    return (
        _span_sentence(STRONG_HOOK, 2.0, 7.0)
        + _span_sentence(
            "Every camera on the street stayed steady while the crew checked the signal.",
            7.1,
            14.0,
        )
        + _span_sentence(
            "Drivers near the corner kept watching the crosswalk until the lane opened.",
            14.1,
            21.0,
        )
        + _span_sentence(
            "The team logged every timestamp cleanly before closing the studio desk.",
            21.1,
            28.0,
        )
    )


def _clean_survivor_clip() -> dict:
    return _score_clip(2.0, 28.35, score=0.75, summary="clean survivor")


def _build_real_footage_1055_fixture(
    candidates_after: list[tuple[str, float, float]],
    *,
    pre_gap_text: str = "And can you give me twenty seconds?",
    clip_end: float = SCORED_CLIP_END,
) -> tuple[list[dict], dict, list[dict], int]:
    """Build the 2026-12-15 real-footage unit planned at 1012.0..1055.242.

    Timing:
      - 1012.000..1029.500: strong hook + calm continuous speech (vetoed later starts)
      - 1029.600..1032.000: pre-gap sentence (question by default, connective opener)
      - 1032.000..1035.811: 3.811 s loud wordless stretch (wants 2.811 s cut)
      - 1035.811..1037.500: mid speech
      - 1037.500..1053.000: 15.500 s loud pause (wants 14.500 s cut)
      - 1053.000..1054.892: closing sentence (+0.35 s pad -> planner end 1055.242)
      - candidates_after: sentences finishing after 1055.242

    share_cap (35%) arithmetic (total wanted cuts = 14.5 + 2.811 = 17.311 s):
      - At 1055.242 (raw 43.242 s, cap 15.135 s): 15.5 s trimmed, 3.811 s kept whole (share_cap).
      - At 1059.093 (cand 1 at 1058.743 + 0.35, raw 47.093 s, cap 16.483 s): 3.811 s still share_cap.
      - At 1064.076 (cand 2 at 1063.726 + 0.35, raw 52.076 s, cap 18.227 s): both trimmed!
      - Shortened to 1032.12 (raw 20.12 s >= 15.0 s): clean speech, blocked only by question_end
        (or payoff_lost when pre_gap_text is a statement).
    """
    w_open = (
        _span_sentence(STRONG_HOOK, UNIT_START, 1017.0)
        + _span_sentence(
            "Every camera on the street stayed steady while the crew checked the signal.",
            1017.1,
            1023.2,
        )
        + _span_sentence(
            "Drivers near the corner kept watching the crosswalk until the lane opened.",
            1023.3,
            1029.5,
        )
    )
    w_pre = _span_sentence(pre_gap_text, 1029.60, 1032.00)
    w_mid = _span_sentence("Then they waited by the desk.", 1035.811, 1037.500)
    w_close = _span_sentence("Then we reached the corner signal now.", 1053.000, 1054.892)

    target_words = w_open + w_pre + w_mid + w_close
    payoff_idx = len(sentences_of(target_words)) - 1  # sentence 5 (w_close ending at 1054.892)
    assert payoff_idx == 5

    extra_words: list[dict] = []
    for text, s_start, s_end in candidates_after:
        extra_words.extend(_span_sentence(text, s_start, s_end))

    all_words = _clean_survivor_words() + target_words + extra_words
    max_t = max(float(all_words[-1]["end"]), clip_end, 1080.0) + 25.0
    curve = _make_curve(max_t, grid_sec=0.1, default_rms=AMP_MINUS_25)
    clips = [
        _score_clip(UNIT_START, clip_end, score=0.90, summary="real footage 1055.242"),
        _clean_survivor_clip(),
    ]
    return all_words, curve, clips, payoff_idx


def _assert_extend_candidates(
    rec: dict,
    expected_sent_ends: list[float],
    *,
    end_pad: float = END_PAD_S,
) -> None:
    """Assert extend_candidates matches the tried candidates in order, 3 decimals each.

    Every fixture in this module spaces consecutive candidate sentences by >= 0.45 s so
    the padded candidate end is always exact round(s.end + 0.35, 3). Rule 2 specifies
    "the list of candidate ends tried, in order, 3 decimals each (its length equals extend_tried)";
    accept either consistent padded candidate unit ends or consistent raw sentence ends,
    never a mix, wrong order, wrong count, or unrelated timestamps.
    """
    assert "extend_candidates" in rec, f"missing extend_candidates in {rec!r}"
    cands = rec["extend_candidates"]
    assert isinstance(cands, list), f"extend_candidates must be a list, got {cands!r}"
    assert len(cands) == rec["extend_tried"] == len(expected_sent_ends), (
        f"len(extend_candidates)={len(cands)} vs extend_tried={rec.get('extend_tried')} "
        f"vs expected={len(expected_sent_ends)}"
    )
    for v in cands:
        assert isinstance(v, (int, float))
        assert float(v) == round(float(v), 3), f"candidate end {v!r} not rounded to 3 decimals"
    assert all(a < b for a, b in zip(cands, cands[1:])), f"not nearest-first order: {cands!r}"

    padded = [round(e + end_pad, 3) for e in expected_sent_ends]
    raw = [round(e, 3) for e in expected_sent_ends]
    actual = [round(float(v), 3) for v in cands]
    assert actual in (padded, raw), (
        f"extend_candidates={actual!r} matched neither padded ends {padded!r} "
        f"nor sentence ends {raw!r}"
    )


def _assert_truthful_gate_rejection(
    out: dict,
    disk: dict,
    uid: str,
    *,
    expected_end: float,
    expected_cut: str,
    expected_tried: int,
    expected_sent_ends: list[float] | None = None,
    expected_wordless_s: float = WORDLESS_STRETCH_S,
) -> None:
    for payload in (out, disk):
        assert uid not in payload["units"], f"unit {uid} unexpectedly kept: {payload['units'].get(uid)}"
        assert uid in payload["rejected"], f"unit {uid} missing from rejected: {payload['rejected']}"
        rec = payload["rejected"][uid]
        assert "wordless_mid" in rec["reasons"]
        assert rec["wordless_s"] == pytest.approx(expected_wordless_s, abs=0.02)
        assert rec.get("wordless_cut") == expected_cut
        assert rec.get("extend_tried") == expected_tried
        assert rec["end"] == pytest.approx(expected_end, abs=1e-4), (
            f"expected truthful gate end {expected_end}, got {rec['end']!r}"
        )
        assert rec["end"] == round(rec["end"], 3), f"end {rec['end']!r} not rounded to 3 decimals"
        assert "wordless_extended_end" not in rec
        assert "end_before_extension" not in rec
        if expected_tried == 0:
            assert "extend_candidates" not in rec, (
                f"extend_candidates must be omitted when extend_tried == 0, got {rec!r}"
            )
        else:
            assert expected_sent_ends is not None
            _assert_extend_candidates(rec, expected_sent_ends)


# ---------------------------------------------------------------------------
# Rule 1: Constants in tighten.py
# ---------------------------------------------------------------------------


def test_rule1_constants_12s_and_4_tries():
    t = _tighten()
    assert t.WORDLESS_EXTEND_MAX_S == 12.0
    assert t.WORDLESS_EXTEND_TRIES == 4
    assert t.MID_WORDLESS_MAX_S == 3.0


# ---------------------------------------------------------------------------
# Expected #1: Real-footage unit 1055.242 extends past 1058.743 to 1063.726
# ---------------------------------------------------------------------------


def test_expected1_real_footage_1055_242_extends_past_1058_743_to_1063_726(
    tmp_path, monkeypatch
):
    """Real-footage unit ended by planner at 1055.242 (scored clip end 1058.74, 3.811 s stretch,
    question end after shortening): cand 1 at 1058.743 fails (stretch still > 3.0 s), cand 2 at
    1063.726 (+8.484 s) passes -> kept with wordless_extended_end == 1064.076."""
    words, curve, clips, payoff_idx = _build_real_footage_1055_fixture(
        [
            ("Wait right there until the next green light comes.", 1055.342, CAND1_SENT_END),
            (
                "Stay right on the line because I am in the left turn lane.",
                1059.193,
                CAND2_SENT_END,
            ),
        ]
    )

    # Preconditions on tighten plan at 1055.242, cand 1 (1059.093), and cand 2 (1064.076).
    t = _tighten()
    p0 = t.plan_cuts(t.find_pauses(words, UNIT_START, PLANNER_UNIT_END), UNIT_START, PLANNER_UNIT_END, curve=curve)
    p1 = t.plan_cuts(t.find_pauses(words, UNIT_START, round(CAND1_SENT_END + END_PAD_S, 3)), UNIT_START, round(CAND1_SENT_END + END_PAD_S, 3), curve=curve)
    p2 = t.plan_cuts(t.find_pauses(words, UNIT_START, CAND2_PADDED_END), UNIT_START, CAND2_PADDED_END, curve=curve)
    assert [_pf(p, "why") for p in p0.pauses] == ["share_cap", "wordless_trimmed"]
    assert [_pf(p, "why") for p in p1.pauses] == ["share_cap", "wordless_trimmed"]
    assert [_pf(p, "why") for p in p2.pauses] == ["wordless_trimmed", "wordless_trimmed"]

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        run_tag="exp1_real_footage_1055_242",
    )

    for payload in (out, disk):
        assert "0" in payload["units"], f"unit 0 rejected: {payload['rejected'].get('0')}"
        assert "0" not in payload["rejected"]
        unit = payload["units"]["0"]
        assert unit["start"] == pytest.approx(UNIT_START, abs=0.05)
        assert unit["wordless_extended_end"] == pytest.approx(CAND2_PADDED_END, abs=0.001)
        assert unit["wordless_extended_end"] == round(unit["wordless_extended_end"], 3)
        assert unit["end"] == pytest.approx(CAND2_PADDED_END, abs=0.001)
        assert "wordless_cut_end" not in unit
        assert "extend_candidates" not in unit
        assert "extend_tried" not in unit
        pauses = unit["tightening"]["pauses"]
        assert [_pf(p, "why") for p in pauses] == ["wordless_trimmed", "wordless_trimmed"]


def test_expected1_payoff_lost_at_1055_242_extends_past_1058_743_to_1063_726(
    tmp_path, monkeypatch
):
    """Same real-footage numbers (1055.242, 3.811 s stretch, cand 1 at 1058.743 fails, cand 2 at
    1063.726 passes) when shortening is blocked by payoff_lost instead of question_end."""
    words, curve, clips, payoff_idx = _build_real_footage_1055_fixture(
        [
            ("Wait right there until the next green light comes.", 1055.342, CAND1_SENT_END),
            (
                "Stay right on the line because I am in the left turn lane.",
                1059.193,
                CAND2_SENT_END,
            ),
        ],
        pre_gap_text="And can you give me twenty seconds.",
    )

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        run_tag="exp1_payoff_lost_1055_242",
    )

    for payload in (out, disk):
        assert "0" in payload["units"], f"unit 0 rejected: {payload['rejected'].get('0')}"
        unit = payload["units"]["0"]
        assert unit["wordless_extended_end"] == pytest.approx(CAND2_PADDED_END, abs=0.001)
        assert unit["end"] == pytest.approx(CAND2_PADDED_END, abs=0.001)
        assert "wordless_cut_end" not in unit


# ---------------------------------------------------------------------------
# Rule 2: Truthful gate rejection record (`end` and `extend_candidates`)
# ---------------------------------------------------------------------------


def test_rule2_real_footage_rejection_records_planner_end_1055_242_and_extend_candidates(
    tmp_path, monkeypatch
):
    """When unit 1055.242 (scored clip end 1058.74) tries cand 1 at 1058.743 (fails: stretch
    still > 3.0 s) and has no passing candidate within 12.0 s, its rejection record carries
    end == 1055.242 (never 1058.74 or cand 1's end) and extend_candidates listing cand 1."""
    words, curve, clips, payoff_idx = _build_real_footage_1055_fixture(
        [
            ("Wait right there until the next green light comes.", 1055.342, CAND1_SENT_END),
        ]
    )

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        run_tag="rule2_real_footage_1055_242",
    )

    _assert_truthful_gate_rejection(
        out,
        disk,
        "0",
        expected_end=PLANNER_UNIT_END,
        expected_cut="question_end",
        expected_tried=1,
        expected_sent_ends=[CAND1_SENT_END],
    )
    assert out["rejected"]["0"]["end"] != pytest.approx(SCORED_CLIP_END, abs=0.01)


def test_rule2_rejection_with_no_candidates_records_planner_end_and_omits_extend_candidates(
    tmp_path, monkeypatch
):
    """When planner end (1055.242) differs from scored clip end (1058.74) and 0 candidates exist
    within 12.0 s, rejection record carries end == 1055.242, extend_tried == 0, and no extend_candidates."""
    words, curve, clips, payoff_idx = _build_real_footage_1055_fixture([])

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        run_tag="rule2_no_candidates_1055_242",
    )

    _assert_truthful_gate_rejection(
        out,
        disk,
        "0",
        expected_end=PLANNER_UNIT_END,
        expected_cut="question_end",
        expected_tried=0,
    )


def test_rule2_payoff_lost_rejection_records_planner_end_and_extend_candidates(
    tmp_path, monkeypatch
):
    """payoff_lost rejection records planner end 1055.242 (not scored clip end 1058.74),
    extend_tried == 2, and extend_candidates listing both tried candidates in order."""
    cand2_q_end = 1062.500
    words, curve, clips, payoff_idx = _build_real_footage_1055_fixture(
        [
            ("Wait right there until the next green light comes.", 1055.342, CAND1_SENT_END),
            ("Are we clear to pull into that lane?", 1059.193, cand2_q_end),
        ],
        pre_gap_text="And can you give me twenty seconds.",
    )

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        run_tag="rule2_payoff_lost_rejection",
    )

    _assert_truthful_gate_rejection(
        out,
        disk,
        "0",
        expected_end=PLANNER_UNIT_END,
        expected_cut="payoff_lost",
        expected_tried=2,
        expected_sent_ends=[CAND1_SENT_END, cand2_q_end],
    )


def test_rule2_too_short_wordless_mid_rejection_records_planner_end_not_clip_end(
    tmp_path, monkeypatch
):
    """A wordless_mid rejection where shortening is below min_length_s (no wordless_cut, no
    extension attempt) still records the unit end the gate judged (1044.5), not c['end'] (1048.0)."""
    start = UNIT_START
    # Short speech before stretch: 8.0 s < min_length_s (15.0 s).
    w_open = (
        _span_sentence(STRONG_HOOK, start, 1016.0)
        + _span_sentence("Drivers near the corner kept watching the signal.", 1016.1, 1020.0)
    )
    # 3.811 s loud stretch: 1020.000..1023.811 (wants 2.811 s cut).
    w_mid = _span_sentence(
        "Then they waited quietly near the studio desk while the red signal blinked.",
        1023.811,
        1029.500,
    )
    # 11.5 s loud pause: 1029.500..1041.000 (wants 10.5 s cut).
    # Raw at 1044.500 = 32.50 s, cap = 11.375 s: 10.5 <= 11.375 < 13.311 -> 3.811 s kept whole.
    w_close = _span_sentence("Then we reached the corner signal now.", 1041.000, 1044.150)
    planned_end = round(1044.150 + END_PAD_S, 3)  # 1044.5
    scored_end = 1048.0

    words = _clean_survivor_words() + w_open + w_mid + w_close
    curve = _make_curve(1070.0, grid_sec=0.1, default_rms=AMP_MINUS_25)
    clips = [
        _score_clip(start, scored_end, score=0.90, summary="too short wordless unit"),
        _clean_survivor_clip(),
    ]

    t = _tighten()
    plan = t.plan_cuts(t.find_pauses(words, start, planned_end), start, planned_end, curve=curve)
    assert [_pf(p, "why") for p in plan.pauses] == ["share_cap", "wordless_trimmed"]

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(),
        run_tag="rule2_too_short_end",
    )

    for payload in (out, disk):
        assert "0" not in payload["units"]
        rec = payload["rejected"]["0"]
        assert "wordless_mid" in rec["reasons"]
        assert rec["wordless_s"] == pytest.approx(WORDLESS_STRETCH_S, abs=0.02)
        assert "wordless_cut" not in rec
        assert "extend_tried" not in rec
        assert "extend_candidates" not in rec
        assert rec["end"] == pytest.approx(planned_end, abs=1e-4)
        assert rec["end"] == round(rec["end"], 3)
        assert rec["end"] != pytest.approx(scored_end, abs=0.01)


# ---------------------------------------------------------------------------
# Expected #2: Nearest passing sentence finishes 12.5 s after unit end
# ---------------------------------------------------------------------------


def test_expected2_nearest_passing_at_12_5s_rejected_records_own_end_and_extend_candidates(
    tmp_path, monkeypatch
):
    """Expected #2: Two failing candidates within 12.0 s (1058.743 fails wordless, 1062.500 fails
    question) and nearest passing sentence at +12.5 s (1067.742) -> rejected; extend_tried == 2;
    end == 1055.242; extend_candidates lists the 2 candidates within 12.0 s."""
    cand2_q_end = 1062.500
    passing_12_5_end = round(PLANNER_UNIT_END + 12.5, 3)  # 1067.742

    words, curve, clips, payoff_idx = _build_real_footage_1055_fixture(
        [
            ("Wait right there until the next green light comes.", 1055.342, CAND1_SENT_END),
            ("Are we clear to pull into that lane?", 1059.193, cand2_q_end),
            (
                "Stay right on the line because we finally pulled straight into the left turn lane.",
                1062.950,
                passing_12_5_end,
            ),
        ]
    )

    # Precondition: the +12.5 s sentence WOULD pass tightening if it were within the 12.0 s window.
    t = _tighten()
    p_late = t.plan_cuts(
        t.find_pauses(words, UNIT_START, round(passing_12_5_end + END_PAD_S, 3)),
        UNIT_START,
        round(passing_12_5_end + END_PAD_S, 3),
        curve=curve,
    )
    assert [_pf(p, "why") for p in p_late.pauses] == ["wordless_trimmed", "wordless_trimmed"]

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        run_tag="exp2_passing_at_12_5s",
    )

    _assert_truthful_gate_rejection(
        out,
        disk,
        "0",
        expected_end=PLANNER_UNIT_END,
        expected_cut="question_end",
        expected_tried=2,
        expected_sent_ends=[CAND1_SENT_END, cand2_q_end],
    )


def test_expected2_nearest_passing_at_12_5s_with_no_candidates_within_12s(
    tmp_path, monkeypatch
):
    """Expected #2 variant: Single passing sentence finishing 12.5 s after 1055.242 (0 candidates
    within 12.0 s) -> rejected with extend_tried == 0, end == 1055.242, no extend_candidates."""
    passing_12_5_end = round(PLANNER_UNIT_END + 12.5, 3)  # 1067.742
    long_passing = (
        "Hold steady on the phone because we just passed the corner market near the main "
        "intersection and pulled straight into the open left turn lane right now today."
    )
    words, curve, clips, payoff_idx = _build_real_footage_1055_fixture(
        [(long_passing, 1055.342, passing_12_5_end)]
    )

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        run_tag="exp2_passing_at_12_5s_zero_in_window",
    )

    _assert_truthful_gate_rejection(
        out,
        disk,
        "0",
        expected_end=PLANNER_UNIT_END,
        expected_cut="question_end",
        expected_tried=0,
    )


# ---------------------------------------------------------------------------
# Expected #3: Five sentences within 12.0 s, only fifth would pass -> tried 4
# ---------------------------------------------------------------------------


def test_expected3_five_sentences_within_12s_only_fifth_passes_rejected_tried_4(
    tmp_path, monkeypatch
):
    """Expected #3: Five sentences finish within 12.0 s of 1055.242; #1..#4 fail and only #5
    (1066.50, +11.258 s <= 12.0 s) would pass -> rejected, extend_tried == 4, end == 1055.242,
    extend_candidates lists #1..#4 in order."""
    c1, c2, c3, c4, c5 = 1057.000, 1059.100, 1061.200, 1063.300, 1066.500
    assert c5 <= PLANNER_UNIT_END + 12.0

    words, curve, clips, payoff_idx = _build_real_footage_1055_fixture(
        [
            ("Did you see that sign?", 1055.342, c1),
            ("Should we turn left here?", 1057.450, c2),
            ("Is the light still green?", 1059.550, c3),
            ("Can we clear the corner?", 1061.650, c4),
            ("Stay right on the line because I am in the left turn lane.", 1063.750, c5),
        ]
    )

    # Precondition: candidate #5 would trim both pauses if tried.
    t = _tighten()
    p5 = t.plan_cuts(
        t.find_pauses(words, UNIT_START, round(c5 + END_PAD_S, 3)),
        UNIT_START,
        round(c5 + END_PAD_S, 3),
        curve=curve,
    )
    assert [_pf(p, "why") for p in p5.pauses] == ["wordless_trimmed", "wordless_trimmed"]

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        run_tag="exp3_five_within_12s_fifth_passes",
    )

    _assert_truthful_gate_rejection(
        out,
        disk,
        "0",
        expected_end=PLANNER_UNIT_END,
        expected_cut="question_end",
        expected_tried=4,
        expected_sent_ends=[c1, c2, c3, c4],
    )


def test_rule1_fourth_candidate_within_12s_passes_when_first_three_fail(
    tmp_path, monkeypatch
):
    """Control for WORDLESS_EXTEND_TRIES == 4: when #1..#3 fail and #4 (1063.726, +8.484 s)
    passes within 12.0 s, #4 is tried and accepted (previously rejected under the old cap of 3)."""
    words, curve, clips, payoff_idx = _build_real_footage_1055_fixture(
        [
            ("Did you see that sign?", 1055.342, 1057.000),
            ("Should we turn left here?", 1057.450, 1059.100),
            ("Is the light still green?", 1059.550, 1061.200),
            ("Wait right there, I am in the turn lane.", 1061.650, CAND2_SENT_END),
        ]
    )

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        run_tag="rule1_fourth_candidate_passes",
    )

    for payload in (out, disk):
        assert "0" in payload["units"], f"unit 0 rejected: {payload['rejected'].get('0')}"
        unit = payload["units"]["0"]
        assert unit["wordless_extended_end"] == pytest.approx(CAND2_PADDED_END, abs=0.001)
        assert unit["end"] == pytest.approx(CAND2_PADDED_END, abs=0.001)


# ---------------------------------------------------------------------------
# Expected #4: Exact 12.0 s included, 12.05 s excluded
# ---------------------------------------------------------------------------


def test_expected4_boundary_exact_12_0s_included_and_12_05s_excluded(
    tmp_path, monkeypatch
):
    """Expected #4: Sentence finishing at exact cur_end + 12.0 s (1067.242) is a candidate and
    passes; sentence finishing at cur_end + 12.05 s (1067.292) is not (rejected, extend_tried == 0)."""
    exact_12_end = round(PLANNER_UNIT_END + 12.0, 3)  # 1067.242
    over_12_end = round(PLANNER_UNIT_END + 12.05, 3)  # 1067.292
    long_passing = (
        "Hold steady on the phone because we just passed the corner market near the main "
        "intersection and pulled straight into the open left turn lane right now today."
    )

    # A) Exact +12.0 s -> included and kept.
    words_in, curve_in, clips_in, payoff_in = _build_real_footage_1055_fixture(
        [(long_passing, 1055.342, exact_12_end)]
    )
    after_in = [s for s in sentences_of(words_in) if s.end > PLANNER_UNIT_END]
    assert len(after_in) == 1
    assert after_in[0].end == pytest.approx(exact_12_end, abs=1e-4)

    out_in, disk_in, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words_in,
        clips_in,
        curve_in,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_in}}),
        run_tag="exp4_exact_12_0s",
    )
    expected_ext = round(exact_12_end + END_PAD_S, 3)  # 1067.592
    for payload in (out_in, disk_in):
        assert "0" in payload["units"], f"unit 0 rejected: {payload['rejected'].get('0')}"
        unit = payload["units"]["0"]
        assert unit["wordless_extended_end"] == pytest.approx(expected_ext, abs=0.001)
        assert unit["end"] == pytest.approx(expected_ext, abs=0.001)

    # B) +12.05 s -> excluded, rejected with extend_tried == 0 and truthful end 1055.242.
    words_out, curve_out, clips_out, payoff_out = _build_real_footage_1055_fixture(
        [(long_passing, 1055.342, over_12_end)]
    )
    after_out = [s for s in sentences_of(words_out) if s.end > PLANNER_UNIT_END]
    assert len(after_out) == 1
    assert after_out[0].end == pytest.approx(over_12_end, abs=1e-4)

    out_over, disk_over, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words_out,
        clips_out,
        curve_out,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_out}}),
        run_tag="exp4_over_12_05s",
    )
    _assert_truthful_gate_rejection(
        out_over,
        disk_over,
        "0",
        expected_end=PLANNER_UNIT_END,
        expected_cut="question_end",
        expected_tried=0,
    )


# ---------------------------------------------------------------------------
# Rule 1 checks still enforced in the wider 12.0 s window (length, neighbour, order)
# ---------------------------------------------------------------------------


def test_rule1_length_limit_enforced_in_wider_12s_window(tmp_path, monkeypatch):
    """A passing sentence at +9.5 s (inside 12.0 s, outside old 8.0 s) whose tightened duration
    exceeds max_length_s is rejected with truthful end and extend_candidates; raising max_length_s
    accepts it."""
    cand_9_5_end = round(PLANNER_UNIT_END + 9.5, 3)  # 1064.742
    long_passing = (
        "Hold steady on the phone because we just passed the corner market "
        "and pulled straight into the open left turn lane right now."
    )
    words, curve, clips, payoff_idx = _build_real_footage_1055_fixture(
        [(long_passing, 1055.342, cand_9_5_end)]
    )
    # Tightened duration at 1065.092: (1065.092 - 1012.0) - 17.311 = 35.781 s.
    # Original tightened duration at 1055.242: 43.242 - 14.5 = 28.742 s <= 33.0 s.

    # A) max_length_s=33.0 rejects the 35.781 s extended candidate.
    out_cap, disk_cap, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        autoclip_opts={"max_length_s": 33.0},
        run_tag="rule1_length_cap_12s",
    )
    _assert_truthful_gate_rejection(
        out_cap,
        disk_cap,
        "0",
        expected_end=PLANNER_UNIT_END,
        expected_cut="question_end",
        expected_tried=1,
        expected_sent_ends=[cand_9_5_end],
    )

    # B) Control with max_length_s=40.0 accepts the +9.5 s candidate.
    out_ok, disk_ok, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        autoclip_opts={"max_length_s": 40.0},
        run_tag="rule1_length_ok_12s",
    )
    expected_ext = round(cand_9_5_end + END_PAD_S, 3)  # 1065.092
    for payload in (out_ok, disk_ok):
        assert "0" in payload["units"], f"unit 0 rejected: {payload['rejected'].get('0')}"
        assert payload["units"]["0"]["wordless_extended_end"] == pytest.approx(expected_ext, abs=0.001)


def test_rule1_neighbour_limit_enforced_in_wider_12s_window(tmp_path, monkeypatch):
    """In the wider 12.0 s window (1055.242 -> cand 1 at 1058.743 fails wordless, cand 2 at
    1063.726 passes), a surviving unit starting at 1060.500 still blocks cand 2 (and records
    end == 1055.242 with extend_candidates); when 1060.500 is rejected later, cand 2 succeeds."""
    neighbour_start = 1060.500
    words, curve, base_clips, payoff_idx = _build_real_footage_1055_fixture(
        [
            ("Wait right there until the next green light comes.", 1055.342, CAND1_SENT_END),
            (
                "Ten thousand dollars waits right in the left turn lane!",
                neighbour_start,
                CAND2_SENT_END,
            ),
        ]
    )
    # Add continuous speech from 1064.20 to 1086.0 (first sentence ends at 1071.5 > 1055.242 + 12.0)
    # so the neighbour at 1060.5..1086.35 meets min_length_s without adding extra <= 12 s candidates.
    w_neighbour_tail = (
        _span_sentence(
            "Every camera on the street stayed steady while the crew checked the signal near the corner.",
            1064.20,
            1071.50,
        )
        + _span_sentence(
            "Drivers near the corner kept watching the crosswalk until the open lane cleared completely.",
            1071.60,
            1078.80,
        )
        + _span_sentence(
            "The crew logged every timestamp cleanly before closing the studio desk tonight.",
            1078.90,
            1086.00,
        )
    )
    all_words = words + w_neighbour_tail
    curve_big = _make_curve(1110.0, grid_sec=0.1, default_rms=AMP_MINUS_25)
    clips = [
        base_clips[0],
        _score_clip(neighbour_start, 1086.35, score=0.86, summary="neighbour at 1060.5"),
        base_clips[1],
    ]

    # Verify only CAND1_SENT_END and CAND2_SENT_END fall inside (1055.242, 1067.242],
    # and cand 2 trims the 3.811 s stretch cleanly with longest wordless <= 3.0 s.
    in_window = [
        s.end for s in sentences_of(all_words) if PLANNER_UNIT_END < s.end <= PLANNER_UNIT_END + 12.0
    ]
    assert in_window == [pytest.approx(CAND1_SENT_END, abs=1e-4), pytest.approx(CAND2_SENT_END, abs=1e-4)]
    t = _tighten()
    p2 = t.plan_cuts(
        t.find_pauses(all_words, UNIT_START, CAND2_PADDED_END),
        UNIT_START,
        CAND2_PADDED_END,
        curve=curve_big,
    )
    longest_s, _ = t.longest_wordless(all_words, p2)
    assert longest_s <= 3.0

    # A) Neighbour at 1060.5 survives -> blocks cand 2, rejected with truthful end and extend_candidates.
    out_blk, disk_blk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        all_words,
        clips,
        curve_big,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        run_tag="rule1_neighbour_blocks_12s",
    )
    _assert_truthful_gate_rejection(
        out_blk,
        disk_blk,
        "0",
        expected_end=PLANNER_UNIT_END,
        expected_cut="question_end",
        expected_tried=2,
        expected_sent_ends=[CAND1_SENT_END, CAND2_SENT_END],
    )
    assert "1" in out_blk["units"]

    # B) Control: Neighbour at 1060.5 rejected later (originality_gate) -> unit 0 extends to 1064.076.
    out_free, disk_free, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        all_words,
        clips,
        curve_big,
        client=_NeighbourStageClient(
            plan_overrides={
                0: {"payoff_sentence": payoff_idx},
                1: {"context_card": "", "card_adds_info": False},
            }
        ),
        autoclip_opts={"info_card": True},  # HS1: card_adds_info=False induces originality_gate.
        run_tag="rule1_neighbour_rejected_12s",
    )
    for payload in (out_free, disk_free):
        assert "0" in payload["units"], f"unit 0 rejected: {payload['rejected'].get('0')}"
        assert payload["units"]["0"]["wordless_extended_end"] == pytest.approx(CAND2_PADDED_END, abs=0.001)
        assert "originality_gate" in payload["rejected"]["1"]["reasons"]


def test_rule1_nearest_first_order_in_wider_12s_window(tmp_path, monkeypatch):
    """When two passing sentences finish in (8.0, 12.0] after 1055.242 (at 1063.726 and 1066.500),
    nearest-first picks 1063.726 (padded 1064.076), not the later 1066.500."""
    words, curve, clips, payoff_idx = _build_real_footage_1055_fixture(
        [
            ("Wait right there until the next green light comes.", 1055.342, CAND1_SENT_END),
            (
                "Stay right on the line because I am in the left turn lane.",
                1059.193,
                CAND2_SENT_END,
            ),
            ("Everyone rolled straight through the green arrow cleanly.", 1064.176, 1066.500),
        ]
    )

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(plan_overrides={0: {"payoff_sentence": payoff_idx}}),
        run_tag="rule1_nearest_first_12s",
    )

    for payload in (out, disk):
        assert "0" in payload["units"], f"unit 0 rejected: {payload['rejected'].get('0')}"
        unit = payload["units"]["0"]
        assert unit["wordless_extended_end"] == pytest.approx(CAND2_PADDED_END, abs=0.001)
        assert unit["end"] == pytest.approx(CAND2_PADDED_END, abs=0.001)


# ---------------------------------------------------------------------------
# Rule 3: Extended unit rejected later preserves its rejection record fields
# ---------------------------------------------------------------------------


def test_rule3_extended_unit_rejected_later_keeps_extension_record_unchanged(
    tmp_path, monkeypatch
):
    """Unit planned at 1055.242, extended across the wider window to 1064.076, and then rejected
    by originality_gate still records end == 1064.076, wordless_extended_end == 1064.076,
    end_before_extension == 1055.242, card_reject, vo_reject, and no extend_candidates."""
    words, curve, clips, payoff_idx = _build_real_footage_1055_fixture(
        [
            ("Wait right there until the next green light comes.", 1055.342, CAND1_SENT_END),
            (
                "Stay right on the line because I am in the left turn lane.",
                1059.193,
                CAND2_SENT_END,
            ),
        ]
    )

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(
            plan_overrides={
                0: {
                    "payoff_sentence": payoff_idx,
                    "context_card": "",
                    "card_adds_info": False,
                }
            }
        ),
        autoclip_opts={"info_card": True},  # HS1: card_adds_info=False induces originality_gate.
        run_tag="rule3_extended_then_originality_gate",
    )

    for payload in (out, disk):
        assert "0" not in payload["units"]
        rec = payload["rejected"]["0"]
        assert rec["reasons"] == ["originality_gate"]
        assert rec["end"] == pytest.approx(CAND2_PADDED_END, abs=0.001)
        assert rec["wordless_extended_end"] == pytest.approx(CAND2_PADDED_END, abs=0.001)
        assert rec["end_before_extension"] == pytest.approx(PLANNER_UNIT_END, abs=0.001)
        assert "card_reject" in rec and "vo_reject" in rec
        assert "extend_candidates" not in rec
