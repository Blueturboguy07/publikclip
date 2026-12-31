"""Spec tests for extending the single-unit wordless gate before rejecting (ROUND-SPEC.md).

Covers:
- Constants in tighten.py: WORDLESS_EXTEND_MAX_S == 12.0, WORDLESS_EXTEND_TRIES == 4.
- Expected #1: Real-footage unit (1014.937..1058.743, 7.94 s wordless stretch after
  "Can you give me 20 seconds?") with next sentence ending at 1063.48 ("I'm in the left
  turn lane.") extends, trims the stretch, keeps the unit, sets wordless_extended_end
  (3 decimals) and omits wordless_cut_end.
- Expected #2: Only sentence within 12.0 s also ends on a question -> rejected with
  question_end and extend_tried == 1 (plus trailing quotes and closing brackets).
- Expected #3: No sentence finishes within 12.0 s -> rejected with extend_tried == 0.
- Expected #4: Extended window still holds a wordless stretch > 3.0 s after
  re-tightening -> rejected with extend_tried counting candidates (both share_cap
  still blocking the original stretch and a new > 3.0 s gap introduced by extension).
- Expected #5: First candidate fails and second passes -> second candidate is used
  (plus first two fail and third passes, and nearest-first order when two pass).
- Expected #6: Rejection for payoff_lost is handled the same way (both extending to
  keep and rejecting with payoff_lost + extend_tried).
- Candidate limit of 4 (WORDLESS_EXTEND_TRIES): 5th passing candidate within 12.0 s is
  never tried; extend_tried is capped at 4.
- 12.0 s window boundary: sentence finishing at cur_end + 12.0 is included; sentence
  finishing at cur_end + 12.05 is excluded (extend_tried == 0).
- Length limit: candidate whose tightened length exceeds the stage's max_length_s is
  rejected (and accepted when max_length_s allows it).
- Next kept unit: extension must not run into the next kept unit's start (with control
  when next unit is absent or starts after the extended end).
- Controls: units shortened today (no payoff or payoff before stretch), units passing
  untouched today (<= 3.0 s gap, laugh-excused gap, tightening off), too-short
  rejections without wordless_cut, and storyline units are unchanged.

Written from ROUND-SPEC.md and existing test helpers only.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.autoclip_profile.text import sentences_of
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.scoring import llm as llm_mod
from tests.test_storyline_edits_record import _clean_moment, _storyline_units
from tests.test_tighten_fourth_pass import _curve_with_arousal
from tests.test_tighten_partial import _make_curve, _pf, _tighten
from tests.test_tighten_stage import (
    BRIEF_TEXT,
    CLEAN_FOLLOW,
    CLEAN_FOURTH,
    CLEAN_HOOK,
    CLEAN_THIRD,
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
from tests.test_wordless_gate_payoff import _PayoffSpokenClient


# ---------------------------------------------------------------------------
# Stage runner and sentence builders
# ---------------------------------------------------------------------------


def _run_stage_full_duration(
    tmp_path: Path,
    monkeypatch,
    words: list[dict],
    clips: list[dict],
    curve: dict,
    *,
    client: _FakeSpokenClient,
    events: list[dict] | None = None,
    autoclip_opts: dict | None = None,
    run_tag: str = "run",
) -> dict:
    """Run AutoclipStage with media duration covering all words and clips plus margin."""
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(
        registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline"))
    )

    media = sub / "game_show.mp4"
    media.write_bytes(b"")

    word_end = float(words[-1]["end"]) if words else 0.0
    clip_end = max(float(c["end"]) for c in clips) if clips else 0.0
    duration = max(word_end, clip_end, 45.0) + 15.0

    curves_path = sub / "curves.json"
    curves_path.write_text(json.dumps(_curve_with_arousal(curve)))

    opts = {
        "min_length_s": 15.0,
        "max_length_s": 70.0,
        "length_bucket": "25-45",
        "max_clips": 4,
        "two_layer_share": 0.0,
        "brief_text": BRIEF_TEXT,
            "paid_campaign": False,  # HS2: non-empty brief_text implies paid_campaign unless False.
        **(autoclip_opts or {}),
    }
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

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
        "diarize": {
            "segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}],
        },
        "events": {"timeline": list(events or []), "curves_path": str(curves_path)},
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


def _span_sentence(text: str, start: float, end: float, *, seg: int = 0) -> list[dict]:
    """Place words of a single sentence evenly across [start, end] with realistic timings."""
    tokens = text.split()
    assert tokens and end > start
    if len(tokens) == 1:
        return [{"word": tokens[0], "start": round(start, 4), "end": round(end, 4), "_seg": seg}]
    gap = 0.05
    word_dur = (end - start - gap * (len(tokens) - 1)) / len(tokens)
    assert 0.08 <= word_dur <= 0.70, (
        f"unrealistic word_dur={word_dur:.3f}s for {len(tokens)} words in {end - start:.3f}s"
    )
    words: list[dict] = []
    t = start
    for i, tok in enumerate(tokens):
        ws = round(start if i == 0 else t, 4)
        we = round(end if i == len(tokens) - 1 else t + word_dur, 4)
        words.append({"word": tok, "start": ws, "end": we, "_seg": seg})
        t += word_dur + gap
    assert words[0]["start"] == pytest.approx(start, abs=1e-4)
    assert words[-1]["end"] == pytest.approx(end, abs=1e-4)
    return words


# ---------------------------------------------------------------------------
# Fixtures grounded in the spec's real-footage numbers
# ---------------------------------------------------------------------------


def _real_footage_base_words(
    *,
    last_before_gap: str = "seconds?",
    pause1_dur: float = 10.0,
) -> tuple[list[dict], dict, dict[str, int]]:
    """Build the spec's real-footage unit planned as 1014.937 to 1058.743:
    - 1014.937..1022.000: clean continuous opening speech (7.063 s, past 5 s hook window)
    - 1022.000..1022.000+pause1_dur: loud pause #1 (default 10.0 s -> trimmed to 1.0 s, -9.0 s)
    - 1032.000..1041.550: continuous speech ending with penultimate sentence at 1041.55
    - 1041.650..1044.000: "Can you give me 20 <last_before_gap>" (ends at 1044.00)
    - 1044.000..1051.940: 7.94 s loud wordless stretch (wants 6.94 s cut)
    - 1051.940..1058.393: continuous post-gap speech (ends with a finished sentence at 1058.393)
    - Planned clip window: [1014.937, 1058.743] (43.806 s; 1058.393 + 0.35 pad = 1058.743).

    Share cap arithmetic (MAX_REMOVED_SHARE = 0.35):
    - Original window 43.806 s: cap = 15.3321 s. Wanted = 9.0 + 6.94 = 15.94 s > 15.3321 s,
      so share_cap keeps 1044.00..1051.94 (7.94 s) whole and trims pause #1 (-9.0 s).
      Tightened duration = 34.806 s (inside 25-45 bucket).
    - Shortened window [1014.937, 1044.12] (29.183 s): cap = 10.214 s >= 9.0 s, so pause #1
      stays trimmed (-9.0 s), tightened duration = 20.183 s >= 15.0 s min_length_s, longest
      wordless = 1.0 s <= 3.0 s. Only question_end or payoff_lost blocks shortening.
    - Extended window to 1063.48 + pad (~1063.83, 48.893 s): cap = 17.113 s >= 15.94 s,
      so BOTH pauses trim to 1.0 s (longest wordless = 1.0 s <= 3.0 s, tightened ~32.95 s).
    """
    p1_end = round(1022.0 + pause1_dur, 4)
    w_open = _fill_continuous_speech(1014.937, 1022.0)
    w_mid1 = _fill_continuous_speech(p1_end, 1040.50, use_hook_first=False)
    w_pen = _span_sentence("This is unbelievable.", 1040.60, 1041.55)
    w_pre, pre_end = make_sentence(
        f"Can you give me 20 {last_before_gap}",
        1041.65,
        word_dur=0.35,
        word_gap=0.05,
    )
    assert pre_end == pytest.approx(1044.00, abs=1e-4)

    w_post1 = _span_sentence("Guys, wait right here for a second.", 1051.94, 1054.50)
    w_post2 = _span_sentence(
        "We finally got the green light on box seven right now.",
        1054.70,
        1058.393,
    )
    words = w_open + w_mid1 + w_pen + w_pre + w_post1 + w_post2
    clip = _score_clip(1014.937, 1058.743, score=0.85)

    sents = sentences_of(words)
    sent_indices = {
        "penultimate": len(sents) - 4,
        "pre_gap": len(sents) - 3,
        "post_gap": len(sents) - 2,
        "in_clip_end": len(sents) - 1,
    }
    assert sents[sent_indices["penultimate"]].end == pytest.approx(1041.55, abs=1e-4)
    assert sents[sent_indices["pre_gap"]].end == pytest.approx(1044.00, abs=1e-4)
    assert sents[sent_indices["post_gap"]].end == pytest.approx(1054.50, abs=1e-4)
    assert sents[sent_indices["in_clip_end"]].end == pytest.approx(1058.393, abs=1e-4)

    return words, clip, sent_indices


def _build_real_footage_fixture(
    extra_sentences: list[tuple[str, float, float]],
    *,
    last_before_gap: str = "seconds?",
    pause1_dur: float = 10.0,
) -> tuple[list[dict], dict, dict, dict[str, int]]:
    """Combine the real-footage base unit with post-unit transcript sentences."""
    base_words, clip, sent_indices = _real_footage_base_words(
        last_before_gap=last_before_gap,
        pause1_dur=pause1_dur,
    )
    extra_words: list[dict] = []
    for text, s_start, s_end in extra_sentences:
        extra_words.extend(_span_sentence(text, s_start, s_end))
    words = base_words + extra_words
    last_t = max(float(words[-1]["end"]), float(clip["end"]))
    curve = _make_curve(last_t + 25.0, grid_sec=0.1, default_rms=AMP_MINUS_25)

    # Precondition: on original window [1014.937, 1058.743], 1044.0..1051.94 is kept by share_cap.
    t = _tighten()
    pre_plan = t.plan_cuts(
        t.find_pauses(words, 1014.937, 1058.743),
        1014.937,
        1058.743,
        curve=curve,
    )
    assert [_pf(p, "why") for p in pre_plan.pauses] == ["wordless_trimmed", "share_cap"]
    assert pre_plan.pauses[1].start == pytest.approx(1044.0)
    assert pre_plan.pauses[1].end == pytest.approx(1051.94)

    # Precondition: shortened window [1014.937, 1044.12] trims pause #1 cleanly and meets 15 s.
    short_end = round(1044.0 + t.WORD_PAD_S, 4)
    short_plan = t.plan_cuts(
        t.find_pauses(words, 1014.937, short_end),
        1014.937,
        short_end,
        curve=curve,
    )
    assert [_pf(p, "why") for p in short_plan.pauses] == ["wordless_trimmed"]
    assert short_plan.duration >= 15.0

    return words, curve, clip, sent_indices


def _build_still_wordless_fixture(
    extra_sentences: list[tuple[str, float, float]],
    *,
    last_before_gap: str = "seconds?",
) -> tuple[list[dict], dict, dict, dict[str, int]]:
    """Unit where share_cap still cannot trim the 7.94 s stretch even across a full +8.0 s extension.

    - 1014.937..1044.000: continuous speech ending with "Can you give me 20 <last_before_gap>"
      (0 pauses before 1044.0 -> shortening to 1044.12 is 29.183 s, blocked only by
      question_end or payoff_lost).
    - 1044.000..1051.940: 7.94 s loud stretch (wants 6.94 s cut).
    - 1051.940..1053.500: mid speech.
    - 1053.500..1071.000: 17.5 s loud pause (wants 16.5 s cut).
    - 1071.000..1072.650: closing speech (+0.35 pad -> clip end 1073.000, raw 58.063 s).

    Total wanted cuts = 16.5 + 6.94 = 23.44 s -> needs raw >= 66.97 s to trim both.
    Original window (58.063 s, cap 20.322 s) trims the 17.5 s pause (-16.5 s, tightened
    41.563 s inside 25-45) and keeps the 7.94 s stretch whole. Even after extending +8.0 s
    plus padding (raw <= 66.7 s, cap <= 23.35 s < 23.44 s), share_cap still keeps 7.94 s.
    """
    w_open = _fill_continuous_speech(1014.937, 1040.50)
    w_pen = _span_sentence("This is unbelievable.", 1040.60, 1041.55)
    w_pre, pre_end = make_sentence(
        f"Can you give me 20 {last_before_gap}",
        1041.65,
        word_dur=0.35,
        word_gap=0.05,
    )
    assert pre_end == pytest.approx(1044.00, abs=1e-4)

    w_mid = _span_sentence("Guys, wait right here.", 1051.94, 1053.50)
    # 17.5 s loud pause: 1053.50..1071.00 (wants 16.5 s cut)
    w_close = _span_sentence("We reached the final lane.", 1071.00, 1072.65)

    base_words = w_open + w_pen + w_pre + w_mid + w_close
    extra_words: list[dict] = []
    for text, s_start, s_end in extra_sentences:
        extra_words.extend(_span_sentence(text, s_start, s_end))
    words = base_words + extra_words
    clip_end = 1073.00
    clip = _score_clip(1014.937, clip_end, score=0.85)

    last_t = max(float(words[-1]["end"]), clip_end)
    curve = _make_curve(last_t + 25.0, grid_sec=0.1, default_rms=AMP_MINUS_25)

    t = _tighten()
    pre_plan = t.plan_cuts(
        t.find_pauses(words, 1014.937, clip_end),
        1014.937,
        clip_end,
        curve=curve,
    )
    assert [_pf(p, "why") for p in pre_plan.pauses] == ["share_cap", "wordless_trimmed"]
    assert pre_plan.pauses[0].start == pytest.approx(1044.0)
    assert pre_plan.pauses[0].end == pytest.approx(1051.94)

    sents = sentences_of(base_words)
    sent_indices = {
        "pre_gap": len(sents) - 3,
        "in_clip_end": len(sents) - 1,
    }
    return words, curve, clip, sent_indices


def _build_length_limit_fixture() -> tuple[list[dict], dict, dict]:
    """Unit whose original tightened length is 32.0 s (<= 36.0 s) but whose extended
    tightened length is 36.95 s (> 36.0 s, <= 40.0 s):
    - 100.00..122.00: continuous speech ending with "Can you give me 20 seconds?" at 122.00
    - 122.00..125.60: 3.6 s loud stretch (> 3.0 s, wants 2.6 s cut)
    - 125.60..128.00: mid speech
    - 128.00..143.00: 15.0 s loud pause (wants 14.0 s cut)
    - 143.00..145.65: closing speech (+0.35 pad -> clip end 146.00; raw 46.0 s, cap 16.10 s)
    - 146.05..153.20: candidate sentence (+7.20 s <= 8.0 s; padded end 153.55 -> raw 53.55 s,
      cap 18.7425 s >= 16.60 s -> both pauses trim, tightened duration = 53.55 - 16.60 = 36.95 s).
    """
    w_open = _fill_continuous_speech(100.0, 119.50)
    w_pre, pre_end = make_sentence(
        "Can you give me 20 seconds?",
        119.65,
        word_dur=0.35,
        word_gap=0.05,
    )
    assert pre_end == pytest.approx(122.00, abs=1e-4)

    w_mid = _span_sentence("Hold tight right here for a beat.", 125.60, 128.00)
    w_close = _span_sentence("We finally cleared the corner light.", 143.00, 145.65)
    w_cand = _span_sentence(
        "Everyone in the car started cheering because I am in the left turn lane right now today.",
        146.05,
        153.20,
    )

    words = w_open + w_pre + w_mid + w_close + w_cand
    clip = _score_clip(100.0, 146.00, score=0.85)
    curve = _make_curve(180.0, grid_sec=0.1, default_rms=AMP_MINUS_25)

    t = _tighten()
    pre_plan = t.plan_cuts(t.find_pauses(words, 100.0, 146.00), 100.0, 146.00, curve=curve)
    assert [_pf(p, "why") for p in pre_plan.pauses] == ["share_cap", "wordless_trimmed"]
    assert pre_plan.duration == pytest.approx(32.0, abs=0.05)

    ext_plan = t.plan_cuts(t.find_pauses(words, 100.0, 153.55), 100.0, 153.55, curve=curve)
    assert [_pf(p, "why") for p in ext_plan.pauses] == ["wordless_trimmed", "wordless_trimmed"]
    assert ext_plan.duration == pytest.approx(36.95, abs=0.05)
    return words, curve, clip


def _run_with_clean_clip0(
    tmp_path: Path,
    monkeypatch,
    words_c1: list[dict],
    curve: dict,
    clip_c1: dict,
    *,
    payoff_c1: int = -1,
    extra_clips: list[dict] | None = None,
    payoff_overrides: dict[int, int] | None = None,
    events: list[dict] | None = None,
    autoclip_opts: dict | None = None,
    run_tag: str = "run",
) -> dict:
    """Run AutoclipStage with clean passing clip 0 and target clip 1."""
    clean_w, clean_end = _clean_four_sentences(2.0)
    clips = [_score_clip(2.0, round(clean_end + 0.35, 4), score=0.95), clip_c1]
    if extra_clips:
        clips.extend(extra_clips)

    payoffs = {0: -1, 1: payoff_c1}
    if extra_clips:
        for i in range(len(extra_clips)):
            payoffs[2 + i] = -1
    if payoff_overrides:
        payoffs.update(payoff_overrides)

    return _run_stage_full_duration(
        tmp_path,
        monkeypatch,
        clean_w + words_c1,
        clips,
        curve,
        client=_PayoffSpokenClient(payoffs),
        events=events,
        autoclip_opts=autoclip_opts,
        run_tag=run_tag,
    )


def _assert_extended_unit(
    out: dict,
    words: list[dict],
    expected_sent_end: float,
    *,
    unit_key: str = "1",
    expected_start: float = 1014.937,
) -> dict:
    t = _tighten()
    assert unit_key not in out["rejected"], (
        f"expected unit {unit_key} kept via extension, got rejected={out['rejected'].get(unit_key)}"
    )
    assert unit_key in out["units"]
    assert int(unit_key) in out["order"]
    unit = out["units"][unit_key]

    assert "wordless_extended_end" in unit
    assert "wordless_cut_end" not in unit
    ext_end = unit["wordless_extended_end"]
    assert isinstance(ext_end, float)
    assert ext_end == round(ext_end, 3)

    # New end is the sentence's last word end plus stage end padding (observed 0.25..0.35 s,
    # up to ~0.60 s in the spec's real-footage note).
    assert expected_sent_end + 0.05 <= ext_end <= expected_sent_end + 0.65, (
        f"wordless_extended_end={ext_end:.3f} not near sentence end {expected_sent_end:.3f} + pad"
    )
    assert unit["end"] == pytest.approx(ext_end, abs=0.002)
    assert unit["start"] == pytest.approx(expected_start, abs=0.05)
    assert unit["segments"][0]["end"] == pytest.approx(unit["end"], abs=0.02)
    assert unit["keep_ranges"][-1][1] == pytest.approx(unit["end"], abs=0.02)
    assert unit["tightening"]["keep_ranges"][-1][1] == pytest.approx(unit["end"], abs=0.02)
    assert unit["duration"] == pytest.approx(unit["tightening"]["duration"], abs=0.02)
    assert unit["length"]["duration"] == pytest.approx(unit["duration"], abs=0.02)

    final_plan = t.plan_from_keep_ranges(unit["keep_ranges"])
    kept_words = [
        w for w in words if w["start"] >= unit["start"] - 0.05 and w["end"] <= unit["end"] + 0.05
    ]
    final_len, _ = t.longest_wordless(kept_words, final_plan)
    assert final_len <= t.MID_WORDLESS_MAX_S
    return unit


def _assert_rejected_after_extend(
    out: dict,
    *,
    expected_cut: str,
    expected_tried: int,
    expected_wordless_s: float = 7.94,
    unit_key: str = "1",
) -> dict:
    assert unit_key in out["rejected"], (
        f"expected unit {unit_key} rejected, got units={list(out['units'])}"
    )
    assert unit_key not in out["units"]
    assert int(unit_key) not in out["order"]
    rec = out["rejected"][unit_key]
    assert "wordless_mid" in rec["reasons"]
    assert "wordless_s" in rec
    val = rec["wordless_s"]
    assert isinstance(val, float)
    assert val == round(val, 3)
    assert val == pytest.approx(expected_wordless_s, abs=0.05)
    assert rec.get("wordless_cut") == expected_cut
    assert "extend_tried" in rec
    assert isinstance(rec["extend_tried"], int)
    assert rec["extend_tried"] == expected_tried
    assert "wordless_extended_end" not in rec
    return rec


# ---------------------------------------------------------------------------
# Constants in tighten.py
# ---------------------------------------------------------------------------


def test_constants_wordless_extend_in_tighten():
    t = _tighten()
    assert t.WORDLESS_EXTEND_MAX_S == 12.0
    assert t.WORDLESS_EXTEND_TRIES == 4
    assert t.MID_WORDLESS_MAX_S == 3.0


# ---------------------------------------------------------------------------
# Expected #1: real-footage unit extends to 1063.48 + padding and passes
# ---------------------------------------------------------------------------


def test_expected1_real_footage_extends_to_1063_48_and_keeps_unit(tmp_path, monkeypatch):
    words, curve, clip, _idx = _build_real_footage_fixture(
        [
            ("Stay right on the line because I'm in the left turn lane.", 1058.793, 1063.48),
        ],
        last_before_gap="seconds?",
    )

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="exp1_extend_1063_48",
    )
    unit = _assert_extended_unit(out, words, 1063.48)

    # Both the 10.0 s pause and the 7.94 s stretch were trimmed to 1.0 s (-9.0 - 6.94 = -15.94 s).
    assert unit["tightening"]["cuts_n"] == 2
    assert unit["tightening"]["removed_s"] == pytest.approx(15.94, abs=0.1)
    assert unit["duration"] == pytest.approx((unit["end"] - unit["start"]) - 15.94, abs=0.15)
    for word_list in (unit.get("words"), unit["segments"][0].get("words")):
        if not word_list:
            continue
        assert any("lane" in str(w.get("word", "")).lower() for w in word_list)


# ---------------------------------------------------------------------------
# Expected #2: only candidate within 8 s ends on a question -> rejected, extend_tried == 1
# ---------------------------------------------------------------------------


def test_expected2_only_candidate_within_8s_is_question_rejected(tmp_path, monkeypatch):
    words, curve, clip, _idx = _build_real_footage_fixture(
        [
            ("Wait a second, am I in the left turn lane?", 1058.793, 1063.48),
        ],
        last_before_gap="seconds?",
    )

    # Precondition: the extended window WOULD trim both stretches cleanly; only '?' rejects it.
    t = _tighten()
    ext_plan = t.plan_cuts(
        t.find_pauses(words, 1014.937, 1063.83),
        1014.937,
        1063.83,
        curve=curve,
    )
    assert [_pf(p, "why") for p in ext_plan.pauses] == ["wordless_trimmed", "wordless_trimmed"]

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="exp2_only_cand_question",
    )
    _assert_rejected_after_extend(out, expected_cut="question_end", expected_tried=1)


@pytest.mark.parametrize(
    "last_word",
    [
        'lane?"',
        "lane?'",
        "lane?\u201d",
        "lane?\u2019",
        "lane?)",
        "lane?]",
        'lane?)"',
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
def test_extended_end_question_mark_with_trailing_quote_or_bracket_rejected(
    tmp_path, monkeypatch, last_word
):
    words, curve, clip, _idx = _build_real_footage_fixture(
        [
            (f"Wait a second, am I in the left turn {last_word}", 1058.793, 1063.48),
        ],
        last_before_gap="seconds?",
    )

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag=f"ext_q_trail_{abs(hash(last_word)) % 100000}",
    )
    _assert_rejected_after_extend(out, expected_cut="question_end", expected_tried=1)


@pytest.mark.parametrize(
    "last_word",
    ['lane."', "lane.)", 'lane!"]'],
    ids=["period_dquote", "period_paren", "bang_dquote_bracket"],
)
def test_extended_end_non_question_quote_or_bracket_accepted(tmp_path, monkeypatch, last_word):
    words, curve, clip, _idx = _build_real_footage_fixture(
        [
            (f"Stay right on the line because I am in the left turn {last_word}", 1058.793, 1063.48),
        ],
        last_before_gap="seconds?",
    )

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag=f"ext_non_q_{abs(hash(last_word)) % 100000}",
    )
    _assert_extended_unit(out, words, 1063.48)


# ---------------------------------------------------------------------------
# Expected #3: no sentence finishes within 8 s -> rejected, extend_tried == 0
# ---------------------------------------------------------------------------


def test_expected3_no_sentence_after_unit_rejected_extend_tried_0(tmp_path, monkeypatch):
    words, curve, clip, _idx = _build_real_footage_fixture([], last_before_gap="seconds?")

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="exp3_no_sentence_after",
    )
    _assert_rejected_after_extend(out, expected_cut="question_end", expected_tried=0)


def test_expected3_only_sentence_after_12s_window_rejected_extend_tried_0(tmp_path, monkeypatch):
    # Next sentence finishes at 1071.50 (+12.757 s > 12.0 s after 1058.743).
    words, curve, clip, _idx = _build_real_footage_fixture(
        [
            (
                "Everyone in the car kept watching the traffic light near the main intersection "
                "until we finally rolled forward and reached the open left turn lane right now.",
                1058.793,
                1071.50,
            ),
        ],
        last_before_gap="seconds?",
    )

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="exp3_only_after_12s",
    )
    _assert_rejected_after_extend(out, expected_cut="question_end", expected_tried=0)


# ---------------------------------------------------------------------------
# 12.0 s window boundary (exact 12.0 s included vs 12.05 s excluded)
# ---------------------------------------------------------------------------


def test_12s_window_boundary_exact_12s_included_and_12_05s_excluded(tmp_path, monkeypatch):
    cur_end = 1058.743
    exact_12s_end = round(cur_end + 12.0, 3)  # 1070.743
    over_12s_end = round(cur_end + 12.05, 3)  # 1070.793

    long_sentence = (
        "Hold steady on the phone because we just passed the corner market "
        "near the main intersection and pulled straight into the open left turn lane right now today."
    )

    # A) Exact +12.0 s boundary (1070.743) -> included and passes!
    words_in, curve_in, clip_in, _ = _build_real_footage_fixture(
        [(long_sentence, 1058.793, exact_12s_end)],
        last_before_gap="seconds?",
    )
    sents_after_in = [s for s in sentences_of(words_in) if s.end > cur_end]
    assert len(sents_after_in) == 1
    assert sents_after_in[0].end == pytest.approx(exact_12s_end, abs=1e-4)

    out_in = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words_in,
        curve_in,
        clip_in,
        payoff_c1=-1,
        run_tag="boundary_exact_12s",
    )
    _assert_extended_unit(out_in, words_in, exact_12s_end)

    # B) Just past +12.0 s (1070.793, +12.05 s) -> excluded, rejected with extend_tried == 0!
    words_out, curve_out, clip_out, _ = _build_real_footage_fixture(
        [(long_sentence, 1058.793, over_12s_end)],
        last_before_gap="seconds?",
    )
    sents_after_out = [s for s in sentences_of(words_out) if s.end > cur_end]
    assert len(sents_after_out) == 1
    assert sents_after_out[0].end == pytest.approx(over_12s_end, abs=1e-4)

    out_over = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words_out,
        curve_out,
        clip_out,
        payoff_c1=-1,
        run_tag="boundary_over_12s",
    )
    _assert_rejected_after_extend(out_over, expected_cut="question_end", expected_tried=0)


# ---------------------------------------------------------------------------
# Expected #4: extended window still has wordless stretch > 3 s after tightening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n_cands", [1, 2, 3], ids=["1_cand", "2_cands", "3_cands"])
def test_expected4_extended_still_wordless_over_3s_rejected_and_counts_tried(
    tmp_path, monkeypatch, n_cands
):
    candidate_pool = [
        ("Hold on right here.", 1073.10, 1074.60),
        ("We are rolling forward now.", 1075.00, 1076.80),
        ("I am in the left turn lane.", 1077.20, 1079.50),
    ]
    chosen = candidate_pool[:n_cands]
    words, curve, clip, _ = _build_still_wordless_fixture(chosen, last_before_gap="seconds?")

    # Precondition: even at the farthest candidate, share_cap still keeps 1044.0..1051.94 whole.
    t = _tighten()
    far_end = round(chosen[-1][2] + 0.35, 4)
    far_plan = t.plan_cuts(
        t.find_pauses(words, 1014.937, far_end),
        1014.937,
        far_end,
        curve=curve,
    )
    far_len, _ = t.longest_wordless(
        [w for w in words if w["end"] <= far_end + 0.05],
        far_plan,
    )
    assert far_len > t.MID_WORDLESS_MAX_S

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag=f"exp4_still_wordless_{n_cands}",
    )
    _assert_rejected_after_extend(out, expected_cut="question_end", expected_tried=n_cands)


def test_expected4_extension_introducing_new_long_wordless_gap_rejected(tmp_path, monkeypatch):
    # A 4.5 s loud wordless gap sits between 1058.393 and the candidate sentence 1062.893..1065.50.
    # Original pauses want 9.0 + 6.94 = 15.94 s; the new 4.5 s gap wants 3.5 s (total 19.44 s).
    # Extended raw length is ~50.9 s -> share_cap = 17.82 s < 19.44 s, so share_cap keeps the
    # new 4.5 s gap (> 3.0 s) whole!
    words, curve, clip, _ = _build_real_footage_fixture(
        [
            ("I am in the left turn lane.", 1062.893, 1065.50),
        ],
        last_before_gap="seconds?",
    )

    t = _tighten()
    ext_plan = t.plan_cuts(
        t.find_pauses(words, 1014.937, 1065.85),
        1014.937,
        1065.85,
        curve=curve,
    )
    ext_len, _ = t.longest_wordless(words, ext_plan)
    assert ext_len == pytest.approx(4.5, abs=0.05)
    assert ext_len > t.MID_WORDLESS_MAX_S

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="exp4_new_gap_in_extension",
    )
    _assert_rejected_after_extend(out, expected_cut="question_end", expected_tried=1)


# ---------------------------------------------------------------------------
# Expected #5: candidate order, first fails and second (or third) passes, limit of 3
# ---------------------------------------------------------------------------


def test_expected5_first_fails_question_second_passes_uses_second(tmp_path, monkeypatch):
    # Candidate 1 (1061.80) is long enough to trim both stretches, but ends on '?'.
    # Candidate 2 (1063.48) is a statement and passes.
    words, curve, clip, _ = _build_real_footage_fixture(
        [
            ("Hold on, are we in the right lane?", 1058.793, 1061.80),
            ("I'm in the left turn lane.", 1062.20, 1063.48),
        ],
        last_before_gap="seconds?",
    )

    t = _tighten()
    c1_plan = t.plan_cuts(
        t.find_pauses(words, 1014.937, 1062.15),
        1014.937,
        1062.15,
        curve=curve,
    )
    assert [_pf(p, "why") for p in c1_plan.pauses] == ["wordless_trimmed", "wordless_trimmed"]

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="exp5_c1_q_c2_pass",
    )
    _assert_extended_unit(out, words, 1063.48)


def test_expected5_first_fails_wordless_second_passes_uses_second(tmp_path, monkeypatch):
    # Candidate 1 (1059.60) is a statement, but window [1014.937, 1059.60 + pad] (cap <= 15.86)
    # STILL cannot trim 15.94 s of pauses. Candidate 2 (1063.48) trims both and passes.
    words, curve, clip, _ = _build_real_footage_fixture(
        [
            ("Wait a second.", 1058.793, 1059.60),
            ("Keep rolling because I'm in the left turn lane.", 1060.00, 1063.48),
        ],
        last_before_gap="seconds?",
    )

    t = _tighten()
    c1_plan = t.plan_cuts(
        t.find_pauses(words, 1014.937, 1059.95),
        1014.937,
        1059.95,
        curve=curve,
    )
    assert [_pf(p, "why") for p in c1_plan.pauses] == ["wordless_trimmed", "share_cap"]

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="exp5_c1_wordless_c2_pass",
    )
    _assert_extended_unit(out, words, 1063.48)


def test_candidate_order_nearest_first_takes_first_passing(tmp_path, monkeypatch):
    # Both Candidate 1 (1061.80) and Candidate 2 (1063.48) are statements and pass all checks.
    # Nearest-first order must take Candidate 1, not Candidate 2.
    words, curve, clip, _ = _build_real_footage_fixture(
        [
            ("Hold on, we just cleared the intersection.", 1058.793, 1061.80),
            ("I'm in the left turn lane.", 1062.20, 1063.48),
        ],
        last_before_gap="seconds?",
    )

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="order_nearest_first",
    )
    unit = _assert_extended_unit(out, words, 1061.80)
    assert unit["end"] < 1063.0


def test_first_two_candidates_fail_third_passes(tmp_path, monkeypatch):
    # Candidate 1 fails wordless (>3 s), Candidate 2 fails question ('?'), Candidate 3 passes.
    words, curve, clip, _ = _build_real_footage_fixture(
        [
            ("Wait one beat.", 1058.793, 1059.60),
            ("Are we turning left right now?", 1060.00, 1061.80),
            ("I'm in the left turn lane.", 1062.20, 1063.48),
        ],
        last_before_gap="seconds?",
    )

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="c1_c2_fail_c3_pass",
    )
    _assert_extended_unit(out, words, 1063.48)


def test_candidate_limit_of_4_ignores_fifth_passing_candidate(tmp_path, monkeypatch):
    # Five sentences all finish within 12.0 s after 1058.743:
    # - #1 (1060.20): question -> fails
    # - #2 (1061.60): question -> fails
    # - #3 (1063.00): question -> fails
    # - #4 (1064.40): question -> fails
    # - #5 (1066.20): statement (+7.457 s <= 12.0 s) -> WOULD pass, but exceeds limit of 4!
    words, curve, clip, _ = _build_real_footage_fixture(
        [
            ("Did you see that sign?", 1058.793, 1060.20),
            ("Should we turn left here?", 1060.60, 1061.60),
            ("Is the light still green?", 1062.00, 1063.00),
            ("Can we clear the corner?", 1063.40, 1064.40),
            ("I'm in the left turn lane.", 1064.80, 1066.20),
        ],
        last_before_gap="seconds?",
    )

    # Precondition: candidate #5 is within 12.0 s and would trim both stretches if tried.
    t = _tighten()
    c5_plan = t.plan_cuts(
        t.find_pauses(words, 1014.937, 1066.55),
        1014.937,
        1066.55,
        curve=curve,
    )
    assert [_pf(p, "why") for p in c5_plan.pauses] == ["wordless_trimmed", "wordless_trimmed"]

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="limit_4_fifth_ignored",
    )
    _assert_rejected_after_extend(out, expected_cut="question_end", expected_tried=4)


def test_candidate_limit_of_4_caps_extend_tried_with_five_failing_sentences(tmp_path, monkeypatch):
    words, curve, clip, _ = _build_real_footage_fixture(
        [
            ("Did you see that?", 1058.793, 1059.90),
            ("Are we turning left?", 1060.30, 1061.30),
            ("Is that light green?", 1061.70, 1062.70),
            ("Can we make it?", 1063.10, 1064.10),
            ("Are we clear now?", 1064.50, 1065.50),
        ],
        last_before_gap="seconds?",
    )

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="limit_4_five_failing",
    )
    _assert_rejected_after_extend(out, expected_cut="question_end", expected_tried=4)


# ---------------------------------------------------------------------------
# Expected #6: payoff_lost rejection handled the same way
# ---------------------------------------------------------------------------


def test_expected6_payoff_lost_extends_to_1063_48_and_keeps_unit(tmp_path, monkeypatch):
    # Pre-gap ends on statement "seconds.", payoff_sentence is after the 7.94 s stretch
    # (in_clip_end at 1058.393), so shortening would fail with payoff_lost.
    words, curve, clip, idx = _build_real_footage_fixture(
        [
            ("Stay right on the line because I'm in the left turn lane.", 1058.793, 1063.48),
        ],
        last_before_gap="seconds.",
    )

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=idx["in_clip_end"],
        run_tag="exp6_payoff_lost_extends",
    )
    unit = _assert_extended_unit(out, words, 1063.48)
    assert unit["plan"]["payoff_sentence"] == idx["in_clip_end"]
    assert unit["end"] >= unit["payoff_end"]


def test_expected6_payoff_lost_rejected_when_candidates_fail(tmp_path, monkeypatch):
    # A) Single question candidate within 8 s -> rejected, payoff_lost, extend_tried == 1.
    words_q, curve_q, clip_q, idx_q = _build_real_footage_fixture(
        [
            ("Wait a second, am I in the left turn lane?", 1058.793, 1063.48),
        ],
        last_before_gap="seconds.",
    )
    out_q = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words_q,
        curve_q,
        clip_q,
        payoff_c1=idx_q["in_clip_end"],
        run_tag="exp6_payoff_lost_q_fail",
    )
    _assert_rejected_after_extend(out_q, expected_cut="payoff_lost", expected_tried=1)

    # B) No candidate within 8 s -> rejected, payoff_lost, extend_tried == 0.
    words_0, curve_0, clip_0, idx_0 = _build_real_footage_fixture(
        [],
        last_before_gap="seconds.",
    )
    out_0 = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words_0,
        curve_0,
        clip_0,
        payoff_c1=idx_0["in_clip_end"],
        run_tag="exp6_payoff_lost_no_cand",
    )
    _assert_rejected_after_extend(out_0, expected_cut="payoff_lost", expected_tried=0)


def test_expected6_payoff_lost_first_fails_second_passes(tmp_path, monkeypatch):
    words, curve, clip, idx = _build_real_footage_fixture(
        [
            ("Hold on, are we in the right lane?", 1058.793, 1061.80),
            ("I'm in the left turn lane.", 1062.20, 1063.48),
        ],
        last_before_gap="seconds.",
    )

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=idx["in_clip_end"],
        run_tag="exp6_payoff_lost_second_passes",
    )
    _assert_extended_unit(out, words, 1063.48)


def test_both_question_end_and_payoff_lost_extends_or_preserves_question_end(tmp_path, monkeypatch):
    # Both rules fail on shortening: question_end wins. Extension rescues when a valid sentence
    # follows, and keeps wordless_cut="question_end" + extend_tried when candidates fail.
    words_ok, curve_ok, clip_ok, idx_ok = _build_real_footage_fixture(
        [
            ("Stay right on the line because I'm in the left turn lane.", 1058.793, 1063.48),
        ],
        last_before_gap="seconds?",
    )
    out_ok = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words_ok,
        curve_ok,
        clip_ok,
        payoff_c1=idx_ok["in_clip_end"],
        run_tag="both_rules_extends",
    )
    _assert_extended_unit(out_ok, words_ok, 1063.48)

    words_fail, curve_fail, clip_fail, idx_fail = _build_real_footage_fixture(
        [
            ("Wait a second, am I in the left turn lane?", 1058.793, 1063.48),
        ],
        last_before_gap="seconds?",
    )
    out_fail = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words_fail,
        curve_fail,
        clip_fail,
        payoff_c1=idx_fail["in_clip_end"],
        run_tag="both_rules_fails_q",
    )
    _assert_rejected_after_extend(out_fail, expected_cut="question_end", expected_tried=1)


# ---------------------------------------------------------------------------
# Rule 2: length limit on the extended unit
# ---------------------------------------------------------------------------


def test_length_limit_rejects_overlong_extension_and_allows_within_limit(tmp_path, monkeypatch):
    words, curve, clip = _build_length_limit_fixture()

    # A) max_length_s=36.0: original tightened 32.0 s <= 36.0 s, extended tightened > 36.0 s
    #    -> candidate rejected by length limit; unit rejected with extend_tried == 1.
    out_cap = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        autoclip_opts={
            "tighten": True,
            "min_length_s": 15.0,
            "max_length_s": 36.0,
            "length_bucket": "25-45",
        },
        run_tag="len_limit_reject_36",
    )
    _assert_rejected_after_extend(
        out_cap,
        expected_cut="question_end",
        expected_tried=1,
        expected_wordless_s=3.6,
    )

    # B) Control with max_length_s=40.0 (same fixture): extended tightened <= 40.0 s -> kept!
    out_ok = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        autoclip_opts={
            "tighten": True,
            "min_length_s": 15.0,
            "max_length_s": 40.0,
            "length_bucket": "25-45",
        },
        run_tag="len_limit_allow_40",
    )
    unit = _assert_extended_unit(out_ok, words, 153.20, expected_start=100.0)
    assert unit["duration"] == pytest.approx((unit["end"] - unit["start"]) - 16.60, abs=0.15)
    assert 36.0 < unit["duration"] <= 40.0


# ---------------------------------------------------------------------------
# Rule 2: does not run into the next kept unit's start
# ---------------------------------------------------------------------------


def test_does_not_run_into_next_kept_unit_start(tmp_path, monkeypatch):
    # Next kept unit (clip 2) starts at 1058.95 with a clean hook ending at 1063.48.
    # Both c2_s0 (+4.737 s) and c2_s1 (+9.457 s) finish within (1058.743, 1070.743]; c2_s2 finishes at 1073.10 (>12 s).
    # Extending to 1063.48 would trim clip 1's stretch cleanly if clip 2 were not a kept unit.
    base_words, clip1, _ = _real_footage_base_words(last_before_gap="seconds?")
    c2_s0 = _span_sentence(CLEAN_HOOK, 1058.95, 1063.48)
    c2_s1 = _span_sentence(CLEAN_FOLLOW, 1063.88, 1068.20)
    c2_s2 = _span_sentence(CLEAN_THIRD, 1068.60, 1073.10)
    c2_s3 = _span_sentence(CLEAN_FOURTH, 1073.50, 1078.00)
    words = base_words + c2_s0 + c2_s1 + c2_s2 + c2_s3
    clip2 = _score_clip(1058.95, 1078.35, score=0.92, summary="second clean box reveal")
    curve = _make_curve(1100.0, grid_sec=0.1, default_rms=AMP_MINUS_25)

    # A) With clip 2 kept at 1058.95: clip 1 must NOT extend into clip 2 -> clip 1 rejected,
    #    clip 2 kept untouched.
    out_blocked = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip1,
        payoff_c1=-1,
        extra_clips=[clip2],
        run_tag="next_unit_blocks_extend",
    )
    assert "2" in out_blocked["units"]
    assert "2" not in out_blocked["rejected"]
    assert out_blocked["units"]["2"]["start"] == pytest.approx(1058.95, abs=0.05)

    assert "1" in out_blocked["rejected"]
    assert "1" not in out_blocked["units"]
    rec1 = out_blocked["rejected"]["1"]
    assert "wordless_mid" in rec1["reasons"]
    assert rec1["wordless_s"] == pytest.approx(7.94, abs=0.05)
    assert rec1.get("wordless_cut") == "question_end"
    assert "wordless_extended_end" not in rec1
    assert "extend_tried" in rec1
    assert isinstance(rec1["extend_tried"], int)
    assert rec1["extend_tried"] == 2

    # B) Control on the exact same transcript WITHOUT clip 2: clip 1 extends to 1063.48 + pad!
    out_free = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip1,
        payoff_c1=-1,
        run_tag="next_unit_absent_allows_extend",
    )
    _assert_extended_unit(out_free, words, 1063.48)


def test_extension_stopping_before_next_kept_unit_start_is_allowed(tmp_path, monkeypatch):
    # Candidate 1 ends at 1063.48 (padded <= 1064.13), and clip 2 starts cleanly later at 1064.50.
    base_words, clip1, _ = _real_footage_base_words(last_before_gap="seconds?")
    w_cand = _span_sentence(
        "Stay right on the line because I'm in the left turn lane.",
        1058.793,
        1063.48,
    )
    c2_s0 = _span_sentence(CLEAN_HOOK, 1064.50, 1069.00)
    c2_s1 = _span_sentence(CLEAN_FOLLOW, 1069.40, 1073.80)
    c2_s2 = _span_sentence(CLEAN_THIRD, 1074.20, 1078.60)
    c2_s3 = _span_sentence(CLEAN_FOURTH, 1079.00, 1083.40)
    words = base_words + w_cand + c2_s0 + c2_s1 + c2_s2 + c2_s3
    clip2 = _score_clip(1064.50, 1083.75, score=0.92, summary="second clean box reveal")
    curve = _make_curve(1105.0, grid_sec=0.1, default_rms=AMP_MINUS_25)

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip1,
        payoff_c1=-1,
        extra_clips=[clip2],
        run_tag="next_unit_after_extended_end",
    )
    u1 = _assert_extended_unit(out, words, 1063.48)
    assert "2" in out["units"]
    u2 = out["units"]["2"]
    assert u1["end"] <= u2["start"] + 1e-6


# ---------------------------------------------------------------------------
# Controls: units shortened or passed today, non-cut rejections, and storylines
# ---------------------------------------------------------------------------


def test_control_shortened_unit_no_payoff_unchanged_when_candidates_follow(tmp_path, monkeypatch):
    t = _tighten()
    words, curve, clip, _idx = _build_real_footage_fixture(
        [
            ("Stay right on the line because I'm in the left turn lane.", 1058.793, 1063.48),
        ],
        last_before_gap="seconds.",
    )

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        run_tag="ctrl_shorten_no_payoff",
    )

    assert "1" not in out["rejected"]
    unit = out["units"]["1"]
    expected_end = round(1044.0 + t.WORD_PAD_S, 4)  # 1044.12
    assert unit["end"] == pytest.approx(expected_end, abs=0.02)
    assert unit["wordless_cut_end"] == pytest.approx(expected_end, abs=0.02)
    assert "wordless_extended_end" not in unit


def test_control_shortened_unit_payoff_before_stretch_unchanged_when_candidates_follow(
    tmp_path, monkeypatch
):
    t = _tighten()
    words, curve, clip, idx = _build_real_footage_fixture(
        [
            ("Stay right on the line because I'm in the left turn lane.", 1058.793, 1063.48),
        ],
        last_before_gap="seconds.",
    )

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=idx["pre_gap"],
        run_tag="ctrl_shorten_payoff_before",
    )

    assert "1" not in out["rejected"]
    unit = out["units"]["1"]
    assert unit["plan"]["payoff_sentence"] == idx["pre_gap"]
    assert unit["payoff_end"] == pytest.approx(1044.00, abs=0.02)
    assert unit["end"] >= unit["payoff_end"] - 0.01
    assert unit["end"] <= 1044.5
    assert "wordless_extended_end" not in unit
    final_plan = t.plan_from_keep_ranges(unit["keep_ranges"])
    kept_words = [
        w for w in words if w["start"] >= unit["start"] - 0.05 and w["end"] <= unit["end"] + 0.05
    ]
    final_len, _ = t.longest_wordless(kept_words, final_plan)
    assert final_len <= t.MID_WORDLESS_MAX_S


def test_control_passing_units_unchanged_when_candidates_follow(tmp_path, monkeypatch):
    # A) Laugh event excuses the 7.94 s stretch -> unit passes untouched at 1058.743.
    words_a, curve_a, clip_a, _ = _build_real_footage_fixture(
        [
            ("Stay right on the line because I'm in the left turn lane.", 1058.793, 1063.48),
        ],
        last_before_gap="seconds?",
    )
    out_a = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words_a,
        curve_a,
        clip_a,
        payoff_c1=-1,
        events=[{"type": "laugh", "start": 1046.0, "end": 1048.5}],
        run_tag="ctrl_pass_laugh",
    )
    assert "1" not in out_a["rejected"]
    unit_a = out_a["units"]["1"]
    assert "wordless_extended_end" not in unit_a
    assert "wordless_cut_end" not in unit_a
    assert unit_a["end"] == pytest.approx(1058.743, abs=0.1)

    # B) Unit with only a 2.5 s gap (<= 3.0 s) and a following sentence -> passes untouched.
    w1 = _fill_continuous_speech(1014.937, 1030.0)
    w2 = _span_sentence("Can you give me 20 seconds?", 1032.5, 1034.85)
    w3 = _span_sentence("I am in the left turn lane.", 1035.25, 1038.50)
    words_b = w1 + w2 + w3
    clip_b = _score_clip(1014.937, 1035.20, score=0.85)
    curve_b = _make_curve(1055.0, grid_sec=0.1, default_rms=AMP_MINUS_25)

    out_b = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words_b,
        curve_b,
        clip_b,
        payoff_c1=-1,
        run_tag="ctrl_pass_short_gap",
    )
    assert "1" not in out_b["rejected"]
    unit_b = out_b["units"]["1"]
    assert "wordless_extended_end" not in unit_b
    assert "wordless_cut_end" not in unit_b
    assert unit_b["end"] == pytest.approx(1035.20, abs=0.1)


def test_control_tightening_off_unchanged_when_candidates_follow(tmp_path, monkeypatch):
    words, curve, clip, _ = _build_real_footage_fixture(
        [
            ("Stay right on the line because I'm in the left turn lane.", 1058.793, 1063.48),
        ],
        last_before_gap="seconds?",
    )

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clip,
        payoff_c1=-1,
        autoclip_opts={
            "tighten": False,
            "min_length_s": 15.0,
            "max_length_s": 70.0,
            "length_bucket": "25-45",
        },
        run_tag="ctrl_tighten_off",
    )
    assert "1" not in out["rejected"]
    unit = out["units"]["1"]
    assert "tightening" not in unit
    assert "wordless_extended_end" not in unit
    assert "wordless_cut_end" not in unit
    assert unit["end"] == pytest.approx(1058.743, abs=0.1)


def test_control_too_short_rejection_without_wordless_cut_does_not_extend(tmp_path, monkeypatch):
    # Gap at 8 s -> shortening is below min_length_s (no wordless_cut). Even with a sentence
    # within 8.0 s after 1054.9 that would make the 7.94 s stretch trimmable
    # (15.94 / 0.35 = 45.54 s -> 1014.9 + 45.54 = 1060.44), extension must NOT trigger!
    words_c1, _curve_orig, clips_c1 = _expected_case2_8s_gap_fixture()
    w_after = _span_sentence(
        "Hold steady because I am in the left turn lane right now today.",
        1054.95,
        1061.50,
    )
    words = words_c1 + w_after
    curve = _make_curve(1080.0, grid_sec=0.1, default_rms=AMP_MINUS_25)

    # Precondition: extending to 1061.85 WOULD trim both pauses if extension erroneously ran.
    t = _tighten()
    ext_plan = t.plan_cuts(
        t.find_pauses(words, 1014.9, 1061.85),
        1014.9,
        1061.85,
        curve=curve,
    )
    assert [_pf(p, "why") for p in ext_plan.pauses] == ["wordless_trimmed", "wordless_trimmed"]

    out = _run_with_clean_clip0(
        tmp_path,
        monkeypatch,
        words,
        curve,
        clips_c1[0],
        payoff_c1=-1,
        run_tag="ctrl_too_short_no_extend",
    )
    assert "1" in out["rejected"]
    assert "1" not in out["units"]
    rec = out["rejected"]["1"]
    assert "wordless_mid" in rec["reasons"]
    assert "wordless_cut" not in rec
    assert "extend_tried" not in rec


def test_control_storyline_unit_unchanged_when_candidates_follow(tmp_path, monkeypatch):
    m0_pre = _fill_continuous_speech(2.0, 8.5, last_word="seconds?")
    m0_post = _fill_continuous_speech(16.44, 21.65, use_hook_first=False)
    m0_follow = _span_sentence("I am in the left turn lane.", 22.05, 25.20)
    m0_words = m0_pre + m0_post
    c0 = _score_clip(2.0, 22.0, score=0.92, summary="box seven setup")

    m1_words, c1 = _clean_moment(35.0, score=0.85, summary="mystery key reveal")
    last_s0 = sum(1 for w in m0_words if w["word"][-1:] in ".!?") - 1
    last_s1 = sum(1 for w in m1_words if w["word"][-1:] in ".!?") - 1

    edits = [
        {
            "relation": "setup_payoff",
            "reason": "Box seven setup connects directly to the mystery key reveal.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": last_s0},
                {"moment": 1, "first_sentence": 0, "last_sentence": last_s1},
            ],
        }
    ]
    words = m0_words + m0_follow + m1_words
    clips = [c0, c1]
    curve = _make_curve(c1["end"] + 15.0, grid_sec=0.1, default_rms=AMP_MINUS_25)

    out_off = _run_stage_full_duration(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve,
        client=_FakeSpokenClient(edits=copy.deepcopy(edits)),
        autoclip_opts={"tighten": False, "min_length_s": 15.0, "max_length_s": 70.0, "max_clips": 3},
        run_tag="ctrl_story_off",
    )
    out_on = _run_stage_full_duration(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve,
        client=_FakeSpokenClient(edits=copy.deepcopy(edits)),
        autoclip_opts={"tighten": True, "min_length_s": 15.0, "max_length_s": 70.0, "max_clips": 3},
        run_tag="ctrl_story_on",
    )

    story_off = _storyline_units(out_off)
    story_on = _storyline_units(out_on)
    assert len(story_off) == 1
    assert len(story_on) == 1
    assert out_on["storyline_edits"][0]["kept"] is True
    assert "wordless_extended_end" not in story_on[0]
    assert "wordless_cut_end" not in story_on[0]
    assert "tightening" not in story_on[0]
    assert story_on[0]["segments"] == story_off[0]["segments"]
    assert story_on[0]["duration"] == pytest.approx(story_off[0]["duration"], abs=0.01)
