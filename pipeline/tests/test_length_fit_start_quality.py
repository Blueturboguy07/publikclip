"""Spec tests for length fit start quality rules (ROUND-SPEC.md).

Written from ROUND-SPEC.md only. Drives all behaviour end to end through the
spoken AutoclipStage and inspects the produced unit json (hook,
length.first_sentence, length.start_vetoes, start, duration).
"""

from __future__ import annotations

import json

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.hook import evaluate_hook
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.autoclip_profile.text import plain_text, sentences_of, words_between
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.scoring import llm as llm_mod
from tests.card_proofs import proves_cards
from tests.headline_answers import answers_headlines


# ---------------------------------------------------------------------------
# realistic transcript helpers
# ---------------------------------------------------------------------------


def make_span_sentence(
    text: str,
    start: float,
    end: float,
    *,
    seg: int = 0,
) -> list[dict]:
    """Place spoken words evenly inside [start, end] so there is no dead air."""
    tokens = text.split()
    assert tokens and end > start
    if len(tokens) == 1:
        return [{"word": tokens[0], "start": round(start, 4), "end": round(end, 4), "_seg": seg}]
    gap = 0.04
    word_dur = (end - start - gap * (len(tokens) - 1)) / len(tokens)
    assert word_dur > 0.02, f"span too tight for {len(tokens)} tokens in {end - start:.3f}s"
    out: list[dict] = []
    t = start
    for i, tok in enumerate(tokens):
        w_start = round(start, 4) if i == 0 else round(t, 4)
        w_end = round(end, 4) if i == len(tokens) - 1 else round(t + word_dur, 4)
        out.append({"word": tok, "start": w_start, "end": w_end, "_seg": seg})
        t += word_dur + gap
    return out


WEAK_S0 = (
    "Every editor on the team looked over the raw export settings before lunch today."
)
STRONG_S0 = (
    "Nobody guessed the final box yet and ten thousand dollars is still on the table!"
)
STRONG_QUESTION = (
    "Why did nobody notice the ten thousand dollar mistake in the studio broadcast?"
)
WEAK_CAND = (
    "Auto editing is still not very good in practice for long videos on desktop machines."
)
REVEAL_CAND = (
    "Turns out the vault was completely empty all along during the studio taping while cameras rolled."
)
ANAPHORIC_STRONG = (
    "He spent thirty thousand dollars in one week without telling anybody on stage "
    "before the producers stopped the broadcast!"
)
TAIL_LINE = (
    "Most teams end up recutting the whole sequence by hand on a desktop workstation tonight."
)


def _three_sentence_window(s0_text: str, s1_text: str, s2_text: str = TAIL_LINE) -> list[dict]:
    """28.0 s three-sentence window for bucket 15-25 with payoff at sentence 2.

    Timing:
      sentence 0:  0.0.. 8.5  (0..2 is 28.0 s, longer than 15-25)
      sentence 1:  8.6..17.5  (1..2 is 19.4 s, fits 15-25 and keeps payoff_sentence=2)
      sentence 2: 17.6..28.0  (2..2 is 10.4 s, shorter than min_length_s=12.0)
    """
    return (
        make_span_sentence(s0_text, 0.0, 8.5)
        + make_span_sentence(s1_text, 8.6, 17.5)
        + make_span_sentence(s2_text, 17.6, 28.0)
    )


def _dead_air_single_sentence(start: float, end: float) -> list[dict]:
    """One sentence with a 0.85 s in-sentence pause (> 0.7 s, < 1.0 s SENTENCE_GAP_S).

    It has no connective opener, needs_context=False, and feature_score=1.0,
    so evaluate_hook rejects it solely for dead_air_first_2s.
    """
    p1_end = round(start + 0.60, 4)
    p2_start = round(p1_end + 0.85, 4)
    assert end > p2_start + 0.35
    return (
        make_span_sentence("Thirty thousand dollars", start, p1_end)
        + make_span_sentence("vanished overnight on stage!", p2_start, end)
    )


