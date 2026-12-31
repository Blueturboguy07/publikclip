"""Spoken-stage tests for Sections 2 and 3: AutoclipOptions.tighten and AutoclipStage.

Written from ROUND-SPEC.md only.
"""

from __future__ import annotations

import copy
import json
import re

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.scoring import llm as llm_mod
from tests.card_proofs import proves_cards
from tests.headline_answers import answers_headlines


BRIEF_TEXT = (
    "Live studio finals in Los Angeles, round five bonus prize. "
    "Chicago regional qualifier jackpot stage."
)

CLEAN_HOOK = "Nobody guessed the final box yet and ten thousand dollars is still on the table!"
CLEAN_FOLLOW = "Pick one number right now before the buzzer stops the clock for good."
CLEAN_THIRD = "Every contestant thought box seven was empty until the host opened the lid."
CLEAN_FOURTH = "You can still double your prize if you risk everything on the next spin."

SECOND_HOOK = "Why did the champion trade away five thousand dollars for a mystery key?"
SECOND_FOLLOW = "The audience screamed when the vault door swung open to reveal the car."
SECOND_THIRD = "Nobody in studio history ever took that gamble on the bonus round."
SECOND_FOURTH = "She drove straight off the stage with every single prize in the bank."

SPONSOR_LINE = "This episode is sponsored by Acme VPN so use code SHOW for twenty percent off today."


# ---------------------------------------------------------------------------
# Transcript, curves, and fake LLM helpers
# ---------------------------------------------------------------------------


def make_sentence(
    text: str,
    start: float,
    *,
    word_dur: float = 0.25,
    word_gap: float = 0.05,
    seg: int = 0,
) -> tuple[list[dict], float]:
    """Build time-ordered word dicts for one spoken sentence; returns (words, last_word_end)."""
    words: list[dict] = []
    t = start
    tokens = text.split()
    for i, tok in enumerate(tokens):
        w_start = round(t, 4)
        w_end = round(t + word_dur, 4)
        words.append({"word": tok, "start": w_start, "end": w_end, "_seg": seg})
        if i + 1 < len(tokens):
            t += word_dur + word_gap
        else:
            t += word_dur
    return words, round(t, 4)


def build_curves(
    words: list[dict],
    duration: float,
    *,
    loud_spans: list[tuple[float, float, float]] = (),
    grid_sec: float = 0.1,
) -> dict:
    """Build 0.1 s RMS/arousal curves where speech is -20 dBFS (0.1) and gaps are silent (0.0)."""
    n_frames = int(duration / grid_sec) + 20
    rms = [0.0] * n_frames
    # Speech sentences keep continuous energy across intra-sentence micro-gaps (< 0.2 s),
    # while true pauses (>= 0.55 s) drop to 0.0 (below -40 dBFS) unless covered by loud_spans.
    speech_intervals: list[tuple[float, float]] = []
    for w in words:
        ws, we = float(w["start"]), float(w["end"])
        if speech_intervals and ws - speech_intervals[-1][1] < 0.25:
            speech_intervals[-1] = (speech_intervals[-1][0], max(speech_intervals[-1][1], we))
        else:
            speech_intervals.append((ws, we))

    for i in range(n_frames):
        mid = (i + 0.5) * grid_sec
        val = 0.0
        for a, b in speech_intervals:
            if a <= mid <= b:
                val = 0.1
                break
        for a, b, amp in loud_spans:
            if a <= mid <= b:
                val = max(val, amp)
        rms[i] = round(val, 6)
    return {
        "rms": rms,
        "grid_sec": grid_sec,
        "arousal": list(rms),
        "arousal_grid_sec": grid_sec,
    }


def _last_sentence_index_per_clip(prompt: str) -> dict[int, int]:
    """Parse numbered `[k]` lines inside each `=== Clip idx ... ===` block."""
    out: dict[int, int] = {}
    blocks = re.split(r"===\s*Clip\s+(\d+)\b[^=]*===", prompt)
    # blocks = [preamble, idx0, body0, idx1, body1, ...]
    for i in range(1, len(blocks) - 1, 2):
        c_idx = int(blocks[i])
        nums = [int(m.group(1)) for m in re.finditer(r"(?m)^\[(\d+)\]\s+", blocks[i + 1])]
        out[c_idx] = max(nums) if nums else 0
    return out


