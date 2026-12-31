"""Stage tests for Section 5: the opening checked on the tightened timeline.

Written from ROUND-SPEC.md only.
"""

from __future__ import annotations

import copy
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
    _clean_four_sentences,
    _score_clip,
    make_sentence,
)


def _fast_build_curves(
    words: list[dict],
    duration: float,
    *,
    loud_spans: list[tuple[float, float, float]] = (),
    grid_sec: float = 0.1,
) -> dict:
    """Fast 0.1 s RMS/arousal curve builder: speech is -20 dBFS (0.1), gaps >= 0.25 s are silent (0.0)."""
    n_frames = int(duration / grid_sec) + 20
    rms = [0.0] * n_frames
    speech_intervals: list[tuple[float, float]] = []
    for w in words:
        ws, we = float(w["start"]), float(w["end"])
        if speech_intervals and ws - speech_intervals[-1][1] < 0.25:
            speech_intervals[-1] = (speech_intervals[-1][0], max(speech_intervals[-1][1], we))
        else:
            speech_intervals.append((ws, we))

    for a, b in speech_intervals:
        lo = max(0, int(a / grid_sec) - 1)
        hi = min(n_frames, int(b / grid_sec) + 2)
        for i in range(lo, hi):
            mid = (i + 0.5) * grid_sec
            if a <= mid <= b:
                rms[i] = 0.1

    for a, b, amp in loud_spans:
        lo = max(0, int(a / grid_sec) - 1)
        hi = min(n_frames, int(b / grid_sec) + 2)
        for i in range(lo, hi):
            mid = (i + 0.5) * grid_sec
            if a <= mid <= b:
                rms[i] = max(rms[i], amp)

    return {
        "rms": rms,
        "grid_sec": grid_sec,
        "arousal": list(rms),
        "arousal_grid_sec": grid_sec,
    }


def _run_opening_stage(
    tmp_path,
    monkeypatch,
    asr_segments: list[dict],
    clips: list[dict],
    *,
    autoclip_opts: dict | None = None,
    events: list[dict] | None = None,
    loud_spans: list[tuple[float, float, float]] = (),
    curve_override: dict | None = None,
    no_curve: bool = False,
    run_tag: str = "run",
) -> dict:
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    client = _FakeSpokenClient()
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))

    media = sub / "game_show.mp4"
    media.write_bytes(b"")
    all_words = [w for seg in asr_segments for w in seg["words"]]
    duration = max(max(c["end"] for c in clips) + 5.0, 45.0)

    events_prior: dict = {"timeline": list(events or [])}
    if not no_curve:
        curves = sub / "curves.json"
        if curve_override is not None:
            curves.write_text(json.dumps(curve_override))
        else:
            curves.write_text(json.dumps(_fast_build_curves(all_words, duration, loud_spans=loud_spans)))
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

    word_end = float(all_words[-1]["end"]) if all_words else duration
    prior = {
        "ingest": {
            "media_path": str(media),
            "title": "Game Show Live",
            "probe": {"duration_sec": duration, "width": 1280, "height": 720},
        },
        "asr": {
            "mode": "speech",
            "segments": asr_segments,
            "word_count": len(all_words),
        },
        "diarize": {
            "segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": all_words}],
        },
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
    return AutoclipStage().run(ctx)


def _real_case_c_fixture() -> tuple[list[dict], list[dict]]:
    """Real case C from ROUND-SPEC.md:
    This 1038.38..1038.60, is 1038.78..1039.10, unbelievable. 1039.64..1040.52,
    Can 1041.64..1041.80, start 1038.375.
    ASR breaks segment across the 0.54 s pause (1039.10..1039.64), so untightened
    dead-air detection rejects the 1038.375 start and re-anchors to 'Can...'.
    """
    seg0_words = [
        {"word": "This", "start": 1038.38, "end": 1038.60},
        {"word": "is", "start": 1038.78, "end": 1039.10},
    ]
    can_rest, t_can = make_sentence(
        "nobody guess the final box yet for ten thousand dollars?",
        1041.85,
        seg=1,
    )
    s2, t2 = make_sentence(CLEAN_FOLLOW, round(t_can + 0.10, 4), seg=1)
    s3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 0.10, 4), seg=1)
    s4, t4 = make_sentence(CLEAN_FOURTH, round(t3 + 0.10, 4), seg=1)
    seg1_words = [
        {"word": "unbelievable.", "start": 1039.64, "end": 1040.52},
        {"word": "Can", "start": 1041.64, "end": 1041.80},
        *[{k: v for k, v in w.items() if k != "_seg"} for w in can_rest + s2 + s3 + s4],
    ]
    segments = [
        {"start": 1038.38, "end": 1039.10, "words": seg0_words},
        {"start": 1039.64, "end": t4, "words": seg1_words},
    ]
    clips = [_score_clip(1038.375, round(t4 + 0.2, 4))]
    return segments, clips