# ---------------------------------------------------------------------------
# spoken AutoclipStage harness (fakes only, offline)
# ---------------------------------------------------------------------------


class _FakeSpokenClient:
    backend = "gemini"
    model = "fake-model"

    def __init__(self, payoff_sentence: int):
        self._payoff_sentence = payoff_sentence

    @answers_headlines
    @proves_cards
    def generate_json(self, prompt, schema, images=None):
        props = (schema or {}).get("properties", {})
        if "sendability" in props:
            return {
                "sendability": 8,
                "niche_fit": 8,
                "payoff_complete": 9,
                "payoff_sentence": self._payoff_sentence,
                "violates_brief": False,
                "violation_reason": "",
                "sponsor_read": False,
                "context_card": "Live studio breakdown of production workflow numbers",
                "card_adds_info": True,
                "hook_variants": {
                    "curiosity_gap": "Why thirty thousand dollars went to editing",
                    "bold_claim": "Auto editing still fails in real production",
                    "relatable_pain": "Frustrated editors recutting every timeline",
                    "pattern_interrupt": "Thirty thousand dollars spent in one week",
                    "visual_shock": "The moment the workflow bill arrived",
                },
                "vo_line": "",
                "vo_position": "hook",
                "sensitive_topic": False,
            }
        return {}


def _run_spoken_stage(
    tmp_path,
    monkeypatch,
    words: list[dict],
    clip_start: float,
    clip_end: float,
    *,
    payoff_sentence: int,
    autoclip_opts: dict | None = None,
) -> dict:
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: _FakeSpokenClient(payoff_sentence))
    monkeypatch.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))

    media = tmp_path / "podcast.mp4"
    media.write_bytes(b"")
    duration = max(clip_end + 10.0, 50.0)
    n_frames = int(duration * 10)
    curves = tmp_path / "curves.json"
    curves.write_text(
        json.dumps(
            {
                "rms": [0.1] * n_frames,
                "grid_sec": 0.1,
                "arousal": [0.1] * n_frames,
                "arousal_grid_sec": 0.1,
            }
        )
    )

    opts = {
        "min_length_s": 12.0,
        "max_length_s": 90.0,
        "length_bucket": "15-25",
        "max_clips": 4,
        "two_layer_share": 0.0,
        **(autoclip_opts or {}),
    }
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    clip = {
        "start": clip_start,
        "end": clip_end,
        "score": 0.85,
        "final_score": 0.85,
        "summary": "workflow breakdown",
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
    word_end = float(words[-1]["end"]) if words else duration
    prior = {
        "ingest": {
            "media_path": str(media),
            "title": "Production Podcast Live",
            "probe": {"duration_sec": duration, "width": 1280, "height": 720},
        },
        "asr": {
            "mode": "speech",
            "segments": [{"start": 0.0, "end": word_end, "words": words}],
            "word_count": len(words),
        },
        "diarize": {
            "segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}],
        },
        "events": {"timeline": [], "curves_path": str(curves)},
        "candidates": {
            "candidates": [{"start": clip_start, "end": clip_end, "curve_score": 0.85, "channel_scores": {}}]
        },
        "score": {"clips": [clip]},
    }
    ctx = queue._StageScopedContext(  # noqa: SLF001
        job=job,
        settings=settings,
        progress=lambda _s, _f, _m: None,
        stage_name="autoclip",
        prior=prior,
    )
    out = AutoclipStage().run(ctx)
    assert out["order"] == [0], f"expected clip 0 kept, got order={out['order']} rejected={out['rejected']}"
    return out["units"]["0"]


# ---------------------------------------------------------------------------
# controls: unchanged behaviour (must PASS before and after implementation)
# ---------------------------------------------------------------------------


def test_control_window_fitting_bucket_keeps_sentence_zero(tmp_path, monkeypatch):
    words = (
        make_span_sentence(WEAK_S0, 0.0, 6.5)
        + make_span_sentence("And " + WEAK_CAND, 6.6, 13.0)
        + make_span_sentence(TAIL_LINE, 13.1, 19.5)
    )
    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 19.5, payoff_sentence=2)

    assert unit["length"]["first_sentence"] == 0
    assert unit["start"] == pytest.approx(0.0, abs=0.05)
    assert 15.0 <= unit["duration"] <= 25.0


