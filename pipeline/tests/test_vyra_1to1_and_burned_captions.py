"""Comprehensive tests for VYRA 1:1 viral niche styling, cross-platform burned-in
caption detection, non-music `action` gameplay fallback, 720x720 -> 1080x1920 9:16
enforcement, and multi-card / prompt meta-leak elimination."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np
import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import cards, frame1, originality, options, rotation
from publikclip_pipeline.autoclip_profile.render import build_unit_ass, run_render
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.camera import director
from publikclip_pipeline.camera.asd import AsdAnalysis
from publikclip_pipeline.candidates.stage import CandidatesStage
from publikclip_pipeline.captions import ass as ass_mod
from publikclip_pipeline.captions import burned_detect
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.music import mode as music_mode
from publikclip_pipeline.music.moments import music_moments
from publikclip_pipeline.render import ffmpeg_bin, renderer
from publikclip_pipeline.render.stage import RenderStage
from publikclip_pipeline.scoring import llm as llm_mod
from headline_answers_b import answer_frame_headline
from publikclip_pipeline.scoring.stage import ScoreStage


class _FixedStage(queue.Stage):
    schema_version = 1

    def __init__(self, name: str, data: dict):
        self.name = name
        self._data = data

    def run(self, ctx: queue.StageContext) -> dict:
        return self._data


# ---------------------------------------------------------------------------
# 1. VYRA 1:1 Typography Presets & ASR Bracketed Noise Stripping
# ---------------------------------------------------------------------------


def test_vyra_podcast_clean_and_gaming_punch_1to1_specs():
    pc = ass_mod.PRESETS["podcast_clean"]
    assert pc.font == "Inter"
    assert pc.font_file == "Inter-Bold.ttf"
    assert (ass_mod.FONTS_DIR / pc.font_file).exists()
    assert pc.size == 64
    assert pc.primary == "&H00FFFFFF"
    assert pc.active == "&H0000E5FF"
    assert pc.emphasis == "&H0000E5FF"
    assert pc.outline_color == "&H00000000"
    assert pc.outline == 4
    assert pc.shadow == 2
    assert pc.bold is True
    assert pc.uppercase is False
    assert pc.margin_v == 500
    assert pc.pop is True
    assert pc.max_words == 3

    gp = ass_mod.PRESETS["gaming_punch"]
    assert gp.font == "Archivo Black"
    assert gp.font_file == "ArchivoBlack-Regular.ttf"
    assert (ass_mod.FONTS_DIR / gp.font_file).exists()
    assert gp.size == 58
    assert gp.primary == "&H00FFFFFF"
    assert gp.active == "&H0000E8FF"
    assert gp.emphasis == "&H0000E8FF"
    assert gp.outline_color == "&H00000000"
    assert gp.outline == 5
    assert gp.shadow == 1
    assert gp.uppercase is False
    assert gp.uppercase_emphasis is True
    assert gp.margin_v == 460
    assert gp.pop is True
    assert gp.max_words == 2


def test_vyra_chunking_single_line_and_uppercase_emphasis():
    words = [
        ass_mod.Word("Most", 0.0, 0.25, emphasized=False),
        ass_mod.Word("founders", 0.26, 0.55, emphasized=False),
        ass_mod.Word("never", 0.56, 0.85, emphasized=True),
        ass_mod.Word("survive", 0.86, 1.20, emphasized=False),
        ass_mod.Word("this", 1.21, 1.45, emphasized=False),
    ]
    pc_chunks = ass_mod.chunk_words(words, max_words=ass_mod.PRESETS["podcast_clean"].max_words)
    assert [len(c.words) for c in pc_chunks] == [3, 2]
    pc_doc = ass_mod.build_ass(words, [], preset_name="podcast_clean")
    cap_lines = [ln for ln in pc_doc.splitlines() if ln.startswith("Dialogue:") and ",Cap," in ln]
    assert cap_lines
    assert all(r"\N" not in ln for ln in cap_lines)
    assert "Most" in cap_lines[0] and "never" in cap_lines[0]

    gp_chunks = ass_mod.chunk_words(words, max_words=ass_mod.PRESETS["gaming_punch"].max_words)
    assert [len(c.words) for c in gp_chunks] == [2, 2, 1]
    gp_doc = ass_mod.build_ass(words, [], preset_name="gaming_punch")
    gp_lines = [ln for ln in gp_doc.splitlines() if ln.startswith("Dialogue:") and ",Cap," in ln]
    joined = "\n".join(gp_lines)
    assert "NEVER" in joined
    assert "survive" in joined
    assert "&H0000E8FF" in joined


def test_asr_noise_tokens_stripped_and_event_tags_gated_in_autoclip():
    raw_words = [
        {"word": "[applause]", "start": 0.0, "end": 0.3},
        {"word": "(laughs)", "start": 0.3, "end": 0.5},
        {"word": "Founders", "start": 0.6, "end": 1.0},
        {"word": "[laughter]", "start": 1.0, "end": 1.2},
        {"word": "build", "start": 1.2, "end": 1.5},
        {"word": "[music] products", "start": 1.5, "end": 2.0},
        {"word": "(applause)", "start": 2.0, "end": 2.3},
    ]
    cleaned = ass_mod.clean_word_dicts(raw_words)
    assert [w["word"] for w in cleaned] == ["Founders", "build", "products"]

    word_objs = [
        ass_mod.Word("[applause]", 0.0, 0.3),
        ass_mod.Word("Real", 0.4, 0.7),
        ass_mod.Word("[laughs]", 0.7, 0.9),
        ass_mod.Word("talk", 0.9, 1.2),
    ]
    events = [{"type": "laugh", "start": 0.5, "end": 1.4}, {"type": "applause", "start": 1.5, "end": 2.2}]

    direct_doc = ass_mod.build_ass(word_objs, events, preset_name="podcast_clean")
    cap_only = [ln for ln in direct_doc.splitlines() if ln.startswith("Dialogue:") and ",Cap," in ln]
    assert all("[applause]" not in ln.lower() and "[laughs]" not in ln.lower() for ln in cap_only)
    assert any(",Tag," in ln for ln in direct_doc.splitlines())

    opts = options.AutoclipOptions()
    assert opts.burn_event_tags is False
    assert opts.caption_presets == ["viral_gold", "hormozi", "beast", "karaoke-pop"]
    assert opts.suppress_on_burned_source is False
    assert rotation.pools_ok(opts) is True

    unit = {
        "duration": 4.0,
        "segments": [{"start": 0.0, "end": 4.0}],
        "hook_overlay": None,
        "card": None,
        "card_style": None,
    }
    unit_doc = build_unit_ass(unit, [word_objs], [events], "podcast_clean", False, "", burn_event_tags=opts.burn_event_tags)
    assert not any(",Tag," in ln for ln in unit_doc.splitlines())
    assert "[laughs]" not in unit_doc and "[applause]" not in unit_doc


def test_niche_style_routing_for_podcast_and_gaming():
    pod_opts = options.AutoclipOptions(niche_style="podcast")
    assert rotation.caption_preset_for(0, pod_opts) == "viral_gold"
    assert rotation.effective_caption_presets(pod_opts) == ["viral_gold", "classic", "karaoke-pop"]
    assert rotation.card_style_for(0, pod_opts) == "editorial_card"

    gam_opts = options.AutoclipOptions(niche_style="gaming")
    assert rotation.caption_preset_for(0, gam_opts) == "gaming_punch"
    assert rotation.effective_caption_presets(gam_opts) == ["gaming_punch", "beast", "hormozi"]
    assert rotation.pools_ok(gam_opts) is True


# ---------------------------------------------------------------------------
# 2. Cross-Platform Burned-In Caption Detector (Positive + Negative + End-to-End Render)
# ---------------------------------------------------------------------------


def _make_speech_words(dur_s: float = 14.0) -> list[dict]:
    vocab = [
        "Every", "single", "founder", "learns", "distribution", "beats",
        "everything", "when", "launching", "products", "online", "today",
        "because", "attention", "compounds", "faster", "than", "capital",
        "across", "modern", "consumer", "markets", "right", "now",
    ]
    out = []
    t = 0.4
    idx = 0
    while t + 0.45 < dur_s - 0.4:
        w = vocab[idx % len(vocab)]
        out.append({"word": w, "start": round(t, 3), "end": round(t + 0.38, 3), "speaker": 0})
        t += 0.48
        idx += 1
    return out


def _render_synthetic_base_video(path: Path, *, width: int = 1280, height: int = 720, duration: float = 15.0) -> None:
    """Clean synthetic talking-head/studio background, ZERO burned subtitles."""
    subprocess.run(
        [
            ffmpeg_bin.ffmpeg(), "-v", "error", "-y",
            "-f", "lavfi",
            "-i", (
                f"color=c=0x263238:s={width}x{height}:r=25:d={duration},"
                f"drawbox=x={width//2 - 90}:y={height//4}:w=180:h=220:color=0xD2A679:t=fill,"
                f"drawbox=x={width//2 - 150}:y={height//2 + 30}:w=300:h=240:color=0x37474F:t=fill"
            ),
            "-f", "lavfi", "-i", f"sine=frequency=220:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", str(path),
        ],
        check=True,
        timeout=120,
    )


def test_burned_caption_detector_positive_suppresses_double_captions_and_negative_renders_vyra(tmp_path, monkeypatch):
    if not ffmpeg_bin.supports_captions():
        pytest.skip("libass subtitles filter required")
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))

    dur = 15.0
    speech_words = _make_speech_words(dur)
    clean_src = tmp_path / "clean_src.mp4"
    _render_synthetic_base_video(clean_src, width=1280, height=720, duration=dur)

    src_ass = tmp_path / "source_burned.ass"
    src_word_objs = [ass_mod.Word(w["word"], w["start"], w["end"]) for w in speech_words]
    burned_ass_doc = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1280\nPlayResY: 720\nWrapStyle: 2\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: SrcCap,Inter,36,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,3,2,2,40,40,120,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Text\n"
    )
    for chunk in ass_mod.chunk_words(src_word_objs, max_words=3):
        txt = " ".join(w.text for w in chunk.words)
        burned_ass_doc += f"Dialogue: 0,{ass_mod._fmt_time(chunk.start)},{ass_mod._fmt_time(chunk.end)},SrcCap,,0,0,0,{txt}\n"
    src_ass.write_text(burned_ass_doc, encoding="utf-8")

    burned_src = tmp_path / "burned_src.mp4"
    subprocess.run(
        [
            ffmpeg_bin.ffmpeg(), "-v", "error", "-y",
            "-i", str(clean_src),
            "-vf", f"subtitles=filename={renderer._q(str(src_ass))}:fontsdir={renderer._q(str(ass_mod.FONTS_DIR))}",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy",
            str(burned_src),
        ],
        check=True,
        timeout=120,
    )

    n_frames = int(dur * 25)
    traj = {"fps": 25, "frames": [[438.0, 0.0, 405.0, 720.0]] * n_frames, "cuts": [], "punches": []}

    pos = burned_detect.detect_burned_captions(
        str(burned_src), [{"start": 0.0, "end": dur}], [traj], [speech_words], src_w=1280, src_h=720
    )
    assert pos.has_burned_captions is True, pos

    neg = burned_detect.detect_burned_captions(
        str(clean_src), [{"start": 0.0, "end": dur}], [traj], [speech_words], src_w=1280, src_h=720
    )
    assert neg.has_burned_captions is False, neg

    hud_ass = tmp_path / "static_hud.ass"
    hud_ass.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1280\nPlayResY: 720\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Hud,Inter,28,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,3,0,2,40,40,90,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Text\n"
        f"Dialogue: 0,0:00:00.00,0:00:{dur:05.2f},Hud,,0,0,0,HP 100  AMMO 30\n",
        encoding="utf-8",
    )
    hud_src = tmp_path / "hud_src.mp4"
    subprocess.run(
        [
            ffmpeg_bin.ffmpeg(), "-v", "error", "-y",
            "-i", str(clean_src),
            "-vf", f"subtitles=filename={renderer._q(str(hud_ass))}:fontsdir={renderer._q(str(ass_mod.FONTS_DIR))}",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy",
            str(hud_src),
        ],
        check=True,
        timeout=120,
    )
    hud_res = burned_detect.detect_burned_captions(
        str(hud_src), [{"start": 0.0, "end": dur}], [traj], [speech_words], src_w=1280, src_h=720
    )
    assert hud_res.has_burned_captions is False, hud_res

    for _label, media_p, expect_burned, suppress_opt in [
        ("burned_default_keep", burned_src, True, False),
        ("burned_opt_in_suppress", burned_src, True, True),
        ("clean", clean_src, False, False),
    ]:
        settings = config.Settings(profile="autoclip", autoclip={"suppress_on_burned_source": suppress_opt, "info_card": True})
        job = queue.create_job("file", str(media_p), json.dumps(settings.to_json()))
        curves_p = job.dir / "curves.json"
        curves_p.write_text(json.dumps({"rms": [0.2] * 200, "grid_sec": 0.1}), encoding="utf-8")
        traj_p = job.dir / "traj_0.json"
        traj_p.write_text(json.dumps(traj), encoding="utf-8")
        unit = {
            "index": 0,
            "kind": "single",
            "segments": [{"moment": 0, "start": 0.0, "end": dur}],
            "start": 0.0,
            "end": dur,
            "duration": dur,
            "hook": None,
            "needs_context": False,
            "length": {"duration": dur, "bucket": "15-25", "requested_bucket": "15-25", "bucket_met": True},
            "payoff_end": dur - 0.5,
            "ends_within_2s_of_payoff": True,
            "storyline": None,
            "card": {"text": "Series B founder breakdown", "start": 0.0, "end": 2.5},
            "card_reject": None,
            "vo": None,
            "layers": [{"type": "card", "start_s": 0.0, "end_s": 2.5, "text": "Series B founder breakdown", "adds_info": True}],
            "layer_types": ["card"],
            "originality_planned": ["card"],
            "loop": False,
            "caption_preset": "podcast_clean",
            "card_style": "editorial_card",
            "hook_archetype": "curiosity_gap",
            "hook_overlay": {"text": "HOW DISTRIBUTION WINS", "archetype": "curiosity_gap", "start": 0.0, "end": 2.2, "held": False},
            "muted_pass": True,
            "muted_note": "spoken hook",
            "rotation_k": 0,
            "rank": 0,
            "variety": {"caption_preset": "podcast_clean", "card_style": "editorial_card", "hook_archetype": "curiosity_gap", "vo": False, "music_id": None, "music_license": None},
            "prepublish_score": 82.0,
            "score_parts": {},
            "base_score": 0.82,
            "best_platform": "shorts",
            "evidence": {},
        }
        prior = {
            "ingest": {"media_path": str(media_p), "probe": {"width": 1280, "height": 720, "duration_sec": dur}},
            "diarize": {"segments": [{"start": 0.0, "end": dur, "words": speech_words}]},
            "events": {"curves_path": str(curves_p), "timeline": []},
            "score": {"clips": [{"start": 0.0, "end": dur, "score": 0.82, "best_platform": "shorts"}]},
            "autoclip": {
                "profile": "autoclip",
                "options": options.AutoclipOptions(suppress_on_burned_source=suppress_opt, info_card=True).to_json(),  # HS1
                "units": {"0": unit},
                "order": [0],
                "rejected": {},
                "two_layer_share": 0.0,
                "originality_share": 1.0,
            },
            "camera": {"trajectories": {"0": str(traj_p)}},
        }
        stages = [_FixedStage(k, v) for k, v in prior.items()] + [RenderStage()]
        res = queue.run_stages(job, stages, lambda *_a, **_k: None)['render']
        kept = [o for o in res["outputs"] if not o.get("excluded")]
        assert len(kept) == 1, res
        entry = kept[0]
        assert entry["burned_in_source_captions"] is expect_burned
        assert entry["evidence"]["burned_in_source_captions"] is expect_burned
        assert entry["muted_pass"] is True
        ass_text = Path(entry["ass"]).read_text(encoding="utf-8")
        cap_dialogues = [ln for ln in ass_text.splitlines() if ln.startswith("Dialogue:") and ",Cap," in ln]
        if expect_burned and suppress_opt:
            assert cap_dialogues == [], f"Expected ZERO duplicate Cap lines when suppress_on_burned_source=True, got {len(cap_dialogues)}"
            assert entry["burned_cap_words"] == 0
        else:
            # HS12: every word is burned. Each dialogue carries one or two words.
            assert entry["burned_cap_words"] == len(speech_words), _label
            assert (len(speech_words) + 1) // 2 <= len(cap_dialogues) <= len(speech_words), _label
            assert entry["cap_dialogue_count"] == len(cap_dialogues)
            assert entry["qc"]["ok"] is True


def test_burned_caption_detector_catches_horizontally_sliced_16x9_subtitles(tmp_path):
    if not ffmpeg_bin.supports_captions():
        pytest.skip("libass subtitles filter required")
    dur = 10.0
    clean_src = tmp_path / "wide_clean.mp4"
    _render_synthetic_base_video(clean_src, width=1280, height=720, duration=dur)

    sliced_ass = tmp_path / "sliced.ass"
    lines = [
        "THIS ENTIRE WIDE SENTENCE RUNS RIGHT PAST BOTH EDGES OF THE VERTICAL CROP",
        "ANOTHER WIDE SUBTITLE LINE GETTING SLICED BY CENTER CROPPING RIGHT NOW",
        "THIRD WIDE CAPTION CHANGING ACROSS SPEECH TIMESTAMPS AT THE BOTTOM EDGE",
        "FOURTH FULL WIDTH SUBTITLE SPANNING BEYOND THE FOUR HUNDRED PIXEL WINDOW",
    ]
    doc = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1280\nPlayResY: 720\nWrapStyle: 2\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: WideCap,Inter,38,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,3,2,2,20,20,65,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Text\n"
    )
    for i, text in enumerate(lines):
        doc += f"Dialogue: 0,{ass_mod._fmt_time(i * 2.2 + 0.3)},{ass_mod._fmt_time((i + 1) * 2.2)},WideCap,,0,0,0,{text}\n"
    sliced_ass.write_text(doc, encoding="utf-8")

    sliced_mp4 = tmp_path / "wide_sliced.mp4"
    subprocess.run(
        [
            ffmpeg_bin.ffmpeg(), "-v", "error", "-y",
            "-i", str(clean_src),
            "-vf", f"subtitles=filename={renderer._q(str(sliced_ass))}:fontsdir={renderer._q(str(ass_mod.FONTS_DIR))}",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy",
            str(sliced_mp4),
        ],
        check=True,
        timeout=120,
    )
    traj = {"fps": 25, "frames": [[438.0, 0.0, 405.0, 720.0]] * int(dur * 25), "cuts": [], "punches": []}
    words = _make_speech_words(dur)
    det = burned_detect.detect_burned_captions(
        str(sliced_mp4), [{"start": 0.0, "end": dur}], [traj], [words], src_w=1280, src_h=720
    )
    assert det.has_burned_captions is True, det
    assert det.sliced_edge is True


# ---------------------------------------------------------------------------
# 3. Non-Music `action` Gameplay Fallback (Zero fake music/song/bass/track_card overlays)
# ---------------------------------------------------------------------------


def test_action_no_speech_fallback_renders_clean_1080x1920_without_music_overlays(tmp_path, monkeypatch):
    if not ffmpeg_bin.supports_captions():
        pytest.skip("libass subtitles filter required")
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))

    # HS2, HS11: action clips write and check their headline from sampled frames.
    class _FrameClient:
        backend, model = "gemini", "fake-model"

        def generate_json(self, prompt, schema, images=None):
            return answer_frame_headline(
                prompt, schema, images,
                text="Player clears the arena alone",
                who="Player",
                basis="moving gameplay bars across a bright arena",
            )

    monkeypatch.setattr(llm_mod, "make_client", lambda *_a, **_k: _FrameClient())

    sr = 16000
    dur = 36.0
    rng = np.random.default_rng(7)
    t = np.arange(int(dur * sr)) / sr
    env = np.where((t >= 5.0) & (t <= 23.0), 0.55, 0.06)
    audio = (env * (0.6 * np.sin(2 * np.pi * 140 * t) + 0.4 * rng.standard_normal(t.size))).astype(np.float32)

    moments = music_moments(audio, sr)
    assert moments, "expected energy peak finder moments"

    src_mp4 = tmp_path / "gameplay_src.mp4"
    _render_synthetic_base_video(src_mp4, width=1280, height=720, duration=dur)

    autoclip_cfg = {
        "no_speech_fallback": "action",
        "niche_style": "gaming",
        "title": "Gameplay Clipping | $2 CPM",
        "brief_text": "Post intense gameplay clips.",
        "max_clips": 2,
    }
    settings = config.Settings(profile="autoclip", autoclip=autoclip_cfg)
    assert music_mode.fallback_for(settings) == "action"

    job = queue.create_job("file", str(src_mp4), json.dumps(settings.to_json()))
    frame = int(0.1 * sr)
    rms = np.sqrt(np.mean(audio[: (audio.size // frame) * frame].reshape(-1, frame) ** 2, axis=1))
    curves_path = job.dir / "curves.json"
    curves_path.write_text(
        json.dumps({"rms": rms.round(6).tolist(), "grid_sec": 0.1, "arousal": rms.round(6).tolist(), "arousal_grid_sec": 0.1}),
        encoding="utf-8",
    )

    stages_plan = [
        _FixedStage("ingest", {"media_path": str(src_mp4), "audio_path": str(src_mp4), "probe": {"width": 1280, "height": 720, "duration_sec": dur}}),
        _FixedStage(
            "asr",
            {
                "mode": "action",
                "mode_reason": "no_speech",
                "segments": [],
                "word_count": 0,
                "music_moments": [{"start": a, "end": b, "score": sc} for a, b, sc in moments],
            },
        ),
        _FixedStage("diarize", {"speakers": 0, "turns": [], "segments": [], "mode": "action"}),
        _FixedStage("events", {"timeline": [], "curves_path": str(curves_path), "mode": "action"}),
        CandidatesStage(),
        ScoreStage(),
        AutoclipStage(),
    ]
    planned = queue.run_stages(job, stages_plan, lambda *_a, **_k: None)
    assert planned["candidates"]["mode"] == "action"
    assert planned["score"]["mode"] == "action"
    assert planned["autoclip"]["mode"] == "action"

    trajs = {}
    for k, u in planned["autoclip"]["units"].items():
        n = max(1, int(round(u["duration"] * 25)))
        tp = job.dir / f"traj_{k}.json"
        tp.write_text(json.dumps({"fps": 25, "frames": [[438.0, 0.0, 405.0, 720.0]] * n, "cuts": [], "punches": []}), encoding="utf-8")
        trajs[k] = str(tp)
    planned["camera"] = {"trajectories": trajs}

    stages_render = [_FixedStage(k, v) for k, v in planned.items()] + [RenderStage()]
    rendered = queue.run_stages(job, stages_render, lambda *_a, **_k: None)['render']
    assert rendered.get("mode") == "action"
    kept = [o for o in rendered["outputs"] if not o.get("excluded")]
    assert kept
    banned_music = ("wait until the bass", "part of the song", "go this hard", "bass", "song", "lyrics", "volume", "trackbox")
    for entry in kept:
        assert entry.get("mode") == "action"
        assert entry.get("track_card") is None
        check = renderer.verify_output(Path(entry["path"]), entry["duration"])
        assert check["ok"] is True
        assert check["width"] == 1080 and check["height"] == 1920
        ass_txt = Path(entry["ass"]).read_text(encoding="utf-8").lower()
        for phrase in banned_music:
            assert phrase not in ass_txt, f"Action mode leaked music overlay '{phrase}' into ASS!"


def test_action_hook_variants_only_emit_clean_gaming_hooks_when_game_named():
    assert music_mode.action_hook_variants("Clipping | $2 CPM", "Post short clips.", set(), options.HOOK_ARCHETYPES) == {}
    variants = music_mode.action_hook_variants("Valorant Ranked Clutches | $3 CPM", "Clip Valorant plays.", set(), options.HOOK_ARCHETYPES)
    assert variants
    for line in variants.values():
        low = line.lower()
        assert "valorant" in low
        for bad in ("music", "song", "bass", "volume", "track", "lyrics", "replay", "hard"):
            assert bad not in low


# ---------------------------------------------------------------------------
# 4. 720x720 (1:1 Square) Source -> Strict 1080x1920 9:16 Crop & Output Verification
# ---------------------------------------------------------------------------


def test_square_720x720_source_crops_404x720_and_renders_1080x1920(tmp_path):
    dur = 6.0
    sq_src = tmp_path / "square_720.mp4"
    _render_synthetic_base_video(sq_src, width=720, height=720, duration=dur)

    analysis = AsdAnalysis(tracks=[], frame_count=int(dur * 25), scene_cuts=[], fps=25)
    traj_obj = director.build_trajectory(analysis, turns=[], timeline=[], energy_dynamics=[], dynamics_grid=0.5, clip_start=0.0, clip_end=dur, src_w=720, src_h=720, camera=config.Settings())
    boxes = renderer.crop_boxes(traj_obj.frames, 720, 720)
    assert boxes
    for w, h, x, y in boxes:
        assert (w, h) == (404, 720), f"Expected 9:16 crop (404, 720) on 720x720 square source, got ({w}, {h})"
        assert 0 <= x <= 720 - 404 and y == 0

    assert renderer.default_crop_box(720, 720) == (404, 720, 158, 0)

    out_mp4 = tmp_path / "square_rendered_9x16.mp4"
    renderer.render_clip(
        str(sq_src), out_mp4, 0.0, dur, {"fps": traj_obj.fps, "frames": traj_obj.frames, "cuts": traj_obj.cuts, "punches": traj_obj.punches}, None, None, src_w=720, src_h=720
    )
    check = renderer.verify_output(out_mp4, dur)
    assert check["ok"] is True, check
    assert check["width"] == 1080 and check["height"] == 1920

    bad_check = renderer.verify_output(sq_src, dur)
    assert bad_check["width"] == 720 and bad_check["height"] == 720
    assert bad_check["ok"] is False


# ---------------------------------------------------------------------------
# 5. Clutter Elimination (Mutual Exclusion of Hook + Card, Sticky Removal, Editorial Card, Meta-Leak Ban)
# ---------------------------------------------------------------------------


def test_editorial_card_sticky_removal_and_headline_safe_height():
    assert "sticky" not in options.DEFAULT_CARD_STYLES
    assert "sticky" in cards.LOOKS
    assert "editorial_card" in options.DEFAULT_CARD_STYLES

    ed = cards.LOOKS["editorial_card"]
    assert ed.font == "Inter"
    assert ed.size == 46
    assert ed.text_color == "&H00121212"
    assert ed.box_color == "&H00FFFFFF"
    assert ed.radius == 24
    assert ed.angle == 0.0
    assert ed.center_y == 340
    assert ed.bold is True
    assert ed.uppercase is False
    assert cards.card_window(15.0) == (0.0, 2.5)

    # HS9, HS15(c): the usual top position is 0.18 to 0.20 of screen height.
    assert 0.18 <= cards.HOOK_CENTER_Y / 1920 <= 0.20
    # HS2: all five headline angles share the house look: black heavy letters on white labels.
    assert cards.HOOK_LOOKS == {
        "curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock",
    }
    for arche in cards.HOOK_LOOKS:
        text_style, box_style = cards.hook_style_lines(arche)
        assert f"Style: Hook_{arche},Archivo Black," in text_style, arche
        assert ",&H00000000," in text_style, arche
        assert "Style: HookBox," in box_style, arche
        assert ",&H00FFFFFF," in box_style, arche


def test_hook_overlay_and_context_card_never_stack_by_default():
    unit = {
        "duration": 12.0,
        "segments": [{"start": 0.0, "end": 12.0}],
        "hook_overlay": {"text": "WHY FOUNDERS FAIL FAST", "archetype": "curiosity_gap", "start": 0.0, "end": 2.2},
        "card": {"text": "Recorded at SaaStr Annual 2026", "start": 0.0, "end": 2.5},
        "card_style": "editorial_card",
    }

    def shown(doc: str, style: str) -> set[tuple[str, str]]:
        rows = [ln.split(",") for ln in doc.splitlines() if ln.startswith("Dialogue:")]
        return {(row[1], row[2]) for row in rows if row[3] == style}

    # By default the card follows the hook for its planned 2.5 s instead of being dropped (CARD1, CARD4).
    ass_default = build_unit_ass(unit, [[]], [[]], "podcast_clean", False, "")
    assert shown(ass_default, "Hook_curiosity_gap") == {("0:00:00.00", "0:00:02.20")}
    assert shown(ass_default, "Card_editorial_card") == {("0:00:02.20", "0:00:04.70")}

    unit_stacked = {**unit, "allow_stacked_cards": True}
    ass_stacked = build_unit_ass(unit_stacked, [[]], [[]], "podcast_clean", False, "")
    assert shown(ass_stacked, "Hook_curiosity_gap") == {("0:00:00.00", "0:00:02.20")}
    assert shown(ass_stacked, "Card_editorial_card") == {("0:00:00.00", "0:00:02.50")}


@pytest.mark.parametrize(
    "leaked_text",
    [
        "The source show for this campaign features tech founders",
        "According to the video they raised twenty million",
        "Intended for a startup founder audience",
        "The speaker is a veteran venture capitalist",
        "The conversation began with product market fit",
        "In this clip he explains customer retention",
        "Clip created for this campaign launch",
    ],
)
def test_meta_leak_phrases_rejected_across_frame1_originality_and_ass(leaked_text):
    assert frame1.contains_meta_leak(leaked_text) is True
    ok_card, _, why = originality.validate_card(leaked_text, "completely unrelated transcript words")
    assert ok_card is False and why == "meta_leak"
    ok_hook, _ = originality.validate_hook_text(leaked_text)
    assert ok_hook is False

    unit = {
        "duration": 10.0,
        "segments": [{"start": 0.0, "end": 10.0}],
        "hook_overlay": None,
        "card": {"text": leaked_text, "start": 0.0, "end": 2.5},
        "card_style": "editorial_card",
    }
    ass_doc = build_unit_ass(unit, [[]], [[]], "podcast_clean", False, "")
    assert "Card_editorial_card" not in ass_doc