class _FakeSpokenClient:
    backend = "gemini"
    model = "fake-model"

    def __init__(self, *, keep_pauses: list[str] | None = None, edits: list[dict] | None = None):
        self.keep_pauses = keep_pauses
        self.edits = edits or []
        self.calls: list[tuple[str, dict]] = []

    def _plan_entry(self, idx: int, payoff_sentence: int) -> dict:
        cards = [
            "Live studio finals tonight, a big bonus prize round",
            "Chicago regional qualifier jackpot stage",
        ]
        suffix = "" if idx == 0 else " tonight"
        entry = {
            "sendability": 8,
            "niche_fit": 8,
            "payoff_complete": 9,
            "payoff_sentence": payoff_sentence,
            "violates_brief": False,
            "violation_reason": "",
            "sponsor_read": False,
            "context_card": cards[idx % len(cards)],
            "card_adds_info": True,
            "hook_variants": {
                "curiosity_gap": f"Why nobody opened box seven{suffix}",
                "bold_claim": f"Ten thousand dollars hides inside{suffix}",
                "relatable_pain": f"Passing up easy prize money{suffix}",
                "pattern_interrupt": f"Stop everything before the buzzer{suffix}",
                "visual_shock": f"The studio went completely silent{suffix}",
            },
            "vo_line": "",
            "vo_position": "hook",
            "sensitive_topic": False,
        }
        if self.keep_pauses is not None:
            entry["keep_pauses"] = list(self.keep_pauses)
        return entry

    @answers_headlines
    @proves_cards
    def generate_json(self, prompt, schema, images=None):
        self.calls.append((prompt, copy.deepcopy(schema or {})))
        props = (schema or {}).get("properties", {})
        if "edits" in props:
            return {"edits": copy.deepcopy(self.edits)}
        last_by_clip = _last_sentence_index_per_clip(prompt)
        if "sendability" in props:
            return self._plan_entry(0, last_by_clip.get(0, 3))
        if "clips" in props:
            item_props = ((props["clips"].get("items") or {}).get("properties") or {})
            clip_ids = sorted(last_by_clip.keys()) or [0]
            if "sendability" in item_props:
                return {
                    "clips": [
                        {"index": cid, **self._plan_entry(cid, last_by_clip.get(cid, 3))}
                        for cid in clip_ids
                    ]
                }
            if "understandable" in item_props:
                muted_ids = [int(m.group(1)) for m in re.finditer(r"Clip\s+(\d+):", prompt)] or [0]
                return {
                    "clips": [
                        {"index": cid, "understandable": True, "reason": "clear", "rewrite": ""}
                        for cid in muted_ids
                    ]
                }
        return {}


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


def _run_spoken_stage(
    tmp_path,
    monkeypatch,
    words: list[dict],
    clips: list[dict],
    *,
    autoclip_opts: dict | None = None,
    events: list[dict] | None = None,
    loud_spans: list[tuple[float, float, float]] = (),
    keep_pauses: list[str] | None = None,
    edits: list[dict] | None = None,
    run_tag: str = "run",
) -> tuple[dict, _FakeSpokenClient]:
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    client = _FakeSpokenClient(keep_pauses=keep_pauses, edits=edits)
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))

    media = sub / "game_show.mp4"
    media.write_bytes(b"")
    duration = max(max(c["end"] for c in clips) + 5.0, 45.0)
    curves = sub / "curves.json"
    curves.write_text(json.dumps(build_curves(words, duration, loud_spans=loud_spans)))

    opts = {
        "min_length_s": 8.0,
        "max_clips": 4,
        "two_layer_share": 0.0,
        "brief_text": BRIEF_TEXT,
            "paid_campaign": False,  # HS2: non-empty brief_text implies paid_campaign unless False.
        **(autoclip_opts or {}),
    }
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    word_end = float(words[-1]["end"]) if words else duration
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
        "diarize": {"segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}]},
        "events": {"timeline": list(events or []), "curves_path": str(curves)},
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
    return AutoclipStage().run(ctx), client


def _clean_four_sentences(start: float = 2.0) -> tuple[list[dict], float]:
    w1, t1 = make_sentence(CLEAN_HOOK, start)
    w2, t2 = make_sentence(CLEAN_FOLLOW, round(t1 + 0.10, 4))
    w3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 0.10, 4))
    w4, t4 = make_sentence(CLEAN_FOURTH, round(t3 + 0.10, 4))
    return w1 + w2 + w3 + w4, t4


def _strip_tighten_fields(unit: dict) -> dict:
    copied = copy.deepcopy(unit)
    copied.pop("keep_ranges", None)
    copied.pop("tightening", None)
    if isinstance(copied.get("hook"), dict):
        copied["hook"].pop("opening_tightened", None)
        copied["hook"].pop("wordless_opening_s", None)
        copied["hook"].pop("opening_cuts", None)
    return copied


# ---------------------------------------------------------------------------
# Controls (must pass before and after tightening is built)
# ---------------------------------------------------------------------------


def test_control_option_off_rejects_unrecoverable_opening_dead_air(tmp_path, monkeypatch):
    clean_words, clean_end = _clean_four_sentences(2.0)
    # Clip 1 starts at 30.0 with "Wait." + 1.4 s dead air; re-anchoring to 31.7 leaves < 8.0 s.
    d0, _ = make_sentence("Wait.", 30.0)
    d1, _ = make_sentence("Nobody guessed the final box yet for ten thousand dollars!", 31.7)
    words = clean_words + d0 + d1

    out, _ = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(2.0, clean_end + 0.2), _score_clip(30.0, 37.0, score=0.75)],
        autoclip_opts={"tighten": False, "min_length_s": 8.0},
    )
    assert out["order"] == [0]
    assert "dead_air_first_2s" in out["rejected"]["1"]["reasons"]


def test_control_option_off_reanchors_recoverable_opening_dead_air(tmp_path, monkeypatch):
    s0, _ = make_sentence("Wait.", 10.0)
    rest, end_t = _clean_four_sentences(11.7)
    out, _ = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        s0 + rest,
        [_score_clip(10.0, end_t + 0.2)],
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
    )
    unit = out["units"]["0"]
    assert unit["hook"]["reanchored"] is True
    assert unit["start"] >= 11.65
    assert "tightening" not in unit
    assert "keep_ranges" not in unit