def test_control_allowed_weak_sentence_zero_strong_question_sentence_one(tmp_path, monkeypatch):
    words = _three_sentence_window(WEAK_S0, STRONG_QUESTION)
    h0 = evaluate_hook(words, 0.0, 28.0)
    h1 = evaluate_hook(words, 8.6, 28.0)
    assert h0.rejected is False and h0.feature_score == 0.0
    assert h1.rejected is False and h1.needs_context is False and h1.feature_score == 1.0

    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 28.0, payoff_sentence=2)

    assert unit["length"]["first_sentence"] == 1
    assert unit["start"] == pytest.approx(8.6, abs=0.05)
    assert 15.0 <= unit["duration"] <= 25.0
    assert unit["hook"]["feature_score"] == pytest.approx(1.0)


def test_control_equal_strong_feature_score_later_start_is_allowed(tmp_path, monkeypatch):
    words = _three_sentence_window(STRONG_S0, STRONG_QUESTION)
    h0 = evaluate_hook(words, 0.0, 28.0)
    h1 = evaluate_hook(words, 8.6, 28.0)
    assert h0.feature_score == pytest.approx(1.0)
    assert h1.rejected is False and h1.needs_context is False
    assert h1.feature_score == pytest.approx(h0.feature_score)

    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 28.0, payoff_sentence=2)

    assert unit["length"]["first_sentence"] == 1
    assert unit["start"] == pytest.approx(8.6, abs=0.05)
    assert 15.0 <= unit["duration"] <= 25.0


@pytest.mark.parametrize(
    "cand_text",
    [
        "Um why did nobody notice the ten thousand dollar mistake in the studio broadcast?",
        "Like why did nobody notice the ten thousand dollar mistake in the studio broadcast?",
        "As everyone knows, why did nobody notice the ten thousand dollar mistake in the studio broadcast?",
        "Nobody forgot what happened as you said when ten thousand dollars vanished on stage!",
    ],
    ids=["um_filler", "like_alone", "as_alone", "mid_sentence_as_you_said"],
)
def test_control_non_connective_openers_and_mid_sentence_phrase_are_allowed(tmp_path, monkeypatch, cand_text):
    words = _three_sentence_window(WEAK_S0, cand_text)
    h1 = evaluate_hook(words, 8.6, 28.0)
    assert h1.rejected is False and h1.needs_context is False and h1.feature_score == 1.0

    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 28.0, payoff_sentence=2)

    assert unit["length"]["first_sentence"] == 1
    assert unit["start"] >= 8.55


def test_control_hook_rejected_later_start_is_skipped(tmp_path, monkeypatch):
    words = (
        make_span_sentence(WEAK_S0, 0.0, 8.5)
        + _dead_air_single_sentence(8.6, 17.5)
        + make_span_sentence(TAIL_LINE, 17.6, 28.0)
    )
    assert len(sentences_of(words)) == 3
    assert evaluate_hook(words, 8.6, 28.0).rejected is True

    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 28.0, payoff_sentence=2)

    assert unit["length"]["first_sentence"] == 0
    assert unit["start"] == pytest.approx(0.0, abs=0.05)


def test_control_reanchored_window_allows_equally_strong_later_start(tmp_path, monkeypatch):
    words = (
        [{"word": "Wait.", "start": 10.0, "end": 10.22, "_seg": 0}]
        + make_span_sentence(STRONG_S0, 11.6, 20.0)
        + make_span_sentence(STRONG_QUESTION, 20.1, 28.0)
        + make_span_sentence("Every camera on the desk records raw footage onto a portable memory card.", 28.1, 35.0)
        + make_span_sentence(TAIL_LINE, 35.1, 41.0)
    )
    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 10.0, 41.0, payoff_sentence=3)

    assert unit["hook"]["reanchored"] is True
    assert unit["length"]["first_sentence"] == 1
    assert unit["start"] == pytest.approx(20.1, abs=0.05)


