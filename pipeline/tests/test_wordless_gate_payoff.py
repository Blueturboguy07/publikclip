"""Spec tests for the wordless gate payoff and question-ending rules (ROUND-SPEC.md).

Covers:
- Expected #1: question ending before a long wordless stretch rejected with
  wordless_mid, wordless_s, and wordless_cut="question_end".
- Expected #2: statement ending before the stretch with no payoff sentence
  recorded (-1) shortened as today.
- Expected #3: statement ending before the stretch with the plan's payoff
  sentence after the stretch rejected with wordless_mid, wordless_s, and
  wordless_cut="payoff_lost".
- Expected #4: payoff sentence ending before the stretch kept and shortened
  before the stretch.
- Trailing quote marks and closing brackets after a question mark
  (e.g. seconds?", seconds?', seconds?), seconds?]).
- Both rules failing at once: wordless_cut="question_end" wins over
  "payoff_lost".
- Controls: tightening off unchanged, unit with no long stretch unchanged,
  earlier question followed by statement ending before stretch shortened,
  non-question quote/bracket ending shortened, and too-short rejection without
  wordless_cut.

Written from ROUND-SPEC.md and existing test helpers only.
"""

from __future__ import annotations

import pytest

from publikclip_pipeline.autoclip_profile.text import sentences_of
from tests.test_mid_wordless import _run_stage_with_client
from tests.test_tighten_partial import _make_curve, _pf, _tighten
from tests.test_tighten_stage import (
    _FakeSpokenClient,
    _clean_four_sentences,
    _score_clip,
    make_sentence,
)
from tests.test_wordless_gate import (
    AMP_MINUS_25,
    _expected_case2_8s_gap_fixture,
    _fill_continuous_speech,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _PayoffSpokenClient(_FakeSpokenClient):
    """Subclass of _FakeSpokenClient that overrides payoff_sentence per clip index."""

    def __init__(self, payoff_by_clip: dict[int, int]):
        super().__init__()
        self._payoff_by_clip = dict(payoff_by_clip)

    def _plan_entry(self, idx: int, payoff_sentence: int) -> dict:
        chosen = self._payoff_by_clip.get(idx, payoff_sentence)
        return super()._plan_entry(idx, chosen)


def _real_footage_payoff_fixture(
    *,
    last_before_gap: str = "seconds?",
    penultimate_sentence: str = "This is unbelievable.",
    score: float = 0.85,
) -> tuple[list[dict], dict, dict, dict[str, int]]:
    """Real-footage-shaped unit from ROUND-SPEC.md:
    - 1014.90..1040.50: clean continuous opening speech (past 5.0 s hook window)
    - 1040.60..1041.55: penultimate sentence ("This is unbelievable.")
    - 1041.65..1044.00: final pre-gap sentence ("Can you give me 20 <last_before_gap>")
    - 1044.00..1051.94: 7.94 s loud wordless stretch (kept whole by share_cap)
    - 1051.94..1053.50: mid speech ("Guys, wait right here for a second.")
    - 1053.50..1066.50: 13.0 s loud pause (trimmed to 1.0 s -> removes 12.0 s;
      12.0 + 6.94 = 18.94 > 0.35 * 53.7 = 18.795 so share_cap keeps 7.94 s whole)
    - 1066.50..1068.25: closing punchline ("I'm in the left turn lane.")
    - Clip window: [1014.9, 1068.6] (53.7 s; tightened 41.7 s inside bucket 25-45;
      shortened [1014.9, 1044.12] is 29.22 s >= 15.0 s min_length_s).

    Returns (words, curve, clip, sent_indices) where sent_indices maps:
      - "penultimate": index of penultimate_sentence (ends 1041.55)
      - "pre_gap": index of "Can you give me 20 ..." (ends 1044.00)
      - "post_gap": index of "Guys, ..." (ends 1053.50)
      - "punchline": index of "I'm in the left turn lane." (ends 1068.25)
    """
    w_open = _fill_continuous_speech(1014.9, 1040.5)

    w_pen, pen_end = make_sentence(
        penultimate_sentence, 1040.60, word_dur=0.28, word_gap=0.055
    )
    assert pen_end == pytest.approx(1041.55, abs=1e-4)

    w_pre, pre_end = make_sentence(
        f"Can you give me 20 {last_before_gap}",
        1041.65,
        word_dur=0.35,
        word_gap=0.05,
    )
    assert pre_end == pytest.approx(1044.00, abs=1e-4)

    w_mid, mid_end = make_sentence(
        "Guys, wait right here for a second.",
        1051.94,
        word_dur=0.18,
        word_gap=0.05,
    )
    assert mid_end == pytest.approx(1053.50, abs=1e-4)

    w_end, end_t = make_sentence(
        "I'm in the left turn lane.",
        1066.50,
        word_dur=0.25,
        word_gap=0.05,
    )
    assert end_t == pytest.approx(1068.25, abs=1e-4)

    words = w_open + w_pen + w_pre + w_mid + w_end
    curve = _make_curve(1074.0, grid_sec=0.1, default_rms=AMP_MINUS_25)
    clip = _score_clip(1014.9, 1068.6, score=score)

    sents = sentences_of(words)
    assert len(sents) >= 4
    sent_indices = {
        "penultimate": len(sents) - 4,
        "pre_gap": len(sents) - 3,
        "post_gap": len(sents) - 2,
        "punchline": len(sents) - 1,
    }
    assert sents[sent_indices["penultimate"]].end == pytest.approx(1041.55, abs=1e-4)
    assert sents[sent_indices["pre_gap"]].end == pytest.approx(1044.00, abs=1e-4)
    assert sents[sent_indices["post_gap"]].end == pytest.approx(1053.50, abs=1e-4)
    assert sents[sent_indices["punchline"]].end == pytest.approx(1068.25, abs=1e-4)

    # Precondition: without the gate, plan_cuts keeps 1044.0..1051.94 whole via share_cap.
    t = _tighten()
    pre_plan = t.plan_cuts(t.find_pauses(words, 1014.9, 1068.6), 1014.9, 1068.6, curve=curve)
    assert [_pf(p, "why") for p in pre_plan.pauses] == ["share_cap", "wordless_trimmed"]
    assert pre_plan.pauses[0].start == pytest.approx(1044.0)
    assert pre_plan.pauses[0].end == pytest.approx(1051.94)

    return words, curve, clip, sent_indices


def _run_with_clean_clip0(
    tmp_path,
    monkeypatch,
    words_c1: list[dict],
    curve: dict,
    clip_c1: dict,
    *,
    payoff_c1: int,
    autoclip_opts: dict | None = None,
    run_tag: str = "run",
) -> dict:
    """Run AutoclipStage with a clean passing clip 0 and the target test clip at index 1."""
    clean_w, clean_end = _clean_four_sentences(2.0)
    clips = [_score_clip(2.0, round(clean_end + 0.2, 4), score=0.95), clip_c1]
    opts = {
        "tighten": True,
        "min_length_s": 15.0,
        "max_length_s": 70.0,
        "length_bucket": "25-45",
        **(autoclip_opts or {}),
    }
    return _run_stage_with_client(
        tmp_path,
        monkeypatch,
        clean_w + words_c1,
        clips,
        curve,
        client=_PayoffSpokenClient({1: payoff_c1}),
        autoclip_opts=opts,
        run_tag=run_tag,
    )


def _assert_rejected_wordless_cut(out: dict, expected_cut: str, expected_wordless_s: float = 7.94) -> None:
    assert "1" in out["rejected"], f"expected clip 1 rejected, got units={list(out['units'])}"
    assert "1" not in out["units"]
    assert 1 not in out["order"]
    rec = out["rejected"]["1"]
    assert "wordless_mid" in rec["reasons"]
    assert "wordless_s" in rec
    val = rec["wordless_s"]
    assert isinstance(val, float)
    assert val == round(val, 3)
    assert val == pytest.approx(expected_wordless_s, abs=0.05)
    assert rec.get("wordless_cut") == expected_cut


# ---------------------------------------------------------------------------
# Four expected cases from ROUND-SPEC.md
# ---------------------------------------------------------------------------


def test_expected1_question_end_before_stretch_rejected(tmp_path, monkeypatch):
    words, curve, clip, _idx = _real_footage_payoff_fixture(last_before_gap="seconds?")
    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="exp1_question_end",
    )
    _assert_rejected_wordless_cut(out, "question_end", 7.94)


