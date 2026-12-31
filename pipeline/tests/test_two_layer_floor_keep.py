"""Spec tests for two-layer floor keep up to three clips (originality.py, options.py, stage.py).

Written from ROUND-SPEC.md only.
"""

from __future__ import annotations

import json
import re

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import originality
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.scoring import llm as llm_mod
from tests.card_proofs import proves_cards
from tests.headline_answers import answers_headlines


def _select():
    assert hasattr(originality, "select_two_layer"), "originality.select_two_layer is missing"
    return originality.select_two_layer


# ---------------------------------------------------------------------------
# Section 1: originality.select_two_layer(ranked, has_two, share, floor_keep=1)
# ---------------------------------------------------------------------------


def test_control_default_floor_keep_is_one():
    select_two_layer = _select()
    ranked = ["a", "b", "c", "d"]
    has_two = {u: False for u in ranked}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7)
    assert kept == ["a"]
    assert dropped == ["d", "c", "b"]
    assert floor_used is True


def test_control_default_floor_keep_one_not_used_when_two_layer_kept():
    select_two_layer = _select()
    ranked = ["a", "b", "c", "d"]
    has_two = {"a": True, "b": False, "c": False, "d": False}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7)
    assert kept == ["a"]
    assert dropped == ["d", "c", "b"]
    assert floor_used is False


def test_spec_example_1_five_single_layer_floor_keep_3():
    select_two_layer = _select()
    ranked = ["a", "b", "c", "d", "e"]
    has_two = {u: False for u in ranked}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7, floor_keep=3)
    assert kept == ["a", "b", "c"]
    assert dropped == ["e", "d"]
    assert floor_used is True


def test_spec_example_2_one_two_layer_three_singles_floor_keep_3():
    select_two_layer = _select()
    ranked = ["a", "b", "c", "d"]
    has_two = {"a": True, "b": False, "c": False, "d": False}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7, floor_keep=3)
    assert kept == ["a", "b", "c"]
    assert dropped == ["d"]
    assert floor_used is True


def test_spec_example_3_three_two_layer_one_single_share_met_no_floor():
    select_two_layer = _select()
    ranked = ["a", "b", "c", "d"]
    has_two = {"a": True, "b": True, "c": True, "d": False}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7, floor_keep=3)
    assert kept == ["a", "b", "c", "d"]
    assert dropped == []
    assert floor_used is False


def test_floor_keep_positional_argument_matches_keyword():
    select_two_layer = _select()
    ranked = ["a", "b", "c", "d", "e"]
    has_two = {u: False for u in ranked}
    assert select_two_layer(ranked, has_two, 0.7, 3) == (["a", "b", "c"], ["e", "d"], True)
    assert select_two_layer(ranked, has_two, 0.7, 1) == (["a"], ["e", "d", "c", "b"], True)


def test_kept_preserves_ranked_order_when_put_back_units_rank_above_two_layer():
    select_two_layer = _select()
    # Share rule keeps only ["t1"]; floor puts back "s1" and "s2", keeping ranked order.
    ranked = ["s1", "s2", "t1", "s3", "s4"]
    has_two = {"s1": False, "s2": False, "t1": True, "s3": False, "s4": False}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7, floor_keep=3)
    assert kept == ["s1", "s2", "t1"]
    assert dropped == ["s4", "s3"]
    assert floor_used is True


def test_interleaved_two_layer_units_put_back_only_missing_count_in_ranked_order():
    select_two_layer = _select()
    # Share rule drops s4, s3, s2, s1 and keeps ["t1", "t2"] (2 units < 3).
    # Floor puts back only the single best dropped unit ("s1").
    ranked = ["s1", "t1", "s2", "t2", "s3", "s4"]
    has_two = {"s1": False, "t1": True, "s2": False, "t2": True, "s3": False, "s4": False}
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 0.7, floor_keep=3)
    assert kept == ["s1", "t1", "t2"]
    assert dropped == ["s4", "s3", "s2"]
    assert floor_used is True


def test_share_rule_keeping_exactly_floor_keep_units_sets_floor_used_false():
    select_two_layer = _select()
    ranked = ["s1", "t1", "t2", "s2", "t3"]
    has_two = {"s1": False, "t1": True, "t2": True, "s2": False, "t3": True}
    # At share=1.0, share rule keeps ["t1", "t2", "t3"] (3 == floor_keep) and drops s2, s1.
    kept, dropped, floor_used = select_two_layer(ranked, has_two, 1.0, floor_keep=3)
    assert kept == ["t1", "t2", "t3"]
    assert dropped == ["s2", "s1"]
    assert floor_used is False