# ---------------------------------------------------------------------------
# Real case C: 0.54 s opening gap cut, 1.12 s gap cut, start kept
# ---------------------------------------------------------------------------


def test_opening_real_case_c_054s_gap_cut_and_start_kept(tmp_path, monkeypatch):
    # Real case C has two silent opening gaps (0.54 s at 1039.10..1039.64 and 1.12 s at
    # 1040.52..1041.64), producing two cuts inside the first 5 s of output (0.845 s and 1.965 s).
    # With OPENING_MAX_CUTS = 1, start 1038.375 fails choppy_opening and re-anchors to "Can" (1041.64).
    segments, clips = _real_case_c_fixture()
    out = _run_opening_stage(
        tmp_path,
        monkeypatch,
        segments,
        clips,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="case_c_on",
    )

    assert out["order"] == [0]
    assert "0" not in out["rejected"]
    unit = out["units"]["0"]

    assert unit["hook"]["reanchored"] is True
    assert unit["hook"]["reanchor_reason"] == "choppy_opening"
    assert unit["hook"]["original_start"] == pytest.approx(1038.375, abs=0.05)
    assert unit["start"] >= 1041.60
    assert unit["hook"]["opening_cuts"] == 0
    assert unit["tightening"]["cuts_n"] == 0


def test_opening_control_real_case_c_tightening_off_reanchors(tmp_path, monkeypatch):
    segments, clips = _real_case_c_fixture()
    out = _run_opening_stage(
        tmp_path,
        monkeypatch,
        segments,
        clips,
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        run_tag="case_c_off",
    )
    unit = out["units"]["0"]
    assert unit["hook"]["reanchored"] is True
    assert unit["start"] >= 1041.60
    assert "tightening" not in unit
    assert "keep_ranges" not in unit


# ---------------------------------------------------------------------------
# Shorter opening gap (0.3..0.54 s): saved vs sound-not-cut
# ---------------------------------------------------------------------------


def _short_045s_opening_fixture() -> tuple[list[dict], list[dict]]:
    clean_words, clean_end = _clean_four_sentences(2.0)
    # Clip 1 [40.0, 48.4] with min_length_s=8.0:
    # "Wait." at 40.00..40.25 + 0.45 s silent gap [40.25..40.70] + 7.65 s of speech to 48.35.
    # Re-anchoring to 40.70 leaves 7.70 s < 8.0 s -> rejected when tighten=False.
    # Tightening cuts [40.37, 40.58] (removes 0.21 s), leaving 8.19 s >= 8.0 s and
    # shrinking the opening gap to 0.24 s <= 0.40 s -> accepted at 40.0!
    d0, _ = make_sentence("Wait.", 40.0)
    d1, td1 = make_sentence(CLEAN_HOOK, 40.70)
    d2, td2 = make_sentence(
        "Pick one single number right now before the buzzer stops!",
        round(td1 + 0.10, 4),
    )
    clip1_end = round(td2 + 0.05, 4)
    assert 7.45 < (clip1_end - 40.70) < 7.95
    assert clip1_end - 40.0 >= 8.25

    all_words = clean_words + d0 + d1 + d2
    segments = [{"start": 0.0, "end": clip1_end, "words": all_words}]
    clips = [
        _score_clip(2.0, clean_end + 0.2, score=0.9),
        _score_clip(40.0, clip1_end, score=0.85),
    ]
    return segments, clips


def test_opening_control_short_045s_gap_tightening_off_rejected(tmp_path, monkeypatch):
    segments, clips = _short_045s_opening_fixture()
    out_off = _run_opening_stage(
        tmp_path,
        monkeypatch,
        segments,
        clips,
        autoclip_opts={"tighten": False, "min_length_s": 8.0},
        run_tag="short_off",
    )
    assert "1" in out_off["rejected"]
    assert "dead_air_first_2s" in out_off["rejected"]["1"]["reasons"]


def test_opening_short_045s_gap_saved_from_rejection(tmp_path, monkeypatch):
    segments, clips = _short_045s_opening_fixture()
    out_on = _run_opening_stage(
        tmp_path,
        monkeypatch,
        segments,
        clips,
        autoclip_opts={"tighten": True, "min_length_s": 8.0},
        run_tag="short_on",
    )
    assert "1" not in out_on["rejected"]
    assert 1 in out_on["order"]
    u1 = out_on["units"]["1"]
    assert u1["start"] == pytest.approx(40.0, abs=0.05)
    assert u1["hook"]["opening_tightened"] is True
    assert u1["hook"]["reanchored"] is False
    assert u1["tightening"]["cuts_n"] == 1


