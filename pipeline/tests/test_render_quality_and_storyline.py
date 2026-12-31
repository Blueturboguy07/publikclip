"""Tests for Step 1: output FPS resolution (>= 30 fps), x264 quality, and storyline gap ceilings."""

from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess

import pytest

from publikclip_pipeline.autoclip_profile import originality as orig
from publikclip_pipeline.autoclip_profile import render as ac_render
from publikclip_pipeline.autoclip_profile.text import Sentence
from publikclip_pipeline.config import Settings
from publikclip_pipeline.edits import render_clip as edits_render
from publikclip_pipeline.edits.timeline import ClipEdit
from publikclip_pipeline.render import renderer


# ---------------------------------------------------------------------------
# resolve_output_fps & encoding constants
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("source_fps", "expected"),
    [
        (24.0, 30.0),
        (23.976, 30.0),
        (25.0, 30.0),
        (29.97, 30.0),
        (30.0, 30.0),
        (48.0, 48.0),
        (59.94, 60.0),
        (60.0, 60.0),
        (120.0, 60.0),
        (None, 30.0),
        (0.0, 30.0),
        (-25.0, 30.0),
        (float("nan"), 30.0),
        (float("inf"), 30.0),
    ],
)
def test_resolve_output_fps_clamps_and_never_outputs_25fps(source_fps, expected):
    out = renderer.resolve_output_fps(source_fps, traj_fps=25.0)
    assert math.isclose(out, expected, rel_tol=1e-6)
    assert out >= 30.0


def test_resolve_output_fps_respects_custom_caps():
    assert renderer.resolve_output_fps(59.94, traj_fps=25.0, max_fps=30.0) == 30.0
    assert renderer.resolve_output_fps(59.94, traj_fps=25.0, max_fps=45.0) == 45.0
    assert renderer.resolve_output_fps(24.0, traj_fps=25.0, min_fps=30.0, max_fps=60.0) == 30.0


def test_encoding_quality_constants():
    assert renderer.X264_CRF == 18
    assert renderer.VT_BITRATE == "10M"


# ---------------------------------------------------------------------------
# FFmpeg command generation: out_fps >= 30 while sendcmd stays on traj_fps
# ---------------------------------------------------------------------------

def _fake_traj(fps: float = 25.0, n_frames: int = 50) -> dict:
    return {
        "fps": fps,
        "frames": [[100.0 + 4.0 * i, 0.0, 608.0, 1080.0] for i in range(n_frames)],
    }


def test_renderer_render_clip_uses_out_fps_and_high_profile_while_sendcmd_uses_traj_fps(
    tmp_path, monkeypatch
):
    captured: list[list[str]] = []
    saved_cmd_text: list[str] = []

    def fake_run(args, *limits, **kwargs):
        captured.append(list(args))
        cmd_file = tmp_path / "out.cmd"
        if cmd_file.exists():
            saved_cmd_text.append(cmd_file.read_text(encoding="utf-8"))
        if "-c:v" in args:
            Path(args[-1]).write_bytes(b"fake-mp4")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(renderer, "videotoolbox_available", lambda: False)
    monkeypatch.setattr(renderer.ffmpeg_bin, "run", fake_run)

    out_path = tmp_path / "out.mp4"
    renderer.render_clip(
        media_path=str(tmp_path / "src.mp4"),
        out_path=out_path,
        clip_start=10.0,
        clip_end=12.0,
        trajectory=_fake_traj(fps=25.0, n_frames=50),
        ass_path=None,
        fonts_dir=None,
        source_fps=59.94,
    )

    # HS6: the video encode precedes the loudness measurements.
    args, = (args for args in captured if "-c:v" in args)
    vf_idx = args.index("-vf")
    vf = args[vf_idx + 1]
    assert "fps=60" in vf
    assert "fps=25" not in vf
    assert "-crf" in args and args[args.index("-crf") + 1] == "18"
    assert "-profile:v" in args and args[args.index("-profile:v") + 1] == "high"
    assert "-level" in args and args[args.index("-level") + 1] == "4.2"
    # sendcmd timestamps must remain driven by traj_fps=25.0 (step = 0.0400s)
    assert saved_cmd_text
    lines = [ln for ln in saved_cmd_text[0].splitlines() if ln.strip()]
    assert any(ln.startswith("0.0400 ") for ln in lines)


