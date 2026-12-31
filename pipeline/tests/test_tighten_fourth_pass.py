"""Tests for gap tightening, fourth pass (Sections 1 to 3 and expected real case).

Written from ROUND-SPEC.md only.
"""

from __future__ import annotations

import copy
import json
import re
import subprocess
from pathlib import Path

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import hook as hook_mod
from publikclip_pipeline.autoclip_profile import stage as stage_mod
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.captions import ass as ass_mod
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin, renderer
from publikclip_pipeline.render.stage import RenderStage
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_tighten_partial import _make_curve, _make_words, _tighten
from tests.test_tighten_render import _FixedStage, _WindowCameraStage, _parse_ass_time
from tests.test_tighten_stage import (
    BRIEF_TEXT,
    CLEAN_FOLLOW,
    CLEAN_FOURTH,
    CLEAN_HOOK,
    CLEAN_THIRD,
    SECOND_FOLLOW,
    SECOND_HOOK,
    SECOND_THIRD,
    _FakeSpokenClient,
    _clean_four_sentences,
    _score_clip,
    make_sentence,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _curve_with_arousal(curve: dict) -> dict:
    out = dict(curve)
    out.setdefault("arousal", list(out["rms"]))
    out.setdefault("arousal_grid_sec", out["grid_sec"])
    return out


def _writer_fixed_tail_s(preset_name: str = "beast") -> float:
    """Return the fixed tail speech_captions adds to a chunk's last word (HS12: STAY_S = 0.25 s)."""
    from publikclip_pipeline.autoclip_profile import speech_captions
    return float(speech_captions.STAY_S)


def _ass_caption_events(ass_path: Path) -> list[tuple[float, float, str]]:
    """Parse spoken-caption Dialogue layer-0 lines as (start_s, end_s, plain_text)."""
    doc = ass_path.read_text(encoding="utf-8")
    in_events = False
    start_idx = 1
    end_idx = 2
    text_idx = 9
    events: list[tuple[float, float, str]] = []
    for line in doc.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_events = stripped.lower() == "[events]"
            continue
        if in_events and stripped.startswith("Format:"):
            cols = [c.strip().lower() for c in stripped[len("Format:"):].split(",")]
            start_idx = cols.index("start")
            end_idx = cols.index("end")
            text_idx = cols.index("text")
            continue
        if not line.startswith("Dialogue: 0,"):
            continue
        fields = line.split(",", text_idx)
        plain = re.sub(r"\{[^}]*\}", "", fields[text_idx]).strip()
        events.append((_parse_ass_time(fields[start_idx]), _parse_ass_time(fields[end_idx]), plain))
    return events


def _max_caption_end_for_token(ass_path: Path, token: str) -> float:
    needle = token.upper()
    ends = [end for _start, end, text in _ass_caption_events(ass_path) if needle in text.upper()]
    assert ends, f"token {token!r} not found in captions at {ass_path}"
    return max(ends)


def _run_stage(
    tmp_path: Path,
    monkeypatch,
    words: list[dict],
    clips: list[dict],
    curve_data: dict | None,
    *,
    events: list[dict] | None = None,
    keep_pauses: list[str] | None = None,
    edits: list[dict] | None = None,
    autoclip_opts: dict | None = None,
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
    events_prior: dict = {"timeline": list(events or [])}
    if curve_data is not None:
        curves = sub / "curves.json"
        curves.write_text(json.dumps(_curve_with_arousal(curve_data) if curve_data else {}))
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


def _run_stage_and_render_captions(
    tmp_path: Path,
    monkeypatch,
    words: list[dict],
    clips: list[dict],
    curve_data: dict | None,
    *,
    events: list[dict] | None = None,
    keep_pauses: list[str] | None = None,
    autoclip_opts: dict | None = None,
    run_tag: str = "render_run",
) -> dict:
    """Run AutoclipStage + RenderStage to produce the real unit .ass caption file
    without requiring an ffmpeg binary with libass."""
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    client = _FakeSpokenClient(keep_pauses=keep_pauses)
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    monkeypatch.setattr(ffmpeg_bin, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(ffmpeg_bin, "supports_captions", lambda: True)
    monkeypatch.setattr(
        renderer,
        "verify_output",
        lambda _out, expected_dur, *_a, **_k: {
            "ok": True,
            "streams": True,
            "duration": float(expected_dur),
            "width": 1080,
            "height": 1920,
        },
    )

    real_run = subprocess.run

    def fake_run(cmd, *a, **kw):
        if isinstance(cmd, (list, tuple)) and cmd and "ffmpeg" in Path(str(cmd[0])).name.lower():
            target = str(cmd[-1])
            if target and not target.startswith("-") and target != "-":
                p = Path(target)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"fake-video")
            is_pcm = "f32le" in [str(x) for x in cmd]
            empty = b"" if is_pcm else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=empty, stderr=empty)
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", fake_run)

    media = sub / "game_show.mp4"
    media.write_bytes(b"fake-source")
    duration = max(max(c["end"] for c in clips) + 5.0, 45.0)
    events_prior: dict = {"timeline": list(events or [])}
    if curve_data is not None:
        curves = sub / "curves.json"
        curves.write_text(json.dumps(_curve_with_arousal(curve_data) if curve_data else {}))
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
    stages = [
        _FixedStage(
            "ingest",
            {
                "media_path": str(media),
                "title": "Game Show Live",
                "probe": {"duration_sec": duration, "width": 1280, "height": 720},
            },
        ),
        _FixedStage(
            "asr",
            {
                "mode": "speech",
                "segments": [{"start": 0.0, "end": word_end, "words": words}],
                "word_count": len(words),
            },
        ),
        _FixedStage(
            "diarize",
            {"segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}]},
        ),
        _FixedStage("events", events_prior),
        _FixedStage(
            "candidates",
            {
                "candidates": [
                    {"start": c["start"], "end": c["end"], "curve_score": 0.85, "channel_scores": {}}
                    for c in clips
                ]
            },
        ),
        _FixedStage("score", {"clips": clips}),
        AutoclipStage(),
        _WindowCameraStage(shift_after_s=None),
        RenderStage(),
    ]
    stage_results = queue.run_stages(job, stages, lambda *_a: None)
    render_disk = json.loads((job.dir / "render.json").read_text())
    autoclip_data = stage_results["autoclip"]
    assert autoclip_data["order"], f"no unit accepted: rejected={autoclip_data.get('rejected')}"
    uid = str(autoclip_data["order"][0])
    unit = autoclip_data["units"][uid]
    outputs = [o for o in render_disk["data"]["outputs"] if not o.get("excluded")]
    assert len(outputs) == 1
    return {
        "autoclip": autoclip_data,
        "unit": unit,
        "output": outputs[0],
        "ass": Path(outputs[0]["ass"]),
        "preset": settings.caption_preset,
    }


def _make_plan(
    start: float,
    end: float,
    cuts: list[tuple[float, float]] = (),
):
    """Build a TightenPlan with the requested cuts via tighten.plan_cuts."""
    t = _tighten()
    if not cuts:
        return t.plan_cuts([], float(start), float(end))
    p_start = min(a for a, _b in cuts) - 0.5
    p_end = max(b for _a, b in cuts) + 0.5
    assert p_start > start and p_end < end
    pad = t.EDGE_PAD_S
    spans = [(a - pad, b + pad, 0.0) for a, b in cuts]
    curve = _make_curve(float(end) + 2.0, grid_sec=0.05, default_rms=0.1, spans=spans)
    words = _make_words([
        ("head", float(start), p_start),
        ("tail", p_end, float(end)),
    ])
    pauses = t.find_pauses(words, float(start), float(end))
    plan = t.plan_cuts(pauses, float(start), float(end), curve=curve)
    assert len(plan.cuts) == len(cuts), (plan.cuts, cuts)
    for got, want in zip(plan.cuts, cuts):
        assert list(got) == pytest.approx(list(want), abs=0.02), (plan.cuts, cuts)
    return plan


def _map_via_keep_ranges(t_src: float, keep_ranges: list[list[float]]) -> float:
    out = 0.0
    for a, b in keep_ranges:
        if t_src <= a:
            return out
        if t_src <= b:
            return out + (t_src - a)
        out += b - a
    return out


def _real_case_fixture(*, guys_start: float = 1051.941) -> tuple[list[dict], dict, list[dict]]:
    """Build the real-footage fixture: 'Can you give me 20 seconds?' with 'seconds?'
    spanning 1043.517..1049.119 (loud only until 1044.0), three silent runs inside
    1044.0..1051.5, and 'Guys,' followed by continuous speech to 1063.976."""
    opening = [
        {"word": "Can", "start": 1041.64, "end": 1041.80, "_seg": 0},
        {"word": "you", "start": 1041.80, "end": 1041.95, "_seg": 0},
        {"word": "give", "start": 1041.95, "end": 1042.20, "_seg": 0},
        {"word": "me", "start": 1042.20, "end": 1042.40, "_seg": 0},
        {"word": "20", "start": 1042.40, "end": 1043.50, "_seg": 0},
        {"word": "seconds?", "start": 1043.517, "end": 1049.119, "_seg": 0},
    ]
    guys = [{"word": "Guys,", "start": guys_start, "end": round(guys_start + 0.40, 4), "_seg": 0}]
    s1, t1 = make_sentence(CLEAN_HOOK, round(guys_start + 0.45, 4))
    s2, t2 = make_sentence(CLEAN_FOLLOW, round(t1 + 0.10, 4))
    s3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 0.10, 4))
    words = opening + guys + s1 + s2 + s3
    clip_end = max(1063.976, round(t3 + 0.20, 4))

    # Loud on opening speech through 1044.0, three silent runs matching the real footage
    # (~1044.0..1046.1, ~1047.1..1047.9, ~1050.0..1051.5) separated by loud noise islands,
    # then loud continuous speech from 1051.5 onward.
    curve = _make_curve(
        clip_end + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (1044.0, 1046.1, 0.0),
            (1047.1, 1047.9, 0.0),
            (1050.0, 1051.5, 0.0),
        ],
    )
    clips = [_score_clip(1041.636, clip_end)]
    return words, curve, clips


