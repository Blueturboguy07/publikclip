r"""Unit & real-FFmpeg regression tests for the caption + visual retention + QC gate upgrade.

Covers:
  1. captions/burned_detect.py: connected-component glyph uniformity rejecting high-contrast
     non-text clutter / faces / solid bars, confidence field & >= 0.85 threshold, tightened
     y=0.52..0.92 dynamic zone & min_transitions=14.0.
  2. autoclip_profile/options.py: new retention & suppression knobs + high-contrast pools.
  3. captions/ass.py: viral_gold preset, active-word highlight + outline >= 4 on ALL presets,
     Windows path quoting in emoji_probe() via renderer._q(...), count_cap_dialogues(),
     and cap_sample_timestamps().
  4. autoclip_profile/retention.py + bundled CC0 WAV SFX: extract_keyword_callouts(),
     callout_dialogues(), single-line \p1 + \clip progress_bar_dialogues(), WAV SFX assets,
     plan_sfx_cues(), and non-blocking resolve_visual_overlays().
  5. autoclip_profile/render.py: emphasis remap bug fix under dropped words, fail-fast when
     not captions_ok on spoken units, B-roll composited before subtitles, event-linked effects
     (HS6), and render.json telemetry fields.
  6. asr/stage.py: 20s dense-speech window (>= 18 words) keeps video in speech mode.
  7. render/qc.py: real FFmpeg render PASS with animated viral_gold captions vs FAIL on
     top-card-only / no-caption / unburned-caption / black MP4, plus run_render exclusion
     with `qc_failed:...`.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import wave

import cv2
import numpy as np
import pytest

from publikclip_pipeline import config
from publikclip_pipeline.asr import stage as asr_stage
from publikclip_pipeline.autoclip_profile import options, render as ac_render, retention, rotation, screen_plan, speech_captions, tighten
from publikclip_pipeline.camera import director
from publikclip_pipeline.captions import ass as ass_mod, burned_detect
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.render import ffmpeg_bin, qc, renderer
from publikclip_pipeline.render.stage import RenderStage


class _FixedStage(queue.Stage):
    schema_version = 1

    def __init__(self, name: str, data: dict):
        self.name = name
        self._data = data

    def run(self, ctx: queue.StageContext) -> dict:
        return self._data


# ---------------------------------------------------------------------------
# 1. Burned-in caption detector: glyph uniformity & confidence >= 0.85
# ---------------------------------------------------------------------------


def test_burned_detect_rejects_high_contrast_clutter_and_upper_band_false_positives():
    """Random moving bright/dark clutter (clothing, shelves, foliage) and text in
    y=0.45..0.51 (above the tightened y=0.52..0.92 zone) must NOT trigger burned captions."""
    rng = np.random.default_rng(42)
    clutter_frames: list[np.ndarray] = []
    for i in range(12):
        fr = np.full((1920, 1080, 3), (38, 45, 52), dtype=np.uint8)
        # Scattered high-contrast rectangles & diagonal edges of wildly varying heights/baselines
        for j in range(18):
            rx = int(rng.integers(140, 900))
            ry = int(rng.integers(1120, 1520))
            rw = int(rng.integers(8, 120))
            rh = int(rng.integers(8, 95))
            cv2.rectangle(fr, (rx - 4, ry - 4), (rx + rw + 4, ry + rh + 4), (10, 10, 10), -1)
            cv2.rectangle(fr, (rx, ry), (rx + rw, ry + rh), (240, 240, 240), -1)
        clutter_frames.append(fr)

    res_clutter = burned_detect.detect_burned_captions_from_frames(clutter_frames)
    assert res_clutter.has_burned_captions is False, res_clutter
    assert res_clutter.confidence < 0.85
    assert "confidence" in res_clutter.to_json()

    # Text placed at y=0.46 (above tightened 0.52 floor) should not trigger dynamic_burned_subtitles
    upper_frames: list[np.ndarray] = []
    phrases = [
        "UPPER ZONE ONE",
        "UPPER ZONE TWO",
        "UPPER ZONE THREE",
        "UPPER ZONE FOUR",
    ]
    for i in range(12):
        fr = np.full((1920, 1080, 3), (35, 42, 48), dtype=np.uint8)
        txt = phrases[i % len(phrases)]
        cv2.putText(fr, txt, (220, int(0.47 * 1920)), cv2.FONT_HERSHEY_SIMPLEX, 2.0, (0, 0, 0), 10, cv2.LINE_AA)
        cv2.putText(fr, txt, (220, int(0.47 * 1920)), cv2.FONT_HERSHEY_SIMPLEX, 2.0, (255, 255, 255), 4, cv2.LINE_AA)
        upper_frames.append(fr)

    res_upper = burned_detect.detect_burned_captions_from_frames(upper_frames)
    assert res_upper.has_burned_captions is False, res_upper


def test_burned_detect_high_confidence_on_real_changing_lower_third_subtitles():
    frames: list[np.ndarray] = []
    phrases = [
        "DISTRIBUTION BEATS EVERYTHING",
        "ATTENTION COMPOUNDS FASTER",
        "MODERN CONSUMER MARKETS",
        "FOUNDERS SHIP DAILY NOW",
    ]
    for i in range(12):
        fr = np.full((1920, 1080, 3), (40, 46, 54), dtype=np.uint8)
        txt = phrases[i % len(phrases)]
        y = int(0.76 * 1920)
        cv2.putText(fr, txt, (120, y), cv2.FONT_HERSHEY_DUPLEX, 1.9, (0, 0, 0), 12, cv2.LINE_AA)
        cv2.putText(fr, txt, (120, y), cv2.FONT_HERSHEY_DUPLEX, 1.9, (255, 255, 255), 5, cv2.LINE_AA)
        frames.append(fr)

    res = burned_detect.detect_burned_captions_from_frames(frames)
    assert res.has_burned_captions is True, res
    assert res.reason == "dynamic_burned_subtitles"
    assert res.confidence >= 0.85


# ---------------------------------------------------------------------------
# 2. Options & high-contrast caption presets + Windows emoji_probe quoting
# ---------------------------------------------------------------------------


def test_options_defaults_and_high_contrast_pools():
    opts = options.AutoclipOptions()
    assert opts.suppress_on_burned_source is False
    assert opts.visual_overlays is True
    assert opts.max_visual_overlays == 2
    assert opts.keyword_callouts is False  # HS1
    assert opts.progress_bar is False  # HS13
    assert opts.sfx is True
    assert options.DEFAULT_CAPTION_PRESETS == ["viral_gold", "hormozi", "beast", "karaoke-pop"]
    assert options.NICHE_CAPTION_PRESETS["podcast"] == ["viral_gold", "classic", "karaoke-pop"]
    assert options.NICHE_CAPTION_PRESETS["gaming"] == ["gaming_punch", "beast", "hormozi"]
    assert rotation.pools_ok(opts) is True


def test_ass_viral_gold_all_presets_high_contrast_and_helpers():
    vg = ass_mod.PRESETS["viral_gold"]
    assert vg.font == "Archivo Black"
    assert vg.size == 82
    assert vg.primary == "&H00FFFFFF"
    assert vg.active == "&H0000E5FF"
    assert vg.emphasis == "&H0000FF7F"
    assert vg.outline_color == "&H00000000"
    assert vg.outline == 6
    assert vg.shadow == 3
    assert vg.uppercase is True
    assert vg.margin_v == 500
    assert vg.pop is True
    assert vg.max_words == 3

    # NO preset lacks active-word highlight or solid black outline >= 4
    for name, pr in ass_mod.PRESETS.items():
        assert pr.active != pr.primary, f"{name} lacks active-word highlight"
        assert pr.outline_color == "&H00000000", f"{name} outline_color is not solid black"
        assert pr.outline >= 4, f"{name} outline {pr.outline} < 4"

    for name in ("podcast_clean", "minimal"):
        pr = ass_mod.PRESETS[name]
        assert pr.active == "&H0000E5FF"
        assert pr.shadow == 2
        assert pr.pop is True
        assert pr.margin_v == 500

    words = [
        ass_mod.Word("Revenue", 0.2, 0.7, emphasized=True),
        ass_mod.Word("grew", 0.7, 1.1),
        ass_mod.Word("300%", 1.1, 1.6, emphasized=True),
        ass_mod.Word("fast.", 1.6, 2.1),
        ass_mod.Word("Watch", 2.2, 2.6),
        ass_mod.Word("this", 2.6, 3.0),
        ass_mod.Word("exact", 3.0, 3.5),
        ass_mod.Word("play.", 3.5, 4.0),
    ]
    doc = ass_mod.build_ass(words, [], preset_name="viral_gold")
    assert ass_mod.count_cap_dialogues(doc) == 8
    ts = ass_mod.cap_sample_timestamps(doc, k=6)
    assert len(ts) == 6
    assert ts == sorted(ts)
    assert ts[0] < ts[-1]


def test_emoji_probe_uses_windows_safe_renderer_quoting(monkeypatch):
    seen_vfs: list[str] = []

    def fake_run(cmd, *a, **kw):
        if "-vf" in cmd:
            seen_vfs.append(cmd[cmd.index("-vf") + 1])
        out = Path(cmd[-1])
        out.write_bytes(b"img-0" if len(seen_vfs) == 1 else b"img-1")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(ffmpeg_bin, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(ffmpeg_bin, "supports_captions", lambda: True)
    monkeypatch.setattr(subprocess, "run", fake_run)

    q_calls: list[str] = []

    def win_q(path: str) -> str:
        q_calls.append(str(path))
        return "'" + str(path).replace("\\", "/").replace(":", "\\:").replace("'", "'\\''") + "'"

    monkeypatch.setattr(renderer, "_q", win_q)
    win_fonts = r"C:\Users\sam\publikclip\pipeline\fonts"
    ok = ass_mod.emoji_probe(win_fonts)
    assert ok is True
    assert len(seen_vfs) == 2
    assert len(q_calls) == 4  # both ass_path and fonts_dir quoted via renderer._q for both probes
    assert any(c.endswith("probe_0.ass") for c in q_calls)
    assert win_fonts in q_calls
    assert ":fontsdir='C\\:/Users/sam/publikclip/pipeline/fonts'" in seen_vfs[0]


# ---------------------------------------------------------------------------
# 3. Retention layers: callouts, progress bar, bundled CC0 WAV SFX, B-roll
# ---------------------------------------------------------------------------


def test_retention_callouts_progress_bar_sfx_and_offline_broll():
    words = [
        ass_mod.Word("Intro", 0.2, 0.8),
        ass_mod.Word("hook", 0.9, 1.5),
        ass_mod.Word("here.", 1.6, 2.2),
        ass_mod.Word("We", 3.3, 3.6),
        ass_mod.Word("hit", 3.6, 3.9),
        ass_mod.Word("$10M", 4.0, 4.5, emphasized=True),
        ass_mod.Word("revenue", 4.5, 5.1, emphasized=True),
        ass_mod.Word("using", 6.0, 6.4),
        ass_mod.Word("one", 6.5, 6.8),
        ass_mod.Word("secret", 9.6, 10.1, emphasized=True),
        ass_mod.Word("growth", 10.1, 10.6),
        ass_mod.Word("strategy", 15.2, 15.8, emphasized=True),
        ass_mod.Word("3x", 15.8, 16.3, emphasized=True),
        ass_mod.Word("faster.", 16.4, 17.0),
    ]
    unit = {"hook_overlay": {"start": 0.0, "end": 2.2}, "card": {"start": 0.0, "end": 2.5}}
    callouts = retention.extract_keyword_callouts(words, unit, clip_duration=20.0, max_callouts=3)
    assert 1 <= len(callouts) <= 3
    for c in callouts:
        assert c["start"] >= 3.2
        assert c["y"] == 1140
        assert c["end"] > c["start"]
    for a, b in zip(callouts, callouts[1:]):
        assert b["start"] - a["start"] >= 5.0

    cd = retention.callout_dialogues(callouts)
    assert len(cd) == 2 * len(callouts)
    assert any("CalloutBox" in ln and r"\p1" in ln for ln in cd)
    assert any("CalloutText" in ln and r"\pos(540,1140)" in ln for ln in cd)

    pb = retention.progress_bar_dialogues(20.0, color="&H0000E5FF")
    assert len(pb) == 1
    assert r"\p1" in pb[0] and r"\clip(" in pb[0] and r"\t(0,20000," in pb[0]

    # HS6: the licensed effects are valid PCM WAVs and follow visible events.
    for name in ("whoosh_in.wav", "cut_soft.wav", "ding.wav", "pop.wav", "thump.wav"):
        p = retention.sfx_path(name)
        assert p is not None and p.exists(), f"missing bundled SFX {name}"
        assert 4_000 <= p.stat().st_size <= 40_000
        with wave.open(str(p), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getnframes() > 500

    events = {"whoosh_in": 0.0, "pop": 4.0, "cut_soft": 9.0, "ding": 15.0}
    cues = retention.plan_sfx_cues(20.0, hook_at=0.0, graphics=[4.0], cuts=[9.0], punch_at=15.0)
    assert [c.name for c in cues] == list(events)
    assert all(abs(c.time_s - events[c.name]) <= 0.1 for c in cues)
    assert all(b.time_s - a.time_s >= 1.5 for a, b in zip(cues, cues[1:]))
    assert len(cues) <= 20 / 3

    # Non-blocking offline B-roll fallback returns [] when no overlays/key exist
    assert retention.resolve_visual_overlays({}, None, enabled=True, max_overlays=2, clip_duration=20.0) == []


# ---------------------------------------------------------------------------
# 4. Emphasis remap bug fix & ASR 20s dense-speech window & director punch-in
# ---------------------------------------------------------------------------


def test_emphasis_remap_matches_by_timestamp_not_blind_zip():
    """When tightening drops a word outside keep_ranges, surviving words must keep their
    OWN emphasized flags rather than shifting onto earlier indices via blind zip()."""
    raw_ws = [
        {"word": "dropped", "start": 0.1, "end": 0.4},   # outside win_start=1.0 -> dropped!
        {"word": "normal", "start": 1.2, "end": 1.6},    # kept, NOT emphasized
        {"word": "MILLION", "start": 1.8, "end": 2.3},   # kept, EMPHASIZED
        {"word": "end", "start": 2.5, "end": 2.9},       # kept, NOT emphasized
    ]
    src_ws = [
        ass_mod.Word("dropped", 0.1, 0.4, emphasized=True),
        ass_mod.Word("normal", 1.2, 1.6, emphasized=False),
        ass_mod.Word("MILLION", 1.8, 2.3, emphasized=True),
        ass_mod.Word("end", 2.5, 2.9, emphasized=False),
    ]
    rplan = tighten.plan_from_keep_ranges([[1.0, 3.0]])
    remapped = ac_render._remap_words_with_emphasis(raw_ws, src_ws, 3.0, rplan)
    assert [w.text for w in remapped] == ["normal", "MILLION", "end"]
    assert [w.emphasized for w in remapped] == [False, True, False]


def test_asr_dense_20s_speech_window_keeps_speech_mode():
    """A 10-minute video with 20 words packed into a 15-second burst stays in speech mode
    instead of falling back to sparse_speech -> music/action."""
    dense_words = [{"word": f"word{i}", "start": 120.0 + i * 0.7, "end": 120.4 + i * 0.7} for i in range(20)]
    segs_dense = [{"start": 120.0, "end": 135.0, "text": " ".join(w["word"] for w in dense_words), "words": dense_words}]
    assert asr_stage._has_dense_speech_window(segs_dense, window_s=20.0, min_words=18) is True

    # Truly sparse: 19 words spread 12s apart over 4 minutes -> no 20s window has >= 18 words
    sparse_words = [{"word": f"call{i}", "start": i * 12.0, "end": i * 12.0 + 0.5} for i in range(19)]
    segs_sparse = [{"start": 0.0, "end": 230.0, "text": "calls", "words": sparse_words}]
    assert asr_stage._has_dense_speech_window(segs_sparse, window_s=20.0, min_words=18) is False


def test_director_punch_responsiveness_preserves_stability():
    assert director.PUNCH_ZOOM >= 1.13
    assert director.PUNCH_RISE <= 0.22
    punches = director.punch_schedule(
        [],
        clip_start=0.0,
        clip_end=30.0,
        energy_dynamics=np.array([0.1, 0.95, 0.1, 0.1, 0.96, 0.1, 0.97, 0.1] * 38, dtype=float),
        dynamics_grid=0.1,
        sensitivity=5,
    )
    assert len(punches) >= 2
    for a, b in zip(punches, punches[1:]):
        assert b.start - a.start >= 2.6


# ---------------------------------------------------------------------------
# 5. Real FFmpeg end-to-end tests for QC Gate (PASS vs FAIL) + render wiring
# ---------------------------------------------------------------------------


def _make_clean_talking_video(path: Path, dur: float = 8.0) -> None:
    subprocess.run(
        [
            ffmpeg_bin.ffmpeg(), "-v", "error", "-y",
            "-f", "lavfi",
            "-i", (
                f"color=c=0x263238:s=1080x1920:r=25:d={dur},"
                "drawbox=x=320:y=420:w=440:h=520:color=0xC89B7B:t=fill,"
                "drawbox=x=220:y=960:w=640:h=560:color=0x37474F:t=fill"
            ),
            "-f", "lavfi", "-i", f"sine=f=320:d={dur}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
        timeout=90,
    )


def test_qc_gate_real_ffmpeg_pass_with_viral_gold_vs_fail_top_card_only_and_black(tmp_path):
    if not ffmpeg_bin.supports_captions():
        pytest.skip("libass subtitles filter required")

    dur = 8.0
    base = tmp_path / "base.mp4"
    _make_clean_talking_video(base, dur=dur)

    # HS12: short adjacent words fit in pairs. Pin the legacy highlight preset
    # because this QC case checks how it looks in the encoded video.
    script = "We all need to get our work out to new fans now."
    words = [ass_mod.Word(token, 0.3 + i * 0.55, 0.8 + i * 0.55, emphasized=i in (6, 10))
             for i, token in enumerate(script.split())]
    unit = {
        "duration": dur,
        "segments": [{"start": 0.0, "end": dur}],
        "hook_overlay": {"text": "HOW FOUNDERS SCALE", "archetype": "curiosity_gap", "start": 0.0, "end": 2.2, "held": False},
        "card": None,
        "card_style": "editorial_card",
    }
    callouts = retention.extract_keyword_callouts(words, unit, dur, max_callouts=2)
    look = ass_mod.PRESETS["viral_gold"]
    flat_words = screen_plan.flat_words([words], unit["segments"])
    screen = screen_plan.Screen(layout="full", look=look,
                                captions=speech_captions.chunk(flat_words, look, dur, colored=False))
    ass_good = tmp_path / "good.ass"
    ass_good.write_text(
        ac_render.build_unit_ass(
            unit, [words], [[]], "viral_gold", False, "", callouts=callouts, progress_bar=True, screen=screen
        ),
        encoding="utf-8",
    )

    # Render real MP4 with viral_gold + callout + progress bar + optional B-roll + SFX
    broll_img = tmp_path / "broll.png"
    img = np.full((320, 480, 3), (60, 140, 210), dtype=np.uint8)
    cv2.putText(img, "CHART", (110, 180), cv2.FONT_HERSHEY_SIMPLEX, 2.0, (255, 255, 255), 5)
    cv2.imwrite(str(broll_img), img)

    traj = {"fps": 25, "frames": [[0.0, 0.0, 1080.0, 1920.0]] * int(dur * 25), "cuts": [], "punches": []}
    mp4_good = tmp_path / "good.mp4"
    sfx_cues = retention.plan_sfx_cues(dur, hook_at=0.0, graphics=[3.5])  # HS6
    ac_render.render_unit(
        str(base),
        mp4_good,
        [{"start": 0.0, "end": dur}],
        [traj],
        ass_good,
        ass_mod.FONTS_DIR,
        loop_clip=False,
        lufs=-14.0,
        true_peak=-1.0,
        src_w=1080,
        src_h=1920,
        visual_overlays=[{"image_path": str(broll_img), "start": 3.5, "end": 5.0, "x": 0.5, "y": 0.24, "scale": 0.50}],
        sfx_cues=sfx_cues,
    )

    res_good = qc.verify_burned_subtitles(
        mp4_good, ass_good, require_spoken_captions=True, caption_preset="viral_gold"
    )
    assert res_good.ok is True, res_good
    assert res_good.cap_dialogue_count == 6  # HS12: this fixture has six pairs.
    assert res_good.has_active_highlight is True
    assert res_good.visible_frames >= 4
    assert res_good.non_black_start is True

    # FAIL Case 1: Top-card-only ASS (zero spoken Cap dialogues)
    ass_top_only = tmp_path / "top_only.ass"
    ass_top_only.write_text(
        ac_render.build_unit_ass(unit, [[]], [[]], "viral_gold", False, "", progress_bar=True),
        encoding="utf-8",
    )
    mp4_top_only = tmp_path / "top_only.mp4"
    ac_render.render_unit(
        str(base), mp4_top_only, [{"start": 0.0, "end": dur}], [traj], ass_top_only, ass_mod.FONTS_DIR,
        loop_clip=False, lufs=-14.0, true_peak=-1.0, src_w=1080, src_h=1920,
    )
    res_top = qc.verify_burned_subtitles(
        mp4_top_only, ass_top_only, require_spoken_captions=True, caption_preset="viral_gold"
    )
    assert res_top.ok is False
    assert res_top.reason == "no_cap_dialogues"

    # FAIL Case 2: ASS has Cap dialogues, but MP4 has NO burned subtitles (unburned / top-only video)
    res_unburned = qc.verify_burned_subtitles(
        mp4_top_only, ass_good, require_spoken_captions=True, caption_preset="viral_gold"
    )
    assert res_unburned.ok is False
    assert res_unburned.reason is not None and res_unburned.reason.startswith("subtitles_not_visible")

    # FAIL Case 3: Black MP4 fails start-frame check
    mp4_black = tmp_path / "black.mp4"
    subprocess.run(
        [
            ffmpeg_bin.ffmpeg(), "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=1080x1920:r=25:d=3",
            "-c:v", "libx264", "-preset", "ultrafast", str(mp4_black),
        ],
        check=True,
        timeout=60,
    )
    res_black = qc.verify_burned_subtitles(mp4_black, ass_good, require_spoken_captions=True)
    assert res_black.ok is False
    assert res_black.reason == "black_start_frame"


def test_run_render_fails_fast_when_spoken_and_no_libass(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(ffmpeg_bin, "ensure_capable", lambda progress=None: False)
    monkeypatch.setattr(ffmpeg_bin, "supports_captions", lambda: False)
    media = tmp_path / "src.mp4"
    media.write_bytes(b"src")
    settings = config.Settings(profile="autoclip")
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))
    curves = job.dir / "curves.json"
    curves.write_text(json.dumps({"rms": [0.2] * 100, "grid_sec": 0.1}))
    traj_p = job.dir / "traj_0.json"
    traj_p.write_text(json.dumps({"fps": 25, "frames": [[0.0, 0.0, 405.0, 720.0]] * 150, "cuts": [], "punches": []}))
    unit = {
        "index": 0, "kind": "single", "segments": [{"moment": 0, "start": 0.0, "end": 6.0}],
        "start": 0.0, "end": 6.0, "duration": 6.0,
        "layers": [{"type": "card"}], "layer_types": ["card"], "originality_planned": ["card"],
        "loop": False, "caption_preset": "viral_gold", "card_style": "editorial_card",
        "hook_overlay": None, "card": None, "vo": None, "muted_pass": True,
        "rank": 0, "prepublish_score": 80.0, "score_parts": {}, "base_score": 0.8,
        "best_platform": "shorts", "evidence": {}, "variety": {},
    }
    prior = {
        "ingest": {"media_path": str(media), "probe": {"width": 1280, "height": 720, "duration_sec": 6.0}},
        "diarize": {"segments": [{"start": 0.0, "end": 6.0, "words": [{"word": "Hello", "start": 0.5, "end": 1.0}]}]},
        "events": {"curves_path": str(curves), "timeline": []},
        "score": {"clips": [{"start": 0.0, "end": 6.0, "score": 0.8, "best_platform": "shorts"}]},
        "autoclip": {
            "profile": "autoclip",
            "options": options.AutoclipOptions().to_json(),
            "units": {"0": unit},
            "order": [0],
            "rejected": {},
        },
        "camera": {"trajectories": {"0": str(traj_p)}},
    }
    stages = [_FixedStage(k, v) for k, v in prior.items()] + [RenderStage()]
    with pytest.raises(queue.StageError, match="libass"):
        queue.run_stages(job, stages, lambda *_a, **_k: None)


def test_run_render_excludes_clip_with_qc_failed_when_qc_fails(tmp_path, monkeypatch):
    if not ffmpeg_bin.supports_captions():
        pytest.skip("libass subtitles filter required")

    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    dur = 6.0
    src = tmp_path / "src.mp4"
    _make_clean_talking_video(src, dur=2 * dur)
    card_options = options.AutoclipOptions(info_card=True).to_json()  # HS1
    settings = config.Settings(profile="autoclip", autoclip=card_options)
    job = queue.create_job("file", str(src), json.dumps(settings.to_json()))
    curves = job.dir / "curves.json"
    curves.write_text(json.dumps({"rms": [0.2] * 150, "grid_sec": 0.1}))
    traj_p = job.dir / "traj_0.json"
    traj_p.write_text(json.dumps({"fps": 25, "frames": [[0.0, 0.0, 1080.0, 1920.0]] * int(dur * 25), "cuts": [], "punches": []}))

    # Force QC to fail on clip 0 while clip 1 passes so render.json records clip 0 as excluded with qc_failed:
    real_verify = qc.verify_burned_subtitles
    calls = {"n": 0}

    def fake_verify(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return qc.SubtitleQCResult(ok=False, reason="subtitles_not_visible_0_of_6", non_black_start=True)
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(qc, "verify_burned_subtitles", fake_verify)

    script = "We saw how it all came down to one vote."
    words = [{"word": token, "start": round(0.4 + k * 0.5, 2), "end": round(0.8 + k * 0.5, 2)}
             for k, token in enumerate(script.split())]

    def _unit(idx: int) -> dict:
        # HS2: the failing and passing QC controls come from disjoint source moments.
        start, end = idx * dur, (idx + 1) * dur
        return {
            "index": idx, "kind": "single", "segments": [{"moment": idx, "start": start, "end": end}],
            "start": start, "end": end, "duration": dur,
            "layers": [{"type": "card"}], "layer_types": ["card"], "originality_planned": ["card"],
            "loop": False, "caption_preset": "viral_gold", "card_style": "editorial_card",
            "hook_overlay": None, "card": {"text": f"Clip {idx} note", "start": 0.0, "end": 2.2},
            "vo": None, "muted_pass": True, "rank": idx, "prepublish_score": 80.0,
            "score_parts": {}, "base_score": 0.8, "best_platform": "shorts", "evidence": {}, "variety": {},
        }

    prior = {
        "ingest": {"media_path": str(src), "probe": {"width": 1080, "height": 1920, "duration_sec": 2 * dur}},
        "diarize": {"segments": [
            {"start": 0.0, "end": dur, "words": words},
            {"start": dur, "end": 2 * dur, "words": [
                {**w, "start": w["start"] + dur, "end": w["end"] + dur} for w in words
            ]},
        ]},
        "events": {"curves_path": str(curves), "timeline": []},
        "score": {"clips": [
            {"start": 0.0, "end": dur, "score": 0.85, "best_platform": "shorts"},
            {"start": dur, "end": 2 * dur, "score": 0.80, "best_platform": "shorts"},
        ]},
        "autoclip": {
            "profile": "autoclip",
            "options": card_options,
            "units": {"0": _unit(0), "1": _unit(1)},
            "order": [0, 1],
            "rejected": {},
        },
        "camera": {"trajectories": {"0": str(traj_p), "1": str(traj_p)}},
    }
    stages = [_FixedStage(k, v) for k, v in prior.items()] + [RenderStage()]
    res = queue.run_stages(job, stages, lambda *_a, **_k: None)["render"]
    by_clip = {o["clip"]: o for o in res["outputs"]}
    assert by_clip[0]["excluded"] is True
    assert by_clip[0]["exclude_reason"] == "qc_failed:subtitles_not_visible_0_of_6"
    assert by_clip[0]["qc"]["ok"] is False
    assert by_clip[1]["excluded"] is False
    assert by_clip[1]["qc"]["ok"] is True
    assert by_clip[1]["source_words"] == 10
    assert by_clip[1]["burned_cap_words"] == 10
    assert by_clip[1]["cap_dialogue_count"] == 5  # HS12: the ten words pair up.