# ---------------------------------------------------------------------------
# new behaviour: field case (ROUND-SPEC.md)
# ---------------------------------------------------------------------------


def test_field_case_keeps_sentence_zero_and_records_connective_opener(tmp_path, monkeypatch):
    s0 = make_span_sentence(
        "I just caught a guy who spent over 30K in a week on Astra model "
        "because he was frankly frustrated with the workflow.",
        0.282,
        10.5,
    )
    s1 = make_span_sentence(
        "And as you said, like basically auto editing is still not very good in production.",
        10.65,
        17.5,
    )
    s2 = make_span_sentence(
        "Every timeline export still needs manual review before a channel publishes the file.",
        17.65,
        24.5,
    )
    s3 = make_span_sentence(
        "Most teams end up recutting the whole sequence by hand on a desktop workstation.",
        24.65,
        32.272,
    )
    words = s0 + s1 + s2 + s3
    assert len(sentences_of(words)) == 4

    h0 = evaluate_hook(words, 0.282, 32.272)
    h1 = evaluate_hook(words, 10.65, 32.272)
    assert h0.rejected is False and h0.feature_score == pytest.approx(1.0)
    assert h1.rejected is False and h1.trimmed == ["And"] and h1.feature_score == 0.0

    unit = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        0.282,
        32.272,
        payoff_sentence=3,
        autoclip_opts={"min_length_s": 12.0, "max_length_s": 90.0, "length_bucket": "15-25"},
    )

    assert unit["length"]["first_sentence"] == 0
    assert unit["start"] == pytest.approx(0.282, abs=0.05)
    opened = plain_text(words_between(words, unit["start"] - 0.02, unit["end"]))
    assert opened.startswith("I just caught a guy")
    assert 12.0 <= unit["duration"] <= 90.0
    assert unit["hook"]["reanchored"] is False
    assert unit["hook"]["feature_score"] == pytest.approx(1.0)

    vetoes = unit["length"]["start_vetoes"]
    assert {"sentence": 1, "why": "connective_opener"} in vetoes
    s1_vetoes = [v for v in vetoes if v["sentence"] == 1]
    assert all(v["why"] == "connective_opener" for v in s1_vetoes)


# ---------------------------------------------------------------------------
# new behaviour: condition (a) on its own (connective and back-reference openers)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "opener",
    [
        "And",
        "But",
        "So",
        "Or",
        "Because",
        "Which",
        "Also,",
        "Then",
        "Yet",
        "Plus,",
    ],
)
def test_condition_a_connective_word_opener_vetoed_on_its_own(tmp_path, monkeypatch, opener):
    cand_text = f"{opener} why did nobody notice the ten thousand dollar mistake on stage right now?"
    words = _three_sentence_window(WEAK_S0, cand_text)

    h0 = evaluate_hook(words, 0.0, 28.0)
    h1 = evaluate_hook(words, 8.6, 28.0)
    assert h0.rejected is False and h0.feature_score == 0.0
    assert h1.rejected is False and h1.needs_context is False and h1.feature_score == 1.0

    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 28.0, payoff_sentence=2)

    assert unit["length"]["first_sentence"] == 0
    assert unit["start"] == pytest.approx(0.0, abs=0.05)
    assert unit["length"]["start_vetoes"] == [{"sentence": 1, "why": "connective_opener"}]


