"""Spec tests for hook re-anchoring quality rules (ROUND-SPEC.md).

Written from ROUND-SPEC.md only. Covers Rule 1 (in-sentence pause limit vs
other gaps), Rule 2 (connective openers, needs_context, feature_score floor,
5.0 s shift cap, 5.0 s / 0.8 s extended dead air window), and Rule 3
(reanchor_skips recording, reason precedence, rounding, and 12-entry cap).
"""

from __future__ import annotations

import pytest

from publikclip_pipeline.autoclip_profile import hook
from publikclip_pipeline.autoclip_profile.hook import (
    HookResult,
    dead_air_in_window,
    evaluate_hook,
)
from publikclip_pipeline.autoclip_profile.text import sentences_of


# ---------------------------------------------------------------------------
# realistic transcript helpers
# ---------------------------------------------------------------------------


def make_sentence(
    text: str,
    start: float,
    *,
    word_dur: float = 0.22,
    word_gap: float = 0.05,
    seg: int = 0,
) -> tuple[list[dict], float]:
    """Build time-ordered word dicts for one spoken sentence."""
    words: list[dict] = []
    t = start
    for tok in text.split():
        words.append(
            {
                "word": tok,
                "start": round(t, 4),
                "end": round(t + word_dur, 4),
                "_seg": seg,
            }
        )
        t += word_dur + word_gap
    return words, round(t, 4)


def make_span_words(
    tokens: list[str],
    start: float,
    end: float,
    *,
    seg: int = 0,
) -> list[dict]:
    """Place tokens evenly so the first starts at `start` and the last ends at `end`."""
    n = len(tokens)
    assert n >= 1 and end > start
    if n == 1:
        return [{"word": tokens[0], "start": start, "end": end, "_seg": seg}]
    gap = 0.04
    word_dur = (end - start - gap * (n - 1)) / n
    assert word_dur > 0.02
    out: list[dict] = []
    t = start
    for i, tok in enumerate(tokens):
        w_start = start if i == 0 else round(t, 4)
        w_end = end if i == n - 1 else round(t + word_dur, 4)
        out.append({"word": tok, "start": w_start, "end": w_end, "_seg": seg})
        t += word_dur + gap
    return out


STRONG_HOOK = (
    "Nobody guessed the final box yet and ten thousand dollars is still on the table!"
)
STRONG_QUESTION = (
    "Why did nobody notice the ten thousand dollar mistake on stage right now?"
)
STRONG_FOLLOW = (
    "Pick one number right now before the buzzer stops the clock for good."
)
REVEAL_HOOK = (
    "Turns out the vault was completely empty all along during the studio taping."
)
WEAK_SENTENCE = (
    "Auto editing is still not very good in practice for long videos right now."
)
WEAK_FOLLOW = (
    "Every camera on the desk records raw footage onto a portable memory card."
)
ANAPHORIC_STRONG = (
    "He spent thirty thousand dollars in one week without telling anybody on stage!"
)
ANAPHORIC_WEAK = (
    "He walked down the quiet hallway after the morning production meeting ended."
)
SPONSOR_STRONG = (
    "Acme VPN is sponsored by our partners with code SHOW today."
)


def _dead_air_prefix(start: float = 10.0) -> list[dict]:
    """Short sentence ending at start + 0.22 so any candidate >= start + 1.0 causes dead air."""
    words, _ = make_sentence("Wait.", start)
    return words


def _strong_dead_air_opening(start: float = 10.0, gap_s: float = 0.85) -> tuple[list[dict], float]:
    """Opening with feature_score == 1.0 that fails Rule 1 with an in-sentence pause > 0.7 s."""
    part1 = make_span_words(["Thirty", "thousand", "dollars"], start, round(start + 0.60, 4))
    p2_start = round(start + 0.60 + gap_s, 4)
    part2, t2 = make_sentence("vanished overnight!", p2_start)
    return part1 + part2, t2


# ---------------------------------------------------------------------------
# control cases: must PASS before and after implementation
# ---------------------------------------------------------------------------


def test_control_clean_opening_passes_without_reanchor():
    s1, t1 = make_sentence(STRONG_HOOK, 10.0)
    s2, _ = make_sentence(STRONG_FOLLOW, round(t1 + 0.1, 4))
    words = s1 + s2

    for min_len in (None, 10.0):
        res = evaluate_hook(words, 10.0, 26.0, min_length_s=min_len)
        assert res.rejected is False
        assert res.reasons == []
        assert res.reanchored is False
        assert res.start == pytest.approx(10.0, abs=0.05)


def test_control_good_field_case_drops_filler_tail_and_opens_on_clean_question():
    # Spec good case: dropped a filler tail and opened on a clean question.
    filler_tail, _ = make_sentence("Yeah.", 10.0)
    q_start = 11.4
    question, tq = make_sentence(STRONG_QUESTION, q_start)
    follow, _ = make_sentence(STRONG_FOLLOW, round(tq + 0.1, 4))
    words = filler_tail + question + follow

    baseline = evaluate_hook(words, 10.0, 26.0, min_length_s=None)
    assert baseline.rejected is True
    assert "dead_air_first_2s" in baseline.reasons

    res = evaluate_hook(words, 10.0, 26.0, min_length_s=10.0)
    assert res.rejected is False
    assert res.reasons == []
    assert res.reanchored is True
    assert res.original_start == 10.0
    assert res.start == pytest.approx(q_start, abs=0.05)
    assert res.reanchored_s == pytest.approx(res.start - 10.0)
    assert res.reanchor_reason == "dead_air_first_2s"