def test_floor_keep_zero_disables_floor():
    select_two_layer = _select()

    # All single-layer: share rule drops every unit.
    ranked_single = ["a", "b", "c"]
    has_two_single = {u: False for u in ranked_single}
    assert select_two_layer(ranked_single, has_two_single, 0.7, floor_keep=0) == ([], ["c", "b", "a"], False)

    # Single unit, single-layer: dropped with no floor.
    assert select_two_layer(["only"], {"only": False}, 0.7, floor_keep=0) == ([], ["only"], False)

    # Mixed: share rule keeps only the two-layer unit, floor puts nothing back.
    ranked_mixed = ["s1", "t1", "s2", "s3"]
    has_two_mixed = {"s1": False, "t1": True, "s2": False, "s3": False}
    assert select_two_layer(ranked_mixed, has_two_mixed, 0.7, floor_keep=0) == (["t1"], ["s3", "s2", "s1"], False)

    # share=0.0 with floor_keep=0 still keeps all via share rule.
    assert select_two_layer(ranked_single, has_two_single, 0.0, floor_keep=0) == (["a", "b", "c"], [], False)


def test_floor_keep_negative_treated_as_no_floor():
    select_two_layer = _select()
    ranked_single = ["a", "b", "c"]
    has_two_single = {u: False for u in ranked_single}

    assert select_two_layer(ranked_single, has_two_single, 0.7, floor_keep=-1) == ([], ["c", "b", "a"], False)
    assert select_two_layer(ranked_single, has_two_single, 0.7, floor_keep=-5) == ([], ["c", "b", "a"], False)

    ranked_mixed = ["a", "b", "c"]
    has_two_mixed = {"a": True, "b": False, "c": False}
    assert select_two_layer(ranked_mixed, has_two_mixed, 0.7, floor_keep=-3) == (["a"], ["c", "b"], False)


def test_floor_keep_larger_than_list_clamps_to_len_ranked():
    select_two_layer = _select()

    # Two single-layer units with floor_keep=5 -> keeps both, floor_used True.
    kept, dropped, floor_used = select_two_layer(["a", "b"], {"a": False, "b": False}, 0.7, floor_keep=5)
    assert kept == ["a", "b"]
    assert dropped == []
    assert floor_used is True

    # One two-layer + one single-layer with floor_keep=10 -> share keeps ["a"], floor puts back "b".
    kept_m, dropped_m, floor_m = select_two_layer(["a", "b"], {"a": True, "b": False}, 0.7, floor_keep=10)
    assert kept_m == ["a", "b"]
    assert dropped_m == []
    assert floor_m is True

    # Two two-layer units with floor_keep=5 -> share rule already keeps all, floor_used False.
    kept_t, dropped_t, floor_t = select_two_layer(["a", "b"], {"a": True, "b": True}, 0.7, floor_keep=5)
    assert kept_t == ["a", "b"]
    assert dropped_t == []
    assert floor_t is False


def test_empty_ranked_with_various_floor_keep_values():
    select_two_layer = _select()
    for fk in (-2, 0, 1, 3, 10):
        assert select_two_layer([], {}, 0.7, floor_keep=fk) == ([], [], False)
        assert select_two_layer([], {"a": True}, 0.7, floor_keep=fk) == ([], [], False)


def test_ties_follow_ranked_input_order_never_sorted_by_id():
    select_two_layer = _select()

    # Non-alphabetical string IDs: input order defines priority.
    ranked_str = ["z", "a", "m", "b", "k"]
    has_two_str = {u: False for u in ranked_str}
    kept, dropped, floor_used = select_two_layer(ranked_str, has_two_str, 0.7, floor_keep=3)
    assert kept == ["z", "a", "m"]
    assert dropped == ["k", "b"]
    assert floor_used is True

    # Non-ascending integer IDs with a two-layer unit in the middle.
    ranked_int = [40, 10, 50, 20, 30]
    has_two_int = {40: False, 10: False, 50: True, 20: False, 30: False}
    kept_i, dropped_i, floor_i = select_two_layer(ranked_int, has_two_int, 0.7, floor_keep=3)
    assert kept_i == [40, 10, 50]
    assert dropped_i == [30, 20]
    assert floor_i is True