def _midclip_shortened_word_fixture() -> tuple[list[dict], dict, list[dict]]:
    """Clip starting at 1037.8 with 'seconds?' at 1043.517..1049.119 (after 5 s so not in
    the opening gate), loud until 1044.0, two silent runs cut by tightening."""
    s1, t1 = make_sentence(CLEAN_HOOK, 1037.8)
    assert t1 < 1042.45
    pre = [
        {"word": "Give", "start": 1042.50, "end": 1042.75, "_seg": 0},
        {"word": "me", "start": 1042.80, "end": 1043.00, "_seg": 0},
        {"word": "20", "start": 1043.05, "end": 1043.45, "_seg": 0},
        {"word": "seconds?", "start": 1043.517, "end": 1049.119, "_seg": 0},
    ]
    s2, t2 = make_sentence(CLEAN_FOLLOW, 1049.119)
    s3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 0.10, 4))
    s4, t4 = make_sentence(CLEAN_FOURTH, round(t3 + 0.10, 4))
    words = s1 + pre + s2 + s3 + s4
    clip_end = round(t4 + 0.2, 4)

    curve = _make_curve(
        clip_end + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (1044.0, 1046.5, 0.0),
            (1047.1, 1048.3, 0.0),
        ],
    )
    clips = [_score_clip(1037.8, clip_end)]
    return words, curve, clips