@pytest.mark.parametrize("first_word", ["Wait.", "Stop!", "Ready?", 'Wait."'])
def test_control_between_sentence_punctuation_gap_0_4_passes_0_41_rejects(first_word):
    # base=0.0 so 0.9 - 0.5 == 0.4 exactly in IEEE 754 float arithmetic.
    s1 = [{"word": first_word, "start": 0.0, "end": 0.5, "_seg": 0}]
    s2_ok, t2_ok = make_sentence(STRONG_HOOK, 0.9)
    s3_ok, _ = make_sentence(STRONG_FOLLOW, round(t2_ok + 0.1, 4))
    res_ok = evaluate_hook(s1 + s2_ok + s3_ok, 0.0, 16.0, min_length_s=None)
    assert res_ok.rejected is False
    assert res_ok.dead_air_s == pytest.approx(0.4, abs=0.01)

    s2_bad, t2_bad = make_sentence(STRONG_HOOK, 0.91)
    s3_bad, _ = make_sentence(STRONG_FOLLOW, round(t2_bad + 0.1, 4))
    res_bad = evaluate_hook(s1 + s2_bad + s3_bad, 0.0, 16.0, min_length_s=None)
    assert res_bad.rejected is True
    assert "dead_air_first_2s" in res_bad.reasons
    assert res_bad.dead_air_s == pytest.approx(0.41, abs=0.01)


def test_control_between_sentence_asr_segment_boundary_0_4_passes_0_41_rejects():
    # No terminal punctuation, but _seg changes from 0 to 1 (sentence boundary in text.py).
    s1 = [{"word": "Alright", "start": 0.0, "end": 0.5, "_seg": 0}]
    s2_ok, t2_ok = make_sentence(STRONG_HOOK, 0.9, seg=1)
    s3_ok, _ = make_sentence(STRONG_FOLLOW, round(t2_ok + 0.1, 4), seg=1)
    assert len(sentences_of(s1 + s2_ok + s3_ok)) == 3

    res_ok = evaluate_hook(s1 + s2_ok + s3_ok, 0.0, 16.0, min_length_s=None)
    assert res_ok.rejected is False
    assert res_ok.dead_air_s == pytest.approx(0.4, abs=0.01)

    s2_bad, t2_bad = make_sentence(STRONG_HOOK, 0.91, seg=1)
    s3_bad, _ = make_sentence(STRONG_FOLLOW, round(t2_bad + 0.1, 4), seg=1)
    res_bad = evaluate_hook(s1 + s2_bad + s3_bad, 0.0, 16.0, min_length_s=None)
    assert res_bad.rejected is True
    assert "dead_air_first_2s" in res_bad.reasons
    assert res_bad.dead_air_s == pytest.approx(0.41, abs=0.01)


def test_control_trailing_silence_in_2s_window_0_4_passes_0_41_rejects():
    # Same sentence continues after 2.0, but trailing silence inside [0.0, 2.0) keeps limit 0.4 s.
    head_ok = make_span_words(["Nobody", "guessed", "box", "seven", "yet"], 0.0, 1.6)
    tail_ok, _ = make_sentence("before ten thousand dollars vanished!", 2.05)
    res_ok = evaluate_hook(head_ok + tail_ok, 0.0, 16.0, min_length_s=None)
    assert res_ok.rejected is False
    assert res_ok.dead_air_s == pytest.approx(0.4, abs=0.01)

    head_bad = make_span_words(["Nobody", "guessed", "box", "seven", "yet"], 0.0, 1.59)
    tail_bad, _ = make_sentence("before ten thousand dollars vanished!", 2.05)
    res_bad = evaluate_hook(head_bad + tail_bad, 0.0, 16.0, min_length_s=None)
    assert res_bad.rejected is True
    assert "dead_air_first_2s" in res_bad.reasons
    assert res_bad.dead_air_s == pytest.approx(0.41, abs=0.01)


def test_control_dead_air_in_window_leading_gap_0_4_and_0_41():
    w_ok, _ = make_sentence(STRONG_HOOK, 0.4)
    w_bad, _ = make_sentence(STRONG_HOOK, 0.41)
    assert dead_air_in_window(w_ok, [], 0.0, 2.0) == pytest.approx(0.4, abs=1e-6)
    assert dead_air_in_window(w_bad, [], 0.0, 2.0) == pytest.approx(0.41, abs=1e-6)


def test_control_in_sentence_gap_over_0_7_still_rejects_and_non_pause_event_covers_it():
    p1 = make_span_words(["I", "just", "caught"], 0.0, 0.5)
    p2, t2 = make_sentence("a guy who spent over 30K in a week on mobile games!", 1.21)
    follow, _ = make_sentence(STRONG_FOLLOW, round(t2 + 0.1, 4))
    words = p1 + p2 + follow

    res = evaluate_hook(words, 0.0, 16.0, min_length_s=None)
    assert res.rejected is True
    assert "dead_air_first_2s" in res.reasons
    assert res.dead_air_s == pytest.approx(0.71, abs=0.01)

    laugh = [{"type": "laugh", "start": 0.45, "end": 1.25}]
    res_laugh = evaluate_hook(words, 0.0, 16.0, events=laugh, min_length_s=None)
    assert res_laugh.rejected is False

    pause_ev = [{"type": "pause", "start": 0.45, "end": 1.25}]
    res_pause = evaluate_hook(words, 0.0, 16.0, events=pause_ev, min_length_s=None)
    assert res_pause.rejected is True
    assert "dead_air_first_2s" in res_pause.reasons