@pytest.mark.parametrize(
    "phrase",
    [
        "As you said,",
        "Like I said,",
        "As I said,",
        "Like you said,",
        "As we said,",
    ],
)
def test_condition_a_back_reference_phrase_opener_vetoed_on_its_own(tmp_path, monkeypatch, phrase):
    cand_text = f"{phrase} why did nobody notice the ten thousand dollar mistake on stage right now?"
    words = _three_sentence_window(WEAK_S0, cand_text)

    h0 = evaluate_hook(words, 0.0, 28.0)
    h1 = evaluate_hook(words, 8.6, 28.0)
    assert h0.rejected is False and h0.feature_score == 0.0
    assert h1.rejected is False and h1.needs_context is False and h1.feature_score == 1.0

    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 28.0, payoff_sentence=2)

    assert unit["length"]["first_sentence"] == 0
    assert unit["start"] == pytest.approx(0.0, abs=0.05)
    assert unit["length"]["start_vetoes"] == [{"sentence": 1, "why": "connective_opener"}]


# ---------------------------------------------------------------------------
# new behaviour: condition (b) on its own (needs_context)
# ---------------------------------------------------------------------------


def test_condition_b_needs_context_vetoed_on_its_own(tmp_path, monkeypatch):
    words = _three_sentence_window(WEAK_S0, ANAPHORIC_STRONG)

    h0 = evaluate_hook(words, 0.0, 28.0)
    h1 = evaluate_hook(words, 8.6, 28.0)
    assert h0.rejected is False and h0.feature_score == 0.0
    assert h1.rejected is False
    assert h1.needs_context is True
    assert h1.feature_score >= 1.0

    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 28.0, payoff_sentence=2)

    assert unit["length"]["first_sentence"] == 0
    assert unit["start"] == pytest.approx(0.0, abs=0.05)
    assert unit["length"]["start_vetoes"] == [{"sentence": 1, "why": "needs_context"}]


# ---------------------------------------------------------------------------
# new behaviour: condition (c) on its own (weaker_hook)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cand_text,expected_cand_fs",
    [
        (WEAK_CAND, 0.0),
        (REVEAL_CAND, 0.8),
    ],
    ids=["zero_vs_one", "nonzero_0_8_vs_1_0"],
)
def test_condition_c_weaker_hook_vetoed_on_its_own(tmp_path, monkeypatch, cand_text, expected_cand_fs):
    words = _three_sentence_window(STRONG_S0, cand_text)

    h0 = evaluate_hook(words, 0.0, 28.0)
    h1 = evaluate_hook(words, 8.6, 28.0)
    assert h0.rejected is False and h0.feature_score == pytest.approx(1.0)
    assert h1.rejected is False and h1.needs_context is False
    assert h1.feature_score == pytest.approx(expected_cand_fs)
    assert h1.feature_score < h0.feature_score

    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 28.0, payoff_sentence=2)

    assert unit["length"]["first_sentence"] == 0
    assert unit["start"] == pytest.approx(0.0, abs=0.05)
    assert unit["hook"]["feature_score"] == pytest.approx(1.0)
    assert unit["length"]["start_vetoes"] == [{"sentence": 1, "why": "weaker_hook"}]


# ---------------------------------------------------------------------------
# new behaviour: start_vetoes recording (empty, hook_rejected, order, cap)
# ---------------------------------------------------------------------------


def test_window_fitting_without_dropping_records_empty_start_vetoes(tmp_path, monkeypatch):
    words = (
        make_span_sentence(WEAK_S0, 0.0, 6.5)
        + make_span_sentence("And " + WEAK_CAND, 6.6, 13.0)
        + make_span_sentence(TAIL_LINE, 13.1, 19.5)
    )
    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 19.5, payoff_sentence=2)

    assert unit["length"]["first_sentence"] == 0
    assert unit["length"]["start_vetoes"] == []


def test_allowed_later_start_records_empty_start_vetoes(tmp_path, monkeypatch):
    words = _three_sentence_window(WEAK_S0, STRONG_QUESTION)
    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 28.0, payoff_sentence=2)

    assert unit["length"]["first_sentence"] == 1
    assert unit["length"]["start_vetoes"] == []