def test_control_storyline_unit_baseline_with_option_off(tmp_path, monkeypatch):
    # Two moments, each with a 1.0 s internal pause after 2 s, joined as a storyline unit.
    m0_a, t0a = make_sentence(CLEAN_HOOK, 2.0)
    m0_b, t0b = make_sentence(CLEAN_FOLLOW, round(t0a + 1.0, 4))
    m0_c, t0c = make_sentence(CLEAN_THIRD, round(t0b + 0.1, 4))

    m1_a, t1a = make_sentence(SECOND_HOOK, 30.0)
    m1_b, t1b = make_sentence(SECOND_FOLLOW, round(t1a + 1.0, 4))
    m1_c, t1c = make_sentence(SECOND_THIRD, round(t1b + 0.1, 4))

    edits = [{
        "relation": "setup_payoff",
        "reason": "Box seven setup connects directly to the mystery key reveal.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    out, _ = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        m0_a + m0_b + m0_c + m1_a + m1_b + m1_c,
        [_score_clip(2.0, t0c + 0.2, score=0.9), _score_clip(30.0, t1c + 0.2, score=0.8)],
        autoclip_opts={"tighten": False, "min_length_s": 8.0, "max_clips": 1},
        edits=edits,
    )
    storyline_units = [u for u in out["units"].values() if u["kind"] == "storyline"]
    assert len(storyline_units) == 1
    assert len(storyline_units[0]["segments"]) == 2
    assert "tightening" not in storyline_units[0]


# ---------------------------------------------------------------------------
# Section 2: AutoclipOptions.tighten and option off vs on with no pauses
# ---------------------------------------------------------------------------


def test_options_tighten_default_true_and_json_roundtrip():
    default_opts = AutoclipOptions()
    assert default_opts.tighten is True
    assert default_opts.to_json()["tighten"] is True

    off_opts = AutoclipOptions(tighten=False)
    assert off_opts.tighten is False
    assert off_opts.to_json()["tighten"] is False

    # Missing key in JSON (or None) defaults to True.
    assert AutoclipOptions.from_json({}).tighten is True
    assert AutoclipOptions.from_json(None).tighten is True
    assert AutoclipOptions.from_json({"min_length_s": 10.0}).tighten is True
    assert AutoclipOptions.from_json({"tighten": False}).tighten is False
    assert AutoclipOptions.from_json({"tighten": True}).tighten is True


def test_no_pauses_option_on_matches_option_off_and_records_zero_cuts(tmp_path, monkeypatch):
    words, end_t = _clean_four_sentences(2.0)
    clips = [_score_clip(2.0, end_t + 0.2)]

    out_off, _ = _run_spoken_stage(
        tmp_path, monkeypatch, words, copy.deepcopy(clips),
        autoclip_opts={"tighten": False}, run_tag="off",
    )
    out_on, _ = _run_spoken_stage(
        tmp_path, monkeypatch, words, copy.deepcopy(clips),
        autoclip_opts={"tighten": True}, run_tag="on",
    )

    assert out_on["order"] == out_off["order"] == [0]
    assert out_on["rejected"] == out_off["rejected"]

    unit_off = out_off["units"]["0"]
    unit_on = out_on["units"]["0"]

    # Option off omits tighten additions; option on includes zero-cut keep_ranges and tightening.
    assert "tightening" not in unit_off
    assert "keep_ranges" not in unit_off
    assert "tightening" in unit_on
    assert "keep_ranges" in unit_on
    assert unit_on["tightening"]["cuts_n"] == 0
    assert unit_on["tightening"]["cuts"] == []
    assert unit_on["tightening"]["removed_s"] == 0.0
    assert unit_on["tightening"]["removed_share"] == 0.0
    assert len(unit_on["keep_ranges"]) == 1
    assert unit_on["keep_ranges"][0] == pytest.approx([unit_on["start"], unit_on["end"]], abs=0.01)
    assert unit_on["hook"]["opening_tightened"] is False

    # Every non-tighten field and decision is identical to option off.
    assert _strip_tighten_fields(unit_on) == _strip_tighten_fields(unit_off)


# ---------------------------------------------------------------------------
# Section 3: Opening dead air removed vs kept by event / non-silent
# ---------------------------------------------------------------------------


def test_opening_dead_air_removed_instead_of_rejected(tmp_path, monkeypatch):
    clean_words, clean_end = _clean_four_sentences(2.0)
    # Clip 1 [40.0, 49.4] with min_length_s=8.0:
    # - "Wait." at 40.00..40.25, then 1.45 s silent pause [40.25..41.70], then two sentences
    #   spanning 41.70..49.35.
    # - Re-anchoring to 41.70 leaves 49.40 - 41.70 = 7.70 < 8.0 s -> rejected when tighten=False.
    # - Tightening cuts [40.37..41.58] (removes 1.21 s), leaving 9.40 - 1.21 = 8.19 >= 8.0 s
    #   and shrinking opening dead air to ~0.24 s -> accepted without re-anchoring when tighten=True!
    d0, _ = make_sentence("Wait.", 40.0)
    d1, td1 = make_sentence(CLEAN_HOOK, 41.70)
    d2, td2 = make_sentence(
        "Pick one single number right now before the buzzer stops!",
        round(td1 + 0.10, 4),
    )
    assert 7.45 < (td2 - 41.70) < 7.90
    clip1_end = round(td2 + 0.05, 4)

    words = clean_words + d0 + d1 + d2
    clips = [_score_clip(2.0, clean_end + 0.2, score=0.9), _score_clip(40.0, clip1_end, score=0.85)]

    out_off, _ = _run_spoken_stage(
        tmp_path, monkeypatch, words, copy.deepcopy(clips),
        autoclip_opts={"tighten": False, "min_length_s": 8.0}, run_tag="off",
    )
    assert "1" in out_off["rejected"]
    assert "dead_air_first_2s" in out_off["rejected"]["1"]["reasons"]

    out_on, _ = _run_spoken_stage(
        tmp_path, monkeypatch, words, copy.deepcopy(clips),
        autoclip_opts={"tighten": True, "min_length_s": 8.0}, run_tag="on",
    )
    assert "1" not in out_on["rejected"]
    assert 1 in out_on["order"]
    u1 = out_on["units"]["1"]
    assert u1["start"] == pytest.approx(40.0, abs=0.05)
    assert u1["hook"]["reanchored"] is False
    assert u1["hook"]["opening_tightened"] is True
    assert u1["hook"]["dead_air_s"] <= 0.35
    assert u1["tightening"]["cuts_n"] >= 1


def test_opening_dead_air_removed_instead_of_reanchored(tmp_path, monkeypatch):
    # Long clip starting at 10.0 with "Wait." [10.00..10.25] + 1.45 s silent gap + 4 clean sentences at 11.70.
    # With tighten=False it re-anchors to 11.70; with tighten=True it removes the opening gap and keeps start ~10.0.
    s0, _ = make_sentence("Wait.", 10.0)
    rest, end_t = _clean_four_sentences(11.70)
    words = s0 + rest

    out_on, _ = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, end_t + 0.2)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
    )
    unit = out_on["units"]["0"]
    assert unit["start"] == pytest.approx(10.0, abs=0.05)
    assert unit["segments"][0]["start"] == pytest.approx(10.0, abs=0.05)
    assert unit["hook"]["reanchored"] is False
    assert "original_start" not in unit["hook"]
    assert unit["hook"]["opening_tightened"] is True
    assert unit["hook"]["dead_air_s"] == pytest.approx(0.24, abs=0.10)
    assert unit["tightening"]["cuts_n"] == 1