def test_put_back_units_identified_by_diff_with_floor_keep_zero():
    select_two_layer = _select()
    ranked = ["s1", "t1", "s2", "s3", "s4"]
    has_two = {"s1": False, "t1": True, "s2": False, "s3": False, "s4": False}

    kept_floor, dropped_floor, floor_used = select_two_layer(ranked, has_two, 0.7, floor_keep=3)
    kept_share, _, floor_zero = select_two_layer(ranked, has_two, 0.7, floor_keep=0)

    assert floor_used is True
    assert floor_zero is False
    assert kept_floor == ["s1", "t1", "s2"]
    assert dropped_floor == ["s4", "s3"]
    assert kept_share == ["t1"]
    put_back = [u for u in kept_floor if u not in set(kept_share)]
    assert put_back == ["s1", "s2"]


def test_inputs_are_not_mutated_across_floor_keep_paths():
    select_two_layer = _select()

    cases = [
        (["a", "b", "c", "d", "e"], {u: False for u in "abcde"}, 0.7, 3),
        (["s1", "t1", "s2", "s3"], {"s1": False, "t1": True, "s2": False, "s3": False}, 0.7, 3),
        (["a", "b", "c"], {"a": False, "b": False, "c": False}, 0.7, 0),
        (["t1", "t2", "t3", "s1"], {"t1": True, "t2": True, "t3": True, "s1": False}, 0.7, 3),
    ]
    for ranked, has_two, share, fk in cases:
        ranked_copy = list(ranked)
        has_two_copy = dict(has_two)
        kept, dropped, _ = select_two_layer(ranked, has_two, share, floor_keep=fk)
        assert ranked == ranked_copy
        assert has_two == has_two_copy
        assert kept is not ranked
        assert dropped is not ranked
        kept.append("sentinel")
        dropped.append("sentinel")
        assert ranked == ranked_copy


# ---------------------------------------------------------------------------
# Section 2: AutoclipOptions.two_layer_floor_keep
# ---------------------------------------------------------------------------


def test_control_existing_autoclip_options_json_round_trip():
    opts = AutoclipOptions(two_layer_share=0.5, max_clips=6, min_length_s=10.0)
    raw = json.loads(json.dumps(opts.to_json()))
    restored = AutoclipOptions.from_json(raw)
    assert restored.two_layer_share == 0.5
    assert restored.max_clips == 6
    assert restored.min_length_s == 10.0


def test_option_default_two_layer_floor_keep_is_three():
    opts = AutoclipOptions()
    assert hasattr(opts, "two_layer_floor_keep"), "AutoclipOptions.two_layer_floor_keep is missing"
    assert opts.two_layer_floor_keep == 3
    assert isinstance(opts.two_layer_floor_keep, int)


def test_option_two_layer_floor_keep_json_round_trip():
    default_json = AutoclipOptions().to_json()
    assert default_json.get("two_layer_floor_keep") == 3

    for val in (0, 1, 2, 3, 5):
        opts = AutoclipOptions(two_layer_floor_keep=val)
        payload = json.loads(json.dumps(opts.to_json()))
        assert payload["two_layer_floor_keep"] == val
        restored = AutoclipOptions.from_json(payload)
        assert restored.two_layer_floor_keep == val


def test_option_from_json_without_key_gives_three():
    assert AutoclipOptions.from_json({}).two_layer_floor_keep == 3
    assert AutoclipOptions.from_json(None).two_layer_floor_keep == 3
    assert AutoclipOptions.from_json({"two_layer_share": 0.5, "max_clips": 8}).two_layer_floor_keep == 3


def test_option_negative_two_layer_floor_keep_treated_as_zero():
    for neg in (-1, -3, -50):
        opts = AutoclipOptions.from_json({"two_layer_floor_keep": neg})
        assert opts.two_layer_floor_keep == 0
        assert opts.to_json()["two_layer_floor_keep"] == 0


# ---------------------------------------------------------------------------
# Section 3: AutoclipStage step 7 with two_layer_floor_keep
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


class _StageSpokenClient:
    """Fake LLM client supporting both single-clip plans and optional storyline edits."""

    backend = "gemini"
    model = "fake-model"

    def __init__(self, plans: list[dict], edits: list[dict] | None = None):
        self._plans = plans
        self._edits = edits or []
        self._idx = 0

    @answers_headlines
    @proves_cards
    def generate_json(self, prompt, schema, images=None):
        props = (schema or {}).get("properties", {})
        if "edits" in props:
            return {"edits": self._edits}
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


def _run_stage(
    tmp_path,
    monkeypatch,
    words,
    clips,
    plans,
    *,
    edits: list[dict] | None = None,
    two_layer_share: float = 0.7,
    max_clips: int = 6,
    two_layer_floor_keep: int | None = None,
):
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: _StageSpokenClient(plans, edits=edits))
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
    opts: dict = {"min_length_s": 8.0, "max_clips": max_clips, "two_layer_share": two_layer_share, "info_card": True}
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


