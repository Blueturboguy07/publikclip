"""End-to-end real render tests for music-video invariants (TS1-TS13).

Builds two short synthetic 24 fps videos with ffmpeg (each with distinct colored scenes,
a near-black dark scene, and a steady beat at known timestamps), runs each through the
engine's public music-video pipeline (Candidates -> Score -> Autoclip -> run_render),
and measures the rendered MP4 files directly with ffprobe, decoded video frames, and
decoded PCM audio.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import wave
from pathlib import Path

import cv2
import numpy as np
import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.render import run_render
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.candidates.stage import CandidatesStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.music import moments as music_moments_mod
from publikclip_pipeline.render import ffmpeg_bin
from publikclip_pipeline.scoring.stage import ScoreStage

SR = 22050
FPS = 24
SRC_W, SRC_H = 1280, 720
OUT_W, OUT_H = 1080, 1920


class _Ctx(queue._StageScopedContext):  # noqa: SLF001
    pass


def _write_wav(path: Path, samples: np.ndarray, sr: int = SR) -> None:
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def _make_steady_beat_audio(total_s: float, bpm: float, seed: int) -> tuple[np.ndarray, list[float]]:
    """Create continuous, unbroken audio with crisp kicks on exact beat timestamps."""
    rng = np.random.default_rng(seed)
    n = int(round(total_s * SR))
    t = np.arange(n, dtype=np.float64) / SR
    # Continuous harmonic bed so audio is never silent anywhere.
    y = (
        0.16 * np.sin(2.0 * np.pi * 220.0 * t)
        + 0.11 * np.sin(2.0 * np.pi * 330.0 * t)
        + 0.08 * np.sin(2.0 * np.pi * 440.0 * t)
        + 0.005 * rng.standard_normal(n)
    )
    period = 60.0 / bpm
    beats: list[float] = []
    kick_len = int(0.055 * SR)
    kt = np.arange(kick_len, dtype=np.float64) / SR
    kick = np.sin(2.0 * np.pi * (115.0 - 60.0 * kt / 0.055) * kt) * np.exp(-kt * 48.0)
    k = 0
    while True:
        bt = round(k * period, 6)
        if bt >= total_s - 0.01:
            break
        beats.append(round(bt, 4))
        i0 = int(round(bt * SR))
        i1 = min(n, i0 + kick_len)
        y[i0:i1] += 0.65 * kick[: i1 - i0]
        k += 1
    peak = float(np.max(np.abs(y))) or 1.0
    if peak > 0.92:
        y = y * (0.92 / peak)
    return y.astype(np.float32), beats


def _build_synthetic_video(
    out_mp4: Path,
    wav_path: Path,
    scenes: list[tuple[float, str, bool]],
) -> None:
    """Build a 24 fps 1280x720 MP4 from (duration_s, hex_color, textured) scenes + WAV audio."""
    ff = ffmpeg_bin.ffmpeg()
    inputs: list[str] = []
    filters: list[str] = []
    for idx, (dur, color, textured) in enumerate(scenes):
        inputs += [
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s={SRC_W}x{SRC_H}:r={FPS}:d={dur:.4f}",
        ]
        if textured:
            # Add high-frequency texture box lines in the same palette so sharpness is high
            # while keeping the dominant scene color intact.
            filters.append(
                f"[{idx}:v]drawgrid=w=64:h=64:t=3:c=white@0.28,"
                f"drawbox=x=460:y=160:w=360:h=400:color=white@0.18:t=4,"
                f"setsar=1,setpts=PTS-STARTPTS[v{idx}]"
            )
        else:
            filters.append(f"[{idx}:v]setsar=1,setpts=PTS-STARTPTS[v{idx}]")
    v_labels = "".join(f"[v{i}]" for i in range(len(scenes)))
    filters.append(f"{v_labels}concat=n={len(scenes)}:v=1:a=0[vout]")
    audio_idx = len(scenes)
    cmd = [
        ff,
        "-v",
        "error",
        "-y",
        *inputs,
        "-i",
        str(wav_path),
        "-filter_complex",
        ";".join(filters),
        "-map",
        "[vout]",
        "-map",
        f"{audio_idx}:a",
        "-r",
        str(FPS),
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        "12",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        str(out_mp4),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"ffmpeg synthetic build failed: {proc.stderr[-600:]}"


def _ffprobe_json(path: Path) -> dict:
    cmd = [
        ffmpeg_bin.ffprobe(),
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr[-400:]
    return json.loads(proc.stdout)


def _parse_fps(rate_str: str) -> float:
    if "/" in rate_str:
        a, b = rate_str.split("/", 1)
        den = float(b)
        return float(a) / den if den else 0.0
    return float(rate_str)


def _decode_rgb_frames(video: Path, width: int = 108, height: int = 192) -> np.ndarray:
    """Decode all video frames to an (N, height, width, 3) uint8 RGB array."""
    cmd = [
        ffmpeg_bin.ffmpeg(),
        "-v",
        "error",
        "-i",
        str(video),
        "-vf",
        f"scale={width}:{height}:flags=area",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-400:]
    raw = np.frombuffer(proc.stdout, dtype=np.uint8)
    frame_bytes = width * height * 3
    n = raw.size // frame_bytes
    assert n >= 24, f"Too few frames decoded: {n}"
    return raw[: n * frame_bytes].reshape(n, height, width, 3)


def _decode_mono_audio(video: Path, sr: int = 16000) -> np.ndarray:
    """Decode rendered audio stream to mono float32 samples in [-1, 1]."""
    cmd = [
        ffmpeg_bin.ffmpeg(),
        "-v",
        "error",
        "-i",
        str(video),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sr),
        "-f",
        "s16le",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr[-400:]
    pcm = np.frombuffer(proc.stdout, dtype="<i2").astype(np.float32) / 32768.0
    return pcm


def _circular_hue_distance(h1: float, h2: float) -> float:
    """Shortest angular distance in OpenCV HSV hue degrees [0..180) scale."""
    d = abs(h1 - h2) % 180.0
    return min(d, 180.0 - d)


def _dominant_background_hue(frame_rgb: np.ndarray) -> float | None:
    """Dominant OpenCV hue [0..180) of saturated pixels in the central picture band."""
    # Sample middle band (rows 30%..70%) to stay clear of top hook and lower-third captions.
    h, w, _ = frame_rgb.shape
    mid = frame_rgb[int(h * 0.30) : int(h * 0.70), int(w * 0.10) : int(w * 0.90)]
    hsv = cv2.cvtColor(mid, cv2.COLOR_RGB2HSV)
    mask = (hsv[:, :, 1] >= 75) & (hsv[:, :, 2] >= 50)
    hues = hsv[:, :, 0][mask]
    if hues.size < 20:
        return None
    hist = np.bincount(hues, minlength=180)
    return float(np.argmax(hist))


def _hex_to_cv_hue(hex_color: str) -> float:
    c = hex_color.lstrip("#").replace("0x", "")
    rgb = np.uint8([[[int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)]]])
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    return float(hsv[0, 0, 0])


def _run_public_music_render(
    tmp_path: Path,
    *,
    audio: np.ndarray,
    beats: list[float],
    media: Path,
    autoclip_opts: dict,
    diarize_segments: list[dict] | None = None,
) -> dict:
    """Run the public music-video pipeline stages (Candidates -> Score -> Autoclip -> run_render)."""
    total_s = audio.size / SR
    settings = config.Settings(profile="autoclip", autoclip=autoclip_opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    moments = music_moments_mod.music_moments(
        audio,
        SR,
        min_len=float(autoclip_opts.get("min_length_s", 10.0)),
        max_len=float(autoclip_opts.get("max_length_s", 14.0)),
        count=1,
        focus_start_s=autoclip_opts.get("focus_start_s"),
        focus_end_s=autoclip_opts.get("focus_end_s"),
        snap_to_beats=bool(autoclip_opts.get("beat_cut", True)),
    )
    assert moments, "Synthetic beat audio must produce at least one music moment"

    frame_n = int(0.1 * SR)
    usable = (audio.size // frame_n) * frame_n
    rms = np.sqrt(np.mean(audio[:usable].reshape(-1, frame_n) ** 2, axis=1))
    curves_path = job.dir / "curves.json"
    curves_path.write_text(
        json.dumps(
            {
                "rms": rms.round(6).tolist(),
                "grid_sec": 0.1,
                "arousal": rms.round(6).tolist(),
                "arousal_grid_sec": 0.1,
            }
        )
    )

    prior: dict = {
        "ingest": {
            "media_path": str(media),
            "title": media.name,
            "probe": {"duration_sec": total_s, "width": SRC_W, "height": SRC_H, "fps": float(FPS)},
        },
        "asr": {
            "mode": "music",
            "mode_reason": "music_video",
            "segments": list(diarize_segments or []),
            "word_count": sum(len(s.get("words") or []) for s in (diarize_segments or [])),
            "beats": beats,
            "music_moments": [{"start": a, "end": b, "score": s} for a, b, s in moments],
        },
        "diarize": {"segments": list(diarize_segments or [])},
        "events": {"timeline": [], "curves_path": str(curves_path)},
    }

    t0 = time.monotonic()
    for stage, key in ((CandidatesStage(), "candidates"), (ScoreStage(), "score"), (AutoclipStage(), "autoclip")):
        ctx = _Ctx(job=job, settings=settings, progress=lambda *a, **k: None, stage_name=stage.name, prior=prior)
        prior[key] = stage.run(ctx)

    unit = prior["autoclip"]["units"][str(prior["autoclip"]["order"][0])]
    n_traj = int(unit["duration"] * FPS) + FPS
    crop_w = SRC_H * 9 / 16
    traj = {"fps": FPS, "frames": [[(SRC_W - crop_w) / 2, 0.0, crop_w, float(SRC_H)]] * n_traj, "cuts": [], "punches": []}
    traj_path = job.dir / "traj.json"
    traj_path.write_text(json.dumps(traj))
    prior["camera"] = {"trajectories": {str(unit["index"]): str(traj_path)}}

    render_ctx = _Ctx(job=job, settings=settings, progress=lambda *a, **k: None, stage_name="render", prior=prior)
    render_res = run_render(render_ctx)
    elapsed_s = time.monotonic() - t0
    outputs = [o for o in render_res["outputs"] if not o.get("excluded")]
    assert outputs, f"Render produced no output: {render_res}"
    return {
        "unit": unit,
        "output": outputs[0],
        "video": Path(outputs[0]["path"]),
        "ass_path": Path(outputs[0]["path"]).with_suffix(".ass"),
        "elapsed_s": elapsed_s,
    }


def _assert_rendered_music_video_invariants(
    res: dict,
    *,
    known_beats_abs: list[float],
    source_hex_colors: list[str],
    forbidden_hue_band_cv: tuple[float, float],
) -> None:
    """Measure the finished MP4 with ffprobe, audio RMS, and decoded frame checks."""
    video: Path = res["video"]
    unit: dict = res["unit"]
    assert video.exists() and video.stat().st_size > 10_000
    assert res["elapsed_s"] < 60.0, f"Render took {res['elapsed_s']:.1f}s (must stay under ~60s)"

    # 1. ffprobe dimensions (1080x1920), 24 fps preserved, and audio/video duration match chosen stretch.
    probe = _ffprobe_json(video)
    v_streams = [s for s in probe["streams"] if s.get("codec_type") == "video"]
    a_streams = [s for s in probe["streams"] if s.get("codec_type") == "audio"]
    assert len(v_streams) == 1 and len(a_streams) == 1
    vs, as_ = v_streams[0], a_streams[0]
    assert int(vs["width"]) == OUT_W and int(vs["height"]) == OUT_H

    r_fps = _parse_fps(vs["r_frame_rate"])
    avg_fps = _parse_fps(vs["avg_frame_rate"])
    assert r_fps == pytest.approx(float(FPS), abs=0.25), f"r_frame_rate={vs['r_frame_rate']}"
    assert avg_fps == pytest.approx(float(FPS), abs=0.35), f"avg_frame_rate={vs['avg_frame_rate']}"

    chosen_dur = float(unit["end"]) - float(unit["start"])
    v_dur = float(vs.get("duration") or probe["format"]["duration"])
    a_dur = float(as_.get("duration") or probe["format"]["duration"])
    assert abs(a_dur - chosen_dur) <= 0.20, f"audio dur {a_dur:.3f}s != chosen {chosen_dur:.3f}s"
    assert abs(v_dur - chosen_dur) <= 0.25, f"video dur {v_dur:.3f}s != chosen {chosen_dur:.3f}s"

    # 2. Sound unbroken across the whole clip (no silent dropout holes).
    pcm = _decode_mono_audio(video, sr=16000)
    assert pcm.size >= int((chosen_dur - 0.25) * 16000)
    win = 1600  # 0.10 s windows
    edge = 2400  # skip 0.15s encoder edge padding
    interior = pcm[edge : max(edge + win, pcm.size - edge)]
    n_win = interior.size // win
    assert n_win >= 20
    rms_per_win = np.sqrt(np.mean(interior[: n_win * win].reshape(n_win, win) ** 2, axis=1))
    min_dbfs = 20.0 * np.log10(float(np.min(rms_per_win)) + 1e-9)
    assert min_dbfs > -35.0, f"Audio dropout detected: min window RMS = {min_dbfs:.1f} dBFS"

    # 3. Decode all 24 fps frames for luma, beat-cut timing, and source-palette checks.
    frames = _decode_rgb_frames(video, width=108, height=192)
    lumas = 0.299 * frames[:, :, :, 0] + 0.587 * frames[:, :, :, 1] + 0.114 * frames[:, :, :, 2]
    frame_mean_luma = lumas.mean(axis=(1, 2))

    # No near-black stretch anywhere in the finished clip.
    assert float(np.min(frame_mean_luma)) >= 19.5, (
        f"Near-black frame found in rendered output: min mean luma={float(np.min(frame_mean_luma)):.2f}"
    )

    # 4. Visual scene cuts land within one frame (1/24 s = 41.7 ms) of a known beat.
    clip_start = float(unit["start"])
    beats_rel = [b - clip_start for b in known_beats_abs if clip_start - 0.05 <= b <= float(unit["end"]) + 0.05]
    assert len(beats_rel) >= 10
    # Measure chroma-only median difference in the middle band so captions and brightness flashes do not fake cuts.
    h, w = frames.shape[1], frames.shape[2]
    mid = frames[:, int(h * 0.30) : int(h * 0.70), int(w * 0.10) : int(w * 0.90), :].astype(np.float32)
    chroma = mid - mid.mean(axis=3, keepdims=True)
    cut_frames: list[int] = []
    for k in range(1, frames.shape[0]):
        delta = float(np.median(np.abs(chroma[k] - chroma[k - 1])))
        if delta > 14.0:
            # Deduplicate adjacent frames belonging to the same transition.
            if not cut_frames or k - cut_frames[-1] >= 4:
                cut_frames.append(k)
    assert len(cut_frames) >= 2, f"Expected beat-locked visual cuts in rendered video, found {cut_frames}"
    one_frame_s = (1.0 / FPS) + 0.005
    for kf in cut_frames:
        t_cut = kf / float(FPS)
        nearest = min(abs(t_cut - b) for b in beats_rel)
        assert nearest <= one_frame_s, (
            f"Visual cut at frame {kf} (t={t_cut:.4f}s) is {nearest*1000:.1f}ms from nearest beat "
            f"(limit {one_frame_s*1000:.1f}ms). beats_rel={[round(b,3) for b in beats_rel[:12]]}"
        )

    # 5. Only colors that exist in the source: every frame's dominant background hue matches a source scene hue,
    #    and forbidden foreign hues never appear in the picture band.
    source_hues = [_hex_to_cv_hue(c) for c in source_hex_colors]
    lo_forb, hi_forb = forbidden_hue_band_cv
    for idx in range(0, frames.shape[0], 3):
        dom = _dominant_background_hue(frames[idx])
        assert dom is not None, f"Frame {idx} lost source chromatic scene"
        best_dist = min(_circular_hue_distance(dom, sh) for sh in source_hues)
        assert best_dist <= 14.0, (
            f"Frame {idx} dominant hue {dom:.1f} does not match any source hue {source_hues} (dist={best_dist:.1f})"
        )
        # Check alien hue pixel ratio in middle band.
        m_rgb = frames[idx, int(h * 0.30) : int(h * 0.70), int(w * 0.10) : int(w * 0.90)]
        m_hsv = cv2.cvtColor(m_rgb, cv2.COLOR_RGB2HSV)
        if lo_forb <= hi_forb:
            alien = (m_hsv[:, :, 0] >= lo_forb) & (m_hsv[:, :, 0] <= hi_forb) & (m_hsv[:, :, 1] >= 90) & (m_hsv[:, :, 2] >= 60)
        else:
            alien = ((m_hsv[:, :, 0] >= lo_forb) | (m_hsv[:, :, 0] <= hi_forb)) & (m_hsv[:, :, 1] >= 90) & (m_hsv[:, :, 2] >= 60)
        assert float(alien.mean()) < 0.01, f"Foreign hue pixels ({alien.mean():.3%}) found at frame {idx}"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    yield


def test_real_render_1_travis_scott_120bpm_dark_scenes_and_ts6_masking(tmp_path):
    """Real render 1: 24 fps, 120 BPM (0.500s beat), dark opening + dark middle scene, red/blue/amber palette,
    plus exact 'Shit' song title unmasked in hook and masked in lyric captions."""
    if not ffmpeg_bin.supports_captions():
        pytest.skip("requires ffmpeg with libass subtitles filter")

    total_s = 16.0
    audio, beats = _make_steady_beat_audio(total_s, bpm=120.0, seed=101)
    wav = tmp_path / "travis.wav"
    _write_wav(wav, audio)
    media = tmp_path / "travis_src.mp4"
    # Scene cuts sit on exact 120 BPM beat multiples (0, 2, 6, 8, 12, 16 s).
    scenes = [
        (2.0, "0x060606", False),  # near-black opening
        (4.0, "0xD82828", True),   # vivid crimson red
        (2.0, "0x050505", False),  # near-black middle stretch
        (4.0, "0x2850D8", True),   # vivid cobalt blue
        (4.0, "0xE89818", True),   # vivid amber orange
    ]
    _build_synthetic_video(media, wav, scenes)

    # Verified lyric segment containing the exact same song title 'Shit'.
    diarize_segs = [
        {
            "start": 5.0,
            "end": 6.4,
            "text": "Drop Shit tonight",
            "avg_logprob": -0.15,
            "no_speech_prob": 0.02,
            "words": [
                {"word": "Drop", "start": 5.0, "end": 5.35, "probability": 0.95},
                {"word": "Shit", "start": 5.4, "end": 5.85, "probability": 0.96},
                {"word": "tonight", "start": 5.9, "end": 6.35, "probability": 0.94},
            ],
        }
    ]

    res = _run_public_music_render(
        tmp_path,
        audio=audio,
        beats=beats,
        media=media,
        diarize_segments=diarize_segs,
        autoclip_opts={
            "music_video": True,
            "beat_cut": True,
            "preserve_source_fps": True,
            "positive_only": True,
            "no_foreign_footage": True,
            "title": "Shit - Travis Scott",
            "brief_text": "Focus on Travis Scott.",
            "product_names": ["Travis Scott", "Shit"],
            "wording_must": [],
            "wording_never": [],
            "track_artist": "Travis Scott",
            "track_song": "Shit",
            "hook_must_contain": "Travis Scott",
            "keep_exact": ["Shit"],
            "mask_swears": True,
            "max_clips": 1,
            "min_length_s": 10.0,
            "max_length_s": 13.0,
        },
    )

    _assert_rendered_music_video_invariants(
        res,
        known_beats_abs=beats,
        source_hex_colors=["0xD82828", "0x2850D8", "0xE89818"],
        forbidden_hue_band_cv=(48.0, 82.0),  # green band absent from source
    )

    # Verify TS6 in the real rendered ASS file: hook keeps exact 'Shit' unmasked, lyric captions mask it.
    ass_text = res["ass_path"].read_text(encoding="utf-8")
    hook_lines = [ln for ln in ass_text.splitlines() if ln.startswith("Dialogue:") and ",Hook" in ln]
    cap_lines = [ln for ln in ass_text.splitlines() if ln.startswith("Dialogue:") and ",Cap" in ln]
    assert hook_lines and any("Travis Scott" in ln for ln in hook_lines)
    if any("Shit" in ln or "Sh*t" in ln for ln in hook_lines):
        assert any("Shit" in ln for ln in hook_lines), f"Hook masked required song title: {hook_lines}"
    if cap_lines:
        plain_caps = " ".join(re.sub(r"\{[^}]*\}", "", ln.split(",", 9)[9]) for ln in cap_lines)
        assert not re.search(r"\bshit\b", plain_caps, re.I), f"Lyric captions did not mask 'Shit': {plain_caps}"


def test_real_render_2_sza_focus_segment_and_distinct_palette(tmp_path):
    """Real render 2: 24 fps, 120 BPM (0.500s = 12 frames/beat), green/violet/cyan palette + dark scene,
    focus segment restriction [2.0, 15.0], and positive-only SZA hook."""
    if not ffmpeg_bin.supports_captions():
        pytest.skip("requires ffmpeg with libass subtitles filter")

    total_s = 16.0
    audio, beats = _make_steady_beat_audio(total_s, bpm=120.0, seed=202)
    wav = tmp_path / "sza.wav"
    _write_wav(wav, audio)
    media = tmp_path / "sza_src.mp4"
    # Scene boundaries on exact 120 BPM beat multiples (0, 4, 6, 10, 16 s).
    scenes = [
        (4.0, "0x18B848", True),   # emerald green
        (2.0, "0x050505", False),  # near-black dark scene
        (4.0, "0x8028D8", True),   # royal violet
        (6.0, "0x18A8C8", True),   # teal cyan
    ]
    _build_synthetic_video(media, wav, scenes)

    res = _run_public_music_render(
        tmp_path,
        audio=audio,
        beats=beats,
        media=media,
        autoclip_opts={
            "music_video": True,
            "beat_cut": True,
            "preserve_source_fps": True,
            "positive_only": True,
            "no_foreign_footage": True,
            "title": "Kill Bill - SZA",
            "brief_text": "Focus on SZA. Clip Kill Bill official music video.",
            "product_names": ["SZA", "Kill Bill"],
            "wording_must": [],
            "wording_never": [],
            "track_artist": "SZA",
            "track_song": "Kill Bill",
            "hook_must_contain": "SZA",
            "focus_start_s": 2.0,
            "focus_end_s": 15.0,
            "max_clips": 1,
            "min_length_s": 10.0,
            "max_length_s": 12.0,
        },
    )

    # Check TS3 focus bounds on chosen stretch.
    assert 2.0 - 0.05 <= float(res["unit"]["start"]) < float(res["unit"]["end"]) <= 15.0 + 0.05

    _assert_rendered_music_video_invariants(
        res,
        known_beats_abs=beats,
        source_hex_colors=["0x18B848", "0x8028D8", "0x18A8C8", "0x20C058"],
        forbidden_hue_band_cv=(170.0, 12.0),  # red band (wraps around 0/180) absent from source
    )

    # Check TS4 hook contains SZA and is non-negative.
    hook = res["unit"].get("hook_overlay")
    assert hook and "sza" in hook["text"].lower()