def test_opening_silence_kept_by_event_still_judged_by_old_rules(tmp_path, monkeypatch):
    # Case A: Opening pause p1 = [10.25, 14.25] (4.00 s). A laugh event on [12.10, 14.25] (2.15 s > 2.00 s)
    # covers more than half of p1, so tightening KEEPS p1 (why="event"), leaving 1.75 s of uncovered
    # dead air inside [10.0, 12.0]. The old rules therefore still re-anchor a long clip to 14.25 and
    # still reject a too-short clip with dead_air_first_2s.
    s0, _ = make_sentence("Wait.", 10.0)
    rest, end_t = _clean_four_sentences(14.25)
    laugh_tail = [{"type": "laugh", "start": 12.10, "end": 14.25}]

    out_reanchor, _ = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        s0 + rest,
        [_score_clip(10.0, end_t + 0.2)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        events=laugh_tail,
        run_tag="event_reanchor",
    )
    u_re = out_reanchor["units"]["0"]
    assert u_re["hook"]["reanchored"] is True
    assert u_re["start"] >= 14.20
    assert u_re["hook"]["opening_tightened"] is False

    # Same event-kept opening pause on a clip too short to re-anchor -> rejected with dead_air_first_2s.
    clean_words, clean_end = _clean_four_sentences(40.0)
    short_tail, _ = make_sentence(CLEAN_HOOK, 14.25)
    out_reject, _ = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        s0 + short_tail + clean_words,
        [_score_clip(40.0, clean_end + 0.2, score=0.9), _score_clip(10.0, 21.0, score=0.8)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        events=laugh_tail,
        run_tag="event_reject",
    )
    assert "1" in out_reject["rejected"]
    assert "dead_air_first_2s" in out_reject["rejected"]["1"]["reasons"]

    # Case B: Laugh covers the full opening pause [10.25, 11.70] -> pause kept as why="event"
    # (not cut, opening_tightened=False), while old hook rules still reject a sponsor opener.
    sp0, spt = make_sentence(SPONSOR_LINE, 60.0)
    sp1, spt1 = make_sentence(CLEAN_FOLLOW, round(spt + 1.20, 4))
    laugh_full = [
        {"type": "laugh", "start": 10.20, "end": 11.75},
        {"type": "laugh", "start": spt, "end": round(spt + 1.20, 4)},
    ]
    valid_after_laugh, valid_end = _clean_four_sentences(11.70)
    out_kept, _ = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        s0 + valid_after_laugh + sp0 + sp1,
        [_score_clip(10.0, valid_end + 0.2, score=0.9), _score_clip(60.0, spt1 + 5.0, score=0.7)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        events=laugh_full,
        run_tag="event_full",
    )
    u_ok = out_kept["units"]["0"]
    assert u_ok["hook"]["opening_tightened"] is False
    assert u_ok["tightening"]["cuts_n"] == 0
    assert u_ok["tightening"]["pauses"][0]["why"] == "event"
    assert "sponsor_read" in out_kept["rejected"]["1"]["reasons"]


