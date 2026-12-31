"""Unit and stage tests for Section 2: tighten.clamp_long_words(words, curve).

Written from ROUND-SPEC.md only.
"""

from __future__ import annotations

import copy
import importlib
import json

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_tighten_stage import (
    BRIEF_TEXT,
    CLEAN_FOLLOW,
    CLEAN_FOURTH,
    CLEAN_HOOK,
    CLEAN_THIRD,
    _FakeSpokenClient,
    _score_clip,
    make_sentence,
)


def _tighten():
    return importlib.import_module("publikclip_pipeline.autoclip_profile.tighten")


def _make_curve(
    duration: float,
    *,
    grid_sec: float = 0.1,
    default_rms: float = 0.0,
    spans: list[tuple[float, float, float]] = (),
) -> dict:
    n = int(round(duration / grid_sec))
    rms = [default_rms] * n
    for s, e, val in spans:
        lo = max(0, int(s / grid_sec) - 1)
        hi = min(n, int(e / grid_sec) + 2)
        for i in range(lo, hi):
            mid = (i + 0.5) * grid_sec
            if s <= mid < e:
                rms[i] = val
    return {"grid_sec": grid_sec, "rms": rms}


def _curve_for_words(
    words: list[dict],
    duration: float,
    *,
    silent_overrides: list[tuple[float, float]] = (),
    grid_sec: float = 0.1,
) -> dict:
    """Loud (0.1) over words (merging micro-gaps < 0.25 s), silent (0.0) in gaps and silent_overrides."""
    n = int(duration / grid_sec) + 20
    rms = [0.0] * n
    intervals: list[tuple[float, float]] = []
    for w in words:
        ws, we = float(w["start"]), float(w["end"])
        if intervals and ws - intervals[-1][1] < 0.25:
            intervals[-1] = (intervals[-1][0], max(intervals[-1][1], we))
        else:
            intervals.append((ws, we))
    for a, b in intervals:
        lo = max(0, int(a / grid_sec) - 1)
        hi = min(n, int(b / grid_sec) + 2)
        for i in range(lo, hi):
            mid = (i + 0.5) * grid_sec
            if a <= mid <= b:
                rms[i] = 0.1
    for a, b in silent_overrides:
        lo = max(0, int(a / grid_sec) - 1)
        hi = min(n, int(b / grid_sec) + 2)
        for i in range(lo, hi):
            mid = (i + 0.5) * grid_sec
            if a <= mid < b:
                rms[i] = 0.0
    return {
        "rms": rms,
        "grid_sec": grid_sec,
        "arousal": list(rms),
        "arousal_grid_sec": grid_sec,
    }


def _run_stage_with_curve(
    tmp_path,
    monkeypatch,
    words: list[dict],
    clips: list[dict],
    curve_data: dict | None,
    *,
    autoclip_opts: dict | None = None,
    run_tag: str = "run",
) -> tuple[dict, _FakeSpokenClient]:
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    client = _FakeSpokenClient()
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))

    media = sub / "game_show.mp4"
    media.write_bytes(b"")
    duration = max(max(c["end"] for c in clips) + 5.0, 45.0)
    events_prior: dict = {"timeline": []}
    if curve_data is not None:
        curves = sub / "curves.json"
        curves.write_text(json.dumps(curve_data))
        events_prior["curves_path"] = str(curves)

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
        "events": events_prior,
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


# ---------------------------------------------------------------------------
# Constants and public export
# ---------------------------------------------------------------------------


def test_section2_constants_and_export():
    t = _tighten()
    assert t.LONG_WORD_S == 1.0
    assert t.MIN_WORD_S == 0.3
    assert hasattr(t, "clamp_long_words")


