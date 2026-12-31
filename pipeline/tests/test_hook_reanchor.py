"""Spec tests for Part 1: re-anchoring opening dead air instead of rejecting (hook.py, stage.py).

Written from ROUND-SPEC.md only.
"""

from __future__ import annotations

import json

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.hook import HookResult, evaluate_hook
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.autoclip_profile.text import flatten_words, sentences_of
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.scoring import llm as llm_mod
from tests.card_proofs import proves_cards
from tests.headline_answers import answers_headlines


# ---------------------------------------------------------------------------
# realistic game-show transcript builders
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
        words.append({"word": tok, "start": round(t, 4), "end": round(t + word_dur, 4), "_seg": seg})
        t += word_dur + word_gap
    return words, round(t, 4)


def make_transcript(
    specs: list[tuple[str, float] | tuple[str, float, int]],
    *,
    word_dur: float = 0.22,
    word_gap: float = 0.05,
) -> list[dict]:
    """Build a multi-sentence word list from (text, start[, seg]) tuples."""
    out: list[dict] = []
    for spec in specs:
        if len(spec) == 2:
            text, start = spec
            seg = 0
        else:
            text, start, seg = spec
        words, _ = make_sentence(text, start, word_dur=word_dur, word_gap=word_gap, seg=seg)
        out.extend(words)
    return out


CLEAN_HOOK = "Nobody guessed the final box yet and ten thousand dollars is still on the table!"
CLEAN_FOLLOW = "Pick one number right now before the buzzer stops the clock for good."
CLEAN_THIRD = "Every contestant thought box seven was empty until the host opened the lid."
CLEAN_FOURTH = "You can still double your prize if you risk everything on the next spin."
SPONSOR_LINE = "This episode is sponsored by Acme VPN so use code SHOW for twenty percent off today."
INTRO_LINE = "Tonight everyone welcome back to the channel as we start the final round."


def _dead_air_game_show(start: float = 10.0) -> tuple[list[dict], float, float]:
    """Host says 'Wait.', pauses 1.3 s (dead air in first 2 s), then two clean sentences."""
    s1, _ = make_sentence("Wait.", start)
    s2_start = round(start + 1.6, 4)
    s2, t2 = make_sentence(CLEAN_HOOK, s2_start)
    s3_start = round(t2 + 0.1, 4)
    s3, _ = make_sentence(CLEAN_FOLLOW, s3_start)
    return s1 + s2 + s3, s2_start, s3_start


# ---------------------------------------------------------------------------
# control cases: today's evaluate_hook behaviour (must pass before and after)
# ---------------------------------------------------------------------------


def test_control_clean_window_is_not_rejected():
    words = make_transcript([(CLEAN_HOOK, 10.0), (CLEAN_FOLLOW, 14.5)])
    res = evaluate_hook(words, 10.0, 26.0)
    assert res.rejected is False
    assert res.reasons == []
    assert res.start == pytest.approx(10.0, abs=0.05)
    assert res.end == 26.0


def test_control_opening_dead_air_rejected_by_default():
    words, _, _ = _dead_air_game_show(10.0)
    res = evaluate_hook(words, 10.0, 26.0)
    assert res.rejected is True
    assert "dead_air_first_2s" in res.reasons


def test_control_laugh_event_covering_gap_prevents_dead_air():
    words, _, _ = _dead_air_game_show(10.0)
    laugh = [{"type": "laugh", "start": 10.2, "end": 11.7}]
    res = evaluate_hook(words, 10.0, 26.0, events=laugh)
    assert res.rejected is False
    assert res.reasons == []
    assert res.start == pytest.approx(10.0, abs=0.05)