def test_opening_non_silent_gap_is_not_cut_and_still_reanchors(tmp_path, monkeypatch):
    # Opening gap [10.25, 11.70] has -20 dBFS room noise (amp=0.1 > -40 dBFS) and no event:
    # tightening keeps it (not_silent), so existing hook rules still re-anchor to 11.70.
    s0, _ = make_sentence("Wait.", 10.0)
    rest, end_t = _clean_four_sentences(11.70)
    out, _ = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        s0 + rest,
        [_score_clip(10.0, end_t + 0.2)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        loud_spans=[(10.0, 12.0, 0.1)],
    )
    unit = out["units"]["0"]
    assert unit["hook"]["reanchored"] is True
    assert unit["start"] >= 11.65
    assert unit["hook"]["opening_tightened"] is False


# ---------------------------------------------------------------------------
# Section 3: Planner markers, schema keep_pauses, unknown ids, opening guard
# ---------------------------------------------------------------------------


def test_planner_markers_schema_and_keep_pauses_honoured(tmp_path, monkeypatch):
    # Window starts at 10.0:
    # - p1 at 10.55..11.45 (0.9s, starts 0.55s into window < 2.0s): silent opening pause -> cut,
    #   NOT shown in planner markers, and NOT keepable even when model returns "p1".
    # - p2 at 14.00..15.20 (1.2s, starts 4.0s >= 2.0s): covered by laugh event -> kept ("event"),
    #   would NOT be cut so NOT shown in planner markers.
    # - p3 at 18.00..19.30 (1.3s, starts 8.0s >= 2.0s): silent -> shown as `[pause p3: 1.3s]`
    #   and HONOURED when model returns "p3" -> why="planned".
    # - p4 at 22.00..22.90 (0.9s, starts 12.0s >= 2.0s): silent -> shown as `[pause p4: 0.9s]`,
    #   omitted from keep_pauses -> cut!
    w_open = [
        {"word": "Nobody", "start": 10.00, "end": 10.25, "_seg": 0},
        {"word": "guessed", "start": 10.30, "end": 10.55, "_seg": 0},
        # p1: 10.55..11.45 (0.9s, < 2.0s into window)
        {"word": "the", "start": 11.45, "end": 11.65, "_seg": 0},
        {"word": "final", "start": 11.70, "end": 12.00, "_seg": 0},
        {"word": "box", "start": 12.05, "end": 12.35, "_seg": 0},
        {"word": "for", "start": 12.40, "end": 12.60, "_seg": 0},
        {"word": "ten", "start": 12.65, "end": 12.90, "_seg": 0},
        {"word": "thousand", "start": 12.95, "end": 13.45, "_seg": 0},
        {"word": "dollars!", "start": 13.50, "end": 14.00, "_seg": 0},
        # p2: 14.00..15.20 (1.2s, laugh event)
        {"word": "Pick", "start": 15.20, "end": 15.55, "_seg": 0},
        {"word": "one", "start": 15.60, "end": 15.90, "_seg": 0},
        {"word": "number", "start": 15.95, "end": 16.40, "_seg": 0},
        {"word": "before", "start": 16.45, "end": 16.90, "_seg": 0},
        {"word": "the", "start": 16.95, "end": 17.20, "_seg": 0},
        {"word": "buzzer", "start": 17.25, "end": 17.60, "_seg": 0},
        {"word": "stops.", "start": 17.65, "end": 18.00, "_seg": 0},
        # p3: 18.00..19.30 (1.3s, silent -> marker [pause p3: 1.3s])
        {"word": "Every", "start": 19.30, "end": 19.65, "_seg": 0},
        {"word": "contestant", "start": 19.70, "end": 20.20, "_seg": 0},
        {"word": "thought", "start": 20.25, "end": 20.65, "_seg": 0},
        {"word": "box", "start": 20.70, "end": 21.00, "_seg": 0},
        {"word": "seven", "start": 21.05, "end": 21.45, "_seg": 0},
        {"word": "was", "start": 21.50, "end": 21.70, "_seg": 0},
        {"word": "empty.", "start": 21.75, "end": 22.00, "_seg": 0},
        # p4: 22.00..22.90 (0.9s, silent -> marker [pause p4: 0.9s])
        {"word": "She", "start": 22.90, "end": 23.20, "_seg": 0},
        {"word": "won", "start": 23.25, "end": 23.55, "_seg": 0},
        {"word": "every", "start": 23.60, "end": 23.95, "_seg": 0},
        {"word": "prize", "start": 24.00, "end": 24.40, "_seg": 0},
        {"word": "tonight.", "start": 24.45, "end": 25.00, "_seg": 0},
    ]
    events = [{"type": "laugh", "start": 14.05, "end": 15.15}]

    # Model asks to keep p3 (valid), p1 (opening -> must be refused), p2 (not shown), and p99 (unknown).
    out, client = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        w_open,
        [_score_clip(10.0, 25.10)],
        autoclip_opts={"tighten": True, "min_length_s": 8.0},
        events=events,
        keep_pauses=["p3", "p1", "p2", "p99"],
    )

    # Locate the planning call and inspect schema + prompt markers.
    plan_calls = [
        (p, s)
        for p, s in client.calls
        if "sendability" in (s.get("properties") or {})
        or "sendability" in (((s.get("properties") or {}).get("clips", {}).get("items") or {}).get("properties") or {})
    ]
    assert len(plan_calls) == 1
    plan_prompt, plan_schema = plan_calls[0]
    plan_props = plan_schema.get("properties") or {}
    if "clips" in plan_props:
        plan_props = (plan_props["clips"].get("items") or {}).get("properties") or {}

    assert "keep_pauses" in plan_props
    assert plan_props["keep_pauses"].get("type") == "array"

    assert "[pause p3: 1.3s]" in plan_prompt
    assert "[pause p4: 0.9s]" in plan_prompt
    assert "[pause p1:" not in plan_prompt
    assert "[pause p2:" not in plan_prompt

    unit = out["units"]["0"]
    by_id = {p["id"]: p for p in unit["tightening"]["pauses"]}
    assert by_id["p1"]["kept"] is False and by_id["p1"]["why"] == "cut"
    assert by_id["p2"]["kept"] is True and by_id["p2"]["why"] == "event"
    assert by_id["p3"]["kept"] is True and by_id["p3"]["why"] == "planned_trimmed"
    assert by_id["p3"]["cuts"] == [[18.4, 18.9]]
    assert "cut" not in by_id["p3"]
    assert by_id["p4"]["kept"] is False and by_id["p4"]["why"] == "cut"
    assert unit["tightening"]["cuts_n"] == 3
    assert unit["hook"]["opening_tightened"] is True