def test_expected2_statement_end_and_no_payoff_shortened_as_today(tmp_path, monkeypatch):
    t = _tighten()
    words, curve, clip, _idx = _real_footage_payoff_fixture(last_before_gap="seconds.")
    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="exp2_statement_no_payoff",
    )

    assert "1" not in out["rejected"]
    assert "1" in out["units"]
    assert 1 in out["order"]
    unit = out["units"]["1"]

    expected_end = round(1044.0 + t.WORD_PAD_S, 4)  # 1044.12
    assert unit["plan"]["payoff_sentence"] == -1
    assert unit["payoff_end"] is None
    assert unit["start"] == pytest.approx(1014.9, abs=0.05)
    assert unit["end"] == pytest.approx(expected_end, abs=0.02)
    assert unit["wordless_cut_end"] == pytest.approx(expected_end, abs=0.02)
    assert unit["duration"] == pytest.approx(29.22, abs=0.05)

    final_plan = t.plan_from_keep_ranges(unit["keep_ranges"])
    kept_words = [
        w for w in words if w["start"] >= unit["start"] - 0.05 and w["end"] <= unit["end"] + 0.05
    ]
    final_len, _ = t.longest_wordless(kept_words, final_plan)
    assert final_len <= t.MID_WORDLESS_MAX_S