# ---------------------------------------------------------------------------
# Pure unit tests for clamp_long_words
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "curve",
    [
        None,
        {},
        {"grid_sec": 0.1, "rms": []},
        {"grid_sec": 0.0, "rms": [0.0] * 100},
    ],
    ids=["none", "empty_dict", "empty_rms", "zero_grid"],
)
def test_clamp_long_words_no_curve_returns_unchanged_copies(curve):
    t = _tighten()
    words = [
        {"word": "seconds?", "start": 10.0, "end": 15.6, "speaker": 0, "_seg": 1},
        {"word": "Next", "start": 15.6, "end": 16.0, "speaker": 0, "_seg": 1},
    ]
    snap = copy.deepcopy(words)
    out = t.clamp_long_words(words, curve)

    assert out == snap
    assert out is not words
    assert out[0] is not words[0]
    assert "clamped_from" not in out[0]

    # Mutating returned dicts never mutates input.
    out[0]["end"] = 99.0
    assert words == snap


def test_clamp_long_words_empty_list():
    t = _tighten()
    curve = _make_curve(5.0, default_rms=0.0)
    assert t.clamp_long_words([], curve) == []


def test_clamp_long_words_real_case_a_seconds_word_and_pause_cut():
    t = _tighten()
    # Real case A: word 1043.517 to 1049.119, curve loud until 1045.3 and silent after;
    # next word starts at 1049.119.
    words = [
        {"word": "twenty", "start": 1043.0, "end": 1043.45, "speaker": 0, "_seg": 0},
        {"word": "seconds?", "start": 1043.517, "end": 1049.119, "speaker": 0, "_seg": 0, "prob": 0.94},
        {"word": "Watch", "start": 1049.119, "end": 1049.5, "speaker": 0, "_seg": 1},
        {"word": "now.", "start": 1049.55, "end": 1055.0, "speaker": 0, "_seg": 1},
    ]
    orig = copy.deepcopy(words)
    curve = _make_curve(
        1060.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[
            (1043.0, 1045.3, 0.1),
            (1049.1, 1055.0, 0.1),
        ],
    )

    clamped = t.clamp_long_words(words, curve)
    # Input is never mutated.
    assert words == orig
    assert clamped is not words

    # "seconds?" is pulled back to 1045.3 with clamped_from recorded and metadata preserved.
    w_sec = clamped[1]
    assert w_sec["start"] == pytest.approx(1043.517)
    assert w_sec["end"] == pytest.approx(1045.3)
    assert w_sec["clamped_from"] == pytest.approx(1049.119)
    assert w_sec["speaker"] == 0 and w_sec["_seg"] == 0 and w_sec["prob"] == 0.94

    # Short words are unchanged and have no clamped_from key.
    assert "clamped_from" not in clamped[0]
    assert "clamped_from" not in clamped[2]

    # Pause finder now sees the ~3.8 s gap and plan_cuts cuts it.
    pauses = t.find_pauses(clamped, 1043.0, 1055.0)
    assert len(pauses) == 1
    assert pauses[0].start == pytest.approx(1045.3)
    assert pauses[0].end == pytest.approx(1049.119)
    assert pauses[0].dur == pytest.approx(3.819, abs=0.01)

    plan = t.plan_cuts(pauses, 1043.0, 1055.0, curve=curve)
    assert plan.pauses[0].kept is False
    assert plan.pauses[0].why == "cut"
    assert len(plan.cuts) == 1
    assert list(plan.cuts[0]) == pytest.approx([1045.42, 1048.999], abs=0.01)

    # Remapped caption for "seconds?" ends at the clamped end (duration ~1.783 s, not 5.602 s).
    remapped = t.remap_words(clamped, plan)
    sec_out = [w for w in remapped if w["word"] == "seconds?"][0]
    assert sec_out["end"] - sec_out["start"] == pytest.approx(1045.3 - 1043.517, abs=0.01)


