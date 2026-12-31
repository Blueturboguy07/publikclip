"""Spec tests for Part 2: two-layer share floor (originality.py, stage.py).

Written from ROUND-SPEC.md only.
"""

from __future__ import annotations

import json

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import originality
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.scoring import llm as llm_mod
from tests.card_proofs import proves_cards
from tests.headline_answers import answers_headlines


def _select():
    """Look up originality.select_two_layer at test time so collection never aborts."""
    assert hasattr(originality, "select_two_layer"), "originality.select_two_layer is missing"
    return originality.select_two_layer


# ---------------------------------------------------------------------------
# pure function: select_two_layer(ranked, has_two, share)
# ---------------------------------------------------------------------------


def test_empty_ranked_returns_empty_and_floor_false():
    select_two_layer = _select()
    assert select_two_layer([], {}, 0.7) == ([], [], False)
    assert select_two_layer([], {"a": True, "b": False}, 0.7) == ([], [], False)
    assert select_two_layer([], {}, 1.0) == ([], [], False)


def test_all_two_layer_keeps_all_in_order():
    select_two_layer = _select()
    ranked = ["u1", "u2", "u3"]
    has_two = {"u1": True, "u2": True, "u3": True}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7)
    assert kept == ["u1", "u2", "u3"]
    assert dropped == []
    assert floor_used is False


def test_no_two_layer_single_unit_keeps_it_with_floor():
    select_two_layer = _select()
    kept, dropped, floor_used = select_two_layer(["only"], {"only": False}, 0.7)
    assert kept == ["only"]
    assert dropped == []
    assert floor_used is True


def test_no_two_layer_multiple_units_keeps_best_and_drops_lowest_first():
    select_two_layer = _select()
    ranked = ["best", "second", "third", "worst"]
    has_two = {u: False for u in ranked}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7)
    assert kept == ["best"]
    assert dropped == ["worst", "third", "second"]
    assert floor_used is True


def test_no_two_layer_in_ranked_ignores_extra_true_keys_in_has_two():
    select_two_layer = _select()
    ranked = [10, 20, 30]
    has_two = {10: False, 20: False, 30: False, 99: True}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7)
    assert kept == [10]
    assert dropped == [30, 20]
    assert floor_used is True


def test_exact_share_0_7_keeps_all_without_dropping():
    # 7 two-layer out of 10 == 0.7 exactly: not below 0.7, so nothing is dropped.
    select_two_layer = _select()
    ranked = ["s1", "t1", "t2", "s2", "t3", "t4", "t5", "s3", "t6", "t7"]
    has_two = {u: u.startswith("t") for u in ranked}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7)
    assert kept == ranked
    assert dropped == []
    assert floor_used is False


def test_drops_only_enough_lowest_single_layer_units_to_hit_exact_0_7():
    # 7 two-layer and 4 single-layer (7/11 < 0.7). Dropping 1 single-layer reaches 7/10 == 0.7.
    select_two_layer = _select()
    ranked = ["s1", "t1", "s2", "t2", "t3", "t4", "s3", "t5", "t6", "t7", "s4"]
    has_two = {u: u.startswith("t") for u in ranked}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7)
    assert kept == ["s1", "t1", "s2", "t2", "t3", "t4", "s3", "t5", "t6", "t7"]
    assert dropped == ["s4"]
    assert floor_used is False


def test_just_below_0_7_drops_lowest_single_layer_until_share_met():
    # 2 two-layer and 1 single-layer: 2/3 = 0.666... < 0.7 -> drop the single-layer unit.
    select_two_layer = _select()
    ranked = ["s_top", "t1", "t2"]
    has_two = {"s_top": False, "t1": True, "t2": True}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7)
    assert kept == ["t1", "t2"]
    assert dropped == ["s_top"]
    assert floor_used is False