def _uncut_shortened_word_fixture() -> tuple[list[dict], dict, list[dict]]:
    """Clip with a shortened word ('seconds?' clamped via a 0.9 s silent run) whose
    resulting pause p1 is kept whole as planned (cuts_n == 0)."""
    s1, t1 = make_sentence(CLEAN_HOOK, 2.0)
    base = round(t1 + 0.10, 4)
    # Place 'seconds?' starting at an exact 0.1 s grid point (> 5 s into the clip).
    sec_start = round(base + 1.50, 1)
    assert sec_start - 2.0 > 5.0
    pre = [
        {"word": "Give", "start": base, "end": round(base + 0.35, 4), "_seg": 0},
        {"word": "me", "start": round(base + 0.40, 4), "end": round(base + 0.75, 4), "_seg": 0},
        {"word": "20", "start": round(base + 0.80, 4), "end": round(sec_start - 0.05, 4), "_seg": 0},
        {"word": "seconds?", "start": sec_start, "end": round(sec_start + 3.40, 4), "_seg": 0},
    ]
    clamp_end = round(sec_start + 0.50, 4)
    old_end = round(sec_start + 3.40, 4)
    s2, t2 = make_sentence(CLEAN_FOLLOW, old_end)
    s3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 0.10, 4))
    s4, t4 = make_sentence(CLEAN_FOURTH, round(t3 + 0.10, 4))
    words = s1 + pre + s2 + s3 + s4
    clip_end = round(t4 + 0.2, 4)

    # Loud on sec_start..clamp_end, silent for 0.9 s (<= 1.1 s planned-keep threshold), loud after.
    curve = _make_curve(
        clip_end + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(clamp_end, round(clamp_end + 0.90, 4), 0.0)],
    )
    clips = [_score_clip(2.0, clip_end)]
    return words, curve, clips, clamp_end, old_end


def _two_second_clean_opener(start: float) -> tuple[list[dict], float]:
    """2.04 s of continuous plain speech with no dead air in the first 2.0 s."""
    return make_sentence(
        "The contestants walked onto the main studio stage.",
        start,
        word_dur=0.22,
        word_gap=0.04,
    )


# ---------------------------------------------------------------------------
# Section 2: tighten.wordless_opening(words, plan, events=()) -> float
# ---------------------------------------------------------------------------


def test_wordless_opening_constant_and_default_events():
    t = _tighten()
    assert t.WORDLESS_WINDOW_S == 5.0
    assert callable(t.wordless_opening)

    words = _make_words([("a", 10.0, 11.0), ("b", 12.5, 14.0), ("c", 14.0, 18.0)])
    plan = _make_plan(10.0, 18.0)
    res = t.wordless_opening(words, plan)
    assert isinstance(res, float)
    assert res == pytest.approx(1.5)


def test_wordless_opening_no_words_returns_plan_duration():
    t = _tighten()
    uncut = _make_plan(10.0, 25.0)
    assert t.wordless_opening([], uncut) == pytest.approx(15.0)

    cut = _make_plan(10.0, 25.0, cuts=[(13.0, 16.0)])
    assert t.wordless_opening([], cut) == pytest.approx(12.0)


def test_wordless_opening_leading_silence_from_output_start():
    t = _tighten()
    plan = _make_plan(10.0, 25.0)

    # First word at output 3.2 -> leading stretch [0.0, 3.2] starts at 0.0 < 5.0.
    w1 = _make_words([("hello", 13.2, 14.0), ("world", 14.1, 20.0)])
    assert t.wordless_opening(w1, plan) == pytest.approx(3.2)

    # First word at output 7.0 -> leading stretch [0.0, 7.0] still starts at 0.0 < 5.0.
    w2 = _make_words([("late", 17.0, 18.0), ("speech", 18.1, 24.0)])
    assert t.wordless_opening(w2, plan) == pytest.approx(7.0)

    # Cut inside leading silence shrinks its output duration.
    plan_cut = _make_plan(10.0, 25.0, cuts=[(10.8, 12.3)])
    assert t.wordless_opening(w1, plan_cut) == pytest.approx(1.7)


def test_wordless_opening_between_words_uses_output_time_and_picks_longest():
    t = _tighten()

    # Multiple gaps beginning < 5.0 -> returns the longest (3.1 s).
    words = _make_words([
        ("w0", 10.0, 10.5),
        ("w1", 11.3, 12.0),  # gap 0.8 starting at 0.5
        ("w2", 15.1, 16.0),  # gap 3.1 starting at 2.0
        ("w3", 17.2, 20.0),  # gap 1.2 starting at 6.0 (>= 5.0, ignored)
    ])
    assert t.wordless_opening(words, _make_plan(10.0, 20.0)) == pytest.approx(3.1)

    # Cuts inside a source gap shrink the output stretch.
    words_gap = _make_words([("a", 10.0, 12.0), ("b", 18.0, 24.0)])
    plan_with_cuts = _make_plan(10.0, 24.0, cuts=[(12.5, 14.5), (15.5, 17.5)])
    assert t.wordless_opening(words_gap, plan_with_cuts) == pytest.approx(2.0)

    # An earlier cut shifts a later gap from source +6.0 to output 4.0 (< 5.0), so it IS counted.
    words_shifted = _make_words([
        ("a", 10.0, 11.0),
        ("b", 13.5, 16.0),  # source gap 11.0..13.5 cut by 2.0 -> output gap 0.5; b ends at output 4.0
        ("c", 19.5, 22.0),  # gap 16.0..19.5 starts at output 4.0 < 5.0, length 3.5
    ])
    plan_shifted = _make_plan(10.0, 22.0, cuts=[(11.2, 13.2)])
    assert t.wordless_opening(words_shifted, plan_shifted) == pytest.approx(3.5)

    # Contiguous words -> 0.0.
    contiguous = _make_words([("a", 10.0, 12.0), ("b", 12.0, 15.0), ("c", 15.0, 18.0)])
    assert t.wordless_opening(contiguous, _make_plan(10.0, 18.0)) == pytest.approx(0.0)