def test_clamp_long_words_duration_boundary_1_0s():
    t = _tighten()
    # Exact 1.0 s word (2.0..3.0) with silent tail -> NOT clamped (<= LONG_WORD_S).
    # 0.8 s word (0.0..0.8) with silent tail -> NOT clamped.
    # 1.05 s word (4.0..5.05) with silent tail 4.5..5.05 -> IS clamped to 4.5.
    words = [
        {"word": "short", "start": 0.0, "end": 0.8},
        {"word": "exact", "start": 2.0, "end": 3.0},
        {"word": "over", "start": 4.0, "end": 5.05},
    ]
    curve = _make_curve(
        6.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[(0.0, 0.3, 0.1), (2.0, 2.4, 0.1), (4.0, 4.5, 0.1)],
    )
    out = t.clamp_long_words(words, curve)

    assert out[0]["end"] == pytest.approx(0.8)
    assert "clamped_from" not in out[0]
    assert out[1]["end"] == pytest.approx(3.0)
    assert "clamped_from" not in out[1]
    assert out[2]["end"] == pytest.approx(4.5)
    assert out[2]["clamped_from"] == pytest.approx(5.05)


def test_clamp_long_words_min_word_s_03_floor():
    t = _tighten()
    # Spec section 1: the first silent stretch whose END is after start + MIN_WORD_S;
    # new end = max(stretch start, start + MIN_WORD_S). A word never ends before start + 0.3.
    # Word 1: completely silent 2.0 s word (5.0..7.0): stretch [5.0, 7.0] ends after 5.3 -> end max(5.0, 5.3) = 5.3.
    # Word 2: loud only for 0.2 s (10.0..10.2), silent 10.2..12.0: stretch ends after 10.3 -> end max(10.2, 10.3) = 10.3.
    # Word 3: loud for 0.5 s (15.0..15.5), silent 15.5..17.0: stretch starts after 15.3 -> end 15.5.
    words = [
        {"word": "ghost", "start": 5.0, "end": 7.0},
        {"word": "brief", "start": 10.0, "end": 12.0},
        {"word": "normal", "start": 15.0, "end": 17.0},
    ]
    curve = _make_curve(
        18.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[(10.0, 10.2, 0.1), (15.0, 15.5, 0.1)],
    )
    out = t.clamp_long_words(words, curve)

    assert out[0]["end"] == pytest.approx(5.3)
    assert out[0]["clamped_from"] == pytest.approx(7.0)
    assert out[1]["end"] == pytest.approx(10.3)
    assert out[1]["clamped_from"] == pytest.approx(12.0)
    assert out[2]["end"] == pytest.approx(15.5)
    assert out[2]["clamped_from"] == pytest.approx(17.0)


def test_clamp_long_words_silence_starting_02s_in_ends_word_at_start_plus_03():
    t = _tighten()
    # Spec section 1: a silence that begins before start + MIN_WORD_S is not ignored;
    # a long word whose silence starts 0.2 s after its start ends at start + 0.3.
    words = [{"word": "early", "start": 30.0, "end": 33.0}]
    curve = _make_curve(
        36.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(30.2, 33.0, 0.0)],
    )
    out = t.clamp_long_words(words, curve)

    assert out[0]["end"] == pytest.approx(30.3)
    assert out[0]["clamped_from"] == pytest.approx(33.0)
    assert out[0]["start"] == pytest.approx(30.0)