def test_expected3_statement_end_with_payoff_after_stretch_rejected(tmp_path, monkeypatch):
    words, curve, clip, idx = _real_footage_payoff_fixture(last_before_gap="seconds.")
    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=idx["punchline"],
        run_tag="exp3_payoff_lost",
    )
    _assert_rejected_wordless_cut(out, "payoff_lost", 7.94)


@pytest.mark.parametrize(
    "slot,expected_payoff_end",
    [
        ("pre_gap", 1044.00),
        ("penultimate", 1041.55),
    ],
    ids=["payoff_right_before_stretch", "payoff_earlier_before_stretch"],
)
def test_expected4_payoff_before_stretch_shortened_as_today(
    tmp_path, monkeypatch, slot, expected_payoff_end
):
    t = _tighten()
    words, curve, clip, idx = _real_footage_payoff_fixture(last_before_gap="seconds.")
    payoff_idx = idx[slot]

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=payoff_idx,
        run_tag=f"exp4_{slot}",
    )

    assert "1" not in out["rejected"]
    assert "1" in out["units"]
    assert 1 in out["order"]
    unit = out["units"]["1"]

    assert unit["plan"]["payoff_sentence"] == payoff_idx
    assert unit["payoff_end"] == pytest.approx(expected_payoff_end, abs=0.02)
    assert unit["payoff_end"] <= 1044.0
    assert unit["start"] == pytest.approx(1014.9, abs=0.05)
    assert unit["end"] >= unit["payoff_end"] - 0.01
    assert unit["end"] <= 1044.5
    assert unit["duration"] >= 15.0

    final_plan = t.plan_from_keep_ranges(unit["keep_ranges"])
    kept_words = [
        w for w in words if w["start"] >= unit["start"] - 0.05 and w["end"] <= unit["end"] + 0.05
    ]
    final_len, _ = t.longest_wordless(kept_words, final_plan)
    assert final_len <= t.MID_WORDLESS_MAX_S


# ---------------------------------------------------------------------------
# Rule 1 edge cases: trailing quote marks and closing brackets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "last_word",
    [
        'seconds?"',
        "seconds?'",
        "seconds?\u201d",
        "seconds?\u2019",
        "seconds?)",
        "seconds?]",
        'seconds?)"',
    ],
    ids=[
        "ascii_dquote",
        "ascii_squote",
        "curly_dquote",
        "curly_squote",
        "close_paren",
        "close_bracket",
        "close_paren_and_dquote",
    ],
)
def test_question_mark_followed_by_quote_or_bracket_rejected(tmp_path, monkeypatch, last_word):
    words, curve, clip, _idx = _real_footage_payoff_fixture(last_before_gap=last_word)
    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag=f"q_trail_{abs(hash(last_word)) % 100000}",
    )
    _assert_rejected_wordless_cut(out, "question_end", 7.94)


# ---------------------------------------------------------------------------
# Precedence: both rules apply at once (question_end wins)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "last_word",
    ["seconds?", 'seconds?"'],
    ids=["plain_question", "quoted_question"],
)
def test_both_rules_apply_question_end_wins(tmp_path, monkeypatch, last_word):
    words, curve, clip, idx = _real_footage_payoff_fixture(last_before_gap=last_word)
    tag = "quoted" if '"' in last_word else "plain"
    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=idx["punchline"],
        run_tag=f"both_rules_{tag}",
    )
    _assert_rejected_wordless_cut(out, "question_end", 7.94)


# ---------------------------------------------------------------------------
# Controls (must pass both before and after implementation)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "last_word",
    ["seconds?", "seconds."],
    ids=["question_and_payoff_after", "statement_and_payoff_after"],
)
def test_control_tightening_off_unchanged(tmp_path, monkeypatch, last_word):
    words, curve, clip, idx = _real_footage_payoff_fixture(last_before_gap=last_word)
    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=idx["punchline"],
        autoclip_opts={"tighten": False, "length_bucket": "45-75"},
        run_tag=f"ctrl_off_{'q' if '?' in last_word else 's'}",
    )

    assert "1" not in out["rejected"]
    assert "1" in out["units"]
    assert 1 in out["order"]
    unit = out["units"]["1"]
    assert "tightening" not in unit
    assert "wordless_cut_end" not in unit
    assert unit["start"] == pytest.approx(1014.9, abs=0.05)
    assert unit["end"] == pytest.approx(1068.6, abs=0.45)