# ---------------------------------------------------------------------------
# Section 3: Length fit, min_length_s, pacing wps, unit JSON, muted pass, storyline
# ---------------------------------------------------------------------------


def test_length_fit_uses_tightened_duration_without_shortening_further(tmp_path, monkeypatch):
    # Build 5 sentences spanning ~27.4 s raw (> 25.0 s ceiling of "15-25" bucket) with four 1.54 s
    # silent pauses between them (4 * 1.30 = 5.20 s removed -> tightened duration ~22.2 s, inside 15-25!).
    sents = [
        CLEAN_HOOK,
        CLEAN_FOLLOW,
        CLEAN_THIRD,
        CLEAN_FOURTH,
        "That single gamble turned a studio underdog into an overnight champion.",
    ]
    words: list[dict] = []
    cur = 2.0
    for idx, line in enumerate(sents):
        sw, cur = make_sentence(line, cur, word_dur=0.28, word_gap=0.06)
        words.extend(sw)
        if idx + 1 < len(sents):
            cur = round(cur + 1.54, 4)
    raw_end = round(cur + 0.10, 4)
    assert raw_end - 2.0 > 26.0  # exceeds "15-25" before tightening

    clips = [_score_clip(2.0, raw_end)]
    out_off, _ = _run_spoken_stage(
        tmp_path, monkeypatch, words, copy.deepcopy(clips),
        autoclip_opts={"tighten": False, "length_bucket": "15-25", "min_length_s": 12.0},
        run_tag="len_off",
    )
    out_on, _ = _run_spoken_stage(
        tmp_path, monkeypatch, words, copy.deepcopy(clips),
        autoclip_opts={"tighten": True, "length_bucket": "15-25", "min_length_s": 12.0},
        run_tag="len_on",
    )

    u_off = out_off["units"]["0"]
    u_on = out_on["units"]["0"]
    # Option off behaves exactly as before this round: the existing length fit rules refuse the
    # later start sentences (weaker hook), so the window keeps the whole raw span (~28.65 s),
    # which lands in the next bucket and does not meet the requested "15-25".
    assert u_off["start"] == pytest.approx(2.0, abs=0.1)
    assert u_off["end"] == pytest.approx(words[-1]["end"], abs=0.5)
    assert u_off["end"] - u_off["start"] == pytest.approx(28.65, abs=0.05)
    assert u_off["duration"] == pytest.approx(u_off["end"] - u_off["start"], abs=0.02)
    assert u_off["length"]["bucket_met"] is False
    assert u_off["length"]["requested_bucket"] == "15-25"
    # With tightening, the full 5-sentence window (~28.6 s source span) fits "15-25" after cuts
    # (~23.4 s tightened) and is NOT shortened further from either end!
    assert u_on["end"] - u_on["start"] > 27.0
    assert u_on["start"] == pytest.approx(2.0, abs=0.1)
    assert u_on["end"] == pytest.approx(words[-1]["end"], abs=0.5)
    assert u_on["duration"] == pytest.approx(u_on["tightening"]["duration"], abs=0.02)
    assert 15.0 <= u_on["duration"] <= 25.0
    assert u_on["length"]["duration"] == pytest.approx(u_on["duration"], abs=0.02)
    assert u_on["length"]["bucket"] == "15-25"
    assert u_on["length"]["bucket_met"] is True