def test_clamp_long_words_requires_silent_stretch_reaching_end_within_one_frame():
    t = _tighten()
    words = [
        # Silent run 10.5..12.0 starts at 10.5 >= 10.3 -> clamped to 10.5.
        {"word": "edge_ok", "start": 10.0, "end": 12.05},
        # Silent run in the middle (14.5..16.0), loud tail 16.0..17.0 -> clamped to 14.5 under first-silence rule.
        {"word": "mid_silent", "start": 14.0, "end": 17.0},
        # Silent tail only 0.2 s (< MIN_SILENT_RUN_S = 0.3) -> NOT clamped.
        {"word": "short_tail", "start": 18.0, "end": 20.0},
        # Silent tail with a 0.1 s blip inside (21.6..22.5 silent, 22.5..22.6 loud, 22.6..24.0 silent) -> clamped to 21.6.
        {"word": "blipped_tail", "start": 21.0, "end": 24.0},
    ]
    curve = _make_curve(
        26.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[
            (10.0, 10.5, 0.1),
            (12.0, 12.3, 0.1),
            (14.0, 14.5, 0.1),
            (16.0, 17.0, 0.1),
            (18.0, 19.8, 0.1),
            (21.0, 21.6, 0.1),
            (22.5, 22.6, 0.1),
        ],
    )
    out = t.clamp_long_words(words, curve)

    assert out[0]["end"] == pytest.approx(10.5)
    assert out[0]["clamped_from"] == pytest.approx(12.05)

    assert out[1]["end"] == pytest.approx(14.5)
    assert out[1]["clamped_from"] == pytest.approx(17.0)

    assert out[2]["end"] == pytest.approx(20.0)
    assert "clamped_from" not in out[2]

    assert out[3]["end"] == pytest.approx(21.6)
    assert out[3]["clamped_from"] == pytest.approx(24.0)


# ---------------------------------------------------------------------------
# Stage integration tests (with controls)
# ---------------------------------------------------------------------------


def _build_real_case_a_clip() -> tuple[list[dict], dict, list[dict]]:
    """Spoken clip containing the real case A long word 'seconds?' (1043.517..1049.119)
    loud until 1045.3 and silent after, with the next word immediately at 1049.119."""
    s1, t1 = make_sentence(CLEAN_HOOK, 1037.8)
    # Place "Give me twenty seconds?" ending with the 5.6 s stretched word.
    pre = [
        {"word": "Give", "start": 1042.50, "end": 1042.75, "_seg": 0},
        {"word": "me", "start": 1042.80, "end": 1043.00, "_seg": 0},
        {"word": "twenty", "start": 1043.05, "end": 1043.45, "_seg": 0},
        {"word": "seconds?", "start": 1043.517, "end": 1049.119, "_seg": 0},
    ]
    assert t1 < 1042.45
    s2, t2 = make_sentence(CLEAN_FOLLOW, 1049.119)
    s3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 0.10, 4))
    s4, t4 = make_sentence(CLEAN_FOURTH, round(t3 + 0.10, 4))
    words = s1 + pre + s2 + s3 + s4
    clip_end = round(t4 + 0.2, 4)
    curve = _curve_for_words(words, clip_end + 5.0, silent_overrides=[(1045.3, 1049.1)])
    return words, curve, [_score_clip(1037.8, clip_end)]


def test_stage_clamps_long_word_real_case_a_finds_pause_and_tightens(tmp_path, monkeypatch):
    words, curve, clips = _build_real_case_a_clip()
    out, client = _run_stage_with_curve(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="case_a_on",
    )
    unit = out["units"]["0"]
    pauses = unit["tightening"]["pauses"]
    # The clamped word creates the ~3.8 s pause [1045.3, 1049.119] and cuts it.
    clamped_pauses = [p for p in pauses if abs(p["start"] - 1045.3) < 0.15 and abs(p["end"] - 1049.119) < 0.15]
    assert len(clamped_pauses) == 1, pauses
    assert clamped_pauses[0]["kept"] is False
    assert clamped_pauses[0]["why"] == "cut"
    assert clamped_pauses[0]["dur"] == pytest.approx(3.819, abs=0.05)
    assert unit["tightening"]["cuts_n"] >= 1
    assert unit["tightening"]["removed_s"] >= 3.4
    assert unit["duration"] < (unit["end"] - unit["start"]) - 3.4

    # Planner prompt sees the pause marker created by clamping.
    plan_prompts = [
        p
        for p, s in client.calls
        if "sendability" in (s.get("properties") or {})
        or "sendability" in (((s.get("properties") or {}).get("clips", {}).get("items") or {}).get("properties") or {})
    ]
    assert plan_prompts
    assert "[pause p" in plan_prompts[0]
    assert "3.8s]" in plan_prompts[0]