def _make_moments(count: int):
    scripts = [
        (
            0.0,
            [
                "Nobody guessed the final box yet and ten thousand dollars is still on the table!",
                "Pick one number right now before the buzzer stops the clock for good.",
                "Every contestant thought box seven was empty until the host opened the lid.",
                "You can still double your prize if you risk everything on the next spin.",
            ],
            0.92,
            "box seven reveal",
            (10, 10, 10, "Live studio finals tonight, a big bonus prize round", "Box seven"),
        ),
        (
            25.0,
            [
                "Why did the champion trade away five thousand dollars for a mystery key?",
                "The audience screamed when the vault door swung open to reveal the car.",
                "Nobody in studio history ever took that gamble on the bonus round.",
                "She drove straight off the stage with every single prize in the bank.",
            ],
            0.80,
            "mystery key trade",
            (8, 8, 8, "Season championship filmed on location last autumn", "Mystery key"),
        ),
        (
            50.0,
            [
                "Three seconds left on the timer and two teams tied at ninety points!",
                "One wrong letter right now hands the trophy straight to the challengers.",
                "He shouted the answer half a beat before the red lights flashed across the board.",
                "That buzzer beater broke the season record by fourteen thousand points.",
            ],
            0.66,
            "buzzer beater tie",
            (6, 6, 6, "One wrong letter hands the trophy to the challengers", "Buzzer beater"),
        ),
        (
            75.0,
            [
                "The rookie spun the wheel backward and landed on the golden wedge!",
                "Every judge stood up to check whether the pointer crossed the silver line.",
                "Wait until you hear the crowd erupt when the scoreboard flips to double.",
                "That single spin knocked the defending winner out of the tournament tonight.",
            ],
            0.52,
            "golden wedge spin",
            (4, 4, 4, "Golden wedge tournament finals recorded on location last spring", "Golden wedge"),
        ),
        (
            100.0,
            [
                "Never bet your whole stack on question nine without checking the category first!",
                "The host read the clue twice because nobody believed the twist at the end.",
                "Two players froze while the underdog buzzed in with the exact year.",
                "One bold wager turned fourth place into the biggest upset of the month.",
            ],
            0.40,
            "question nine upset",
            (2, 2, 2, "Underdog wager match filmed during the summer charity special", "Question nine"),
        ),
    ]
    words: list[dict] = []
    clips: list[dict] = []
    plans: list[dict] = []
    for start, lines, score, summary, plan_args in scripts[:count]:
        w, end = _make_clip_words(start, lines)
        words.extend(w)
        clips.append(_score_clip(start, end + 0.5, score, summary))
        plans.append(_plan(*plan_args))
    return words, clips, plans


def _has_floor_progress_with_count(messages: list[str], count: int) -> bool:
    pattern = re.compile(rf"\b{count}\b")
    return any(
        "floor" in m.lower() and "single" in m.lower() and pattern.search(m)
        for m in messages
    )