def test_autoclip_render_unit_uses_out_fps_and_high_profile_both_paths(tmp_path, monkeypatch):
    captured_cmds: list[list[str]] = []
    captured_sendcmd: list[str] = []

    def fake_run(args, *limits, **kwargs):
        captured_cmds.append(list(args))
        if "-c:v" in args:
            Path(args[-1]).write_bytes(b"fake-mp4")
            for p in tmp_path.glob("*.cmd"):
                captured_sendcmd.append(p.read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(renderer, "videotoolbox_available", lambda: False)
    monkeypatch.setattr(ac_render.ffmpeg_bin, "run", fake_run)

    # Path A: single-segment without keep_ranges, source_fps=None -> defaults to 30 fps (never 25)
    ac_render.render_unit(
        media_path=str(tmp_path / "missing.mp4"),
        out_path=tmp_path / "clip_a.mp4",
        segments=[{"start": 0.0, "end": 4.0}],
        trajectories=[_fake_traj(fps=25.0, n_frames=100)],
        ass_path=None,
        fonts_dir=None,
        lufs=-14.0,
        true_peak=-1.0,
        src_w=1920,
        src_h=1080,
        source_fps=None,
    )
    # HS6: the video encode precedes the loudness measurements.
    args_a, = (args for args in captured_cmds if "-c:v" in args)
    fc_a = args_a[args_a.index("-filter_complex") + 1]
    assert "fps=30" in fc_a
    assert "fps=25" not in fc_a
    assert "-crf" in args_a and args_a[args_a.index("-crf") + 1] == "18"
    assert "-profile:v" in args_a and args_a[args_a.index("-profile:v") + 1] == "high"
    assert "-level" in args_a and args_a[args_a.index("-level") + 1] == "4.2"
    assert any(ln.startswith("0.0400 ") for ln in captured_sendcmd[-1].splitlines())

    captured_cmds.clear()
    captured_sendcmd.clear()

    # Path B: tightened keep_ranges with 59.94 fps source -> outputs 60 fps
    ac_render.render_unit(
        media_path=str(tmp_path / "missing.mp4"),
        out_path=tmp_path / "clip_b.mp4",
        segments=[{"start": 0.0, "end": 6.0}],
        trajectories=[_fake_traj(fps=25.0, n_frames=150)],
        ass_path=None,
        fonts_dir=None,
        lufs=-14.0,
        true_peak=-1.0,
        src_w=1920,
        src_h=1080,
        keep_ranges=[(0.0, 2.5), (3.5, 6.0)],
        source_fps=59.94,
    )
    args_b, = (args for args in captured_cmds if "-c:v" in args)
    fc_b = args_b[args_b.index("-filter_complex") + 1]
    assert "fps=60" in fc_b
    assert "fps=25" not in fc_b
    assert "-profile:v" in args_b and args_b[args_b.index("-profile:v") + 1] == "high"


def test_edits_render_clip_edit_sets_out_fps_and_high_profile(tmp_path, monkeypatch):
    job_dir = tmp_path / "job"
    (job_dir / "clips").mkdir(parents=True)
    traj_path = job_dir / "traj_0.json"
    traj_path.write_text(json.dumps(_fake_traj(fps=25.0, n_frames=100)), encoding="utf-8")

    def _write_stage(name: str, payload: dict) -> None:
        (job_dir / f"{name}.json").write_text(json.dumps({"data": payload}), encoding="utf-8")

    _write_stage(
        "ingest",
        {
            "media_path": str(tmp_path / "src.mp4"),
            "probe": {"width": 1920, "height": 1080, "fps": 59.94},
        },
    )
    _write_stage(
        "score",
        {"clips": [{"start": 0.0, "end": 4.0, "score": 0.9, "best_platform": "tiktok"}]},
    )
    _write_stage("camera", {"trajectories": {"0": str(traj_path)}})
    _write_stage("diarize", {"segments": []})
    _write_stage("events", {"timeline": [], "curves_path": str(job_dir / "curves.json")})
    (job_dir / "curves.json").write_text(
        json.dumps({"rms": [0.1] * 40, "grid_sec": 0.1}), encoding="utf-8"
    )

    captured: list[list[str]] = []

    def fake_run(args, *limits, **kwargs):
        captured.append(list(args))
        if "-c:v" in args:
            Path(args[-1]).write_bytes(b"fake-mp4")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(renderer, "videotoolbox_available", lambda: False)
    monkeypatch.setattr(edits_render.ffmpeg_bin, "run", fake_run)
    monkeypatch.setattr(edits_render.ffmpeg_bin, "supports_captions", lambda: False)
    monkeypatch.setattr(
        renderer,
        "verify_output",
        lambda path, dur: {"ok": True, "streams": True, "duration": dur, "width": 1080, "height": 1920},
    )

    (job_dir / "settings.json").write_text(
        json.dumps(Settings().to_json()), encoding="utf-8"
    )
    edits_render.render_clip_edit(job_dir, 0, lambda *a, **kw: None)
    # HS6: the video encode precedes the loudness measurements.
    args, = (args for args in captured if "-c:v" in args)
    fc = args[args.index("-filter_complex") + 1]
    assert "fps=60" in fc
    assert "fps=25" not in fc
    assert "-crf" in args and args[args.index("-crf") + 1] == "18"
    assert "-profile:v" in args and args[args.index("-profile:v") + 1] == "high"
    assert "-level" in args and args[args.index("-level") + 1] == "4.2"
    assert (job_dir / "clips" / "clip_00.mp4").is_file()


# ---------------------------------------------------------------------------
# Storyline gap validation: kill 20-30 minute Frankenstein splices
# ---------------------------------------------------------------------------

def _sent(start: float, end: float, text: str = "Complete sentence here.") -> Sentence:
    tokens = text.split()
    step = (end - start) / max(1, len(tokens))
    words = [
        {"word": tok, "start": start + i * step, "end": start + (i + 1) * step}
        for i, tok in enumerate(tokens)
    ]
    return Sentence(index=0, words=words)


def _end_time(sents: list[Sentence], idx: int) -> float:
    return sents[idx].end


def test_storyline_gap_constants():
    assert orig.STORY_MAX_GAP_S == 300.0
    assert orig.STORY_CALLBACK_MAX_GAP_S == 600.0


def test_validate_storyline_edit_rejects_30_minute_frankenstein_splice():
    sents_by_moment = {
        0: [_sent(100.0, 112.0, "Setup moment early in the stream.")],
        1: [_sent(1912.0, 1924.0, "Completely unrelated moment thirty minutes later.")],
    }
    raw = {
        "relation": "setup_payoff",
        "reason": "Early claim supposedly pays off much later.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 0},
            {"moment": 1, "first_sentence": 0, "last_sentence": 0},
        ],
    }
    edit, record, why = orig.validate_storyline_edit(raw, sents_by_moment, 60.0, _end_time)
    assert edit is None
    assert why == "segment_gap_too_large"
    assert record["relation"] == "setup_payoff"

    # Also rejected when ordered backwards (flash-forward > 30 minutes)
    raw_rev = {
        **raw,
        "segments": list(reversed(raw["segments"])),
    }
    edit_rev, _, why_rev = orig.validate_storyline_edit(raw_rev, sents_by_moment, 60.0, _end_time)
    assert edit_rev is None
    assert why_rev == "segment_gap_too_large"