def test_stage_clamps_opening_long_word_before_hooks_and_captions(tmp_path, monkeypatch):
    # Opening word spans 10.00..11.80 (1.80 s > 1.0 s), loud 10.00..10.30, silent 10.30..11.80.
    # Next words "GOLDEN VAULT" sit at 11.80..12.45:
    # - Without clamping, no pause exists and "VAULT" (12.15..12.45) is past 2.0 s.
    # - With clamping before hooks/pauses/captions, word ends at 10.30, pause [10.30, 11.80]
    #   is found and cut (removing 1.26 s), opening_tightened is True, and "GOLDEN VAULT"
    #   moves into the first 2 s of output-time captions sent to the muted pass.
    w_head = [
        {"word": "Nobody", "start": 10.00, "end": 11.80, "_seg": 0},
        {"word": "GOLDEN", "start": 11.80, "end": 12.10, "_seg": 0},
        {"word": "VAULT", "start": 12.15, "end": 12.45, "_seg": 0},
        {"word": "opened", "start": 12.50, "end": 12.80, "_seg": 0},
        {"word": "for", "start": 12.85, "end": 13.05, "_seg": 0},
        {"word": "ten", "start": 13.10, "end": 13.35, "_seg": 0},
        {"word": "thousand", "start": 13.40, "end": 13.80, "_seg": 0},
        {"word": "dollars!", "start": 13.85, "end": 14.25, "_seg": 0},
    ]
    s2, t2 = make_sentence(CLEAN_FOLLOW, 14.35)
    s3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 0.10, 4))
    s4, t4 = make_sentence(CLEAN_FOURTH, round(t3 + 0.10, 4))
    words = w_head + s2 + s3 + s4
    clip_end = round(t4 + 0.2, 4)
    curve = _curve_for_words(words, clip_end + 5.0, silent_overrides=[(10.3, 11.8)])

    out, client = _run_stage_with_curve(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, clip_end)],
        curve,
        # HS1: separate muted-rewrite pass runs when info_card is switched on.
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "info_card": True},
        run_tag="open_clamp",
    )
    unit = out["units"]["0"]
    assert unit["tightening"]["cuts_n"] == 1
    assert unit["tightening"]["pauses"][0]["start"] == pytest.approx(10.3, abs=0.05)
    assert unit["tightening"]["pauses"][0]["end"] == pytest.approx(11.8, abs=0.05)
    assert unit["hook"]["opening_tightened"] is True
    assert unit["hook"]["reanchored"] is False

    muted_prompts = [
        p
        for p, s in client.calls
        if "understandable" in (((s.get("properties") or {}).get("clips", {}).get("items") or {}).get("properties") or {})
    ]
    assert len(muted_prompts) == 1
    assert "GOLDEN VAULT" in muted_prompts[0]


def test_stage_control_tightening_off_does_not_clamp_long_word(tmp_path, monkeypatch):
    words, curve, clips = _build_real_case_a_clip()
    out, _ = _run_stage_with_curve(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        run_tag="case_a_off",
    )
    unit = out["units"]["0"]
    assert "tightening" not in unit
    assert "keep_ranges" not in unit
    assert unit["duration"] == pytest.approx(unit["end"] - unit["start"], abs=0.02)


def test_stage_control_no_curve_does_not_clamp_long_word(tmp_path, monkeypatch):
    words, _curve, clips = _build_real_case_a_clip()
    out, _ = _run_stage_with_curve(
        tmp_path,
        monkeypatch,
        words,
        clips,
        {},
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="case_a_no_curve",
    )
    unit = out["units"]["0"]
    # Without a curve, the 5.6 s word is not clamped, so no ~3.8 s pause exists.
    assert unit["tightening"]["cuts_n"] == 0
    assert unit["tightening"]["removed_s"] == 0.0