def test_interleaved_ranking_drops_lowest_single_layers_in_order_and_preserves_kept_order():
    select_two_layer = _select()
    ranked = ["s1", "t1", "s2", "t2", "s3"]
    has_two = {"s1": False, "t1": True, "s2": False, "t2": True, "s3": False}
    # 2/5 -> drop s3 (2/4) -> drop s2 (2/3) -> drop s1 (2/2 >= 0.7)
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7)
    assert kept == ["t1", "t2"]
    assert dropped == ["s3", "s2", "s1"]
    assert floor_used is False


def test_two_layer_unit_at_bottom_is_never_dropped_for_single_layer():
    select_two_layer = _select()
    # 1 two-layer at the bottom, 2 single-layer above it.
    ranked = ["s1", "s2", "t1"]
    has_two = {"s1": False, "s2": False, "t1": True}

    # share=0.5: 1/3 < 0.5 -> drop s2 (lowest single-layer, NOT t1) -> 1/2 == 0.5 -> stop.
    kept_half, dropped_half, floor_half = select_two_layer(ranked, has_two, 0.5)
    assert kept_half == ["s1", "t1"]
    assert dropped_half == ["s2"]
    assert floor_half is False

    # share=0.7: drops s2 then s1, keeping only t1; floor_used is still False because a two-layer unit existed.
    kept_07, dropped_07, floor_07 = select_two_layer(ranked, has_two, 0.7)
    assert kept_07 == ["t1"]
    assert dropped_07 == ["s2", "s1"]
    assert floor_07 is False


def test_share_edge_values_zero_and_one():
    select_two_layer = _select()
    ranked = ["s1", "t1", "s2", "t2"]
    has_two = {"s1": False, "t1": True, "s2": False, "t2": True}

    kept_zero, dropped_zero, floor_zero = select_two_layer(ranked, has_two, 0.0)
    assert kept_zero == ranked
    assert dropped_zero == []
    assert floor_zero is False

    kept_one, dropped_one, floor_one = select_two_layer(ranked, has_two, 1.0)
    assert kept_one == ["t1", "t2"]
    assert dropped_one == ["s2", "s1"]
    assert floor_one is False


def test_inputs_are_not_mutated():
    select_two_layer = _select()

    # Normal path (at least one two-layer unit)
    ranked_mixed = ["s1", "t1", "s2", "t2", "s3"]
    has_two_mixed = {"s1": False, "t1": True, "s2": False, "t2": True, "s3": False}
    ranked_mixed_copy = list(ranked_mixed)
    has_two_mixed_copy = dict(has_two_mixed)
    kept, dropped, _ = select_two_layer(ranked_mixed, has_two_mixed, 0.7)
    assert ranked_mixed == ranked_mixed_copy
    assert has_two_mixed == has_two_mixed_copy
    assert kept is not ranked_mixed
    kept.append("mutated")
    dropped.append("mutated")
    assert ranked_mixed == ranked_mixed_copy

    # Floor path (no two-layer units)
    ranked_single = ["a", "b", "c"]
    has_two_single = {"a": False, "b": False, "c": False}
    ranked_single_copy = list(ranked_single)
    has_two_single_copy = dict(has_two_single)
    kept_f, dropped_f, floor_f = select_two_layer(ranked_single, has_two_single, 0.7)
    assert floor_f is True
    assert ranked_single == ranked_single_copy
    assert has_two_single == has_two_single_copy
    assert kept_f is not ranked_single
    kept_f.append("mutated")
    dropped_f.append("mutated")
    assert ranked_single == ranked_single_copy


# ---------------------------------------------------------------------------
# spoken stage end-to-end tests (AutoclipStage step 7 floor behaviour)
# ---------------------------------------------------------------------------


def _make_sentence(text: str, start: float, word_dur: float = 0.22, word_gap: float = 0.05) -> tuple[list[dict], float]:
    words: list[dict] = []
    t = start
    for tok in text.split():
        words.append({"word": tok, "start": round(t, 4), "end": round(t + word_dur, 4), "_seg": 0})
        t += word_dur + word_gap
    return words, round(t, 4)