def test_min_length_and_pacing_use_tightened_duration(tmp_path, monkeypatch):
    # Part 1: Clip 1 has raw span ~12.9 s (>= min_length_s=12.0) with two 1.74 s silent pauses
    # after 2 s (removes 3.00 s -> tightened duration ~9.9 s < 12.0 s).
    clean_words, clean_end = _clean_four_sentences(2.0)

    c1_s0, t0 = make_sentence("Nobody opened box seven for ten thousand dollars!", 40.0, word_dur=0.35, word_gap=0.05)
    c1_s1, t1 = make_sentence("Pick one single number right now before the buzzer.", round(t0 + 1.74, 4), word_dur=0.35, word_gap=0.05)
    c1_s2, t2 = make_sentence("She won every grand prize tonight.", round(t1 + 1.74, 4), word_dur=0.35, word_gap=0.05)
    c1_words = c1_s0 + c1_s1 + c1_s2
    assert 12.5 <= (t2 - 40.0) <= 14.0  # >= 12.0 raw, < 12.0 tightened

    both_clips = [_score_clip(2.0, clean_end + 0.2, score=0.9), _score_clip(40.0, round(t2 + 0.1, 4), score=0.8)]
    out_off, _ = _run_spoken_stage(
        tmp_path, monkeypatch, clean_words + c1_words, copy.deepcopy(both_clips),
        autoclip_opts={"tighten": False, "min_length_s": 12.0}, run_tag="min_off",
    )
    out_on, _ = _run_spoken_stage(
        tmp_path, monkeypatch, clean_words + c1_words, copy.deepcopy(both_clips),
        autoclip_opts={"tighten": True, "min_length_s": 12.0}, run_tag="min_on",
    )
    assert "1" not in out_off["rejected"]
    assert "1" in out_on["rejected"]

    # Part 2: Words-per-second in pacing score uses tightened duration rather than slow raw span.
    slow_sents = [
        "Nobody opened box seven for ten thousand dollars!",
        "Pick one number right now.",
        "Every contestant thought it was empty.",
        "She won the grand prize.",
    ]
    slow_words: list[dict] = []
    cur = 50.0
    for idx, line in enumerate(slow_sents):
        sw, cur = make_sentence(line, cur, word_dur=0.35, word_gap=0.05)
        slow_words.extend(sw)
        if idx + 1 < len(slow_sents):
            cur = round(cur + 1.80, 4)
    slow_clip = [_score_clip(50.0, round(cur + 0.2, 4))]

    p_off, _ = _run_spoken_stage(
        tmp_path, monkeypatch, slow_words, copy.deepcopy(slow_clip),
        autoclip_opts={"tighten": False, "min_length_s": 8.0}, run_tag="pace_off",
    )
    p_on, _ = _run_spoken_stage(
        tmp_path, monkeypatch, slow_words, copy.deepcopy(slow_clip),
        autoclip_opts={"tighten": True, "min_length_s": 8.0}, run_tag="pace_on",
    )
    assert p_on["units"]["0"]["score_parts"]["pacing"]["value"] > (
        p_off["units"]["0"]["score_parts"]["pacing"]["value"] + 0.2
    )


def test_loop_decision_uses_tightened_duration(tmp_path, monkeypatch):
    # Raw window is ~21.2 s (>= 20 s -> loop False when untightened); removing three 1.64 s pauses
    # cuts 3 * 1.40 = 4.20 s -> tightened duration ~17.0 s (<= 18 s -> loop True when tightened).
    sents = [CLEAN_HOOK, CLEAN_FOLLOW, CLEAN_THIRD, CLEAN_FOURTH]
    words: list[dict] = []
    cur = 2.0
    for idx, line in enumerate(sents):
        sw, cur = make_sentence(line, cur, word_dur=0.25, word_gap=0.05)
        words.extend(sw)
        if idx + 1 < len(sents):
            cur = round(cur + 1.64, 4)
    clips = [_score_clip(2.0, round(cur + 0.2, 4))]

    out_off, _ = _run_spoken_stage(
        tmp_path, monkeypatch, words, copy.deepcopy(clips),
        autoclip_opts={"tighten": False, "min_length_s": 10.0}, run_tag="loop_off",
    )
    out_on, _ = _run_spoken_stage(
        tmp_path, monkeypatch, words, copy.deepcopy(clips),
        autoclip_opts={"tighten": True, "min_length_s": 10.0}, run_tag="loop_on",
    )
    assert out_off["units"]["0"]["loop"] is False
    assert out_on["units"]["0"]["loop"] is True