@pytest.mark.parametrize(
    "cand_text",
    [
        "Um nobody guessed the final box yet with ten thousand dollars on the table!",
        "Like nobody guessed the final box yet with ten thousand dollars on the table!",
        "As everyone knows, nobody guessed the ten thousand dollar box on stage!",
        "Nobody forgot what happened as you said yesterday and everyone cheered loudly!",
    ],
    ids=["um_filler", "like_alone", "as_alone", "mid_sentence_as_you_said"],
)
def test_control_non_connective_openers_and_mid_sentence_phrase_still_qualify(cand_text):
    s1 = _dead_air_prefix(10.0)
    s2, t2 = make_sentence(cand_text, 11.5)
    s3, _ = make_sentence(STRONG_FOLLOW, round(t2 + 0.1, 4))
    words = s1 + s2 + s3

    res = evaluate_hook(words, 10.0, 28.0, min_length_s=10.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.original_start == 10.0


@pytest.mark.parametrize(
    "orig_kind,cand_text",
    [
        ("zero", WEAK_SENTENCE),
        ("reveal", REVEAL_HOOK),
        ("strong", STRONG_QUESTION),
    ],
    ids=["equal_0_0", "equal_0_8", "equal_1_0"],
)
def test_control_equal_feature_score_qualifies(orig_kind, cand_text):
    if orig_kind == "zero":
        s1 = _dead_air_prefix(10.0)
        s2_start = 11.6
    elif orig_kind == "reveal":
        p1 = make_span_words(["Turns", "out", "the"], 10.0, 10.5)
        p2, t1 = make_sentence("vault stayed closed.", 11.35)
        s1 = p1 + p2
        s2_start = round(t1 + 0.1, 4)
    else:
        s1, t1 = _strong_dead_air_opening(10.0, gap_s=0.85)
        s2_start = round(t1 + 0.1, 4)

    s2, t2 = make_sentence(cand_text, s2_start)
    s3, _ = make_sentence(STRONG_FOLLOW, round(t2 + 0.1, 4))
    words = s1 + s2 + s3

    orig = evaluate_hook(words, 10.0, 28.0, min_length_s=None)
    cand = evaluate_hook(words, s2_start, 28.0, min_length_s=None)
    assert orig.rejected is True and "dead_air_first_2s" in orig.reasons
    assert cand.rejected is False
    assert cand.feature_score == pytest.approx(orig.feature_score)

    res = evaluate_hook(words, 10.0, 28.0, min_length_s=10.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.start == pytest.approx(cand.start)


def test_control_shift_exact_5_0_qualifies():
    # base=0.0 so 5.0 - 0.0 == 5.0 exactly in IEEE 754.
    s1 = _dead_air_prefix(0.0)
    s2, t2 = make_sentence(SPONSOR_STRONG, 1.5)
    assert t2 < 4.9
    s3, t3 = make_sentence(STRONG_HOOK, 5.0)
    s4, _ = make_sentence(STRONG_FOLLOW, round(t3 + 0.1, 4))
    words = s1 + s2 + s3 + s4

    cand = evaluate_hook(words, 5.0, 22.0, min_length_s=None)
    assert cand.rejected is False and cand.start == 5.0

    res = evaluate_hook(words, 0.0, 22.0, min_length_s=10.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.start == pytest.approx(5.0)
    assert res.reanchored_s == pytest.approx(5.0)


def test_control_extended_gap_exact_0_8_and_gap_after_5s_and_event_covered_gap_qualify():
    # 1) Exact 0.8 s gap inside [2.0, 7.0): 5.0 - 4.2 <= 0.8 in IEEE 754.
    s1 = _dead_air_prefix(0.0)
    s2_a = make_span_words(
        ["Nobody", "guessed", "the", "final", "box", "yet", "for", "ten", "thousand", "dollars!"],
        2.0,
        4.2,
    )
    s2_b, _ = make_sentence(STRONG_FOLLOW, 5.0)
    words_exact = s1 + s2_a + s2_b
    res_exact = evaluate_hook(words_exact, 0.0, 20.0, min_length_s=10.0)
    assert res_exact.rejected is False
    assert res_exact.reanchored is True
    assert res_exact.start == pytest.approx(2.0)

    # 2) 1.5 s silence starting strictly after cand.start + 5.0 (at 7.1..8.6).
    s2_cont = make_span_words(
        [
            "Nobody", "guessed", "box", "seven", "yet", "and", "ten", "thousand",
            "dollars", "is", "still", "sitting", "right", "here", "on", "the",
            "main", "stage", "tonight!",
        ],
        2.0,
        7.1,
    )
    s3_late, _ = make_sentence(STRONG_FOLLOW, 8.6)
    res_late = evaluate_hook(s1 + s2_cont + s3_late, 0.0, 22.0, min_length_s=10.0)
    assert res_late.rejected is False
    assert res_late.reanchored is True
    assert res_late.start == pytest.approx(2.0)

    # 3) 1.2 s silence inside [2.0, 7.0) covered by a laugh event.
    s2_gap_a = make_span_words(
        ["Nobody", "guessed", "the", "final", "box", "yet", "for", "ten", "thousand", "dollars!"],
        2.0,
        4.5,
    )
    s2_gap_b, _ = make_sentence(STRONG_FOLLOW, 5.7)
    laugh = [{"type": "laugh", "start": 4.45, "end": 5.75}]
    res_ev = evaluate_hook(s1 + s2_gap_a + s2_gap_b, 0.0, 20.0, events=laugh, min_length_s=10.0)
    assert res_ev.rejected is False
    assert res_ev.reanchored is True
    assert res_ev.start == pytest.approx(2.0)


# ---------------------------------------------------------------------------
# new behaviour: exported spec constants
# ---------------------------------------------------------------------------


def test_spec_constants_exported_with_exact_values():
    assert getattr(hook, "IN_SENTENCE_PAUSE_MAX_S", None) == 0.7
    assert getattr(hook, "DEAD_AIR_MAX_S", None) == 0.4
    assert getattr(hook, "REANCHOR_MAX_SHIFT_S", None) == 5.0
    assert getattr(hook, "REANCHOR_CHECK_WINDOW_S", None) == 5.0
    assert getattr(hook, "REANCHOR_MAX_GAP_S", None) == 0.8


# ---------------------------------------------------------------------------
# new behaviour: field cases from ROUND-SPEC.md (Bad 1 and Bad 2)
# ---------------------------------------------------------------------------


def _build_bad1_transcript(*, pause_s: float = 0.54) -> tuple[list[dict], float]:
    """Spec Bad 1: 'I just caught a guy' ending at +1.24, 'who' at +1.24+pause_s,
    and at +11 s 'And as you said, like basically auto editing is still not very good.'"""
    start = 10.0
    p1 = make_span_words(["I", "just", "caught", "a", "guy"], start, round(start + 1.24, 4))
    p2_start = round(start + 1.24 + pause_s, 4)
    p2, t2 = make_sentence("who spent over 30K in a week on mobile games!", p2_start)
    filler_mid, _ = make_sentence(
        "Every single receipt showed another bundle bought after midnight on stream.",
        round(t2 + 0.1, 4),
    )
    backref_start = 21.0
    backref, tb = make_sentence(
        "And as you said, like basically auto editing is still not very good.",
        backref_start,
    )
    tail, _ = make_sentence(WEAK_FOLLOW, round(tb + 0.1, 4))
    return p1 + p2 + filler_mid + backref + tail, backref_start


def test_field_case_bad1_in_sentence_0_54s_pause_not_rejected_not_reanchored():
    words, _ = _build_bad1_transcript(pause_s=0.54)
    assert words[4]["word"] == "guy" and words[4]["end"] == 11.24
    assert words[5]["word"] == "who" and words[5]["start"] == 11.78

    for min_len in (10.0, None):
        res = evaluate_hook(words, 10.0, 36.0, min_length_s=min_len)
        assert res.rejected is False
        assert res.reasons == []
        assert res.reanchored is False
        assert res.start == pytest.approx(10.0, abs=0.05)
        assert res.dead_air_s == pytest.approx(0.54, abs=0.01)
        assert res.to_json()["reanchor_skips"] == []


def test_field_case_bad1_forced_opening_dead_air_still_blocks_backref_sentence():
    # Stretch the opening pause to 0.85 s so the opening IS rejected; verify the +11 s
    # back-reference sentence is still blocked by Rule 2 (connective_opener before weaker/shift).
    start = 10.0
    p1 = make_span_words(["I", "just", "caught", "a", "guy"], start, 10.8)
    p2, _ = make_sentence("who spent over 30K in a week on mobile games!", 11.65)
    backref_start = 21.0
    backref, tb = make_sentence(
        "And as you said, like basically auto editing is still not very good.",
        backref_start,
    )
    tail, _ = make_sentence(WEAK_FOLLOW, round(tb + 0.1, 4))
    words = p1 + p2 + backref + tail

    res = evaluate_hook(words, start, 36.0, min_length_s=10.0)
    assert res.rejected is True
    assert "dead_air_first_2s" in res.reasons
    assert res.reanchored is False
    skips = res.to_json()["reanchor_skips"]
    assert skips == [{"start": 21.0, "why": "connective_opener"}, {"start": round(tb + 0.1, 3), "why": "weaker_hook"}]


def test_field_case_bad2_can_you_give_me_20_seconds_with_1_31s_silence_at_3_6s_is_skipped():
    # Spec Bad 2: re-anchoring candidate "Can you give me 20 seconds?" is followed by
    # 1.31 s of silence at 3.6 s after its start; must be skipped as later_dead_air.
    s0 = _dead_air_prefix(10.0)
    cand_start = 12.0
    s1, t1 = make_sentence("Can you give me 20 seconds?", cand_start)
    # Speech continues until cand_start + 3.6 = 15.6, then 1.31 s of silence to 16.91.
    s2 = make_span_words(["Watch", "the", "real", "payoff", "right", "here."], round(t1 + 0.1, 4), 15.6)
    s3_start = 16.91
    s3, _ = make_sentence(STRONG_FOLLOW, s3_start)
    words = s0 + s1 + s2 + s3

    # Confirm the candidate passes ordinary 2 s evaluation and has strong features.
    cand_eval = evaluate_hook(words, cand_start, 30.0, min_length_s=None)
    assert cand_eval.rejected is False
    assert cand_eval.needs_context is False
    assert cand_eval.feature_score >= 1.0

    res = evaluate_hook(words, 10.0, 30.0, min_length_s=10.0)
    assert res.rejected is True
    assert "dead_air_first_2s" in res.reasons
    assert res.reanchored is False
    skips = res.to_json()["reanchor_skips"]
    assert skips[0] == {"start": 12.0, "why": "later_dead_air"}


# ---------------------------------------------------------------------------
# new behaviour: Rule 1 (in-sentence pause limit 0.7 s, dead_air_s, min_length_s=None)
# ---------------------------------------------------------------------------


def test_rule1_in_sentence_pause_exact_0_7_passes_both_modes():
    # base=0.0 so 1.2 - 0.5 == 0.7 exactly in IEEE 754.
    p1 = make_span_words(["I", "just", "caught"], 0.0, 0.5)
    p2, t2 = make_sentence("a guy who spent over 30K in a week on mobile games!", 1.2)
    follow, _ = make_sentence(STRONG_FOLLOW, round(t2 + 0.1, 4))
    words = p1 + p2 + follow

    for min_len in (None, 10.0):
        res = evaluate_hook(words, 0.0, 16.0, min_length_s=min_len)
        assert res.rejected is False
        assert res.reasons == []
        assert res.reanchored is False
        assert res.dead_air_s == pytest.approx(0.7, abs=0.01)


def test_rule1_applies_with_min_length_s_none_while_keeping_reanchoring_off():
    # 1) 0.60 s in-sentence pause with min_length_s=None -> not rejected.
    p1 = make_span_words(["Nobody", "guessed"], 0.0, 0.5)
    p2, t2 = make_sentence("box seven held ten thousand dollars all night!", 1.1)
    s_next, _ = make_sentence(STRONG_QUESTION, round(t2 + 0.1, 4))
    res_ok = evaluate_hook(p1 + p2 + s_next, 0.0, 20.0, min_length_s=None)
    assert res_ok.rejected is False
    assert res_ok.reanchored is False
    assert res_ok.dead_air_s == pytest.approx(0.6, abs=0.01)

    # 2) 0.71 s in-sentence pause with min_length_s=None -> rejected and NOT re-anchored
    # even though a clean later sentence exists.
    p2_bad, t2_bad = make_sentence("box seven held ten thousand dollars all night!", 1.21)
    s_next_bad, t3 = make_sentence(STRONG_QUESTION, round(t2_bad + 0.1, 4))
    s_follow, _ = make_sentence(STRONG_FOLLOW, round(t3 + 0.1, 4))
    res_bad = evaluate_hook(p1 + p2_bad + s_next_bad + s_follow, 0.0, 20.0, min_length_s=None)
    assert res_bad.rejected is True
    assert "dead_air_first_2s" in res_bad.reasons
    assert res_bad.reanchored is False
    assert res_bad.dead_air_s == pytest.approx(0.71, abs=0.01)


def test_rule1_dead_air_s_stays_longest_gap_of_any_kind():
    # Case A: only a 0.65 s in-sentence pause -> not rejected, dead_air_s == 0.65.
    a1 = make_span_words(["Nobody", "guessed"], 0.0, 0.5)
    a2, ta = make_sentence("the final box held ten thousand dollars!", 1.15)
    a3, _ = make_sentence(STRONG_FOLLOW, round(ta + 0.1, 4))
    res_a = evaluate_hook(a1 + a2 + a3, 0.0, 16.0, min_length_s=None)
    assert res_a.rejected is False
    assert res_a.dead_air_s == pytest.approx(0.65, abs=0.01)

    # Case B: 0.45 s between-sentence gap triggers rejection AND 0.65 s in-sentence gap
    # is the longest gap in the 2 s window -> dead_air_s stays 0.65.
    b1 = [{"word": "Wait.", "start": 0.0, "end": 0.25, "_seg": 0}]
    b2 = [{"word": "Nobody", "start": 0.70, "end": 0.90, "_seg": 0}]
    b3, tb = make_sentence("guessed ten thousand dollars was inside!", 1.55)
    b4, _ = make_sentence(STRONG_FOLLOW, round(tb + 0.1, 4))
    res_b = evaluate_hook(b1 + b2 + b3 + b4, 0.0, 16.0, min_length_s=None)
    assert res_b.rejected is True
    assert "dead_air_first_2s" in res_b.reasons
    assert res_b.dead_air_s == pytest.approx(0.65, abs=0.01)


# ---------------------------------------------------------------------------
# new behaviour: Rule 2a (connective and back-reference openers)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "opener",
    [
        "And",
        "AND,",
        "But",
        "but,",
        "So",
        "SO,",
        "Or",
        "Because",
        '"Because',
        "Which",
        "Also,",
        "Then",
        "Yet",
        "Plus,",
    ],
)
def test_rule2a_all_connective_openers_skipped_before_trimming(opener):
    s1 = _dead_air_prefix(10.0)
    s2_start = 11.5
    long_cand, _ = make_sentence(
        f"{opener} nobody guessed the final box yet with ten thousand dollars still sitting "
        "right here on the main studio table before the final buzzer!",
        s2_start,
    )
    words_one = s1 + long_cand
    assert len(sentences_of(words_one)) == 2

    # Candidate itself is clean on ordinary evaluation (and for And/So, even trimmed).
    cand_eval = evaluate_hook(words_one, s2_start, 28.0, min_length_s=None)
    assert cand_eval.rejected is False
    assert cand_eval.needs_context is False

    res = evaluate_hook(words_one, 10.0, 28.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reanchored is False
    assert res.to_json()["reanchor_skips"] == [
        {"start": s2_start, "why": "connective_opener"}
    ]


@pytest.mark.parametrize(
    "phrase",
    [
        "As you said,",
        "LIKE I SAID,",
        "As I said:",
        "Like you said,",
        "As we said,",
    ],
)
def test_rule2a_all_back_reference_phrases_skipped_before_trimming(phrase):
    s1 = _dead_air_prefix(10.0)
    s2_start = 11.5
    long_cand, _ = make_sentence(
        f"{phrase} nobody guessed the final box yet with ten thousand dollars still sitting "
        "right here on the main studio table before the final buzzer!",
        s2_start,
    )
    words = s1 + long_cand
    assert len(sentences_of(words)) == 2

    cand_eval = evaluate_hook(words, s2_start, 28.0, min_length_s=None)
    assert cand_eval.rejected is False
    assert cand_eval.needs_context is False

    res = evaluate_hook(words, 10.0, 28.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reanchored is False
    assert res.to_json()["reanchor_skips"] == [
        {"start": s2_start, "why": "connective_opener"}
    ]


def test_rule2a_skips_connective_and_reanchors_to_following_clean_sentence():
    s1 = _dead_air_prefix(10.0)
    s2, t2 = make_sentence("And nobody checked box seven!", 11.4)
    s3_start = round(t2 + 0.1, 4)
    assert s3_start - 10.0 <= 5.0
    s3, t3 = make_sentence(STRONG_QUESTION, s3_start)
    s4, _ = make_sentence(STRONG_FOLLOW, round(t3 + 0.1, 4))
    words = s1 + s2 + s3 + s4

    res = evaluate_hook(words, 10.0, 28.0, min_length_s=10.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.original_start == 10.0
    assert res.start == pytest.approx(s3_start, abs=0.05)
    assert res.to_json()["reanchor_skips"] == []


# ---------------------------------------------------------------------------
# new behaviour: Rule 2b (needs_context)
# ---------------------------------------------------------------------------


def test_rule2b_skips_candidate_with_needs_context_true():
    s1 = _dead_air_prefix(10.0)
    s2_start = 11.5
    s2, _ = make_sentence(
        "He spent thirty thousand dollars in one week without telling anybody on stage "
        "before the producers stopped the broadcast tonight!",
        s2_start,
    )
    words = s1 + s2
    assert len(sentences_of(words)) == 2

    cand_eval = evaluate_hook(words, s2_start, 28.0, min_length_s=None)
    assert cand_eval.rejected is False
    assert cand_eval.needs_context is True
    assert cand_eval.feature_score >= 1.0

    res = evaluate_hook(words, 10.0, 28.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reanchored is False
    assert res.to_json()["reanchor_skips"] == [
        {"start": s2_start, "why": "needs_context"}
    ]


def test_rule2b_skips_anaphoric_sentence_and_reanchors_to_self_contained_sentence():
    s1 = _dead_air_prefix(10.0)
    s2, t2 = make_sentence("They lost fifty thousand dollars!", 11.4)
    s3_start = round(t2 + 0.1, 4)
    assert s3_start - 10.0 <= 5.0
    s3, t3 = make_sentence(STRONG_QUESTION, s3_start)
    s4, _ = make_sentence(STRONG_FOLLOW, round(t3 + 0.1, 4))
    words = s1 + s2 + s3 + s4

    assert evaluate_hook(words, 11.4, 28.0, min_length_s=None).needs_context is True

    res = evaluate_hook(words, 10.0, 28.0, min_length_s=10.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.start == pytest.approx(s3_start, abs=0.05)
    assert res.to_json()["reanchor_skips"] == []


# ---------------------------------------------------------------------------
# new behaviour: Rule 2c (feature_score floor: weaker_hook)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "weak_text,expected_cand_fs",
    [
        (
            "Auto editing is still not very good in practice for long videos on desktop "
            "machines when editors cut podcast footage.",
            0.0,
        ),
        (
            "Turns out the vault was completely empty all along during the studio taping "
            "while cameras recorded from the back row.",
            0.8,
        ),
    ],
    ids=["zero_vs_one", "nonzero_0_8_vs_1_0"],
)
def test_rule2c_skips_weaker_feature_score_candidate(weak_text, expected_cand_fs):
    s1, t1 = _strong_dead_air_opening(10.0, gap_s=0.85)
    s2_start = round(t1 + 0.1, 4)
    s2, _ = make_sentence(weak_text, s2_start)
    words = s1 + s2
    assert len(sentences_of(words)) == 2

    orig = evaluate_hook(words, 10.0, 28.0, min_length_s=None)
    cand = evaluate_hook(words, s2_start, 28.0, min_length_s=None)
    assert orig.rejected is True and "dead_air_first_2s" in orig.reasons
    assert orig.feature_score == pytest.approx(1.0)
    assert cand.rejected is False and cand.needs_context is False
    assert cand.feature_score == pytest.approx(expected_cand_fs)
    assert cand.feature_score < orig.feature_score

    res = evaluate_hook(words, 10.0, 28.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reanchored is False
    assert res.to_json()["reanchor_skips"] == [
        {"start": round(s2_start, 3), "why": "weaker_hook"}
    ]


def test_rule2c_skips_weaker_sentence_and_reanchors_to_matching_strength_sentence():
    s1, t1 = _strong_dead_air_opening(10.0, gap_s=0.85)
    s2_start = round(t1 + 0.1, 4)
    s2, t2 = make_sentence("Cameras kept rolling quietly.", s2_start)
    s3_start = round(t2 + 0.1, 4)
    assert s3_start - 10.0 <= 5.0
    s3, t3 = make_sentence(STRONG_QUESTION, s3_start)
    s4, _ = make_sentence(STRONG_FOLLOW, round(t3 + 0.1, 4))
    words = s1 + s2 + s3 + s4

    assert evaluate_hook(words, s2_start, 28.0, min_length_s=None).feature_score == 0.0
    assert evaluate_hook(words, s3_start, 28.0, min_length_s=None).feature_score == 1.0

    res = evaluate_hook(words, 10.0, 28.0, min_length_s=10.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.start == pytest.approx(s3_start, abs=0.05)
    assert res.to_json()["reanchor_skips"] == []


# ---------------------------------------------------------------------------
# new behaviour: Rule 2d (REANCHOR_MAX_SHIFT_S = 5.0, trimmed start)
# ---------------------------------------------------------------------------


def test_rule2d_shift_just_over_5_0_skipped_as_shift_too_long():
    s1 = _dead_air_prefix(0.0)
    s2, t2 = make_sentence(SPONSOR_STRONG, 1.5)
    assert t2 < 4.95
    s3_start = 5.01
    s3, _ = make_sentence(
        "Nobody guessed the final box yet and ten thousand dollars is still sitting "
        "right here on the main studio table before the final buzzer!",
        s3_start,
    )
    words = s1 + s2 + s3

    cand = evaluate_hook(words, s3_start, 22.0, min_length_s=None)
    assert cand.rejected is False and cand.start == pytest.approx(5.01)

    res = evaluate_hook(words, 0.0, 22.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reanchored is False
    assert res.to_json()["reanchor_skips"] == [
        {"start": 1.5, "why": "rejected", "reasons": ["sponsor_read"]},
        {"start": 5.01, "why": "shift_too_long"},
    ]


def test_rule2d_shift_measured_from_candidate_trimmed_start():
    # Raw sentence start is 4.85 (<= 5.0), but leading filler "Um" trims cand.start past 5.0.
    s1 = _dead_air_prefix(0.0)
    s2, t2 = make_sentence(SPONSOR_STRONG, 1.4)
    assert t2 < 4.8
    s3_raw_start = 4.85
    s3, _ = make_sentence(
        "Um nobody guessed the final box yet and ten thousand dollars is still sitting "
        "right here on the main studio table before the final buzzer!",
        s3_raw_start,
    )
    words = s1 + s2 + s3

    cand = evaluate_hook(words, s3_raw_start, 22.0, min_length_s=None)
    assert cand.rejected is False
    assert cand.start > 5.0

    res = evaluate_hook(words, 0.0, 22.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reanchored is False
    assert res.to_json()["reanchor_skips"] == [
        {"start": 1.4, "why": "rejected", "reasons": ["sponsor_read"]},
        {"start": 4.85, "why": "shift_too_long"},
    ]


# ---------------------------------------------------------------------------
# new behaviour: Rule 2e (5.0 s extended dead air window, 0.8 s limit)
# ---------------------------------------------------------------------------


def test_rule2e_extended_gap_0_81_skipped_as_later_dead_air():
    s1 = _dead_air_prefix(0.0)
    s2_a = make_span_words(
        ["Nobody", "guessed", "the", "final", "box", "yet", "for", "ten", "thousand", "dollars!"],
        2.0,
        4.2,
    )
    # Gap 5.01 - 4.2 = 0.81 s > 0.8 s inside [2.0, 7.0), outside [2.0, 4.0).
    s2_b, _ = make_sentence(STRONG_FOLLOW, 5.01)
    words = s1 + s2_a + s2_b

    cand = evaluate_hook(words, 2.0, 20.0, min_length_s=None)
    assert cand.rejected is False

    res = evaluate_hook(words, 0.0, 20.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reanchored is False
    skips = res.to_json()["reanchor_skips"]
    assert skips[0] == {"start": 2.0, "why": "later_dead_air"}


def test_rule2e_pause_event_does_not_excuse_extended_gap():
    s1 = _dead_air_prefix(0.0)
    s2_a = make_span_words(
        ["Nobody", "guessed", "the", "final", "box", "yet", "for", "ten", "thousand", "dollars!"],
        2.0,
        4.5,
    )
    s2_b, _ = make_sentence(STRONG_FOLLOW, 5.7)
    words = s1 + s2_a + s2_b
    pause_ev = [{"type": "pause", "start": 4.45, "end": 5.75}]

    res = evaluate_hook(words, 0.0, 20.0, events=pause_ev, min_length_s=10.0)
    assert res.rejected is True
    assert res.reanchored is False
    skips = res.to_json()["reanchor_skips"]
    assert skips[0] == {"start": 2.0, "why": "later_dead_air"}


def test_rule2e_5s_window_uses_candidate_trimmed_start():
    # S2 raw start is 2.0 with greeting "Hey guys " trimmed forward (~2.39).
    # Silence sits at 6.45..7.85:
    # - Inside [2.0, 7.0) (raw), only 0.55 s is silent (<= 0.8 s).
    # - Inside [cand.start, cand.start + 5.0) (trimmed), > 0.85 s is silent (> 0.8 s).
    s1 = _dead_air_prefix(0.0)
    s2_tokens = (
        "Hey guys nobody guessed the final box yet and ten thousand dollars is still "
        "sitting right here on the main stage tonight!"
    ).split()
    s2 = make_span_words(s2_tokens, 2.0, 6.45)
    s3, _ = make_sentence(STRONG_FOLLOW, 7.85)
    words = s1 + s2 + s3

    cand = evaluate_hook(words, 2.0, 22.0, min_length_s=None)
    assert cand.rejected is False
    assert 7.0 - 6.45 <= 0.8
    assert (cand.start + 5.0) - 6.45 > 0.85

    res = evaluate_hook(words, 0.0, 22.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reanchored is False
    skips = res.to_json()["reanchor_skips"]
    assert skips[0] == {"start": 2.0, "why": "later_dead_air"}


# ---------------------------------------------------------------------------
# new behaviour: Rule 3 (reanchor_skips presence, rounding, order, 12-entry cap)
# ---------------------------------------------------------------------------


def test_rule3_reanchor_skips_present_and_empty_when_not_unrecoverable_dead_air():
    # 1) Default HookResult
    assert HookResult(start=0.0, end=10.0).to_json()["reanchor_skips"] == []

    # 2) Clean window
    s1, t1 = make_sentence(STRONG_HOOK, 10.0)
    s2, _ = make_sentence(STRONG_FOLLOW, round(t1 + 0.1, 4))
    clean = evaluate_hook(s1 + s2, 10.0, 26.0, min_length_s=10.0).to_json()
    assert "reanchor_skips" in clean and clean["reanchor_skips"] == []

    # 3) Non-dead-air rejection (sponsor_read only)
    sp, tsp = make_sentence(SPONSOR_STRONG, 10.0)
    sp2, _ = make_sentence(STRONG_HOOK, round(tsp + 0.1, 4))
    sp_json = evaluate_hook(sp + sp2, 10.0, 28.0, min_length_s=10.0).to_json()
    assert sp_json["rejected"] is True and "dead_air_first_2s" not in sp_json["reasons"]
    assert sp_json["reanchor_skips"] == []

    # 4) Non-dead-air rejection (no_speech)
    empty_json = evaluate_hook([], 10.0, 26.0, min_length_s=10.0).to_json()
    assert empty_json["reanchor_skips"] == []

    # 5) Dead-air rejection with min_length_s=None (re-anchoring off)
    d1 = _dead_air_prefix(10.0)
    d2, td = make_sentence(STRONG_HOOK, 11.6)
    d3, _ = make_sentence(STRONG_FOLLOW, round(td + 0.1, 4))
    none_json = evaluate_hook(d1 + d2 + d3, 10.0, 26.0, min_length_s=None).to_json()
    assert none_json["rejected"] is True and "dead_air_first_2s" in none_json["reasons"]
    assert none_json["reanchor_skips"] == []

    # 6) Dead-air rejection with no later sentence in window
    only_one = [
        {"word": "Wait", "start": 10.0, "end": 10.25, "_seg": 0},
        {"word": "now", "start": 11.1, "end": 11.35, "_seg": 0},
        {"word": "go!", "start": 11.4, "end": 11.65, "_seg": 0},
    ]
    no_later_json = evaluate_hook(only_one, 10.0, 26.0, min_length_s=10.0).to_json()
    assert no_later_json["rejected"] is True
    assert no_later_json["reanchor_skips"] == []

    # 7) Re-anchored result, even after skipping an earlier failing sentence
    skip_s2, ts2 = make_sentence("And nobody checked box seven!", 11.4)
    win_s3, ts3 = make_sentence(STRONG_QUESTION, round(ts2 + 0.1, 4))
    win_s4, _ = make_sentence(STRONG_FOLLOW, round(ts3 + 0.1, 4))
    reanc_json = evaluate_hook(d1 + skip_s2 + win_s3 + win_s4, 10.0, 28.0, min_length_s=10.0).to_json()
    assert reanc_json["reanchored"] is True
    assert "reanchor_skips" in reanc_json and reanc_json["reanchor_skips"] == []


def test_rule3_start_rounded_to_3_decimals_and_too_short_before_and_after_trim():
    # 1) Pre-trim too_short with 4-decimal start 11.4567 -> 11.457
    s1 = _dead_air_prefix(10.0)
    s2, _ = make_sentence(STRONG_HOOK, 11.4567)
    res_pre = evaluate_hook(s1 + s2, 10.0, 20.0, min_length_s=12.0)
    assert res_pre.rejected is True and res_pre.reanchored is False
    skips_pre = res_pre.to_json()["reanchor_skips"]
    assert skips_pre == [{"start": 11.457, "why": "too_short"}]
    assert set(skips_pre[0].keys()) == {"start", "why"}

    # 2) Post-trim too_short: raw remaining is 12.0 >= 12.0, trimmed start drops below 12.0.
    s_trim, _ = make_sentence("Um " + STRONG_HOOK, 14.0)
    cand_trim = evaluate_hook(s1 + s_trim, 14.0, 26.0, min_length_s=None)
    assert cand_trim.rejected is False and 26.0 - cand_trim.start < 12.0
    res_post = evaluate_hook(s1 + s_trim, 10.0, 26.0, min_length_s=12.0)
    assert res_post.rejected is True and res_post.reanchored is False
    assert res_post.to_json()["reanchor_skips"] == [{"start": 14.0, "why": "too_short"}]


def test_rule3_skip_reason_order_all_adjacent_pairs():
    # Spec order:
    # too_short -> rejected -> connective_opener -> needs_context -> weaker_hook
    # -> shift_too_long -> later_dead_air

    # 1) too_short beats rejected, connective_opener, needs_context, weaker_hook, shift_too_long, later_dead_air
    s0, _ = _strong_dead_air_opening(0.0, gap_s=0.85)
    c_short, _ = make_sentence(
        "And this episode is sponsored by Acme VPN today.",
        6.0,
    )
    res1 = evaluate_hook(s0 + c_short, 0.0, 15.0, min_length_s=10.0)
    assert res1.to_json()["reanchor_skips"] == [{"start": 6.0, "why": "too_short"}]

    # 2) rejected beats connective_opener, needs_context, weaker_hook, shift_too_long, later_dead_air
    c_rej, _ = make_sentence(
        "And this episode is sponsored by Acme VPN today.",
        6.0,
    )
    ev2 = evaluate_hook(s0 + c_rej, 6.0, 25.0, min_length_s=None)
    assert ev2.rejected is True
    res2 = evaluate_hook(s0 + c_rej, 0.0, 25.0, min_length_s=10.0)
    assert res2.to_json()["reanchor_skips"] == [
        {"start": 6.0, "why": "rejected", "reasons": list(ev2.reasons)},
    ]

    # 3) connective_opener beats needs_context, weaker_hook, shift_too_long, later_dead_air
    # "And he walked..." trims "And", leaving "he" (needs_context=True), feature_score=0.0,
    # shift > 5.0, and a 0.95 s internal gap inside the 5 s window (later_dead_air).
    c_conn_a = make_span_words(
        "And he walked down the quiet hallway after morning coffee today".split(),
        6.0,
        8.9,
    )
    c_conn_b, _ = make_sentence("quietly before the weekly meeting started.", 9.85)
    c_conn = c_conn_a + c_conn_b
    assert len(sentences_of(s0 + c_conn)) == 2
    ev3 = evaluate_hook(s0 + c_conn, 6.0, 25.0, min_length_s=None)
    assert ev3.rejected is False and ev3.needs_context is True and ev3.feature_score == 0.0
    res3 = evaluate_hook(s0 + c_conn, 0.0, 25.0, min_length_s=10.0)
    assert res3.to_json()["reanchor_skips"] == [{"start": 6.0, "why": "connective_opener"}]

    # 4) needs_context beats weaker_hook, shift_too_long, later_dead_air
    c_nc, _ = make_sentence(ANAPHORIC_WEAK, 6.0)
    ev4 = evaluate_hook(s0 + c_nc, 6.0, 25.0, min_length_s=None)
    assert ev4.rejected is False and ev4.needs_context is True and ev4.feature_score == 0.0
    res4 = evaluate_hook(s0 + c_nc, 0.0, 25.0, min_length_s=10.0)
    assert res4.to_json()["reanchor_skips"] == [{"start": 6.0, "why": "needs_context"}]

    # 5) weaker_hook beats shift_too_long, later_dead_air
    c_weak, _ = make_sentence(WEAK_SENTENCE, 6.0)
    ev5 = evaluate_hook(s0 + c_weak, 6.0, 25.0, min_length_s=None)
    assert ev5.rejected is False and ev5.needs_context is False and ev5.feature_score == 0.0
    res5 = evaluate_hook(s0 + c_weak, 0.0, 25.0, min_length_s=10.0)
    assert res5.to_json()["reanchor_skips"] == [{"start": 6.0, "why": "weaker_hook"}]

    # 6) shift_too_long beats later_dead_air
    # STRONG_HOOK is 4.0 s long (1.0 s trailing silence inside 5.0 s check window) and at 6.0 (> 5.0).
    c_shift, _ = make_sentence(STRONG_HOOK, 6.0)
    ev6 = evaluate_hook(s0 + c_shift, 6.0, 25.0, min_length_s=None)
    assert ev6.rejected is False and ev6.needs_context is False and ev6.feature_score == 1.0
    res6 = evaluate_hook(s0 + c_shift, 0.0, 25.0, min_length_s=10.0)
    assert res6.to_json()["reanchor_skips"] == [{"start": 6.0, "why": "shift_too_long"}]


@pytest.mark.parametrize("n_later,expected_len", [(12, 12), (13, 12), (16, 12)])
def test_rule3_reanchor_skips_capped_at_12_entries(n_later, expected_len):
    # Place all n_later sentences within <= 5.0 s shift and well above min_length_s so
    # every sentence is genuinely tried (no possible early stop on shift or length).
    s0 = _dead_air_prefix(10.0)
    words = list(s0)
    expected_starts: list[float] = []
    t = 10.9
    for i in range(n_later - 1):
        s_start = round(t, 4)
        expected_starts.append(round(s_start, 3))
        sent = [
            {"word": "And", "start": s_start, "end": round(s_start + 0.09, 4), "_seg": 0},
            {"word": f"box{i}.", "start": round(s_start + 0.11, 4), "end": round(s_start + 0.20, 4), "_seg": 0},
        ]
        words.extend(sent)
        t += 0.24
    # Final later sentence keeps speech flowing smoothly so none fail dead_air_first_2s.
    last_start = round(t, 4)
    expected_starts.append(round(last_start, 3))
    tail, _ = make_sentence("And " + STRONG_FOLLOW, last_start)
    words.extend(tail)
    assert len(sentences_of(words)) == n_later + 1
    assert expected_starts[-1] - 10.0 <= 5.0

    res = evaluate_hook(words, 10.0, 30.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reanchored is False
    skips = res.to_json()["reanchor_skips"]
    assert len(skips) == expected_len
    assert [entry["start"] for entry in skips] == expected_starts[:12]
    assert all(entry["why"] == "connective_opener" for entry in skips)