def _make_clip_words(start: float, topic_words: list[str]) -> tuple[list[dict], float]:
    words: list[dict] = []
    t = start
    for line in topic_words:
        sent, t = _make_sentence(line, t)
        words.extend(sent)
        t = round(t + 0.1, 4)
    return words, t


class _RankedSpokenClient:
    """Returns distinct LLM plans and scores per clip based on call order."""

    backend = "gemini"
    model = "fake-model"

    def __init__(self, plans: list[dict]):
        self._plans = plans
        self._idx = 0

    @answers_headlines
    @proves_cards
    def generate_json(self, prompt, schema, images=None):
        props = (schema or {}).get("properties", {})
        if "sendability" in props:
            plan = self._plans[min(self._idx, len(self._plans) - 1)]
            self._idx += 1
            return plan
        return {}


def _plan(sendability: int, niche_fit: int, payoff: int, card: str, hook_prefix: str) -> dict:
    return {
        "sendability": sendability,
        "niche_fit": niche_fit,
        "payoff_complete": payoff,
        "payoff_sentence": 3,
        "violates_brief": False,
        "violation_reason": "",
        "sponsor_read": False,
        "context_card": card,
        "card_adds_info": True,
        "hook_variants": {
            "curiosity_gap": f"{hook_prefix} mystery revealed live",
            "bold_claim": f"{hook_prefix} changes the whole round",
            "relatable_pain": f"{hook_prefix} left everyone speechless",
            "pattern_interrupt": f"{hook_prefix} stopped the studio cold",
            "visual_shock": f"{hook_prefix} shocked the entire crowd",
        },
        "vo_line": "",
        "vo_position": "hook",
        "sensitive_topic": False,
    }


def _score_clip(start: float, end: float, score: float, summary: str) -> dict:
    return {
        "start": start,
        "end": end,
        "score": score,
        "final_score": score,
        "summary": summary,
        "hook": int(round(score * 10)),
        "hook_type": "claim",
        "funniness": 5,
        "shock": 7,
        "curiosity_gap": 8,
        "value": 6,
        "self_contained": True,
        "bait_phrases": [],
        "punchline_index": -1,
    }


def _rejection_reasons(rejected: dict, idx: int) -> list[str]:
    entry = rejected.get(str(idx)) if str(idx) in rejected else rejected.get(idx)
    if isinstance(entry, dict):
        reasons = entry.get("reasons") or entry.get("reason")
        if isinstance(reasons, str):
            return [reasons]
        return list(reasons or [])
    if isinstance(entry, list):
        return list(entry)
    return [str(entry)] if entry else []


def _run_spoken_stage(
    tmp_path,
    monkeypatch,
    words,
    clips,
    plans,
    *,
    two_layer_share: float = 0.7,
    two_layer_floor_keep: int | None = None,
):
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: _RankedSpokenClient(plans))
    monkeypatch.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))

    media = tmp_path / "show.mp4"
    media.write_bytes(b"")
    duration = max(max(c["end"] for c in clips) + 5.0, 90.0)
    n_frames = int(duration * 10)
    curves = tmp_path / "curves.json"
    curves.write_text(
        json.dumps({"rms": [0.1] * n_frames, "grid_sec": 0.1, "arousal": [0.1] * n_frames, "arousal_grid_sec": 0.1})
    )

    # HS1: info_card is off unless requested; these tests exercise 1-layer card vs 2-layer floor.
    opts = {"min_length_s": 8.0, "max_clips": 4, "two_layer_share": two_layer_share, "info_card": True}
    if two_layer_floor_keep is not None:
        opts["two_layer_floor_keep"] = two_layer_floor_keep
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    word_end = float(words[-1]["end"])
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
            "candidates": [{"start": c["start"], "end": c["end"], "curve_score": c["score"], "channel_scores": {}} for c in clips]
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