def test_wordless_opening_control_stretch_starting_at_or_after_5s_not_counted():
    t = _tighten()
    plan = _make_plan(10.0, 25.0)

    # Begins at output 4.99 (< 5.0) -> counted (4.0 s).
    w_before = _make_words([("a", 10.0, 14.99), ("b", 18.99, 24.0)])
    assert t.wordless_opening(w_before, plan) == pytest.approx(4.0)

    # Begins at exact output 5.0 (not < 5.0) -> NOT counted.
    w_exact = _make_words([("a", 10.0, 15.0), ("b", 19.0, 24.0)])
    assert t.wordless_opening(w_exact, plan) == pytest.approx(0.0)

    # Begins at output 5.2 (> 5.0) -> NOT counted; earlier small gap (0.4 s) is returned instead.
    w_after = _make_words([("a", 10.0, 11.0), ("b", 11.4, 15.2), ("c", 21.2, 24.0)])
    assert t.wordless_opening(w_after, plan) == pytest.approx(0.4)


def test_wordless_opening_event_overlap_rules():
    t = _tighten()
    plan = _make_plan(10.0, 24.0)
    words = _make_words([
        ("a", 10.0, 10.5),
        ("b", 11.1, 12.0),  # gap 0.6 at 0.5..1.1
        ("c", 16.0, 22.0),  # gap 4.0 at 2.0..6.0 (source 12.0..16.0)
    ])

    # Laugh overlapping source span by exact 0.50 s -> 4.0 s stretch not counted, returns 0.6.
    assert t.wordless_opening(
        words, plan, events=[{"type": "laugh", "start": 13.0, "end": 13.5}]
    ) == pytest.approx(0.6)

    # Laugh overlapping by 0.49 s (< 0.5 s) -> stretch still counted (4.0).
    assert t.wordless_opening(
        words, plan, events=[{"type": "laugh", "start": 13.0, "end": 13.49}]
    ) == pytest.approx(4.0)

    # Partial boundary overlap >= 0.5 s vs < 0.5 s.
    assert t.wordless_opening(
        words, plan, events=[{"type": "laugh", "start": 11.0, "end": 12.55}]
    ) == pytest.approx(0.6)
    assert t.wordless_opening(
        words, plan, events=[{"type": "laugh", "start": 11.0, "end": 12.45}]
    ) == pytest.approx(4.0)

    # Other non-speech event types (applause, cheer, music) also excuse the stretch.
    for ev_type in ("applause", "cheer", "music"):
        assert t.wordless_opening(
            words, plan, events=[{"type": ev_type, "start": 13.0, "end": 13.8}]
        ) == pytest.approx(0.6)

    # Event of type "pause" is ignored even if it covers the entire stretch.
    assert t.wordless_opening(
        words, plan, events=[{"type": "pause", "start": 12.0, "end": 16.0}]
    ) == pytest.approx(4.0)

    # Leading stretch excused when overlapped >= 0.5 s by a laugh event.
    leading_words = _make_words([("first", 13.5, 14.5), ("second", 14.6, 20.0)])
    assert t.wordless_opening(
        leading_words, plan, events=[{"type": "laugh", "start": 11.0, "end": 12.0}]
    ) == pytest.approx(0.1)


def test_wordless_opening_real_case_plan_and_laugh_control():
    t = _tighten()
    plan = _make_plan(
        1041.636,
        1063.976,
        cuts=[(1044.4, 1046.1), (1047.2, 1047.9), (1050.0, 1051.5)],
    )
    expected_kr = [
        [1041.636, 1044.4],
        [1046.1, 1047.2],
        [1047.9, 1050.0],
        [1051.5, 1063.976],
    ]
    assert len(plan.keep_ranges) == len(expected_kr)
    for got, want in zip(plan.keep_ranges, expected_kr):
        assert [float(got[0]), float(got[1])] == pytest.approx(want, abs=0.02)
    base_words = [
        {"word": "Can", "start": 1041.64, "end": 1041.80},
        {"word": "you", "start": 1041.80, "end": 1041.95},
        {"word": "give", "start": 1041.95, "end": 1042.20},
        {"word": "me", "start": 1042.20, "end": 1042.40},
        {"word": "20", "start": 1042.40, "end": 1043.50},
        {"word": "seconds?", "start": 1043.517, "end": 1044.0, "clamped_from": 1049.119},
    ]

    # Output 2.364 to 6.405 -> 4.041 s (matches the real footage finding of 4.04 s).
    words_404 = base_words + [
        {"word": "Guys,", "start": 1051.941, "end": 1052.341},
        {"word": "listen.", "start": 1052.35, "end": 1053.0},
    ]
    assert t.to_output_time(1044.0, plan) == pytest.approx(2.364, abs=1e-3)
    assert t.to_output_time(1051.941, plan) == pytest.approx(6.405, abs=1e-3)
    assert t.wordless_opening(words_404, plan) == pytest.approx(4.041, abs=0.01)

    # Literal timestamp 1053.6 from the spec's summary line -> output 2.364 to 8.064 (5.70 s).
    words_1053 = base_words + [
        {"word": "Guys,", "start": 1053.6, "end": 1054.0},
        {"word": "listen.", "start": 1054.05, "end": 1055.0},
    ]
    assert t.wordless_opening(words_1053, plan) == pytest.approx(5.70, abs=0.01)

    # Control: laugh event 1047.0..1049.5 excuses the stretch in both cases.
    laugh = [{"type": "laugh", "start": 1047.0, "end": 1049.5}]
    assert t.wordless_opening(words_404, plan, events=laugh) < 0.05
    assert t.wordless_opening(words_1053, plan, events=laugh) < 0.05