def test_hook_rejected_later_start_recorded_in_start_vetoes(tmp_path, monkeypatch):
    words = (
        make_span_sentence(WEAK_S0, 0.0, 8.5)
        + _dead_air_single_sentence(8.6, 17.5)
        + make_span_sentence(TAIL_LINE, 17.6, 28.0)
    )
    assert len(sentences_of(words)) == 3
    h1 = evaluate_hook(words, 8.6, 28.0)
    assert h1.rejected is True and h1.needs_context is False and h1.feature_score == 1.0

    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 28.0, payoff_sentence=2)

    assert unit["length"]["first_sentence"] == 0
    assert unit["length"]["start_vetoes"] == [{"sentence": 1, "why": "hook_rejected"}]


def test_start_vetoes_order_all_four_reasons_and_advances_to_valid_later_sentence(tmp_path, monkeypatch):
    # Six sentences in a 27.5 s window (bucket 15-25, payoff at sentence 5):
    #   0: strong opening (feature_score 1.0)
    #   1: hook_rejected only (0.85 s in-sentence pause)
    #   2: connective_opener only
    #   3: needs_context only
    #   4: weaker_hook only
    #   5: valid strong question (16.1 s, fits 15-25)
    s0 = make_span_sentence(STRONG_S0, 0.0, 3.5)
    s1 = _dead_air_single_sentence(3.6, 5.6)
    s2 = make_span_sentence("And why did ten thousand viewers cheer right now?", 5.7, 7.5)
    s3 = make_span_sentence("He spent thirty thousand dollars in one week!", 7.6, 9.4)
    s4 = make_span_sentence("Cameras kept rolling across the quiet desk.", 9.5, 11.3)
    s5 = make_span_sentence(
        "Why did nobody notice the ten thousand dollar mistake on stage while every camera kept rolling tonight?",
        11.4,
        27.5,
    )
    words = s0 + s1 + s2 + s3 + s4 + s5
    assert len(sentences_of(words)) == 6

    assert evaluate_hook(words, 0.0, 27.5).feature_score == pytest.approx(1.0)
    assert evaluate_hook(words, 3.6, 27.5).rejected is True
    h2 = evaluate_hook(words, 5.7, 27.5)
    assert h2.rejected is False and h2.needs_context is False and h2.feature_score == pytest.approx(1.0)
    h3 = evaluate_hook(words, 7.6, 27.5)
    assert h3.rejected is False and h3.needs_context is True and h3.feature_score == pytest.approx(1.0)
    h4 = evaluate_hook(words, 9.5, 27.5)
    assert h4.rejected is False and h4.needs_context is False and h4.feature_score == 0.0
    h5 = evaluate_hook(words, 11.4, 27.5)
    assert h5.rejected is False and h5.needs_context is False and h5.feature_score == pytest.approx(1.0)

    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 0.0, 27.5, payoff_sentence=5)

    assert unit["length"]["first_sentence"] == 5
    assert unit["start"] == pytest.approx(11.4, abs=0.05)
    assert 15.0 <= unit["duration"] <= 25.0
    assert unit["length"]["start_vetoes"] == [
        {"sentence": 1, "why": "hook_rejected"},
        {"sentence": 2, "why": "connective_opener"},
        {"sentence": 3, "why": "needs_context"},
        {"sentence": 4, "why": "weaker_hook"},
    ]