def _three_single_layer_clips():
    w0, e0 = _make_clip_words(0.0, [
        "Nobody guessed the final box yet and ten thousand dollars is still on the table!",
        "Pick one number right now before the buzzer stops the clock for good.",
        "Every contestant thought box seven was empty until the host opened the lid.",
        "You can still double your prize if you risk everything on the next spin.",
    ])
    w1, e1 = _make_clip_words(25.0, [
        "Why did the champion trade away five thousand dollars for a mystery key?",
        "The audience screamed when the vault door swung open to reveal the car.",
        "Nobody in studio history ever took that gamble on the bonus round.",
        "She drove straight off the stage with every single prize in the bank.",
    ])
    w2, e2 = _make_clip_words(50.0, [
        "Three seconds left on the timer and two teams tied at ninety points!",
        "One wrong letter right now hands the trophy straight to the challengers.",
        "He shouted the answer half a beat before the red lights flashed across the board.",
        "That buzzer beater broke the season record by fourteen thousand points.",
    ])
    words = w0 + w1 + w2
    clips = [
        _score_clip(0.0, e0 + 0.5, 0.90, "box seven reveal"),
        _score_clip(25.0, e1 + 0.5, 0.70, "mystery key trade"),
        _score_clip(50.0, e2 + 0.5, 0.50, "buzzer beater tie"),
    ]
    plans = [
        _plan(10, 10, 10, "Live studio finals tonight, a big bonus prize round", "Box seven"),
        _plan(6, 6, 7, "Season championship filmed on location last autumn", "Mystery key"),
        _plan(3, 3, 4, "One wrong letter hands the trophy to the challengers", "Buzzer beater"),
    ]
    return words, clips, plans


def test_stage_control_single_clip_passes_when_two_layer_share_zero(tmp_path, monkeypatch):
    words, clips, plans = _three_single_layer_clips()
    out, _ = _run_spoken_stage(tmp_path, monkeypatch, words, [clips[0]], [plans[0]], two_layer_share=0.0)
    assert out["order"] == [0]
    assert len(out["units"]["0"].get("layer_types") or []) == 1


def test_stage_floor_keeps_best_single_layer_clip_records_flag_and_emits_progress(tmp_path, monkeypatch):
    words, clips, plans = _three_single_layer_clips()
    out, messages = _run_spoken_stage(
        tmp_path, monkeypatch, words, clips, plans, two_layer_share=0.7, two_layer_floor_keep=1
    )

    assert len(out["order"]) == 1
    kept_id = out["order"][0]
    assert kept_id == 0

    kept_unit = out["units"][str(kept_id)]
    assert kept_unit.get("two_layer_floor") is True
    assert len(kept_unit.get("layer_types") or []) == 1

    # Every other finalist is rejected with originality_two_layer_share.
    for dropped_id in (1, 2):
        assert "originality_two_layer_share" in _rejection_reasons(out["rejected"], dropped_id)

    # One progress line emitted through the stage's emit call noting the floor kept one single-layer clip.
    assert any(
        "floor" in m.lower() and ("single" in m.lower() or "layer" in m.lower() or "clip" in m.lower())
        for m in messages
    ), f"expected a floor progress line, got: {messages}"


def test_stage_floor_keeps_only_clip_when_batch_has_one_single_layer_candidate(tmp_path, monkeypatch):
    w0, e0 = _make_clip_words(0.0, [
        "Nobody guessed the final box yet and ten thousand dollars is still on the table!",
        "Pick one number right now before the buzzer stops the clock for good.",
        "Every contestant thought box seven was empty until the host opened the lid.",
        "You can still double your prize if you risk everything on the next spin.",
    ])
    clips = [_score_clip(0.0, e0 + 0.5, 0.85, "box seven reveal")]
    plans = [_plan(9, 9, 9, "Live studio finals tonight, a big bonus prize round", "Box seven")]

    out, messages = _run_spoken_stage(tmp_path, monkeypatch, w0, clips, plans, two_layer_share=0.7)

    assert out["order"] == [0]
    assert out["units"]["0"].get("two_layer_floor") is True
    assert out["rejected"] == {}
    assert any(
        "floor" in m.lower() and ("single" in m.lower() or "layer" in m.lower() or "clip" in m.lower())
        for m in messages
    ), f"expected a floor progress line, got: {messages}"