# ---------------------------------------------------------------------------
# Section 1: Captions follow the shortened words (at unit .ass production level)
# ---------------------------------------------------------------------------


def test_section1_captions_follow_shortened_word_in_tightened_unit(tmp_path, monkeypatch):
    words, curve, clips = _midclip_shortened_word_fixture()

    res = _run_stage_and_render_captions(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec1_tightened",
    )
    unit = res["unit"]
    tight = unit["tightening"]
    assert tight["cuts_n"] >= 1

    shortened_out_end = _map_via_keep_ranges(1044.0, tight["keep_ranges"])
    old_out_end = _map_via_keep_ranges(1049.119, tight["keep_ranges"])
    assert old_out_end - shortened_out_end > 1.0

    fixed_tail = _writer_fixed_tail_s(res["preset"])
    cap_end = _max_caption_end_for_token(res["ass"], "seconds?")
    assert cap_end <= shortened_out_end + fixed_tail + 0.04, (
        f"caption for shortened 'seconds?' stayed on screen until {cap_end:.3f}s; "
        f"expected <= {shortened_out_end + fixed_tail:.3f}s (old end mapped to {old_out_end:.3f}s)"
    )


def test_section1_captions_follow_shortened_word_when_unit_has_no_cuts(tmp_path, monkeypatch):
    words, curve, clips, clamp_end, old_end = _uncut_shortened_word_fixture()

    res = _run_stage_and_render_captions(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        keep_pauses=["p1"],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec1_uncut",
    )
    unit = res["unit"]
    assert unit["tightening"]["cuts_n"] == 0

    shortened_out_end = clamp_end - unit["start"]
    old_out_end = old_end - unit["start"]
    assert old_out_end - shortened_out_end > 2.5

    fixed_tail = _writer_fixed_tail_s(res["preset"])
    cap_end = _max_caption_end_for_token(res["ass"], "seconds?")
    assert cap_end <= shortened_out_end + fixed_tail + 0.04, (
        f"uncut unit caption for shortened 'seconds?' stayed until {cap_end:.3f}s; "
        f"expected <= {shortened_out_end + fixed_tail:.3f}s (old end {old_out_end:.3f}s)"
    )


def test_section1_control_tightening_off_leaves_captions_unchanged(tmp_path, monkeypatch):
    words, curve, clips, _clamp_end, old_end = _uncut_shortened_word_fixture()

    res = _run_stage_and_render_captions(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        run_tag="sec1_ctrl_off",
    )
    unit = res["unit"]
    assert "tightening" not in unit

    old_out_end = old_end - unit["start"]
    fixed_tail = _writer_fixed_tail_s(res["preset"])
    cap_end = _max_caption_end_for_token(res["ass"], "seconds?")
    # HS12: speech_captions holds a caption at most STAY_S (0.25 s) after its last word,
    # capped at the next word's start when tightening is off.
    assert old_out_end - 0.05 <= cap_end <= old_out_end + fixed_tail + 0.05


def test_section1_control_no_curve_leaves_captions_unchanged(tmp_path, monkeypatch):
    words, _curve, clips, _clamp_end, _old_end = _uncut_shortened_word_fixture()
    empty_curve = {"rms": [], "grid_sec": 0.1}

    res_off = _run_stage_and_render_captions(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        empty_curve,
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        run_tag="sec1_ctrl_nocurve_off",
    )
    res_on = _run_stage_and_render_captions(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        empty_curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec1_ctrl_nocurve_on",
    )
    assert res_on["unit"]["tightening"]["cuts_n"] == 0
    assert _ass_caption_events(res_on["ass"]) == _ass_caption_events(res_off["ass"])


# ---------------------------------------------------------------------------
# Section 3: The gate (WORDLESS_MAX_S = 2.5, re-anchoring, rejection, hook json)
# ---------------------------------------------------------------------------


def test_section3_wordless_max_constant_and_exact_boundary(tmp_path, monkeypatch):
    t = _tighten()
    assert 1.8 in (
        getattr(t, "WORDLESS_MAX_S", None),
        getattr(hook_mod, "WORDLESS_MAX_S", None),
        getattr(stage_mod, "WORDLESS_MAX_S", None),
    ), "WORDLESS_MAX_S = 1.8 must be defined on tighten, hook, or stage"

    # Clip 0: 2.00 s clean speech (2.0..4.0) + exact 1.80 s room-noise gap (4.0..5.8, <= 1.80 -> PASSES).
    c0_head, c0_t = make_sentence(
        "The contestants walked onto the main studio stage.",
        2.0,
        word_dur=0.25,
        word_gap=0.0,
    )
    assert c0_t == 4.0
    c0_tail, c0_end = _clean_four_sentences(5.8)

    # Clip 1: 2.05 s clean speech + 1.90 s room-noise gap (> 1.80 -> FAILS) and too short to re-anchor.
    c1_head, c1_t = _two_second_clean_opener(60.0)
    c1_tail, c1_end = make_sentence(CLEAN_HOOK, round(c1_t + 1.90, 4))

    words = c0_head + c0_tail + c1_head + c1_tail
    clip0_end = round(c0_end + 0.2, 4)
    clip1_end = round(c1_end + 0.2, 4)
    curve = _make_curve(clip1_end + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(2.0, clip0_end, score=0.9), _score_clip(60.0, clip1_end, score=0.8)],
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 8.0},
        run_tag="sec3_boundary",
    )

    assert "0" not in out["rejected"]
    u0 = out["units"]["0"]
    assert u0["start"] == pytest.approx(2.0, abs=0.05)
    assert u0["hook"]["reanchored"] is False
    assert u0["hook"]["wordless_opening_s"] == pytest.approx(1.8, abs=0.01)

    assert "1" in out["rejected"]
    assert "wordless_opening" in out["rejected"]["1"]["reasons"]
    assert "dead_air_first_2s" not in out["rejected"]["1"]["reasons"]