def test_control_unit_with_no_long_stretch_unchanged(tmp_path, monkeypatch):
    # A) Question mid-clip followed by a 2.5 s gap (<= 3.0 s) and punchline payoff: unchanged.
    w_open = _fill_continuous_speech(1014.9, 1028.0)
    w_q, q_end = make_sentence(
        "Can you give me 20 seconds?", 1028.10, word_dur=0.30, word_gap=0.05
    )
    assert q_end == pytest.approx(1030.15, abs=1e-4)
    w_after, after_end = make_sentence(
        "Guys, I am in the left turn lane right now.",
        round(q_end + 2.5, 4),
        word_dur=0.30,
        word_gap=0.05,
    )
    words_a = w_open + w_q + w_after
    clip_end_a = round(after_end + 0.35, 4)
    curve_a = _make_curve(clip_end_a + 5.0, grid_sec=0.1, default_rms=AMP_MINUS_25)
    clip_a = _score_clip(1014.9, clip_end_a, score=0.85)
    last_idx_a = len(sentences_of(words_a)) - 1

    out_a = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words_a,
        curve_a,
        clip_a,
        payoff_c1=last_idx_a,
        run_tag="ctrl_no_long_stretch_mid_q",
    )
    assert "1" not in out_a["rejected"]
    unit_a = out_a["units"]["1"]
    assert "wordless_cut_end" not in unit_a
    assert unit_a["start"] == pytest.approx(1014.9, abs=0.05)
    assert unit_a["end"] == pytest.approx(clip_end_a, abs=0.2)

    # B) Unit ending on a question mark with continuous speech and no long stretch: unchanged.
    w_cont = _fill_continuous_speech(1014.9, 1034.0)
    w_end_q, end_q = make_sentence(
        "Can you give me 20 seconds?", 1034.10, word_dur=0.30, word_gap=0.05
    )
    words_b = w_cont + w_end_q
    clip_end_b = round(end_q + 0.35, 4)
    curve_b = _make_curve(clip_end_b + 5.0, grid_sec=0.1, default_rms=AMP_MINUS_25)
    clip_b = _score_clip(1014.9, clip_end_b, score=0.85)

    out_b = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words_b,
        curve_b,
        clip_b,
        payoff_c1=-1,
        run_tag="ctrl_no_long_stretch_end_q",
    )
    assert "1" not in out_b["rejected"]
    unit_b = out_b["units"]["1"]
    assert "wordless_cut_end" not in unit_b
    assert unit_b["start"] == pytest.approx(1014.9, abs=0.05)
    assert unit_b["end"] == pytest.approx(clip_end_b, abs=0.2)


def test_control_earlier_question_statement_last_word_shortened(tmp_path, monkeypatch):
    t = _tighten()
    words, curve, clip, _idx = _real_footage_payoff_fixture(
        penultimate_sentence="Is this unbelievable?",
        last_before_gap="seconds.",
    )
    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="ctrl_earlier_q_stmt_last",
    )

    assert "1" not in out["rejected"]
    unit = out["units"]["1"]
    expected_end = round(1044.0 + t.WORD_PAD_S, 4)
    assert unit["end"] == pytest.approx(expected_end, abs=0.02)
    assert unit["wordless_cut_end"] == pytest.approx(expected_end, abs=0.02)


@pytest.mark.parametrize(
    "last_word",
    ['seconds."', "seconds.)", 'seconds!"]'],
    ids=["period_dquote", "period_paren", "bang_dquote_bracket"],
)
def test_control_non_question_quote_or_bracket_shortened(tmp_path, monkeypatch, last_word):
    t = _tighten()
    words, curve, clip, _idx = _real_footage_payoff_fixture(last_before_gap=last_word)
    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag=f"ctrl_non_q_{abs(hash(last_word)) % 100000}",
    )

    assert "1" not in out["rejected"]
    unit = out["units"]["1"]
    expected_end = round(1044.0 + t.WORD_PAD_S, 4)
    assert unit["end"] == pytest.approx(expected_end, abs=0.02)
    assert unit["wordless_cut_end"] == pytest.approx(expected_end, abs=0.02)


def test_control_too_short_rejection_has_no_wordless_cut_field(tmp_path, monkeypatch):
    words_c1, curve_c1, clips_c1 = _expected_case2_8s_gap_fixture()
    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words_c1,
        curve_c1,
        clips_c1[0],
        payoff_c1=-1,
        run_tag="ctrl_too_short_no_cut_reason",
    )

    assert "1" in out["rejected"]
    rec = out["rejected"]["1"]
    assert "wordless_mid" in rec["reasons"]
    assert rec["wordless_s"] == pytest.approx(7.94, abs=0.05)
    assert "wordless_cut" not in rec