def test_validate_storyline_edit_keeps_tight_splice_and_handles_callback_and_tuning():
    sents_tight = {
        0: [_sent(100.0, 112.0, "Setup question with real tension.")],
        1: [_sent(220.0, 232.0, "Direct payoff two minutes later.")],
    }
    raw_tight = {
        "relation": "setup_payoff",
        "reason": "Setup question gets answered two minutes later.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 0},
            {"moment": 1, "first_sentence": 0, "last_sentence": 0},
        ],
    }
    edit, _, why = orig.validate_storyline_edit(raw_tight, sents_tight, 60.0, _end_time)
    assert edit is not None
    assert why == ""

    # Callback allows up to 600s, rejects > 600s
    sents_cb_ok = {
        0: [_sent(100.0, 110.0, "Early joke setup.")],
        1: [_sent(600.0, 610.0, "Callback punchline eight minutes later.")],
    }
    raw_cb = {
        "relation": "callback",
        "reason": "Running joke gets a clean callback.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 0},
            {"moment": 1, "first_sentence": 0, "last_sentence": 0},
        ],
    }
    edit_cb, _, why_cb = orig.validate_storyline_edit(raw_cb, sents_cb_ok, 60.0, _end_time)
    assert edit_cb is not None
    assert why_cb == ""

    # Same 490s gap rejected for non-callback
    raw_non_cb = {**raw_cb, "relation": "setup_payoff"}
    edit_non_cb, _, why_non_cb = orig.validate_storyline_edit(raw_non_cb, sents_cb_ok, 60.0, _end_time)
    assert edit_non_cb is None
    assert why_non_cb == "segment_gap_too_large"

    # Callback > 600s still rejected
    sents_cb_far = {
        0: [_sent(100.0, 110.0, "Early joke setup.")],
        1: [_sent(800.0, 810.0, "Way too far away.")],
    }
    edit_far, _, why_far = orig.validate_storyline_edit(raw_cb, sents_cb_far, 60.0, _end_time)
    assert edit_far is None
    assert why_far == "segment_gap_too_large"

    # Optional max_gap_s RSI tuning parameter tightens bound cleanly, and hard-caps at 600s
    edit_tight_tuned, _, why_tuned = orig.validate_storyline_edit(
        raw_tight, sents_tight, 60.0, _end_time, max_gap_s=90.0
    )
    assert edit_tight_tuned is None
    assert why_tuned == "segment_gap_too_large"

    edit_cap, _, why_cap = orig.validate_storyline_edit(
        raw_cb, sents_cb_far, 60.0, _end_time, max_gap_s=5000.0
    )
    assert edit_cap is None
    assert why_cap == "segment_gap_too_large"