def test_section3_wordless_opening_reanchors_to_qualifying_later_start(tmp_path, monkeypatch):
    # Original start 10.0: 2.05 s clean speech (no dead_air_first_2s) + 2.65 s room noise
    # (12.05..14.70, > 2.5 s) + strong clean sentence at 14.70 (shift 4.70 <= 5.0).
    s0, t0 = _two_second_clean_opener(10.0)
    s1_start = round(t0 + 2.65, 4)
    assert s1_start - 10.0 <= 4.9
    rest, end_t = _clean_four_sentences(s1_start)
    words = s0 + rest
    clip_end = round(end_t + 0.2, 4)
    curve = _make_curve(clip_end + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, clip_end)],
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec3_reanchor",
    )

    assert "0" not in out["rejected"]
    unit = out["units"]["0"]
    assert unit["start"] == pytest.approx(s1_start, abs=0.05)
    assert unit["hook"]["reanchored"] is True
    assert unit["hook"]["original_start"] == pytest.approx(10.0, abs=0.05)
    assert unit["hook"]["reanchor_reason"] == "wordless_opening"
    assert unit["hook"]["wordless_opening_s"] <= 0.15


def test_section3_reanchor_candidate_judged_on_its_own_tightened_plan(tmp_path, monkeypatch):
    # Clean clip 0 ensures stage always has an accepted clip.
    clean_w, clean_end = _clean_four_sentences(2.0)

    # Clip 1 starts at 40.0: 2.05 s clean speech + 2.60 s room noise -> fails wordless_opening.
    # Candidate 1 at ~44.65 (shift <= 4.8 <= 5.0) has 4.45 s of continuous speech (CLEAN_HOOK)
    # so only 0.55 s <= 0.80 s of silence falls inside [cand_start, cand_start + 5.0) (passes
    # later_dead_air), followed by a 3.00 s gap starting at 4.45 s (< 5.0 s -> counted by
    # wordless_opening!).
    s0, t0 = _two_second_clean_opener(40.0)
    c1_start = round(t0 + 2.60, 4)
    assert c1_start - 40.0 <= 4.85
    c1_hook, c1_t1 = make_sentence(CLEAN_HOOK, c1_start)
    assert 4.30 <= (c1_t1 - c1_start) <= 4.65
    gap_start = c1_t1
    gap_end = round(c1_t1 + 3.00, 4)
    c1_tail, c1_end = _clean_four_sentences(gap_end)
    words = clean_w + s0 + c1_hook + c1_tail
    clip1_end = round(c1_end + 0.2, 4)

    clips = [
        _score_clip(2.0, round(clean_end + 0.2, 4), score=0.9),
        _score_clip(40.0, clip1_end, score=0.8),
    ]

    # Case A: Candidate 1's 3.00 s gap is loud room noise -> cannot be cut on Candidate 1's
    # tightened plan -> Candidate 1 fails wordless_opening -> Clip 1 is rejected.
    curve_loud = _make_curve(clip1_end + 5.0, grid_sec=0.1, default_rms=0.1)
    out_loud, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve_loud,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec3_cand_loud",
    )
    assert "1" in out_loud["rejected"]
    assert "wordless_opening" in out_loud["rejected"]["1"]["reasons"]

    # Case B: Candidate 1's 3.00 s gap is SILENT -> Candidate 1's own tightened plan cuts it
    # down to ~0.24 s <= 2.5 s -> Candidate 1 PASSES and Clip 1 re-anchors to c1_start.
    curve_silent = _make_curve(
        clip1_end + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(gap_start, gap_end, 0.0)],
    )
    out_silent, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve_silent,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec3_cand_silent",
    )
    assert "1" not in out_silent["rejected"]
    u1 = out_silent["units"]["1"]
    assert u1["hook"]["reanchored"] is True
    assert u1["start"] == pytest.approx(c1_start, abs=0.05)
    assert u1["hook"]["reanchor_reason"] == "wordless_opening"
    assert u1["hook"]["wordless_opening_s"] <= 0.35


def test_section3_silent_opening_stretch_cut_by_tightening_passes_gate(tmp_path, monkeypatch):
    # 2.05 s clean speech + 3.50 s SILENT gap (cut to 0.24 s by tightening) -> final plan
    # has wordless_opening ~0.24 s <= 2.5 s, so start 10.0 is kept without re-anchoring.
    s0, t0 = _two_second_clean_opener(10.0)
    gap_end = round(t0 + 3.50, 4)
    rest, end_t = _clean_four_sentences(gap_end)
    words = s0 + rest
    clip_end = round(end_t + 0.2, 4)
    curve = _make_curve(clip_end + 5.0, grid_sec=0.1, default_rms=0.1, spans=[(t0, gap_end, 0.0)])

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, clip_end)],
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec3_silent_cut",
    )
    assert "0" not in out["rejected"]
    u0 = out["units"]["0"]
    assert u0["start"] == pytest.approx(10.0, abs=0.05)
    assert u0["hook"]["reanchored"] is False
    assert u0["tightening"]["cuts_n"] >= 1
    assert u0["hook"]["wordless_opening_s"] <= 0.35