def test_opening_short_gap_that_is_sound_is_not_cut_and_reanchors(tmp_path, monkeypatch):
    # 0.48 s opening gap [10.25..10.73] filled with -20 dBFS sound (not silence):
    # tightening cannot cut it -> dead air stays -> today's re-anchor rules apply.
    s0, _ = make_sentence("Wait.", 10.0)
    rest, end_t = _clean_four_sentences(10.73)
    words = s0 + rest
    segments = [{"start": 0.0, "end": end_t, "words": words}]

    out = _run_opening_stage(
        tmp_path,
        monkeypatch,
        segments,
        [_score_clip(10.0, end_t + 0.2)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        loud_spans=[(10.0, 11.0, 0.1)],
        run_tag="sound_open",
    )
    unit = out["units"]["0"]
    assert unit["hook"]["reanchored"] is True
    assert unit["start"] >= 10.70
    assert unit["hook"]["opening_tightened"] is False


# ---------------------------------------------------------------------------
# Partially silent opening gaps: dead air removed vs dead air still remaining
# ---------------------------------------------------------------------------


def test_opening_partial_cut_removes_dead_air_and_keeps_start(tmp_path, monkeypatch):
    # Opening pause [10.25, 11.15] (0.90 s): loud 10.25..10.40 (0.15 s, > 1 frame at 0.1 s),
    # silent 10.40..11.15 (0.75 s). Partial cut removes [10.45, 11.03] (0.58 s), shrinking
    # the gap on the tightened timeline to 0.32 s <= 0.40 s -> start 10.0 is kept!
    s0, _ = make_sentence("Wait.", 10.0)
    rest, end_t = _clean_four_sentences(11.15)
    words = s0 + rest
    segments = [{"start": 0.0, "end": end_t, "words": words}]

    out = _run_opening_stage(
        tmp_path,
        monkeypatch,
        segments,
        [_score_clip(10.0, end_t + 0.2)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        loud_spans=[(10.0, 10.39, 0.3)],
        run_tag="partial_open_ok",
    )
    unit = out["units"]["0"]
    assert unit["start"] == pytest.approx(10.0, abs=0.05)
    assert unit["hook"]["opening_tightened"] is True
    assert unit["hook"]["reanchored"] is False
    assert unit["tightening"]["cuts_n"] == 1
    assert unit["tightening"]["pauses"][0]["why"] == "cut_partial"


def test_opening_partial_cut_leaving_dead_air_still_reanchors(tmp_path, monkeypatch):
    # Opening pause [10.25, 11.75] (1.50 s): loud 10.25..10.85 (0.60 s), silent 10.85..11.75 (0.90 s).
    # Partial cut removes ~0.73 s, leaving ~0.77 s > 0.40 s dead air -> re-anchor rules apply!
    s0, _ = make_sentence("Wait.", 10.0)
    rest, end_t = _clean_four_sentences(11.75)
    words = s0 + rest
    segments = [{"start": 0.0, "end": end_t, "words": words}]

    out = _run_opening_stage(
        tmp_path,
        monkeypatch,
        segments,
        [_score_clip(10.0, end_t + 0.2)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        loud_spans=[(10.0, 10.84, 0.1)],
        run_tag="partial_open_reanchor",
    )
    unit = out["units"]["0"]
    assert unit["hook"]["reanchored"] is True
    assert unit["start"] >= 11.70
    assert unit["hook"]["opening_tightened"] is False


# ---------------------------------------------------------------------------
# Control: no curve behaves as before
# ---------------------------------------------------------------------------


def test_opening_control_no_curve_behaves_as_before(tmp_path, monkeypatch):
    s0, _ = make_sentence("Wait.", 10.0)
    rest, end_t = _clean_four_sentences(11.70)
    words = s0 + rest
    segments = [{"start": 0.0, "end": end_t, "words": words}]
    clips = [_score_clip(10.0, end_t + 0.2)]

    out_on = _run_opening_stage(
        tmp_path,
        monkeypatch,
        segments,
        copy.deepcopy(clips),
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        no_curve=True,
        run_tag="noc_on",
    )
    u_on = out_on["units"]["0"]
    assert u_on["start"] == pytest.approx(10.0, abs=0.05)
    assert u_on["hook"]["opening_tightened"] is True
    assert u_on["hook"]["reanchored"] is False
    assert u_on["tightening"]["cuts_n"] == 1
    assert u_on["tightening"]["pauses"][0]["why"] == "cut"

    out_off = _run_opening_stage(
        tmp_path,
        monkeypatch,
        segments,
        copy.deepcopy(clips),
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        no_curve=True,
        run_tag="noc_off",
    )
    u_off = out_off["units"]["0"]
    assert u_off["hook"]["reanchored"] is True
    assert u_off["start"] >= 11.65
    assert "tightening" not in u_off