def test_unit_json_fields_and_muted_pass_uses_output_time_words(tmp_path, monkeypatch):
    # Opening word at 10.00..10.30, then 1.50 s silent pause [10.30..11.80] (cut removes 1.26 s).
    # Distinct words "GOLDEN VAULT" sit at source 12.15..12.80 (> 2.0 s from source start 10.0,
    # so excluded from source-time first-2s captions, but at 0.89..1.54 s in output time!).
    w_head = [
        {"word": "Nobody", "start": 10.00, "end": 10.30, "_seg": 0},
        # p1: 10.30..11.80 (1.50 s -> cut [10.42..11.68], removes 1.26 s)
        {"word": "unlocked", "start": 11.80, "end": 12.10, "_seg": 0},
        {"word": "GOLDEN", "start": 12.15, "end": 12.45, "_seg": 0},
        {"word": "VAULT", "start": 12.50, "end": 12.80, "_seg": 0},
        {"word": "for", "start": 12.85, "end": 13.05, "_seg": 0},
        {"word": "ten", "start": 13.10, "end": 13.35, "_seg": 0},
        {"word": "thousand", "start": 13.40, "end": 13.80, "_seg": 0},
        {"word": "dollars!", "start": 13.85, "end": 14.25, "_seg": 0},
    ]
    tail, end_t = _clean_four_sentences(14.35)
    words = w_head + tail

    out, client = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, end_t + 0.2)],
        # HS1: muted pass runs when info_card is switched on.
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "info_card": True},
    )
    unit = out["units"]["0"]

    # Unit JSON invariants for a single tightened unit:
    assert unit["kind"] == "single"
    assert len(unit["segments"]) == 1
    assert unit["segments"][0]["start"] == pytest.approx(unit["start"])
    assert unit["segments"][0]["end"] == pytest.approx(unit["end"])
    assert unit["end"] - unit["start"] > unit["duration"] + 1.0

    tight = unit["tightening"]
    assert set(tight.keys()) >= {
        "pauses",
        "cuts",
        "keep_ranges",
        "removed_s",
        "duration",
        "cuts_n",
        "removed_share",
    }
    assert tight["cuts_n"] == 1
    assert tight["removed_s"] == pytest.approx(1.26, abs=0.01)
    assert unit["duration"] == pytest.approx(tight["duration"], abs=0.02)
    assert unit["keep_ranges"] == tight["keep_ranges"]
    assert unit["keep_ranges"][0][0] == pytest.approx(unit["start"], abs=0.01)
    assert unit["keep_ranges"][-1][1] == pytest.approx(unit["end"], abs=0.01)

    # Muted pass receives first-2-second captions in OUTPUT time, so "GOLDEN VAULT" is included.
    muted_prompts = [
        p
        for p, s in client.calls
        if "understandable" in (((s.get("properties") or {}).get("clips", {}).get("items") or {}).get("properties") or {})
    ]
    assert len(muted_prompts) == 1
    assert "GOLDEN VAULT" in muted_prompts[0]


def test_storyline_units_untouched_when_tighten_enabled(tmp_path, monkeypatch):
    # Two moments, each with a 1.10 s silent pause after 2 s, plus a third moment with a pause so
    # single units in the same job DO trigger tighten while the storyline unit stays untouched.
    m0_a, t0a = make_sentence(CLEAN_HOOK, 2.0)
    m0_b, t0b = make_sentence(CLEAN_FOLLOW, round(t0a + 1.10, 4))
    m0_c, t0c = make_sentence(CLEAN_THIRD, round(t0b + 0.10, 4))

    m1_a, t1a = make_sentence(SECOND_HOOK, 30.0)
    m1_b, t1b = make_sentence(SECOND_FOLLOW, round(t1a + 1.10, 4))
    m1_c, t1c = make_sentence(SECOND_THIRD, round(t1b + 0.10, 4))

    m2_a, t2a = make_sentence(CLEAN_HOOK, 60.0)
    m2_b, t2b = make_sentence(CLEAN_FOLLOW, round(t2a + 1.20, 4))
    m2_c, t2c = make_sentence(CLEAN_FOURTH, round(t2b + 0.10, 4))

    edits = [{
        "relation": "setup_payoff",
        "reason": "Box seven setup connects directly to the mystery key reveal.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    words = m0_a + m0_b + m0_c + m1_a + m1_b + m1_c + m2_a + m2_b + m2_c
    clips = [
        _score_clip(2.0, t0c + 0.2, score=0.92),
        _score_clip(30.0, t1c + 0.2, score=0.85),
        _score_clip(60.0, t2c + 0.2, score=0.80, summary="bonus spin"),
    ]

    out_off, _ = _run_spoken_stage(
        tmp_path, monkeypatch, words, copy.deepcopy(clips),
        autoclip_opts={"tighten": False, "min_length_s": 8.0, "max_clips": 3},
        edits=edits, run_tag="story_off",
    )
    out_on, client_on = _run_spoken_stage(
        tmp_path, monkeypatch, words, copy.deepcopy(clips),
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        edits=edits, run_tag="story_on",
    )

    story_off = [u for u in out_off["units"].values() if u["kind"] == "storyline"][0]
    story_on = [u for u in out_on["units"].values() if u["kind"] == "storyline"][0]
    singles_on = [u for u in out_on["units"].values() if u["kind"] == "single"]
    assert len(singles_on) == 1
    assert singles_on[0]["tightening"]["cuts_n"] >= 1

    assert story_on["kind"] == "storyline"
    assert story_on["segments"] == story_off["segments"]
    # Internal 1.10 s pauses inside storyline segments are NOT tightened!
    assert story_on["duration"] == pytest.approx(story_off["duration"])
    assert "tightening" not in story_on
    assert "keep_ranges" not in story_on

    # Storyline block in planning prompt does not carry single-unit [pause p...] tighten markers.
    plan_prompts = [
        p
        for p, s in client_on.calls
        if "sendability" in (s.get("properties") or {})
        or "sendability" in (((s.get("properties") or {}).get("clips", {}).get("items") or {}).get("properties") or {})
    ]
    assert plan_prompts
    for block in re.split(r"(?====\s*Clip\s+\d+)", plan_prompts[0]):
        if "storyline" in block.lower():
            assert "[pause p" not in block