def test_section3_hook_json_carries_wordless_opening_s_rounded_to_3_places(tmp_path, monkeypatch):
    s0, t0 = _two_second_clean_opener(10.0)
    # 1.4567 s uncuttable gap -> rounds to 1.457 (3 decimal places).
    rest, end_t = _clean_four_sentences(round(t0 + 1.4567, 4))
    words = s0 + rest
    clip_end = round(end_t + 0.2, 4)
    curve = _make_curve(clip_end + 5.0, grid_sec=0.1, default_rms=0.1)

    out_on, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        [_score_clip(10.0, clip_end)],
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec3_round_on",
    )
    val = out_on["units"]["0"]["hook"]["wordless_opening_s"]
    assert isinstance(val, float)
    assert val == round(val, 3)
    assert val == pytest.approx(1.457, abs=1e-6)

    out_off, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        [_score_clip(10.0, clip_end)],
        curve,
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        run_tag="sec3_round_off",
    )
    assert "wordless_opening_s" not in out_off["units"]["0"]["hook"]


def test_section3_control_tightening_off_unchanged(tmp_path, monkeypatch):
    s0, t0 = _two_second_clean_opener(10.0)
    rest, end_t = _clean_four_sentences(round(t0 + 3.50, 4))
    words = s0 + rest
    clip_end = round(end_t + 0.2, 4)
    curve = _make_curve(clip_end + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, clip_end)],
        curve,
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        run_tag="sec3_ctrl_off",
    )
    assert "0" not in out["rejected"]
    u0 = out["units"]["0"]
    assert u0["start"] == pytest.approx(10.0, abs=0.05)
    assert u0["hook"]["reanchored"] is False
    assert "wordless_opening_s" not in u0["hook"]


def test_section3_control_laugh_event_keeps_start(tmp_path, monkeypatch):
    s0, t0 = _two_second_clean_opener(10.0)
    gap_end = round(t0 + 3.50, 4)
    rest, end_t = _clean_four_sentences(gap_end)
    words = s0 + rest
    clip_end = round(end_t + 0.2, 4)
    curve = _make_curve(clip_end + 5.0, grid_sec=0.1, default_rms=0.1)
    laugh = [{"type": "laugh", "start": round(t0 + 1.0, 4), "end": round(t0 + 2.2, 4)}]

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, clip_end)],
        curve,
        events=laugh,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec3_ctrl_laugh",
    )
    assert "0" not in out["rejected"]
    u0 = out["units"]["0"]
    assert u0["start"] == pytest.approx(10.0, abs=0.05)
    assert u0["hook"]["reanchored"] is False


def test_section3_control_stretch_starting_after_5s_keeps_start(tmp_path, monkeypatch):
    # Continuous speech for > 5.2 s, then a 4.0 s room-noise gap starting after 5.0 s.
    s1, t1 = make_sentence(CLEAN_HOOK, 10.0)
    s2, t2 = make_sentence("Watch closely right now!", round(t1 + 0.05, 4))
    assert t2 - 10.0 > 5.2
    s3, t3 = make_sentence(CLEAN_FOLLOW, round(t2 + 4.00, 4))
    s4, t4 = make_sentence(CLEAN_THIRD, round(t3 + 0.10, 4))
    words = s1 + s2 + s3 + s4
    clip_end = round(t4 + 0.2, 4)
    curve = _make_curve(clip_end + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, clip_end)],
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec3_ctrl_after5s",
    )
    assert "0" not in out["rejected"]
    u0 = out["units"]["0"]
    assert u0["start"] == pytest.approx(10.0, abs=0.05)
    assert u0["hook"]["reanchored"] is False