def test_stage_control_two_layer_unit_kept_by_share_rule_not_marked(tmp_path, monkeypatch):
    # Storyline edit combines moments 0 and 1 into a two-layer unit; moment 2 is single-layer.
    # At two_layer_share=0.5, share rule keeps both (1/2 >= 0.5) so floor is not used.
    words, clips, plans = _make_moments(3)
    edits = [{
        "relation": "setup_payoff",
        "reason": "Box seven setup connects directly to the mystery key reveal.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    out, messages = _run_stage(tmp_path, monkeypatch, words, clips, plans, edits=edits, two_layer_share=0.5)

    assert len(out["order"]) == 2
    two_layer_units = [uid for uid in out["order"] if len(out["units"][str(uid)].get("layer_types") or []) >= 2]
    single_layer_units = [uid for uid in out["order"] if len(out["units"][str(uid)].get("layer_types") or []) == 1]
    assert len(two_layer_units) == 1
    assert len(single_layer_units) == 1

    # Neither the two-layer unit nor the single-layer unit kept by the share rule is marked.
    for uid in out["order"]:
        assert not out["units"][str(uid)].get("two_layer_floor")
    assert out["rejected"] == {}
    assert not any("floor" in m.lower() for m in messages), f"unexpected floor progress line: {messages}"


def test_stage_three_single_layer_finalists_all_kept_and_marked_under_default_options(tmp_path, monkeypatch):
    words, clips, plans = _make_moments(3)
    out, messages = _run_stage(tmp_path, monkeypatch, words, clips, plans, two_layer_share=0.7)

    assert len(out["order"]) == 3
    assert set(out["order"]) == {0, 1, 2}
    for uid in out["order"]:
        unit = out["units"][str(uid)]
        assert unit.get("two_layer_floor") is True
        assert len(unit.get("layer_types") or []) == 1
    assert out["rejected"] == {}
    assert _has_floor_progress_with_count(messages, 3), f"expected floor progress line with count 3, got: {messages}"


def test_stage_four_single_layer_finalists_keeps_top_three_and_rejects_fourth(tmp_path, monkeypatch):
    words, clips, plans = _make_moments(4)
    out, messages = _run_stage(tmp_path, monkeypatch, words, clips, plans, two_layer_share=0.7)

    assert len(out["order"]) == 3
    assert set(out["order"]) == {0, 1, 2}
    for uid in out["order"]:
        unit = out["units"][str(uid)]
        assert unit.get("two_layer_floor") is True
        assert len(unit.get("layer_types") or []) == 1
    assert "originality_two_layer_share" in _rejection_reasons(out["rejected"], 3)
    assert _has_floor_progress_with_count(messages, 3), f"expected floor progress line with count 3, got: {messages}"


def test_stage_mixed_two_layer_kept_by_share_rule_not_marked_put_back_singles_marked(tmp_path, monkeypatch):
    # Moments 0 and 1 form one two-layer storyline unit; moments 2, 3, 4 are three single-layer finalists.
    # Under default two_layer_floor_keep=3 and two_layer_share=0.7:
    # share rule keeps the two-layer unit; floor puts back the 2 best single-layer units and rejects 1.
    words, clips, plans = _make_moments(5)
    edits = [{
        "relation": "setup_payoff",
        "reason": "Box seven setup connects directly to the mystery key reveal.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    out, messages = _run_stage(tmp_path, monkeypatch, words, clips, plans, edits=edits, two_layer_share=0.7)

    assert len(out["order"]) == 3
    two_layer_ids = [uid for uid in out["order"] if len(out["units"][str(uid)].get("layer_types") or []) >= 2]
    single_layer_ids = [uid for uid in out["order"] if len(out["units"][str(uid)].get("layer_types") or []) == 1]

    assert len(two_layer_ids) == 1
    assert len(single_layer_ids) == 2

    # Two-layer unit kept by the share rule is not marked.
    assert not out["units"][str(two_layer_ids[0])].get("two_layer_floor")

    # Both single-layer units put back by the floor are marked.
    for uid in single_layer_ids:
        assert out["units"][str(uid)].get("two_layer_floor") is True

    # Exactly one dropped single-layer unit rejected with originality_two_layer_share.
    share_rejected = [
        k for k in out["rejected"]
        if "originality_two_layer_share" in _rejection_reasons(out["rejected"], k)
    ]
    assert len(share_rejected) == 1

    # Progress line reports 2 single-layer clips kept by the floor (not 3).
    assert _has_floor_progress_with_count(messages, 2), f"expected floor progress line with count 2, got: {messages}"


def test_stage_floor_keep_zero_drops_all_single_layer_finalists(tmp_path, monkeypatch):
    # With the floor disabled every single-layer finalist is dropped by the share rule, so no clip
    # survives and the stage raises its long-standing "no clip passed" StageError. The message lists
    # originality_two_layer_share for every finalist, and no clip is produced.
    words, clips, plans = _make_moments(3)
    with pytest.raises(queue.StageError, match=r"no clip passed the profile rules") as info:
        _run_stage(
            tmp_path,
            monkeypatch,
            words,
            clips,
            plans,
            two_layer_share=0.7,
            two_layer_floor_keep=0,
        )

    message = str(info.value)
    for uid in (0, 1, 2):
        assert f"clip {uid}: originality_two_layer_share" in message, message
    assert message.count("originality_two_layer_share") == 3, message
    assert "floor" not in message.lower(), message


def test_stage_max_clips_runs_after_floor(tmp_path, monkeypatch):
    words, clips, plans = _make_moments(3)
    out, messages = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        plans,
        two_layer_share=0.7,
        max_clips=2,
        two_layer_floor_keep=3,
    )

    assert len(out["order"]) == 2
    for uid in out["order"]:
        assert out["units"][str(uid)].get("two_layer_floor") is True
    # The third clip was kept by the floor and then trimmed by max_clips, not rejected for two-layer share.
    assert "originality_two_layer_share" not in _rejection_reasons(out["rejected"], 2)
    assert _has_floor_progress_with_count(messages, 3), f"expected floor progress line with count 3, got: {messages}"
