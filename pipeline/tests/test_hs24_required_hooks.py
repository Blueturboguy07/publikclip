"""HS24: closed-list required on-screen hooks (required_hooks) and required phrase (hook_must_contain).

Written strictly from docs/INVARIANTS.md (HS24) and public interfaces without inspecting
production implementation internals.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from publikclip_pipeline.autoclip_profile import (
    cards,
    guard,
    headline,
    render as render_mod,
)
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.camera import layouts
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage, _hook_span
from publikclip_pipeline.captions import ass as ass_mod, burned_detect
from publikclip_pipeline.config import Settings
from publikclip_pipeline.jobs.queue import StageError
from publikclip_pipeline.render import ffmpeg_bin, qc as qc_mod, renderer

SEED = 20261228


def _prop(n: int = 50):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _ocr_png_macos(png_path: Path) -> str:
    """Read visible text directly from a rendered PNG frame using macOS Vision OCR."""
    if sys.platform != "darwin" or not shutil.which("swift"):
        pytest.skip("macOS Vision OCR via swift is required to read rendered frames")
    swift_src = r"""
import Foundation
import Vision
import AppKit

let path = CommandLine.arguments[1]
guard let img = NSImage(contentsOfFile: path),
      let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
    fputs("BAD_IMAGE\n", stderr)
    exit(2)
}
let req = VNRecognizeTextRequest()
req.recognitionLevel = .accurate
req.usesLanguageCorrection = false
let handler = VNImageRequestHandler(cgImage: cg, options: [:])
try handler.perform([req])
for obs in req.results ?? [] {
    if let top = obs.topCandidates(1).first {
        print(top.string)
    }
}
"""
    proc = subprocess.run(
        ["swift", "-e", swift_src, str(png_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return proc.stdout.strip()


def _extract_frame(video_path: Path, t_sec: float, out_png: Path) -> Path:
    ff = shutil.which("ffmpeg") or "ffmpeg"
    subprocess.run(
        [
            ff, "-y", "-ss", f"{t_sec:.3f}", "-i", str(video_path),
            "-frames:v", "1", str(out_png),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert out_png.is_file() and out_png.stat().st_size > 1000
    return out_png


def _make_synthetic_video(out_mp4: Path, *, duration: float = 6.5, width: int = 1080, height: int = 1920, fps: int = 25) -> Path:
    ff = shutil.which("ffmpeg") or "ffmpeg"
    subprocess.run(
        [
            ff, "-y",
            "-f", "lavfi", "-i", f"color=c=0x161b24:s={width}x{height}:d={duration:.2f}:r={fps}",
            "-f", "lavfi", "-i", f"sine=frequency=330:duration={duration:.2f}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-b:a", "96k",
            "-shortest", str(out_mp4),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert out_mp4.is_file() and out_mp4.stat().st_size > 1000
    return out_mp4


def _sample_unit(*, duration: float = 18.0, text_words: str = "We tested this routine for thirty days and it doubled output.") -> dict:
    parts = text_words.split()
    words = []
    t = 0.2
    for w in parts:
        words.append({"word": w, "start": round(t, 2), "end": round(t + 0.35, 2)})
        t += 0.4
    return {
        "start": 0.0,
        "end": duration,
        "duration": duration,
        "segments": [{"start": 0.0, "end": duration}],
        "mode": "speech",
        "kind": "single",
        "text": text_words,
        "words": words,
        "_words": words,
        "caption_preset": "classic",
        "layer_types": [],
        "layers": [],
    }


# ---------------------------------------------------------------------------
# 1. AutoclipOptions serialization & verbatim normalization
# ---------------------------------------------------------------------------

def test_hs24_options_defaults_omitted_and_roundtrip_verbatim():
    default = AutoclipOptions()
    assert default.required_hooks == []
    assert default.hook_must_contain == ""
    d_json = default.to_json()
    assert "required_hooks" not in d_json
    assert "hook_must_contain" not in d_json

    raw_hooks = [
        "  wait until the end...  ",
        "Nadie habla de esto!",
        "Personne ne t'a dit \u00e7a.",
        "He used made-up name Blorb",
        "   ",
        "STOP DOING THIS AT 5AM",
    ]
    opts = AutoclipOptions(required_hooks=raw_hooks, hook_must_contain="  Acme   AI  ")
    expected = [
        "wait until the end...",
        "Nadie habla de esto!",
        "Personne ne t'a dit \u00e7a.",
        "He used made-up name Blorb",
        "STOP DOING THIS AT 5AM",
    ]
    assert opts.required_hooks == expected
    assert opts.hook_must_contain == "Acme AI"

    ser = opts.to_json()
    assert ser["required_hooks"] == expected
    assert ser["hook_must_contain"] == "Acme AI"
    restored = AutoclipOptions.from_json(ser)
    assert restored.required_hooks == expected
    assert restored.hook_must_contain == "Acme AI"


# ---------------------------------------------------------------------------
# 2. HS24(a): headline.select_required & parse_required_choice
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "choices, chosen_idx",
    [
        (["Wait until the end", "Nobody talks about this."], 0),
        (["wait until the end...", "STOP DOING THIS"], 1),
        (["Nadie habla de esto", "Personne ne t'a dit \u00e7a."], 1),
        (["He used made-up name Blorb.", "Plain alternative"], 0),
        (['She said "never quit" on air.', "Another option"], 0),
    ],
)
def test_hs24a_select_required_accepts_verbatim_when_proven(choices, chosen_idx):
    lines = [
        {
            "index": idx,
            "true_for_clip": idx == chosen_idx,
            "proof": ["Speaker states this directly at 0:04."] if idx == chosen_idx else [],
            "against": [] if idx == chosen_idx else ["Clip is about another topic."],
        }
        for idx in range(len(choices))
    ]
    settled = headline.select_required(
        choices,
        lambda: {"chosen": chosen_idx, "lines": lines},
        ["curiosity_gap", "bold_claim"],
    )
    assert settled.why == ""
    assert len(settled.records) == 1
    rec = next(iter(settled.records.values()))
    assert rec["text"] == _norm_ws(choices[chosen_idx])
    assert rec.get("exact") is True


@pytest.mark.parametrize(
    "label, answer",
    [
        (
            "chosen_is_none",
            {
                "chosen": None,
                "lines": [
                    {"index": 0, "true_for_clip": False, "proof": [], "against": ["Not true"]},
                    {"index": 1, "true_for_clip": False, "proof": [], "against": ["Not true"]},
                ],
            },
        ),
        (
            "true_for_clip_false_even_with_proof",
            {
                "chosen": 0,
                "lines": [
                    {"index": 0, "true_for_clip": False, "proof": ["Weak mention"], "against": []},
                    {"index": 1, "true_for_clip": False, "proof": [], "against": ["No"]},
                ],
            },
        ),
        (
            "against_non_empty_even_with_true_and_proof",
            {
                "chosen": 0,
                "lines": [
                    {"index": 0, "true_for_clip": True, "proof": ["Quote A"], "against": ["Contradicted at 0:09"]},
                    {"index": 1, "true_for_clip": False, "proof": [], "against": ["No"]},
                ],
            },
        ),
        (
            "proof_empty_even_with_true_and_no_against",
            {
                "chosen": 1,
                "lines": [
                    {"index": 0, "true_for_clip": False, "proof": [], "against": ["No"]},
                    {"index": 1, "true_for_clip": True, "proof": [], "against": []},
                ],
            },
        ),
        (
            "chosen_out_of_range_high",
            {
                "chosen": 2,
                "lines": [
                    {"index": 0, "true_for_clip": True, "proof": ["P"], "against": []},
                    {"index": 1, "true_for_clip": True, "proof": ["P"], "against": []},
                ],
            },
        ),
        (
            "chosen_negative",
            {
                "chosen": -1,
                "lines": [
                    {"index": 0, "true_for_clip": True, "proof": ["P"], "against": []},
                    {"index": 1, "true_for_clip": True, "proof": ["P"], "against": []},
                ],
            },
        ),
        (
            "chosen_bool_true",
            {
                "chosen": True,
                "lines": [
                    {"index": 0, "true_for_clip": True, "proof": ["P"], "against": []},
                    {"index": 1, "true_for_clip": True, "proof": ["P"], "against": []},
                ],
            },
        ),
        ("malformed_non_dict", "choose 0"),
        ("missing_lines", {"chosen": 0}),
    ],
)
def test_hs24a_select_required_refuses_unproven_or_invalid(label, answer):
    choices = ["Wait until the end", "Nobody talks about this."]
    settled = headline.select_required(choices, lambda: answer, ["curiosity_gap"])
    assert settled.records == {}, f"{label}: must refuse with empty records"
    assert settled.why == "required_hook_none", f"{label}: got why={settled.why!r}"


def test_hs24a_select_required_none_picker_refuses():
    settled = headline.select_required(["Hook A", "Hook B"], None, ["curiosity_gap"])
    assert settled.records == {}
    assert settled.why == "required_hook_none"


def test_hs24a_pick_required_prompt_includes_all_choices_and_context():
    choices = ["Wait until the end", "Nadie habla de esto"]
    prompt = headline.pick_required_prompt(
        choices,
        said="We tested this for 30 days.",
        before="Earlier we set up the experiment.",
        after="Next we show the final numbers.",
        title="Founder Lab",
        brief="Use exact hook if true.",
        frames=2,
        channel="FounderLabTV",
    )
    for c in choices:
        assert c in prompt
    assert "We tested this for 30 days." in prompt
    assert "Use exact hook if true." in prompt


# ---------------------------------------------------------------------------
# 3. HS24(a)+(b): Stage wiring, window >= 3s, headline_optional, muted pass, guard
# ---------------------------------------------------------------------------

def test_hs24ab_stage_layers_attaches_exact_hook_and_enforces_3s_window(tmp_path: Path):
    stage = AutoclipStage()
    choices = ["wait until the end of this podcast clip.", "Other line"]
    opts = AutoclipOptions(required_hooks=choices, headline_optional=True)
    unit = _sample_unit(duration=15.0)
    # Give a shorter normal hook window (2.1s) to verify HS24 extends end >= min(duration, 3.0)
    short_windows = ((0.0, 2.1), (4.0, 8.0))

    def _pick_ok():
        return {
            "chosen": 0,
            "lines": [
                {"index": 0, "true_for_clip": True, "proof": ["Direct match in clip"], "against": []},
                {"index": 1, "true_for_clip": False, "proof": [], "against": ["Not true"]},
            ],
        }

    reason = stage._layers(
        unit,
        opts,
        vo_ready=False,
        vo_dir=tmp_path,
        i=0,
        title="Test Episode",
        windows=short_windows,
        pick_required=_pick_ok,
    )
    assert reason == ""
    headlines = unit.get("_headlines") or {}
    assert len(headlines) == 1
    arche, rec = next(iter(headlines.items()))
    assert rec["text"] == "wait until the end of this podcast clip."
    assert rec.get("exact") is True
    span = _hook_span(short_windows[0], unit["duration"], opts)
    AutoclipStage._show_headline(unit, arche, span)
    ho = unit.get("hook_overlay")
    assert isinstance(ho, dict)
    assert ho["text"] == "wait until the end of this podcast clip."
    assert ho.get("exact") is True
    assert ho["start"] == 0.0
    assert ho["end"] >= 3.0


def test_hs24a_stage_layers_refuses_even_when_headline_optional_true(tmp_path: Path):
    stage = AutoclipStage()
    opts = AutoclipOptions(required_hooks=["Hook A", "Hook B"], headline_optional=True)
    unit = _sample_unit(duration=15.0)

    def _pick_none():
        return {
            "chosen": None,
            "lines": [
                {"index": 0, "true_for_clip": False, "proof": [], "against": ["False"]},
                {"index": 1, "true_for_clip": False, "proof": [], "against": ["False"]},
            ],
        }

    reason = stage._layers(
        unit,
        opts,
        vo_ready=False,
        vo_dir=tmp_path,
        i=0,
        title="Test Episode",
        windows=((0.0, 2.5), (4.0, 8.0)),
        pick_required=_pick_none,
    )
    assert reason == "required_hook_none"
    assert "hook_overlay" not in unit or not unit["hook_overlay"]


def test_hs24b_muted_pass_never_rewrites_exact_required_hook():
    stage = AutoclipStage()
    exact_text = "wait until the end."
    unit = _sample_unit(duration=12.0)
    unit["hook_overlay"] = {
        "text": exact_text,
        "archetype": "curiosity_gap",
        "start": 0.0,
        "end": 3.0,
        "exact": True,
    }
    kept = {0: unit}

    class _FakeLlm:
        def __init__(self):
            self.calls = 0

        def json(self, prompt, schema, images=None):
            self.calls += 1
            return {
                "clips": [{
                    "index": 0,
                    "understandable": False,
                    "reason": "Too vague without sound",
                    "rewrite": "Founder explains the exact 30 day routine",
                }]
            }

    llm = _FakeLlm()
    stage._muted_pass(llm, kept, unit["words"], [0], tighten=False)
    assert llm.calls == 0, "exact required hook must not even be sent for muted rewrite"
    assert unit["hook_overlay"]["text"] == exact_text
    assert unit["hook_overlay"].get("exact") is True


def test_hs24b_guard_duplicate_of_allows_shared_exact_hook_but_still_drops_shared_footage():
    u1 = {
        "index": 0,
        "segments": [{"start": 10.0, "end": 28.0}],
        "hook_overlay": {"text": "Wait until the end", "exact": True},
    }
    u2_same_exact_diff_footage = {
        "segments": [{"start": 80.0, "end": 98.0}],
        "hook_overlay": {"text": "Wait until the end", "exact": True},
    }
    u3_same_exact_same_footage = {
        "segments": [{"start": 12.0, "end": 30.0}],
        "hook_overlay": {"text": "Wait until the end", "exact": True},
    }
    assert guard.duplicate_of(u2_same_exact_diff_footage, [u1]) is None
    dup_footage = guard.duplicate_of(u3_same_exact_same_footage, [u1])
    assert dup_footage is not None and dup_footage[1] == "duplicate_moment"

    # Non-exact hooks still trigger duplicate_hook on distinct footage
    n1 = {
        "index": 0,
        "segments": [{"start": 10.0, "end": 28.0}],
        "hook_overlay": {"text": "Wait until the end", "exact": False},
    }
    n2 = {
        "segments": [{"start": 80.0, "end": 98.0}],
        "hook_overlay": {"text": "Wait until the end", "exact": False},
    }
    dup_hook = guard.duplicate_of(n2, [n1])
    assert dup_hook is not None and dup_hook[1] == "duplicate_hook"


def test_hs24b_run_render_rejects_missing_required_hook(
    tmp_path: Path, monkeypatch
):
    traj_path = tmp_path / "traj_0.json"
    n = 100
    traj_path.write_text(json.dumps({
        "clip_start": 0.0,
        "clip_end": 4.0,
        "fps": 25,
        "frames": [[0.0, 0.0, 1080.0, 1920.0]] * n,
        "cuts": [],
        "punches": [],
        "union_locked": [],
        "meta": {"faces": {}, "layout": layouts.FULL},
    }))
    curves_path = tmp_path / "curves.json"
    curves_path.write_text(json.dumps({"rms": [0.1] * 40, "grid_sec": 0.1}))

    captured_ass: list[str] = []

    def _fake_render_unit(media, out_path, segs, trajs, ass_path, fonts_dir, **kwargs):
        out_path.write_bytes(b"fake_mp4")
        captured_ass.append(Path(ass_path).read_text(encoding="utf-8") if ass_path else "")
        return {"ok": True, "lufs": -14.0}

    monkeypatch.setattr(render_mod, "render_unit", _fake_render_unit)
    monkeypatch.setattr(ffmpeg_bin, "supports_captions", lambda: True)
    monkeypatch.setattr(ass_mod, "emoji_probe", lambda: False)
    monkeypatch.setattr(
        burned_detect,
        "detect_burned_captions",
        lambda *a, **kw: burned_detect.BurnedCaptionResult(has_burned_captions=False),
    )
    monkeypatch.setattr(renderer, "verify_output", lambda p, d: {"ok": True, "duration": d, "width": 1080, "height": 1920})
    monkeypatch.setattr(render_mod.phash, "clip_phash", lambda *a, **kw: None)
    monkeypatch.setattr(
        qc_mod,
        "verify_burned_subtitles",
        lambda *a, **kw: SimpleNamespace(ok=True, reason="ok", to_json=lambda: {"ok": True}),
    )

    def _ctx(unit: dict, ac_opts: dict, job_id: str):
        return SimpleNamespace(
            job=SimpleNamespace(dir=tmp_path / job_id, id=job_id),
            job_dir=tmp_path / job_id,
            settings=Settings(
                profile="autoclip",
                autoclip={
                    "info_card": False,
                    "graphics": False,
                    "sfx": False,
                    "keyword_callouts": False,
                    "visual_overlays": False,
                    **ac_opts,
                },
            ),
            prior={
                "ingest": {"media_path": "fake.mp4", "probe": {"width": 1080, "height": 1920, "duration": 10.0, "fps": 25.0}},
                "diarize": {"segments": [{"speaker": "A", "words": [{"word": "hello", "start": 0.2, "end": 0.8}]}]},
                "events": {"timeline": [], "curves_path": str(curves_path)},
                "score": {"clips": [{"start": 0.0, "end": 4.0}]},
                "camera": {"trajectories": {"0": str(traj_path)}},
                "autoclip": {"order": [0], "units": {"0": unit}, "options_fingerprint": "fp"},
            },
            emit=lambda *a, **k: None,
        )

    # Single clip missing required hook: every clip refused -> StageError naming reason, no file offered
    missing_dir = tmp_path / "missing"
    missing_dir.mkdir()
    unit_missing = {
        "start": 0.0, "end": 4.0, "duration": 4.0,
        "segments": [{"start": 0.0, "end": 4.0}],
        "mode": "speech",
        "caption_preset": "classic",
        "layer_types": [],
        "layers": [],
        "prepublish_score": 80,
        "kind": "single",
    }
    with pytest.raises(StageError) as exc_info:
        render_mod.run_render(_ctx(unit_missing, {"required_hooks": ["Wait until the end"]}, "missing"))
    assert "required_hook_not_drawn" in str(exc_info.value)
    assert captured_ass == []
    assert list(missing_dir.rglob("*.mp4")) == []


def test_hs24b_run_render_makes_hooked_clip_and_rejects_missing_required_hook(
    tmp_path: Path, monkeypatch
):
    n = 100
    traj_0 = tmp_path / "traj_0.json"
    traj_0.write_text(json.dumps({
        "clip_start": 0.0,
        "clip_end": 4.0,
        "fps": 25,
        "frames": [[0.0, 0.0, 1080.0, 1920.0]] * n,
        "cuts": [],
        "punches": [],
        "union_locked": [],
        "meta": {"faces": {}, "layout": layouts.FULL},
    }))
    traj_1 = tmp_path / "traj_1.json"
    traj_1.write_text(json.dumps({
        "clip_start": 5.0,
        "clip_end": 9.0,
        "fps": 25,
        "frames": [[0.0, 0.0, 1080.0, 1920.0]] * n,
        "cuts": [],
        "punches": [],
        "union_locked": [],
        "meta": {"faces": {}, "layout": layouts.FULL},
    }))
    curves_path = tmp_path / "curves.json"
    curves_path.write_text(json.dumps({"rms": [0.1] * 100, "grid_sec": 0.1}))

    captured_ass: list[str] = []

    def _fake_render_unit(media, out_path, segs, trajs, ass_path, fonts_dir, **kwargs):
        out_path.write_bytes(b"fake_mp4")
        captured_ass.append(Path(ass_path).read_text(encoding="utf-8") if ass_path else "")
        return {"ok": True, "lufs": -14.0}

    monkeypatch.setattr(render_mod, "render_unit", _fake_render_unit)
    monkeypatch.setattr(ffmpeg_bin, "supports_captions", lambda: True)
    monkeypatch.setattr(ass_mod, "emoji_probe", lambda: False)
    monkeypatch.setattr(
        burned_detect,
        "detect_burned_captions",
        lambda *a, **kw: burned_detect.BurnedCaptionResult(has_burned_captions=False),
    )
    monkeypatch.setattr(renderer, "verify_output", lambda p, d: {"ok": True, "duration": d, "width": 1080, "height": 1920})
    monkeypatch.setattr(render_mod.phash, "clip_phash", lambda *a, **kw: None)
    monkeypatch.setattr(
        qc_mod,
        "verify_burned_subtitles",
        lambda *a, **kw: SimpleNamespace(ok=True, reason="ok", to_json=lambda: {"ok": True}),
    )

    job_dir = tmp_path / "two_clips"
    job_dir.mkdir()
    phrase = "Wait until the end"
    unit_with_hook = {
        "start": 0.0, "end": 4.0, "duration": 4.0,
        "segments": [{"start": 0.0, "end": 4.0}],
        "mode": "speech",
        "caption_preset": "classic",
        "hook_overlay": {
            "text": phrase,
            "archetype": "curiosity_gap",
            "start": 0.0,
            "end": 3.0,
            "exact": True,
        },
        "layer_types": ["hook"],
        "layers": [{"type": "text_info", "adds_info": True}],
        "prepublish_score": 80,
        "kind": "single",
    }
    unit_missing_hook = {
        "start": 5.0, "end": 9.0, "duration": 4.0,
        "segments": [{"start": 5.0, "end": 9.0}],
        "mode": "speech",
        "caption_preset": "classic",
        "layer_types": [],
        "layers": [],
        "prepublish_score": 80,
        "kind": "single",
    }
    ctx = SimpleNamespace(
        job=SimpleNamespace(dir=job_dir, id="two_clips"),
        job_dir=job_dir,
        settings=Settings(
            profile="autoclip",
            autoclip={
                "info_card": False,
                "graphics": False,
                "sfx": False,
                "keyword_callouts": False,
                "visual_overlays": False,
                "required_hooks": [phrase],
            },
        ),
        prior={
            "ingest": {"media_path": "fake.mp4", "probe": {"width": 1080, "height": 1920, "duration": 10.0, "fps": 25.0}},
            "diarize": {
                "segments": [
                    {"speaker": "A", "words": [{"word": "hello", "start": 0.2, "end": 0.8}]},
                    {"speaker": "A", "words": [{"word": "world", "start": 5.2, "end": 5.8}]},
                ]
            },
            "events": {"timeline": [], "curves_path": str(curves_path)},
            "score": {"clips": [{"start": 0.0, "end": 4.0}, {"start": 5.0, "end": 9.0}]},
            "camera": {"trajectories": {"0": str(traj_0), "1": str(traj_1)}},
            "autoclip": {
                "order": [0, 1],
                "units": {"0": unit_with_hook, "1": unit_missing_hook},
                "options_fingerprint": "fp",
            },
        },
        emit=lambda *a, **k: None,
    )

    res = render_mod.run_render(ctx)
    assert len(res["outputs"]) == 1
    made = res["outputs"][0]
    assert made["clip"] == 0
    assert made["excluded"] is False
    assert Path(made["path"]).is_file()
    assert len(captured_ass) == 1 and phrase in captured_ass[0]
    assert len(list(job_dir.rglob("*.mp4"))) == 1

    rej = res.get("rejected") or {}
    assert "1" in rej
    assert "0" not in rej
    assert "required_hook_not_drawn" in (rej["1"].get("reasons") or [])

def test_hs24b_run_render_skips_hs23_quote_if_fits_for_exact_hook(tmp_path: Path, monkeypatch):
    traj_path = tmp_path / "traj_0.json"
    n = 100
    traj_path.write_text(json.dumps({
        "clip_start": 0.0,
        "clip_end": 4.0,
        "fps": 25,
        "frames": [[0.0, 0.0, 1080.0, 1920.0]] * n,
        "cuts": [],
        "punches": [],
        "union_locked": [],
        "meta": {"faces": {}, "layout": layouts.FULL},
    }))
    curves_path = tmp_path / "curves.json"
    curves_path.write_text(json.dumps({"rms": [0.1] * 40, "grid_sec": 0.1}))

    captured_ass: list[str] = []

    def _fake_render_unit(media, out_path, segs, trajs, ass_path, fonts_dir, **kwargs):
        out_path.write_bytes(b"fake_mp4")
        captured_ass.append(Path(ass_path).read_text(encoding="utf-8") if ass_path else "")
        return {"ok": True, "lufs": -14.0}

    monkeypatch.setattr(render_mod, "render_unit", _fake_render_unit)
    monkeypatch.setattr(ffmpeg_bin, "supports_captions", lambda: True)
    monkeypatch.setattr(ass_mod, "emoji_probe", lambda: False)
    monkeypatch.setattr(
        burned_detect,
        "detect_burned_captions",
        lambda *a, **kw: burned_detect.BurnedCaptionResult(has_burned_captions=False),
    )
    monkeypatch.setattr(renderer, "verify_output", lambda p, d: {"ok": True, "duration": d, "width": 1080, "height": 1920})
    monkeypatch.setattr(render_mod.phash, "clip_phash", lambda *a, **kw: None)
    monkeypatch.setattr(
        qc_mod,
        "verify_burned_subtitles",
        lambda *a, **kw: SimpleNamespace(ok=True, reason="ok", to_json=lambda: {"ok": True}),
    )

    def _ctx(unit: dict, ac_opts: dict, job_id: str):
        return SimpleNamespace(
            job=SimpleNamespace(dir=tmp_path / job_id, id=job_id),
            job_dir=tmp_path / job_id,
            settings=Settings(
                profile="autoclip",
                autoclip={
                    "info_card": False,
                    "graphics": False,
                    "sfx": False,
                    "keyword_callouts": False,
                    "visual_overlays": False,
                    **ac_opts,
                },
            ),
            prior={
                "ingest": {"media_path": "fake.mp4", "probe": {"width": 1080, "height": 1920, "duration": 10.0, "fps": 25.0}},
                "diarize": {"segments": [{"speaker": "A", "words": [{"word": "hello", "start": 0.2, "end": 0.8}]}]},
                "events": {"timeline": [], "curves_path": str(curves_path)},
                "score": {"clips": [{"start": 0.0, "end": 4.0}]},
                "camera": {"trajectories": {"0": str(traj_path)}},
                "autoclip": {"order": [0], "units": {"0": unit}, "options_fingerprint": "fp"},
            },
            emit=lambda *a, **k: None,
        )

    # exact=True hook with "made-up name Blorb" MUST NOT have HS23 quotes added
    (tmp_path / "exact_no_quote").mkdir()
    phrase = "He used made-up name Blorb"
    assert '"Blorb"' in headline.quote_if_fits(phrase), "sanity check: HS23 normally quotes Blorb"
    unit_exact = {
        "start": 0.0, "end": 4.0, "duration": 4.0,
        "segments": [{"start": 0.0, "end": 4.0}],
        "mode": "speech",
        "caption_preset": "classic",
        "hook_overlay": {
            "text": phrase,
            "archetype": "curiosity_gap",
            "start": 0.0,
            "end": 3.0,
            "exact": True,
        },
        "layer_types": ["hook"],
        "layers": [{"type": "text_info", "adds_info": True}],
        "prepublish_score": 80,
        "kind": "single",
    }
    res_exact = render_mod.run_render(_ctx(unit_exact, {"required_hooks": [phrase]}, "exact_no_quote"))
    assert len(res_exact["outputs"]) == 1
    assert captured_ass
    ass_doc = captured_ass[-1]
    hook_lines = [
        line.split("}", 1)[-1].strip()
        for line in ass_doc.splitlines()
        if line.startswith("Dialogue:") and ",Hook_" in line
    ]
    assert " ".join(hook_lines) == phrase
    assert '"Blorb"' not in ass_doc


# ---------------------------------------------------------------------------
# 4. HS24(c): hook_must_contain rules
# ---------------------------------------------------------------------------

def test_hs24b_run_render_preserves_exact_hook_over_top_band_burned_text(tmp_path: Path, monkeypatch):
    """HS24(b): burned-text top-band clearing must not strip an exact required hook."""
    traj_path = tmp_path / "traj_tb.json"
    n = 100
    traj_path.write_text(json.dumps({
        "clip_start": 0.0,
        "clip_end": 4.0,
        "fps": 25,
        "frames": [[0.0, 0.0, 1080.0, 1920.0]] * n,
        "cuts": [],
        "punches": [],
        "union_locked": [],
        "meta": {"faces": {}, "layout": layouts.FULL},
    }))
    curves_path = tmp_path / "curves_tb.json"
    curves_path.write_text(json.dumps({"rms": [0.1] * 40, "grid_sec": 0.1}))

    captured_ass: list[str] = []

    def _fake_render_unit(media, out_path, segs, trajs, ass_path, fonts_dir, **kwargs):
        out_path.write_bytes(b"fake_mp4")
        captured_ass.append(Path(ass_path).read_text(encoding="utf-8") if ass_path else "")
        return {"ok": True, "lufs": -14.0}

    monkeypatch.setattr(render_mod, "render_unit", _fake_render_unit)
    monkeypatch.setattr(ffmpeg_bin, "supports_captions", lambda: True)
    monkeypatch.setattr(ass_mod, "emoji_probe", lambda: False)
    monkeypatch.setattr(
        burned_detect,
        "detect_burned_captions",
        lambda *a, **kw: burned_detect.BurnedCaptionResult(
            has_burned_captions=True, confidence=0.98, band_y=(0.05, 0.20)
        ),
    )
    monkeypatch.setattr(renderer, "verify_output", lambda p, d: {"ok": True, "duration": d, "width": 1080, "height": 1920})
    monkeypatch.setattr(render_mod.phash, "clip_phash", lambda *a, **kw: None)
    monkeypatch.setattr(
        qc_mod,
        "verify_burned_subtitles",
        lambda *a, **kw: SimpleNamespace(ok=True, reason="ok", to_json=lambda: {"ok": True}),
    )

    job_dir = tmp_path / "top_band"
    job_dir.mkdir()
    unit = {
        "start": 0.0, "end": 4.0, "duration": 4.0,
        "segments": [{"start": 0.0, "end": 4.0}],
        "mode": "speech",
        "caption_preset": "classic",
        "hook_overlay": {
            "text": "Wait until the end",
            "archetype": "curiosity_gap",
            "start": 0.0,
            "end": 3.0,
            "exact": True,
        },
        "layer_types": ["hook"],
        "layers": [{"type": "text_info", "adds_info": True}],
        "prepublish_score": 80,
        "kind": "single",
    }
    ctx = SimpleNamespace(
        job=SimpleNamespace(dir=job_dir, id="top_band"),
        job_dir=job_dir,
        settings=Settings(
            profile="autoclip",
            autoclip={
                "required_hooks": ["Wait until the end"],
                "suppress_on_burned_source": True,
                "info_card": False,
                "graphics": False,
                "sfx": False,
                "keyword_callouts": False,
                "visual_overlays": False,
            },
        ),
        prior={
            "ingest": {"media_path": "fake.mp4", "probe": {"width": 1080, "height": 1920, "duration": 10.0, "fps": 25.0}},
            "diarize": {"segments": [{"speaker": "A", "words": [{"word": "hello", "start": 0.2, "end": 0.8}]}]},
            "events": {"timeline": [], "curves_path": str(curves_path)},
            "score": {"clips": [{"start": 0.0, "end": 4.0}]},
            "camera": {"trajectories": {"0": str(traj_path)}},
            "autoclip": {"order": [0], "units": {"0": unit}, "options_fingerprint": "fp"},
        },
        emit=lambda *a, **k: None,
    )
    res = render_mod.run_render(ctx)
    assert len(res["outputs"]) == 1
    assert captured_ass and "Wait until the end" in captured_ass[-1]


def test_hs24c_quotes_of_enforces_hook_must_contain():
    said = "Acme AI doubled our deploy speed. Every team noticed the jump."
    words = [{"word": w, "start": i * 0.4, "end": i * 0.4 + 0.3} for i, w in enumerate(said.split())]
    facts = headline.Facts(said=said, title="DevOps Talk", must_contain="Acme AI")
    raw_quotes = [
        "Every team noticed the jump.",
        "Acme AI doubled our deploy speed.",
    ]
    kept, why = headline.quotes_of(raw_quotes, words, facts)
    assert len(kept) == 1
    assert "acme ai" in kept[0]["text"].lower()

    kept_none, why_none = headline.quotes_of(["Every team noticed the jump."], words, facts)
    assert kept_none == []
    assert why_none in ("hook_must_contain", "headline_campaign_rules")


def test_hs24c_judge_enforces_hook_must_contain():
    facts = headline.Facts(
        said="Acme AI cut our deploy time in half this quarter.",
        title="DevOps Talk",
        must_contain="Acme AI",
    )

    ok_rec, ok_why = headline.judge(
        {"text": "The speaker says Acme AI cut deploy time", "who": "The speaker", "basis": "Acme AI cut our deploy time in half"},
        facts,
    )
    assert ok_rec is not None and ok_why == ""

    ok_case, ok_case_why = headline.judge(
        {"text": "The speaker says ACME AI cut deploy time", "who": "The speaker", "basis": "Acme AI cut our deploy time in half"},
        facts,
    )
    assert ok_case is not None and ok_case_why == ""

    bad_rec, bad_why = headline.judge(
        {"text": "The speaker says Acme cut deploy time", "who": "The speaker", "basis": "Acme AI cut our deploy time in half"},
        facts,
    )
    assert bad_rec is None and bad_why == "hook_must_contain"

    rm_ok, rm_ok_why = headline.ready_made("Why Acme AI doubled deploy speed", facts)
    assert rm_ok is not None and rm_ok_why == ""


def test_hs24c_ready_made_missing_must_contain_reports_hook_must_contain():
    """HS24(c): candidates without hook_must_contain fail with 'hook_must_contain'."""
    facts = headline.Facts(
        said="Acme AI cut our deploy time in half this quarter.",
        title="DevOps Talk",
        must_contain="Acme AI",
    )
    rm_bad, rm_why = headline.ready_made("Why deploy time dropped by half", facts)
    assert rm_bad is None
    assert rm_why == "hook_must_contain"


def test_hs24c_stage_layers_refuses_missing_must_contain_even_when_headline_optional(tmp_path: Path):
    stage = AutoclipStage()
    opts = AutoclipOptions(hook_must_contain="Acme AI", headline_optional=True)
    unit = _sample_unit(duration=15.0, text_words="We cut our deploy time in half this quarter.")

    def _write(tried):
        return {
            "curiosity_gap": {
                "text": "The speaker says deploy time dropped fast",
                "who": "The speaker",
                "basis": "We cut our deploy time in half",
            }
        }

    def _check(texts):
        return (
            [{"why": "", "ok": True, "verdict": "true", "odd": False, "pull": 8.0, "proof": ["We cut our deploy time in half"], "against": []} for _ in texts],
            [],
            "",
        )

    reason = stage._layers(
        unit,
        opts,
        vo_ready=False,
        vo_dir=tmp_path,
        i=0,
        title="DevOps Talk",
        windows=((0.0, 2.2), (4.0, 8.0)),
        desk=(_write, _check),
    )
    assert reason in ("hook_must_contain", "headline_campaign_rules")
    assert not unit.get("_headlines")
    assert "hook_overlay" not in unit or not unit["hook_overlay"]


def test_hs24c_stage_layers_enforces_3s_window_for_hook_must_contain(tmp_path: Path):
    stage = AutoclipStage()
    opts = AutoclipOptions(hook_must_contain="Acme AI")
    unit = _sample_unit(duration=15.0, text_words="Acme AI cut our deploy time in half this quarter.")

    def _write(tried):
        return {
            "curiosity_gap": {
                "text": "The speaker says Acme AI cut deploy time",
                "who": "The speaker",
                "basis": "Acme AI cut our deploy time in half",
            }
        }

    def _check(texts):
        return (
            [{"why": "", "ok": True, "verdict": "true", "odd": False, "pull": 8.0, "proof": ["Acme AI cut our deploy time in half"], "against": []} for _ in texts],
            [],
            "",
        )

    reason = stage._layers(
        unit,
        opts,
        vo_ready=False,
        vo_dir=tmp_path,
        i=0,
        title="DevOps Talk",
        windows=((0.0, 2.1), (4.0, 8.0)),
        desk=(_write, _check),
    )
    assert reason == ""
    headlines = unit.get("_headlines") or {}
    assert headlines
    arche, rec = next(iter(headlines.items()))
    assert "acme ai" in rec["text"].lower()
    span = _hook_span((0.0, 2.1), unit["duration"], opts)
    AutoclipStage._show_headline(unit, arche, span)
    ho = unit["hook_overlay"]
    assert "acme ai" in ho["text"].lower()
    assert ho["start"] == 0.0
    assert ho["end"] >= 3.0


def test_hs24c_muted_pass_rejects_rewrite_missing_must_contain():
    stage = AutoclipStage()
    original = "How Acme AI cut deploy time"
    unit = _sample_unit(duration=12.0, text_words="Acme AI cut our deploy time in half this quarter.")
    unit["hook_overlay"] = {
        "text": original,
        "archetype": "curiosity_gap",
        "start": 0.0,
        "end": 3.0,
        "exact": False,
    }
    kept = {0: unit}

    class _FakeLlm:
        def __init__(self):
            self.calls = 0

        def json(self, prompt, schema, images=None):
            self.calls += 1
            return {
                "clips": [{
                    "index": 0,
                    "understandable": False,
                    "reason": "Could be clearer",
                    "rewrite": "How deploy time dropped in half",  # omits Acme AI!
                }]
            }

    llm = _FakeLlm()
    stage._muted_pass(llm, kept, unit["words"], [0], tighten=False, must_contain="Acme AI")
    assert llm.calls == 1, "sanity check: muted pass must actually evaluate the non-exact hook"
    assert "acme ai" in unit["hook_overlay"]["text"].lower()


# ---------------------------------------------------------------------------
# 5. Property tests named with HS24 (Hypothesis, fixed seed)
# ---------------------------------------------------------------------------

_TOK = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789\u00e9\u00f1\u00fc",
    min_size=2,
    max_size=9,
).filter(lambda s: any(c.isalpha() for c in s))

_HOOK_STR = st.tuples(
    st.lists(_TOK, min_size=2, max_size=5),
    st.sampled_from(["", ".", "!", "?", "..."]),
).map(lambda tp: " ".join(tp[0]) + tp[1])


@seed(SEED)
@_prop(60)
@given(
    choices=st.lists(_HOOK_STR, min_size=1, max_size=5, unique_by=lambda s: s.lower()),
    chosen=st.one_of(st.none(), st.integers(min_value=-1, max_value=6)),
    flags=st.lists(
        st.tuples(
            st.booleans(),
            st.lists(st.text(alphabet="abcdefghij ", min_size=3, max_size=12).filter(str.strip), min_size=0, max_size=2),
            st.lists(st.text(alphabet="klmnopqrst ", min_size=3, max_size=12).filter(str.strip), min_size=0, max_size=2),
        ),
        min_size=5,
        max_size=5,
    ),
)
def test_hs24_property_select_required_and_options(choices, chosen, flags):
    # Options preserve case/punctuation while normalizing whitespace and round-tripping JSON
    padded_choices = [f"  {'   '.join(c.split())}  " for c in choices]
    opts = AutoclipOptions(required_hooks=padded_choices)
    normed = [_norm_ws(c) for c in choices]
    assert opts.required_hooks == normed
    assert AutoclipOptions.from_json(opts.to_json()).required_hooks == normed

    lines = []
    for idx in range(len(choices)):
        t_flag, proof, against = flags[idx]
        lines.append({
            "index": idx,
            "true_for_clip": t_flag,
            "proof": proof,
            "against": against,
        })

    # Independent HS24(a) mathematical predicate
    valid_idx = isinstance(chosen, int) and not isinstance(chosen, bool) and 0 <= chosen < len(choices)
    expected_ok = (
        valid_idx
        and flags[chosen][0] is True
        and len(flags[chosen][1]) >= 1
        and len(flags[chosen][2]) == 0
    )

    settled = headline.select_required(
        opts.required_hooks,
        lambda: {"chosen": chosen, "lines": lines},
        ["curiosity_gap", "bold_claim"],
    )
    if expected_ok:
        assert settled.why == ""
        assert len(settled.records) == 1
        rec = next(iter(settled.records.values()))
        assert rec["text"] == normed[chosen]
        assert rec.get("exact") is True
    else:
        assert settled.records == {}
        assert settled.why == "required_hook_none"


@seed(SEED + 1)
@_prop(50)
@given(
    phrase=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ", min_size=3, max_size=8),
        min_size=1,
        max_size=2,
    ).map(lambda ws: " ".join(ws)),
    tail=st.lists(
        st.text(alphabet="abcdefghijklm", min_size=3, max_size=7),
        min_size=2,
        max_size=3,
    ).map(lambda ws: " ".join(ws)),
)
def test_hs24_property_hook_must_contain(phrase, tail):
    facts = headline.Facts(
        said=f"{phrase} {tail} happened on stage.",
        title="Show",
        must_contain=phrase,
    )
    if phrase.lower() not in tail.lower():
        rec_bad, why_bad = headline.judge(
            {
                "text": f"The speaker explains {tail}",
                "who": "The speaker",
                "basis": f"{phrase} {tail} happened on stage",
            },
            facts,
        )
        assert rec_bad is None
        assert why_bad == "hook_must_contain"

        rec_ok, why_ok = headline.judge(
            {
                "text": f"The speaker explains {phrase.swapcase()} {tail}",
                "who": "The speaker",
                "basis": f"{phrase} {tail} happened on stage",
            },
            facts,
        )
        assert rec_ok is not None
        assert why_ok == ""


# ---------------------------------------------------------------------------
# 6. Real render test: read rendered frames with Vision OCR
# ---------------------------------------------------------------------------

def test_hs24_real_render_required_hook_readable_in_first_3s_and_gone_after(tmp_path: Path, monkeypatch):
    """Render a real 6.5 s synthetic video through run_render and OCR the rendered PNG frames.

    Proves:
    - The exact required hook line (including trailing period and a phrase HS23 would normally
      quote) is visibly readable in the rendered picture within the first 3 seconds.
    - After the 3-second hook window ends, the required hook is gone from the rendered picture.
    """
    duration = 6.5
    fps = 25
    n_frames = int(duration * fps)
    src_mp4 = _make_synthetic_video(tmp_path / "src.mp4", duration=duration, width=1080, height=1920, fps=fps)

    traj_path = tmp_path / "traj_0.json"
    traj_path.write_text(json.dumps({
        "clip_start": 0.0,
        "clip_end": duration,
        "fps": fps,
        "frames": [[0.0, 0.0, 1080.0, 1920.0]] * n_frames,
        "cuts": [],
        "punches": [],
        "union_locked": [],
        "meta": {"faces": {}, "layout": layouts.FULL},
    }))
    curves_path = tmp_path / "curves.json"
    curves_path.write_text(json.dumps({"rms": [0.1] * int(duration * 10), "grid_sec": 0.1}))

    # Avoid external burned-caption detection or phash overhead while running the REAL ffmpeg render_unit
    monkeypatch.setattr(
        burned_detect,
        "detect_burned_captions",
        lambda *a, **kw: burned_detect.BurnedCaptionResult(has_burned_captions=False),
    )
    monkeypatch.setattr(render_mod.phash, "clip_phash", lambda *a, **kw: None)

    required_line = "He used made-up name Blorb."
    unit = {
        "start": 0.0,
        "end": duration,
        "duration": duration,
        "segments": [{"start": 0.0, "end": duration}],
        "mode": "speech",
        "caption_preset": "classic",
        "hook_overlay": {
            "text": required_line,
            "archetype": "curiosity_gap",
            "start": 0.0,
            "end": 3.0,
            "exact": True,
        },
        "layer_types": ["hook"],
        "layers": [{"type": "text_info", "adds_info": True}],
        "prepublish_score": 85,
        "kind": "single",
    }

    job_dir = tmp_path / "render_job"
    job_dir.mkdir()
    ctx = SimpleNamespace(
        job=SimpleNamespace(dir=job_dir, id="hs24-real-render"),
        job_dir=job_dir,
        settings=Settings(
            profile="autoclip",
            autoclip={
                "required_hooks": [required_line],
                "info_card": False,
                "graphics": False,
                "sfx": False,
                "keyword_callouts": False,
                "visual_overlays": False,
            },
        ),
        prior={
            "ingest": {
                "media_path": str(src_mp4),
                "probe": {"width": 1080, "height": 1920, "duration": duration, "fps": float(fps)},
            },
            "diarize": {
                "segments": [{
                    "speaker": "A",
                    "words": [
                        {"word": "Hello", "start": 3.5, "end": 4.0},
                        {"word": "world", "start": 4.1, "end": 4.6},
                    ],
                }],
            },
            "events": {"timeline": [], "curves_path": str(curves_path)},
            "score": {"clips": [{"start": 0.0, "end": duration}]},
            "camera": {"trajectories": {"0": str(traj_path)}},
            "autoclip": {"order": [0], "units": {"0": unit}, "options_fingerprint": "fp-real"},
        },
        emit=lambda *a, **k: None,
    )

    res = render_mod.run_render(ctx)
    assert not res.get("rejected"), f"unexpected rejection: {res.get('rejected')}"
    assert len(res["outputs"]) == 1
    out_mp4 = Path(res["outputs"][0]["path"])
    assert out_mp4.is_file()

    # Check rendered frames inside the first 3 seconds
    early_texts = []
    for t_early in (0.8, 1.6, 2.4):
        png = _extract_frame(out_mp4, t_early, tmp_path / f"frame_{t_early:.1f}.png")
        ocr = _ocr_png_macos(png)
        early_texts.append((t_early, ocr))
        norm_ocr = _norm_ws(ocr)
        assert required_line in norm_ocr, (
            f"at t={t_early}s expected exact hook {required_line!r} readable in frame, OCR saw: {ocr!r}"
        )
        assert '"Blorb"' not in norm_ocr, (
            f"at t={t_early}s HS23 must not add quotes around exact required hook, OCR saw: {ocr!r}"
        )

    # Check rendered frames after the 3-second hook window: required hook must be gone
    for t_late in (4.2, 5.5):
        png = _extract_frame(out_mp4, t_late, tmp_path / f"frame_{t_late:.1f}.png")
        ocr = _ocr_png_macos(png)
        assert "Blorb" not in ocr and "made-up" not in ocr, (
            f"at t={t_late}s required hook should be gone after 3s, OCR still saw: {ocr!r}"
        )


def test_hs24_real_render_required_hook_replaced_by_card_after_3s(tmp_path: Path, monkeypatch):
    """Render a real 6.5 s video where a context card replaces the required hook after 3 s."""
    duration = 6.5
    fps = 25
    n_frames = int(duration * fps)
    src_mp4 = _make_synthetic_video(tmp_path / "src_card.mp4", duration=duration, width=1080, height=1920, fps=fps)

    traj_path = tmp_path / "traj_card.json"
    traj_path.write_text(json.dumps({
        "clip_start": 0.0,
        "clip_end": duration,
        "fps": fps,
        "frames": [[0.0, 0.0, 1080.0, 1920.0]] * n_frames,
        "cuts": [],
        "punches": [],
        "union_locked": [],
        "meta": {"faces": {}, "layout": layouts.FULL},
    }))
    curves_path = tmp_path / "curves_card.json"
    curves_path.write_text(json.dumps({"rms": [0.1] * int(duration * 10), "grid_sec": 0.1}))

    monkeypatch.setattr(
        burned_detect,
        "detect_burned_captions",
        lambda *a, **kw: burned_detect.BurnedCaptionResult(has_burned_captions=False),
    )
    monkeypatch.setattr(render_mod.phash, "clip_phash", lambda *a, **kw: None)

    required_line = "Wait until the end."
    card_text = "Second test phase begins"
    unit = {
        "start": 0.0,
        "end": duration,
        "duration": duration,
        "segments": [{"start": 0.0, "end": duration}],
        "mode": "speech",
        "caption_preset": "classic",
        "card_style": "headline",
        "hook_overlay": {
            "text": required_line,
            "archetype": "curiosity_gap",
            "start": 0.0,
            "end": 3.0,
            "exact": True,
        },
        "card": {
            "text": card_text,
            "start_s": 3.5,
            "end_s": 6.0,
            "adds_info": True,
        },
        "layer_types": ["hook", "card"],
        "layers": [
            {"type": "text_info", "adds_info": True},
            {"type": "card", "text": card_text, "start_s": 3.5, "end_s": 6.0, "adds_info": True},
        ],
        "prepublish_score": 85,
        "kind": "single",
    }

    job_dir = tmp_path / "render_card_job"
    job_dir.mkdir()
    ctx = SimpleNamespace(
        job=SimpleNamespace(dir=job_dir, id="hs24-real-card"),
        job_dir=job_dir,
        settings=Settings(
            profile="autoclip",
            autoclip={
                "required_hooks": [required_line],
                "info_card": True,
                "graphics": False,
                "sfx": False,
                "keyword_callouts": False,
                "visual_overlays": False,
            },
        ),
        prior={
            "ingest": {
                "media_path": str(src_mp4),
                "probe": {"width": 1080, "height": 1920, "duration": duration, "fps": float(fps)},
            },
            "diarize": {
                "segments": [{
                    "speaker": "A",
                    "words": [
                        {"word": "Hello", "start": 3.6, "end": 4.0},
                        {"word": "world", "start": 4.1, "end": 4.5},
                    ],
                }],
            },
            "events": {"timeline": [], "curves_path": str(curves_path)},
            "score": {"clips": [{"start": 0.0, "end": duration}]},
            "camera": {"trajectories": {"0": str(traj_path)}},
            "autoclip": {"order": [0], "units": {"0": unit}, "options_fingerprint": "fp-card"},
        },
        emit=lambda *a, **k: None,
    )

    res = render_mod.run_render(ctx)
    assert not res.get("rejected"), f"unexpected rejection: {res.get('rejected')}"
    assert len(res["outputs"]) == 1
    out_mp4 = Path(res["outputs"][0]["path"])

    # In the first 3 seconds: required hook is readable and card is not yet shown
    for t_early in (0.8, 2.2):
        ocr = _norm_ws(_ocr_png_macos(_extract_frame(out_mp4, t_early, tmp_path / f"card_early_{t_early:.1f}.png")))
        assert required_line in ocr, f"t={t_early}s expected hook {required_line!r}, OCR saw {ocr!r}"
        assert "Second test phase" not in ocr

    # After 3.5 seconds: required hook is gone and replaced by the card text
    ocr_late = _norm_ws(_ocr_png_macos(_extract_frame(out_mp4, 4.5, tmp_path / "card_late_4.5.png")))
    assert required_line not in ocr_late and "Wait until" not in ocr_late, (
        f"t=4.5s hook should be gone, OCR saw {ocr_late!r}"
    )
    assert "second test phase" in ocr_late.lower(), (
        f"t=4.5s card should replace hook, OCR saw {ocr_late!r}"
    )