def test_section3_control_storyline_unit_untouched(tmp_path, monkeypatch):
    # Storyline unit whose first segment has a 3.2 s room-noise gap after 2.05 s:
    # kept untightened when tightening is off; dropped by the storyline opening gate
    # with why='wordless_opening' when tightening is on and a curve is available.
    m0_a, t0a = _two_second_clean_opener(2.0)
    m0_b, t0b = make_sentence(CLEAN_FOLLOW, round(t0a + 3.20, 4))
    m0_c, t0c = make_sentence(CLEAN_THIRD, round(t0b + 0.10, 4))

    m1_a, t1a = make_sentence(SECOND_HOOK, 30.0)
    m1_b, t1b = make_sentence(SECOND_FOLLOW, round(t1a + 0.10, 4))
    m1_c, t1c = make_sentence(SECOND_THIRD, round(t1b + 0.10, 4))

    edits = [{
        "relation": "setup_payoff",
        "reason": "Box seven setup connects directly to the mystery key reveal.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    words = m0_a + m0_b + m0_c + m1_a + m1_b + m1_c
    clips = [
        _score_clip(2.0, round(t0c + 0.2, 4), score=0.92),
        _score_clip(30.0, round(t1c + 0.2, 4), score=0.85),
    ]
    curve = _make_curve(t1c + 5.0, grid_sec=0.1, default_rms=0.1)

    out_off, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve,
        edits=edits,
        autoclip_opts={"tighten": False, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec3_story_off",
    )
    out_on, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec3_story_on",
    )
    story_off = [u for u in out_off["units"].values() if u["kind"] == "storyline"][0]
    assert "tightening" not in story_off
    assert [u for u in out_on["units"].values() if u["kind"] == "storyline"] == []
    assert out_on["storyline_edits"][0]["kept"] is False
    assert out_on["storyline_edits"][0]["why"] == "wordless_opening"
    consumed_on = {int(x) for x in (out_on.get("consumed") or [])}
    assert 0 not in consumed_on
    assert 1 not in consumed_on


# ---------------------------------------------------------------------------
# Expected real case end-to-end (Sections 1, 2, and 3 together)
# ---------------------------------------------------------------------------


def test_expected_real_case_without_laugh_rejected_with_wordless_opening(
    tmp_path, monkeypatch
):
    # Exact real-case timestamps with no events: start 1041.636 has ~4 s wordless opening
    # after cuts, and 'Guys,' is > 5 s away (exceeds existing 5 s re-anchor shift cap),
    # so the unit is rejected with wordless_opening.
    clean_w, clean_end = _clean_four_sentences(1000.0)
    real_w, curve, real_clips = _real_case_fixture(guys_start=1051.941)
    clips = [_score_clip(1000.0, round(clean_end + 0.2, 4), score=0.9), real_clips[0]]

    out_no_laugh, _ = _run_stage(
        tmp_path,
        monkeypatch,
        clean_w + real_w,
        clips,
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="real_no_laugh",
    )
    assert "1" in out_no_laugh["rejected"]
    assert "wordless_opening" in out_no_laugh["rejected"]["1"]["reasons"]


def test_expected_real_case_reanchors_to_guys_when_reanchor_rules_pass(
    tmp_path, monkeypatch
):
    # Same 'Can you give me 20 seconds?' opener where 'Guys, ...' sits within the
    # existing 5.0 s re-anchor shift cap and passes all existing re-anchor rules ->
    # re-anchors to Guys.
    opening_b = [
        {"word": "Can", "start": 1041.64, "end": 1041.80, "_seg": 0},
        {"word": "you", "start": 1041.80, "end": 1041.95, "_seg": 0},
        {"word": "give", "start": 1041.95, "end": 1042.20, "_seg": 0},
        {"word": "me", "start": 1042.20, "end": 1042.40, "_seg": 0},
        {"word": "20", "start": 1042.40, "end": 1043.20, "_seg": 0},
        {"word": "seconds?", "start": 1043.20, "end": 1043.65, "_seg": 0},
    ]
    # 2.60 s room noise (1043.65..1046.25) -> shift to 1046.25 is 4.61 s (<= 5.0 even if
    # 'Guys,' 0.25 s is trimmed -> 4.86 s <= 5.0).
    guys_start_b = 1046.25
    guys_b = [{"word": "Guys,", "start": guys_start_b, "end": 1046.50, "_seg": 0}]
    gb1, gt1 = make_sentence(
        "Why did nobody guess box seven yet for ten thousand dollars?",
        1046.55,
    )
    gb2, gt2 = make_sentence(CLEAN_FOLLOW, round(gt1 + 0.10, 4))
    gb3, gt3 = make_sentence(CLEAN_THIRD, round(gt2 + 0.10, 4))
    words_b = opening_b + guys_b + gb1 + gb2 + gb3
    clip_end_b = round(gt3 + 0.20, 4)
    curve_b = _make_curve(clip_end_b + 5.0, grid_sec=0.1, default_rms=0.1)

    # Precondition: candidate at Guys passes existing evaluate_hook rules with >= feature_score.
    orig_hook = hook_mod.evaluate_hook(words_b, 1041.636, clip_end_b)
    cand_hook = hook_mod.evaluate_hook(words_b, guys_start_b, clip_end_b)
    assert not cand_hook.rejected
    assert not cand_hook.needs_context
    assert cand_hook.feature_score >= orig_hook.feature_score
    assert cand_hook.start - 1041.636 <= 5.0

    out_reanchor, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words_b,
        [_score_clip(1041.636, clip_end_b)],
        curve_b,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="real_reanchor_guys",
    )
    assert "0" not in out_reanchor["rejected"]
    u_re = out_reanchor["units"]["0"]
    assert u_re["hook"]["reanchored"] is True
    assert u_re["hook"]["reanchor_reason"] == "wordless_opening"
    assert u_re["hook"]["original_start"] == pytest.approx(1041.636, abs=0.05)
    assert u_re["start"] >= guys_start_b - 0.05
    assert u_re["hook"]["wordless_opening_s"] <= 1.8


def test_expected_real_case_with_laugh_keeps_start_and_shortens_seconds_caption(
    tmp_path, monkeypatch
):
    words, _curve, clips = _real_case_fixture(guys_start=1051.941)
    laugh = [{"type": "laugh", "start": 1047.0, "end": 1049.5}]
    # During the laugh (1047.0..1049.5) audio is loud; silent runs before (1044.0..1046.1)
    # and after (1050.0..1051.5) yield one cut inside the first 5 s (2.484 s) and one after (6.484 s).
    curve = _make_curve(
        clips[0]["end"] + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (1044.0, 1046.1, 0.0),
            (1050.0, 1051.5, 0.0),
        ],
    )

    res = _run_stage_and_render_captions(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        events=laugh,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="real_with_laugh_render",
    )
    unit = res["unit"]
    assert "0" not in res["autoclip"]["rejected"]
    assert unit["start"] == pytest.approx(1041.636, abs=0.05)
    assert unit["hook"]["reanchored"] is False
    assert unit["tightening"]["cuts_n"] >= 2

    fixed_tail = _writer_fixed_tail_s(res["preset"])
    cap_end = _max_caption_end_for_token(res["ass"], "seconds?")
    expected_out_end = 1044.0 - unit["start"]  # 2.364
    assert expected_out_end == pytest.approx(2.364, abs=0.01)
    assert cap_end <= expected_out_end + fixed_tail + 0.05, (
        f"real-case caption for 'seconds?' stayed until {cap_end:.3f}s; "
        f"expected <= {expected_out_end + fixed_tail:.3f}s (buggy unshortened end was ~5.08s)"
    )
    assert unit["hook"]["wordless_opening_s"] <= 0.10