def test_control_sponsor_and_intro_and_mid_sentence_and_no_speech_reject():
    sponsor_words, _ = make_sentence(SPONSOR_LINE, 10.0)
    r_sponsor = evaluate_hook(sponsor_words, 10.0, 26.0)
    assert r_sponsor.rejected is True
    assert "sponsor_read" in r_sponsor.reasons
    assert "dead_air_first_2s" not in r_sponsor.reasons

    intro_words, _ = make_sentence(INTRO_LINE, 10.0)
    r_intro = evaluate_hook(intro_words, 10.0, 26.0)
    assert r_intro.rejected is True
    assert "dead_air_first_2s" not in r_intro.reasons

    pre, pt = make_sentence("Yesterday every contestant in the studio agreed to open", 8.0)
    post, _ = make_sentence("the red envelope before the host turned around and walked away.", pt)
    r_mid = evaluate_hook(pre + post, pt, 26.0)
    assert r_mid.rejected is True
    assert "starts_mid_sentence" in r_mid.reasons
    assert "dead_air_first_2s" not in r_mid.reasons

    r_empty = evaluate_hook([], 10.0, 26.0)
    assert r_empty.rejected is True
    assert "no_speech" in r_empty.reasons


# ---------------------------------------------------------------------------
# new behaviour: min_length_s=None default and HookResult field defaults
# ---------------------------------------------------------------------------


def test_min_length_s_none_matches_default_behaviour():
    words, _, _ = _dead_air_game_show(10.0)
    baseline = evaluate_hook(words, 10.0, 26.0)
    explicit_none = evaluate_hook(words, 10.0, 26.0, min_length_s=None)

    assert explicit_none.rejected is True
    assert explicit_none.reasons == baseline.reasons
    assert explicit_none.start == baseline.start
    assert explicit_none.end == baseline.end
    assert explicit_none.dead_air_s == pytest.approx(baseline.dead_air_s)
    assert explicit_none.reanchored is False
    assert explicit_none.original_start is None
    assert explicit_none.reanchored_s == 0.0
    assert explicit_none.reanchor_reason == ""


def test_hook_result_new_field_defaults_on_clean_window():
    words = make_transcript([(CLEAN_HOOK, 10.0), (CLEAN_FOLLOW, 14.5)])
    res = evaluate_hook(words, 10.0, 26.0)
    assert res.reanchored is False
    assert res.original_start is None
    assert res.reanchored_s == 0.0
    assert res.reanchor_reason == ""

    raw = HookResult(start=0.0, end=10.0)
    assert raw.reanchored is False
    assert raw.original_start is None
    assert raw.reanchored_s == 0.0
    assert raw.reanchor_reason == ""


# ---------------------------------------------------------------------------
# new behaviour: re-anchoring to the earliest qualifying later sentence
# ---------------------------------------------------------------------------


def test_reanchors_to_earliest_clean_later_sentence():
    words, s2_start, _s3_start = _dead_air_game_show(10.0)
    end = 26.0
    expected = evaluate_hook(words, s2_start, end)
    assert expected.rejected is False

    res = evaluate_hook(words, 10.0, end, min_length_s=10.0)
    assert res.rejected is False
    assert res.reasons == []
    assert res.start == pytest.approx(expected.start)
    assert res.end == end
    assert res.features == expected.features
    assert res.dead_air_s == pytest.approx(expected.dead_air_s)
    assert res.needs_context == expected.needs_context
    assert res.reanchored is True
    assert res.original_start == 10.0
    assert res.reanchored_s == pytest.approx(res.start - 10.0)
    assert res.reanchor_reason == "dead_air_first_2s"


def test_reanchors_when_dead_air_fires_together_with_other_reasons():
    # Window starts mid-sentence AND has dead air in its first 2 s.
    pre, pt = make_sentence("Earlier tonight every contestant agreed to open", 8.0)
    mid1, mt1 = make_sentence("that envelope.", pt + 0.05)
    s2_start = round(mt1 + 1.2, 4)
    s2, t2 = make_sentence(CLEAN_HOOK, s2_start)
    s3, _ = make_sentence(CLEAN_FOLLOW, t2 + 0.1)
    words = pre + mid1 + s2 + s3
    orig_start = round(pt + 0.05, 4)

    baseline = evaluate_hook(words, orig_start, 30.0)
    assert baseline.rejected is True
    assert "dead_air_first_2s" in baseline.reasons
    assert "starts_mid_sentence" in baseline.reasons

    res = evaluate_hook(words, orig_start, 30.0, min_length_s=12.0)
    assert res.rejected is False
    assert res.reasons == []
    assert res.reanchored is True
    assert res.original_start == pytest.approx(orig_start)
    assert res.start == pytest.approx(s2_start, abs=0.05)
    assert res.reanchored_s == pytest.approx(res.start - orig_start)
    assert res.reanchor_reason == "dead_air_first_2s"