@pytest.mark.parametrize("n_vetoed", [12, 13, 16])
def test_start_vetoes_capped_at_12_in_order_considered(tmp_path, monkeypatch, n_vetoed):
    # Sentence 0 is weak (feature_score 0.0), sentences 1..n_vetoed are short clean
    # connective sentences that all fit bucket 15-25, and sentence n_vetoed+1 is a
    # 16.0 s strong question that fits 15-25 and wins.
    words = make_span_sentence(WEAK_S0, 0.0, 4.0)
    t = 4.1
    for i in range(n_vetoed):
        words.extend(
            [
                {"word": "And", "start": round(t, 4), "end": round(t + 0.18, 4), "_seg": 0},
                {"word": "check.", "start": round(t + 0.22, 4), "end": round(t + 0.40, 4), "_seg": 0},
            ]
        )
        t += 0.45
    last_start = round(t, 4)
    clip_end = round(last_start + 16.0, 4)
    words.extend(
        make_span_sentence(
            "Why did nobody notice the ten thousand dollar mistake on stage "
            "while the studio clock kept running tonight?",
            last_start,
            clip_end,
        )
    )
    sents = sentences_of(words)
    assert len(sents) == n_vetoed + 2
    assert clip_end > 25.0
    assert clip_end - sents[1].start <= 24.5

    for k in range(1, n_vetoed + 1):
        hk = evaluate_hook(words, sents[k].start, clip_end)
        assert hk.rejected is False and hk.needs_context is False

    unit = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        0.0,
        clip_end,
        payoff_sentence=n_vetoed + 1,
    )

    assert unit["length"]["first_sentence"] == n_vetoed + 1
    assert unit["start"] == pytest.approx(last_start, abs=0.05)

    vetoes = unit["length"]["start_vetoes"]
    assert len(vetoes) == 12
    assert [v["sentence"] for v in vetoes] == list(range(1, 13))
    assert all(v["why"] == "connective_opener" for v in vetoes)
    assert all(set(v.keys()) == {"sentence", "why"} for v in vetoes)


# ---------------------------------------------------------------------------
# new behaviour: re-anchored window uses re-anchored opening as baseline for (c)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cand_text,expected_cand_fs",
    [
        (WEAK_CAND, 0.0),
        (REVEAL_CAND, 0.8),
    ],
    ids=["zero_vs_reanchored_one", "nonzero_0_8_vs_reanchored_one"],
)
def test_reanchored_window_uses_reanchored_opening_as_baseline_for_condition_c(
    tmp_path, monkeypatch, cand_text, expected_cand_fs
):
    # Pre-reanchor start at 10.0 ("Wait.") has feature_score 0.0 and dead_air_first_2s.
    # Admission re-anchors to 11.6 (strong hook, feature_score 1.0).
    # Sentence 1 of the re-anchored window (20.1) is clean, non-connective, needs_context=False,
    # with feature_score 0.0 or 0.8: >= pre-reanchor (0.0), but < re-anchored baseline (1.0).
    words = (
        [{"word": "Wait.", "start": 10.0, "end": 10.22, "_seg": 0}]
        + make_span_sentence(STRONG_S0, 11.6, 20.0)
        + make_span_sentence(cand_text, 20.1, 28.0)
        + make_span_sentence(
            "Every camera on the desk records raw footage onto a portable memory card.",
            28.1,
            35.0,
        )
        + make_span_sentence(TAIL_LINE, 35.1, 41.0)
    )

    pre = evaluate_hook(words, 10.0, 41.0, min_length_s=None)
    reanc = evaluate_hook(words, 10.0, 41.0, min_length_s=12.0)
    cand = evaluate_hook(words, 20.1, 41.0, min_length_s=None)
    assert pre.rejected is True and "dead_air_first_2s" in pre.reasons
    assert pre.feature_score == 0.0
    assert reanc.rejected is False and reanc.reanchored is True
    assert reanc.start == pytest.approx(11.6, abs=0.05)
    assert reanc.feature_score == pytest.approx(1.0)
    assert cand.rejected is False and cand.needs_context is False
    assert cand.feature_score == pytest.approx(expected_cand_fs)
    assert pre.feature_score <= cand.feature_score < reanc.feature_score

    unit = _run_spoken_stage(tmp_path, monkeypatch, words, 10.0, 41.0, payoff_sentence=3)

    assert unit["hook"]["reanchored"] is True
    assert unit["hook"]["original_start"] == pytest.approx(10.0, abs=0.05)
    assert unit["hook"]["feature_score"] == pytest.approx(1.0)
    assert unit["length"]["first_sentence"] == 0
    assert unit["start"] == pytest.approx(11.6, abs=0.05)
    assert 12.0 <= unit["duration"] <= 90.0
    assert {"sentence": 1, "why": "weaker_hook"} in unit["length"]["start_vetoes"]