def test_reanchors_when_dead_air_fires_with_sponsor_read():
    s1, _ = make_sentence("Sponsored.", 10.0)
    s2, t2 = make_sentence("This show is brought to you by Acme VPN today.", 11.4)
    s3_start = round(t2 + 0.1, 4)
    s3, t3 = make_sentence(CLEAN_HOOK, s3_start)
    s4, _ = make_sentence(CLEAN_FOLLOW, round(t3 + 0.1, 4))
    words = s1 + s2 + s3 + s4

    baseline = evaluate_hook(words, 10.0, 30.0)
    assert baseline.rejected is True
    assert "dead_air_first_2s" in baseline.reasons
    assert "sponsor_read" in baseline.reasons

    res = evaluate_hook(words, 10.0, 30.0, min_length_s=12.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.start == pytest.approx(s3_start, abs=0.05)
    assert res.original_start == 10.0
    assert res.reanchor_reason == "dead_air_first_2s"


def test_reanchors_across_asr_segment_boundary_and_long_pause_without_punctuation():
    # Sentence 0 has no terminal punctuation, followed by a >1.0 s pause (SENTENCE_GAP_S)
    # and a new ASR segment in flatten_words.
    long_hook = (
        "Nobody guessed the final box yet and ten thousand dollars is still on the table "
        "before the final buzzer stops the clock!"
    )
    segments = [
        {"words": [{"word": "Alright", "start": 10.0, "end": 10.3}]},
        {"words": [
            {"word": tok, "start": round(11.6 + i * 0.27, 3), "end": round(11.82 + i * 0.27, 3)}
            for i, tok in enumerate(long_hook.split())
        ]},
    ]
    words = flatten_words(segments)
    sents = sentences_of(words)
    assert len(sents) == 2
    assert sents[1].start == pytest.approx(11.6)

    baseline = evaluate_hook(words, 10.0, 26.0)
    assert baseline.rejected is True and "dead_air_first_2s" in baseline.reasons

    res = evaluate_hook(words, 10.0, 26.0, min_length_s=10.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.start == pytest.approx(11.6, abs=0.05)
    assert res.original_start == 10.0
    assert res.reanchored_s == pytest.approx(res.start - 10.0)
    assert res.reanchor_reason == "dead_air_first_2s"


# ---------------------------------------------------------------------------
# new behaviour: skipping disqualifying later sentences
# ---------------------------------------------------------------------------


def test_skips_later_sentence_that_itself_has_dead_air():
    # S1: dead air. S2: also dead air (pause > 0.7 s inside its first 2 s). S3: clean.
    s1, _ = make_sentence("Wait.", 10.0)
    s2_a, _ = make_sentence("Hold", 11.6)
    s2_b, t2 = make_sentence("on everybody.", 12.8)
    s3_start = round(t2 + 0.1, 4)
    s3, t3 = make_sentence(CLEAN_HOOK, s3_start)
    s4, _ = make_sentence(CLEAN_FOLLOW, round(t3 + 0.1, 4))
    words = s1 + s2_a + s2_b + s3 + s4

    # Verify S2 itself fails ordinary evaluation with dead air.
    assert evaluate_hook(words, 11.6, 30.0).rejected is True

    res = evaluate_hook(words, 10.0, 30.0, min_length_s=12.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.start == pytest.approx(s3_start, abs=0.05)
    # Must record the outer window start (10.0), not S2 (no nested re-anchoring).
    assert res.original_start == 10.0
    assert res.reanchored_s == pytest.approx(res.start - 10.0)
    assert res.reanchor_reason == "dead_air_first_2s"


def test_skips_later_sentence_with_sponsor_phrase():
    short_sponsor = "Acme VPN is sponsored by our partners with code SHOW today."
    s1, _ = make_sentence("Wait.", 10.0)
    s2, t2 = make_sentence(short_sponsor, 11.6)
    s3_start = round(t2 + 0.1, 4)
    s3, t3 = make_sentence(CLEAN_HOOK, s3_start)
    s4, _ = make_sentence(CLEAN_FOLLOW, round(t3 + 0.1, 4))
    words = s1 + s2 + s3 + s4

    assert "sponsor_read" in evaluate_hook(words, 11.6, 32.0).reasons

    res = evaluate_hook(words, 10.0, 32.0, min_length_s=12.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.start == pytest.approx(s3_start, abs=0.05)
    assert res.original_start == 10.0

    # When allow_sponsor_read=True, S2 qualifies and wins as the earliest candidate.
    res_allowed = evaluate_hook(words, 10.0, 32.0, allow_sponsor_read=True, min_length_s=12.0)
    assert res_allowed.rejected is False
    assert res_allowed.reanchored is True
    assert res_allowed.start == pytest.approx(11.6, abs=0.05)
    assert res_allowed.original_start == 10.0


def test_skips_later_sentence_with_intro_phrase():
    short_intro = "Tonight welcome back to the channel for round two."
    s1, _ = make_sentence("Wait.", 10.0)
    s2, t2 = make_sentence(short_intro, 11.6)
    s3_start = round(t2 + 0.1, 4)
    s3, t3 = make_sentence(CLEAN_HOOK, s3_start)
    s4, _ = make_sentence(CLEAN_FOLLOW, round(t3 + 0.1, 4))
    words = s1 + s2 + s3 + s4

    assert evaluate_hook(words, 11.6, 32.0).rejected is True

    res = evaluate_hook(words, 10.0, 32.0, min_length_s=12.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.start == pytest.approx(s3_start, abs=0.05)
    assert res.original_start == 10.0


def test_skips_later_sentence_when_remaining_duration_below_min_length_s():
    words, s2_start, _ = _dead_air_game_show(10.0)
    # s2_start is 11.6, end is 23.0 -> remaining is 11.4 s < 12.0 s.
    baseline = evaluate_hook(words, 10.0, 23.0)
    res = evaluate_hook(words, 10.0, 23.0, min_length_s=12.0)

    assert res.rejected is True
    assert res.reasons == baseline.reasons
    assert res.start == baseline.start
    assert res.end == baseline.end
    assert res.reanchored is False
    assert res.original_start is None
    assert res.reanchored_s == 0.0
    assert res.reanchor_reason == ""


def test_candidate_with_exact_min_length_s_qualifies():
    words, s2_start, _ = _dead_air_game_show(10.0)
    # end - s2_start == 12.0 exactly, and ordinary evaluation does not trim s2_start forward.
    end = round(s2_start + 12.0, 4)
    ordinary = evaluate_hook(words, s2_start, end)
    assert ordinary.rejected is False and ordinary.start == pytest.approx(s2_start)

    res = evaluate_hook(words, 10.0, end, min_length_s=12.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.start == pytest.approx(s2_start)
    assert res.end == end


def test_candidate_rejected_when_trimmed_start_leaves_less_than_min_length_s():
    # S2 starts at 14.0 with leading filler ('Um yeah so ...') so end - 14.0 == 12.0 >= 12.0,
    # but ordinary evaluation trims leading filler forward so end - trimmed_start < 12.0.
    s1, _ = make_sentence("Wait.", 10.0)
    s2, _ = make_sentence("Um yeah so " + CLEAN_HOOK, 14.0)
    words = s1 + s2
    end = 26.0

    ordinary = evaluate_hook(words, 14.0, end)
    assert ordinary.rejected is False
    assert ordinary.start > 14.0
    assert end - ordinary.start < 12.0

    baseline = evaluate_hook(words, 10.0, end)
    res = evaluate_hook(words, 10.0, end, min_length_s=12.0)
    assert res.rejected is True
    assert res.reasons == baseline.reasons
    assert res.start == baseline.start
    assert res.reanchored is False


def test_reanchored_s_uses_trimmed_start_of_qualifying_candidate():
    # Same filler-trimmed S2 at 14.0, now with enough room after trimming (end = 27.0).
    s1, _ = make_sentence("Wait.", 10.0)
    s2, _ = make_sentence("Um yeah so " + CLEAN_HOOK, 14.0)
    words = s1 + s2
    end = 27.0

    ordinary = evaluate_hook(words, 14.0, end)
    assert ordinary.rejected is False and ordinary.start > 14.0
    assert end - ordinary.start >= 12.0

    res = evaluate_hook(words, 10.0, end, min_length_s=12.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.start == pytest.approx(ordinary.start)
    assert res.original_start == 10.0
    assert res.reanchored_s == pytest.approx(ordinary.start - 10.0)


def test_no_later_sentence_keeps_original_rejection():
    # Single sentence with an internal pause > 0.4 s inside the first 2 s (no second sentence).
    w1 = {"word": "Wait", "start": 10.0, "end": 10.25, "_seg": 0}
    w2 = {"word": "now", "start": 11.0, "end": 11.25, "_seg": 0}
    w3 = {"word": "go!", "start": 11.3, "end": 11.55, "_seg": 0}
    words = [w1, w2, w3]
    assert len(sentences_of(words)) == 1

    baseline = evaluate_hook(words, 10.0, 25.0)
    assert baseline.rejected is True and "dead_air_first_2s" in baseline.reasons

    res = evaluate_hook(words, 10.0, 25.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reasons == baseline.reasons
    assert res.start == baseline.start
    assert res.end == baseline.end
    assert res.dead_air_s == pytest.approx(baseline.dead_air_s)
    assert res.reanchored is False


# ---------------------------------------------------------------------------
# new behaviour: untouched windows (other rejections, clean, laugh-covered)
# ---------------------------------------------------------------------------


def test_sponsor_only_rejection_is_never_reanchored():
    s1, t1 = make_sentence(SPONSOR_LINE, 10.0)
    s2, _ = make_sentence(CLEAN_HOOK, t1 + 0.1)
    words = s1 + s2

    baseline = evaluate_hook(words, 10.0, 32.0)
    assert baseline.rejected is True and baseline.reasons == ["sponsor_read"]

    res = evaluate_hook(words, 10.0, 32.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reasons == ["sponsor_read"]
    assert res.start == baseline.start
    assert res.reanchored is False


def test_starts_mid_sentence_only_rejection_is_never_reanchored():
    pre, pt = make_sentence("Earlier tonight every contestant agreed to open", 8.0)
    rest, rt = make_sentence("the red envelope before the host turned around.", pt)
    s2, _ = make_sentence(CLEAN_HOOK, rt + 0.1)
    words = pre + rest + s2

    baseline = evaluate_hook(words, pt, 32.0)
    assert baseline.rejected is True
    assert "starts_mid_sentence" in baseline.reasons
    assert "dead_air_first_2s" not in baseline.reasons

    res = evaluate_hook(words, pt, 32.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reasons == baseline.reasons
    assert res.start == baseline.start
    assert res.reanchored is False


def test_intro_only_rejection_is_never_reanchored():
    s1, t1 = make_sentence(INTRO_LINE, 10.0)
    s2, _ = make_sentence(CLEAN_HOOK, t1 + 0.1)
    words = s1 + s2

    baseline = evaluate_hook(words, 10.0, 32.0)
    assert baseline.rejected is True
    assert "dead_air_first_2s" not in baseline.reasons

    res = evaluate_hook(words, 10.0, 32.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reasons == baseline.reasons
    assert res.start == baseline.start
    assert res.reanchored is False


def test_no_speech_rejection_is_never_reanchored():
    res = evaluate_hook([], 10.0, 26.0, min_length_s=10.0)
    assert res.rejected is True
    assert "no_speech" in res.reasons
    assert res.reanchored is False


def test_non_rejected_window_is_untouched_with_min_length_s():
    words = make_transcript([(CLEAN_HOOK, 10.0), (CLEAN_FOLLOW, 14.5)])
    baseline = evaluate_hook(words, 10.0, 26.0)
    res = evaluate_hook(words, 10.0, 26.0, min_length_s=10.0)

    assert res.rejected is False
    assert res.reasons == []
    assert res.start == baseline.start
    assert res.end == baseline.end
    assert res.features == baseline.features
    assert res.reanchored is False
    assert res.original_start is None
    assert res.reanchored_s == 0.0
    assert res.reanchor_reason == ""


def test_laugh_event_covering_gap_means_no_dead_air_and_no_reanchor():
    words, s2_start, _ = _dead_air_game_show(10.0)
    laugh = [{"type": "laugh", "start": 10.2, "end": 11.7}]

    with_laugh = evaluate_hook(words, 10.0, 26.0, events=laugh, min_length_s=10.0)
    assert with_laugh.rejected is False
    assert with_laugh.reanchored is False
    assert with_laugh.start == pytest.approx(10.0, abs=0.05)
    assert with_laugh.original_start is None
    assert with_laugh.reanchored_s == 0.0
    assert with_laugh.reanchor_reason == ""

    # Contrast: without the laugh event, the exact same window re-anchors to S2.
    without_laugh = evaluate_hook(words, 10.0, 26.0, events=[], min_length_s=10.0)
    assert without_laugh.rejected is False
    assert without_laugh.reanchored is True
    assert without_laugh.start == pytest.approx(s2_start, abs=0.05)


def test_events_passed_through_to_candidate_evaluation():
    # S1 has uncovered dead air. S2 has a 1.0 s pause inside its first 2 s covered by a laugh event.
    s1, _ = make_sentence("Wait.", 10.0)
    s2_a, _ = make_sentence("Stop", 11.6)
    s2_b, t2 = make_sentence("everything right now before the final buzzer sounds!", 12.7)
    s3_start = round(t2 + 0.1, 4)
    s3, _ = make_sentence(CLEAN_FOLLOW, s3_start)
    words = s1 + s2_a + s2_b + s3
    laugh_on_s2 = [{"type": "laugh", "start": 11.75, "end": 12.8}]

    res = evaluate_hook(words, 10.0, 30.0, events=laugh_on_s2, min_length_s=10.0)
    assert res.rejected is False
    assert res.reanchored is True
    assert res.start == pytest.approx(11.6, abs=0.05)
    assert res.original_start == 10.0


# ---------------------------------------------------------------------------
# new behaviour: HookResult.to_json() serialization
# ---------------------------------------------------------------------------


def test_to_json_when_not_reanchored():
    words = make_transcript([(CLEAN_HOOK, 10.0), (CLEAN_FOLLOW, 14.5)])
    clean_json = evaluate_hook(words, 10.0, 26.0, min_length_s=10.0).to_json()
    assert "reanchored" in clean_json
    assert clean_json["reanchored"] is False
    assert "original_start" not in clean_json
    assert "reanchored_s" not in clean_json
    assert "reanchor_reason" not in clean_json

    dead_words, _, _ = _dead_air_game_show(10.0)
    rej_json = evaluate_hook(dead_words, 10.0, 20.0, min_length_s=12.0).to_json()
    assert rej_json["rejected"] is True
    assert rej_json["reanchored"] is False
    assert "original_start" not in rej_json
    assert "reanchored_s" not in rej_json
    assert "reanchor_reason" not in rej_json


def test_to_json_when_reanchored_includes_rounded_fields():
    orig_start = 10.1234
    s1, _ = make_sentence("Wait.", orig_start)
    s2_start = 12.5678
    s2, t2 = make_sentence(CLEAN_HOOK, s2_start)
    s3, _ = make_sentence(CLEAN_FOLLOW, t2 + 0.1)
    words = s1 + s2 + s3

    res = evaluate_hook(words, orig_start, 28.0, min_length_s=10.0)
    assert res.reanchored is True

    data = res.to_json()
    assert data["reanchored"] is True
    assert data["original_start"] == round(orig_start, 3)
    assert data["reanchored_s"] == round(res.start - orig_start, 3)
    assert data["reanchor_reason"] == "dead_air_first_2s"


# ---------------------------------------------------------------------------
# spoken stage end-to-end tests (AutoclipStage with fake LLM and offline models)
# ---------------------------------------------------------------------------


class _FakeSpokenClient:
    backend = "gemini"
    model = "fake-model"

    @answers_headlines
    @proves_cards
    def generate_json(self, prompt, schema, images=None):
        props = (schema or {}).get("properties", {})
        if "sendability" in props:
            return {
                "sendability": 8,
                "niche_fit": 8,
                "payoff_complete": 9,
                "payoff_sentence": 3,
                "violates_brief": False,
                "violation_reason": "",
                "sponsor_read": False,
                "context_card": "Live studio finals tonight, a big bonus prize round",
                "card_adds_info": True,
                "hook_variants": {
                    "curiosity_gap": "Why nobody opened box seven yet",
                    "bold_claim": "Ten thousand dollars hides in plain sight",
                    "relatable_pain": "Watching contestants pass up easy money",
                    "pattern_interrupt": "Stop everything before the final buzzer",
                    "visual_shock": "The moment the studio went completely silent",
                },
                "vo_line": "",
                "vo_position": "hook",
                "sensitive_topic": False,
            }
        return {}


def _run_spoken_stage(tmp_path, monkeypatch, words, clips, *, autoclip_opts=None):
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: _FakeSpokenClient())
    monkeypatch.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))

    media = tmp_path / "game_show.mp4"
    media.write_bytes(b"")
    duration = max(max(c["end"] for c in clips) + 5.0, 40.0)
    n_frames = int(duration * 10)
    curves = tmp_path / "curves.json"
    curves.write_text(
        json.dumps({"rms": [0.1] * n_frames, "grid_sec": 0.1, "arousal": [0.1] * n_frames, "arousal_grid_sec": 0.1})
    )

    opts = {"min_length_s": 8.0, "max_clips": 4, "two_layer_share": 0.0, **(autoclip_opts or {})}
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    word_end = float(words[-1]["end"]) if words else duration
    prior = {
        "ingest": {
            "media_path": str(media),
            "title": "Game Show Live",
            "probe": {"duration_sec": duration, "width": 1280, "height": 720},
        },
        "asr": {"mode": "speech", "segments": [{"start": 0.0, "end": word_end, "words": words}], "word_count": len(words)},
        "diarize": {"segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}]},
        "events": {"timeline": [], "curves_path": str(curves)},
        "candidates": {
            "candidates": [{"start": c["start"], "end": c["end"], "curve_score": 0.8, "channel_scores": {}} for c in clips]
        },
        "score": {"clips": clips},
    }
    messages: list[str] = []
    ctx = queue._StageScopedContext(  # noqa: SLF001
        job=job,
        settings=settings,
        progress=lambda _s, _f, m: messages.append(m),
        stage_name="autoclip",
        prior=prior,
    )
    return AutoclipStage().run(ctx), messages


def _score_clip(start: float, end: float, score: float = 0.85, summary: str = "final box reveal") -> dict:
    return {
        "start": start,
        "end": end,
        "score": score,
        "final_score": score,
        "summary": summary,
        "hook": 8,
        "hook_type": "claim",
        "funniness": 5,
        "shock": 7,
        "curiosity_gap": 8,
        "value": 6,
        "self_contained": True,
        "bait_phrases": [],
        "punchline_index": -1,
    }


def test_stage_control_clean_spoken_clip_keeps_original_start(tmp_path, monkeypatch):
    w1, t1 = make_sentence(CLEAN_HOOK, 2.0)
    w2, t2 = make_sentence(CLEAN_FOLLOW, t1 + 0.1)
    w3, t3 = make_sentence(CLEAN_THIRD, t2 + 0.1)
    w4, t4 = make_sentence(CLEAN_FOURTH, t3 + 0.1)
    words = w1 + w2 + w3 + w4

    out, _ = _run_spoken_stage(tmp_path, monkeypatch, words, [_score_clip(2.0, t4 + 0.5)])
    assert out["order"] == [0]
    unit = out["units"]["0"]
    assert unit["start"] == pytest.approx(2.0, abs=0.05)
    assert unit["segments"][0]["start"] == pytest.approx(2.0, abs=0.05)


def test_stage_reanchored_start_used_downstream_and_hook_fields_preserved(tmp_path, monkeypatch):
    # Candidate opens at 10.0 with 'Wait.' + 1.4 s pause (dead_air_first_2s), then 4 clean sentences.
    s0, _ = make_sentence("Wait.", 10.0)
    s1_start = 11.7
    s1, t1 = make_sentence(CLEAN_HOOK, s1_start)
    s2, t2 = make_sentence(CLEAN_FOLLOW, t1 + 0.1)
    s3, t3 = make_sentence(CLEAN_THIRD, t2 + 0.1)
    s4, t4 = make_sentence(CLEAN_FOURTH, t3 + 0.1)
    words = s0 + s1 + s2 + s3 + s4

    out, _ = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, t4 + 0.5)],
        autoclip_opts={"min_length_s": 10.0, "two_layer_share": 0.0},
    )

    assert out["order"] == [0]
    assert "0" not in out["rejected"]
    unit = out["units"]["0"]

    # Downstream clip starts at the re-anchored start, never the original dead-air start.
    assert unit["start"] >= s1_start - 0.05
    assert unit["segments"][0]["start"] >= s1_start - 0.05
    if "length" in unit and "start" in unit["length"]:
        assert unit["length"]["start"] >= s1_start - 0.05
    assert unit["start"] > 10.5

    # The unit's hook json preserves the re-anchor metadata even after downstream steps.
    hook = unit["hook"]
    assert hook["reanchored"] is True
    assert hook["original_start"] == pytest.approx(10.0, abs=0.01)
    assert hook["reanchored_s"] == pytest.approx(hook["start"] - 10.0, abs=0.02)
    assert hook["reanchor_reason"] == "dead_air_first_2s"


def test_stage_control_unrecoverable_dead_air_clip_remains_rejected(tmp_path, monkeypatch):
    w1, t1 = make_sentence(CLEAN_HOOK, 2.0)
    w2, t2 = make_sentence(CLEAN_FOLLOW, t1 + 0.1)
    w3, t3 = make_sentence(CLEAN_THIRD, t2 + 0.1)
    w4, t4 = make_sentence(CLEAN_FOURTH, t3 + 0.1)
    # Clip 1 starts at 30.0 with dead air and ends at 37.0: its later sentence at 31.7 leaves < 8.0 s.
    d0, _ = make_sentence("Wait.", 30.0)
    d1, _ = make_sentence("Only three seconds left on the main board right now.", 31.7)
    words = w1 + w2 + w3 + w4 + d0 + d1

    out, _ = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(2.0, t4 + 0.5), _score_clip(30.0, 37.0, score=0.75, summary="too short dead air")],
        autoclip_opts={"min_length_s": 8.0, "two_layer_share": 0.0},
    )
    assert out["order"] == [0]
    assert "dead_air_first_2s" in out["rejected"]["1"]["reasons"]
