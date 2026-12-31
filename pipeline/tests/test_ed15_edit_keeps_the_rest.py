"""ED15 end-to-end user tests: an edit changes only what the user changed.

Each test makes R0 via the engine CLI (offline, with stand-ins for the models
only), opens the clip with `edit context`, writes `<job>/clip_edits.json` the
way the app does (modifying only the requested field), runs `edit render-clip`,
and judges the finished video file itself (ffprobe duration, decoded pixels in
the headline, picture, and caption bands, decoded sound compared against a
render without effects, and the sibling `.evidence.json` record).
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import random
import shutil
import sqlite3
import subprocess
import wave
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest
from scipy.signal import butter, sosfilt

from publikclip_pipeline import cli, config
from publikclip_pipeline.camera import asd, detect
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin
from publikclip_pipeline.scoring import llm as llm_mod

from card_proofs import proves_cards
from headline_answers import answers_headlines

SR = 16000
AUDIO_DEC_SR = 48000
FPS = 25
SRC_W, SRC_H = 1280, 720
OUT_W, OUT_H = 1080, 1920

# Empirically separated vertical bands on 1080x1920 output (y0, y1, x0, x1).
HEADLINE_BAND = (180, 560, 40, 1040)
PICTURE_BAND = (740, 1060, 160, 920)
CAPTION_BAND = (1220, 1740, 60, 1020)

BG_RGB = (18, 20, 26)
LEVELS = (48, 108, 168, 228)

_HP_SOS = butter(4, 1500.0, btype="highpass", fs=AUDIO_DEC_SR, output="sos")


def _need_captions() -> None:
    try:
        ffmpeg_bin.ffmpeg()
    except Exception:  # noqa: BLE001
        pytest.skip("no ffmpeg available")
    if not ffmpeg_bin.supports_captions():
        pytest.skip("needs an ffmpeg with the subtitles filter")


def _sec_to_rgb(sec: int) -> tuple[int, int, int]:
    return (LEVELS[sec % 4], LEVELS[(sec // 4) % 4], LEVELS[(sec // 16) % 4])


def _span_words(tokens: list[str], start: float, end: float) -> list[dict]:
    step = (end - start) / len(tokens)
    return [
        {
            "word": tok,
            "start": round(start + i * step, 3),
            "end": round(start + (i + 0.78) * step, 3),
            "speaker": 0,
        }
        for i, tok in enumerate(tokens)
    ]


def _make_synthetic_media(dest: Path, words: list[dict], duration_s: int) -> tuple[Path, Path]:
    """Build a small synthetic MP4 with uniform dark headline/caption bands,
    a colour-coded per-second middle picture band, and pure low-frequency tone
    bursts for spoken words."""
    n_samples = duration_s * SR
    audio = np.zeros(n_samples, dtype=np.float64)
    ramp = max(1, int(0.005 * SR))
    for idx, w in enumerate(words):
        a = max(0, int(round(float(w["start"]) * SR)))
        b = min(n_samples, int(round(float(w["end"]) * SR)))
        if b <= a:
            continue
        freq = 420.0 + (idx % 5) * 45.0
        t = np.arange(b - a, dtype=np.float64) / SR
        burst = 0.28 * np.sin(2.0 * np.pi * freq * t)
        if b - a > 2 * ramp:
            env = np.ones(b - a, dtype=np.float64)
            env[:ramp] = np.linspace(0.0, 1.0, ramp)
            env[-ramp:] = np.linspace(1.0, 0.0, ramp)
            burst *= env
        audio[a:b] = burst

    wav = dest.with_suffix(".wav")
    pcm = np.clip(audio * 32767.0, -32768, 32767).astype("<i2")
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm.tobytes())

    err_path = dest.with_suffix(".err")
    with err_path.open("w", encoding="utf-8") as ef:
        proc = subprocess.Popen(
            [
                ffmpeg_bin.ffmpeg(),
                "-y",
                "-v",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                f"{SRC_W}x{SRC_H}",
                "-r",
                str(FPS),
                "-i",
                "pipe:0",
                "-i",
                str(wav),
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-shortest",
                str(dest),
            ],
            stdin=subprocess.PIPE,
            stderr=ef,
        )
        assert proc.stdin is not None
        for sec in range(duration_s):
            frame = np.full((SRC_H, SRC_W, 3), BG_RGB, dtype=np.uint8)
            frame[265:415, :, :] = _sec_to_rgb(sec)
            raw = frame.tobytes()
            for _ in range(FPS):
                proc.stdin.write(raw)
        proc.stdin.close()
        rc = proc.wait(timeout=60)
        assert rc == 0, err_path.read_text(encoding="utf-8")
    return dest, wav


def _make_fake_model(*, edits: list[dict] | None = None, allow_headline: bool = True, payoff_sentence: int = 1):
    """Stand-in for the LLM only; returns deterministic structured plans."""

    def _base_plan(prompt: str, schema: dict) -> dict:
        props = (schema or {}).get("properties", {})
        if "edits" in props:
            return {"edits": copy.deepcopy(edits or [])}
        if not allow_headline and (
            "headlines" in props
            or "headline" in props
            or "candidates" in props
            or "choice" in props
            or "fits" in props
            or "passes" in props
        ):
            if "headlines" in props:
                return {"headlines": []}
            if "candidates" in props:
                return {"candidates": []}
            if "headline" in props:
                return {"headline": ""}
            if "passes" in props:
                return {"passes": False, "reason": "no headline requested"}
            if "fits" in props:
                return {"fits": False}
            return {}
        entry = {
            "sendability": 8,
            "niche_fit": 8,
            "payoff_complete": 9,
            "payoff_sentence": payoff_sentence,
            "violates_brief": False,
            "violation_reason": "",
            "sponsor_read": False,
            "context_card": "Live studio finals bonus round",
            "card_adds_info": True,
            "hook_variants": {
                "curiosity_gap": "Why nobody opened box seven",
                "bold_claim": "Ten thousand dollars hides inside",
                "relatable_pain": "Passing up easy prize money",
                "pattern_interrupt": "Stop everything before the buzzer",
                "visual_shock": "The studio went completely silent",
            },
            "vo_line": "",
            "vo_position": "hook",
            "sensitive_topic": False,
            "keep_pauses": [],
        }
        if "sendability" in props:
            return entry
        return {"clips": [entry, dict(entry)]}

    if allow_headline:

        class ModelWithHeadline:
            @answers_headlines
            @proves_cards
            def generate_json(self, prompt, schema, images=None):
                return _base_plan(prompt, schema)

        return ModelWithHeadline()

    class ModelWithoutHeadline:
        @proves_cards
        def generate_json(self, prompt, schema, images=None):
            return _base_plan(prompt, schema)

    return ModelWithoutHeadline()


def _two_people(_media, start, end, *_):
    """Stand-in for the face/active-speaker vision model."""
    n = max(1, int((end - start) * asd.ASD_FPS))
    half = max(1, int(asd.ASD_FPS * 2.5))

    def person(x: float, first: int):
        talks = [4.0 if (f // half) % 2 == first else -4.0 for f in range(n)]
        return asd.ScoredTrack(
            start=0, centres=[x] * n, centres_y=[0.45] * n, areas=[0.05] * n, scores=talks
        )

    return asd.AsdAnalysis([person(0.25, 0), person(0.75, 1)], n, [], asd.ASD_FPS)


def _install_model_standins(mp: pytest.MonkeyPatch, home: Path, model) -> None:
    mp.setenv("PUBLIKCLIP_HOME", str(home))
    config.ensure_home()
    (config.home_dir() / ".pipeline_deps_synced").write_text("ok", encoding="utf-8")
    weights = config.ensure_home() / "models" / "weights"
    weights.parent.mkdir(parents=True, exist_ok=True)
    weights.write_bytes(b"weights")
    mp.setattr(registry, "ensure", lambda *a, **k: weights)
    mp.setattr(detect, "FaceDetector", lambda *_: object())
    mp.setattr(asd, "FaceDetector", lambda *_: object())
    mp.setattr(asd, "AsdModel", lambda *_: object())
    mp.setattr(asd, "analyze_clip", _two_people)
    mp.setattr(llm_mod, "make_client", lambda *a, **k: model)


def _run_cli_json(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(argv)
    lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    payload = json.loads(lines[-1]) if lines else {}
    return rc, payload


def _ffprobe_info(path: Path) -> tuple[float, float]:
    out = subprocess.check_output(
        [
            ffmpeg_bin.ffprobe(),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "format=duration:stream=avg_frame_rate,r_frame_rate",
            "-of",
            "json",
            str(path),
        ],
        text=True,
    )
    info = json.loads(out)
    dur = float(info["format"]["duration"])
    stream = (info.get("streams") or [{}])[0]
    rate_str = stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "30/1"
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        fps = float(num) / max(1.0, float(den))
    else:
        fps = float(rate_str)
    return dur, fps if fps > 0 else 30.0


def _decode_frames_batch(path: Path, timestamps: list[float], fps: float) -> dict[float, np.ndarray]:
    """Decode all requested timestamps in one ffmpeg call."""
    if not timestamps:
        return {}
    t_to_n = {t: max(0, int(round(t * fps))) for t in timestamps}
    unique_ns = sorted(set(t_to_n.values()))
    expr = "+".join(f"eq(n,{n})" for n in unique_ns)
    raw = subprocess.check_output(
        [
            ffmpeg_bin.ffmpeg(),
            "-v",
            "error",
            "-i",
            str(path),
            "-vf",
            f"select='{expr}'",
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ]
    )
    frame_bytes = OUT_W * OUT_H * 3
    n_got = len(raw) // frame_bytes
    assert n_got == len(unique_ns), f"expected {len(unique_ns)} frames, got {n_got} (ns={unique_ns})"
    frames = np.frombuffer(raw, dtype=np.uint8).reshape((n_got, OUT_H, OUT_W, 3))
    by_n = {n: frames[i] for i, n in enumerate(unique_ns)}
    return {t: by_n[n] for t, n in t_to_n.items()}


def _crop(frame: np.ndarray, band: tuple[int, int, int, int]) -> np.ndarray:
    y0, y1, x0, x1 = band
    return frame[y0:y1, x0:x1]


_BG_ARR = np.array(BG_RGB, dtype=np.int16)


def _ink_mask(band: np.ndarray, tol: int = 35) -> np.ndarray:
    """Boolean mask of non-background ink pixels inside a headline or caption band."""
    return np.abs(band.astype(np.int16) - _BG_ARR).max(axis=2) > tol


def _ink_frac(band: np.ndarray, tol: int = 35) -> float:
    return float(_ink_mask(band, tol=tol).mean())


def _ink_diff(a: np.ndarray, b: np.ndarray, tol: int = 35) -> tuple[float, float, float, float]:
    """Compare two bands strictly over the union of their non-background ink pixels.

    Returns (union_mae, iou, ink_frac_a, ink_frac_b). Measuring over the ink union
    avoids diluting caption or headline differences across empty dark background.
    """
    ma = _ink_mask(a, tol=tol)
    mb = _ink_mask(b, tol=tol)
    ink_a = float(ma.mean())
    ink_b = float(mb.mean())
    union = np.logical_or(ma, mb)
    u_cnt = int(union.sum())
    if u_cnt == 0:
        return 0.0, 1.0, ink_a, ink_b
    diff = np.abs(a.astype(np.float32) - b.astype(np.float32))
    union_mae = float(diff[union].mean())
    iou = float(np.logical_and(ma, mb).sum()) / float(u_cnt)
    return union_mae, iou, ink_a, ink_b


def _decode_source_second(frame: np.ndarray, max_sec: int = 40) -> int:
    band = _crop(frame, PICTURE_BAND).astype(np.float32)
    best_sec = -1
    best_dist = 999.0
    for sec in range(max_sec):
        ref = np.array(_sec_to_rgb(sec), dtype=np.float32)
        dist = float(np.abs(band - ref).mean())
        if dist < best_dist:
            best_dist = dist
            best_sec = sec
    assert best_dist <= 10.0, (
        f"could not decode colour-clock: mean_rgb={band.mean(axis=(0, 1)).round(1).tolist()}, "
        f"pixel_mae={best_dist:.2f}"
    )
    return best_sec


def _decode_audio(path: Path) -> np.ndarray:
    raw = subprocess.check_output(
        [
            ffmpeg_bin.ffmpeg(),
            "-v",
            "error",
            "-i",
            str(path),
            "-ac",
            "1",
            "-ar",
            str(AUDIO_DEC_SR),
            "-f",
            "f32le",
            "-",
        ]
    )
    return np.frombuffer(raw, dtype=np.float32).copy()


def _hp_envelope(audio: np.ndarray, *, win_s: float = 0.20, step_s: float = 0.02) -> tuple[np.ndarray, np.ndarray]:
    hp = sosfilt(_HP_SOS, audio.astype(np.float64))
    win = max(1, int(round(win_s * AUDIO_DEC_SR)))
    step = max(1, int(round(step_s * AUDIO_DEC_SR)))
    if len(hp) < win:
        return np.array([0.0]), np.array([float(np.sqrt(np.mean(hp**2))) if len(hp) else 0.0])
    starts = np.arange(0, len(hp) - win + 1, step)
    rms = np.array([float(np.sqrt(np.mean(hp[k : k + win] ** 2))) for k in starts], dtype=np.float64)
    return starts / AUDIO_DEC_SR, rms


def _find_effect_times(r0_audio: np.ndarray, no_fx_audio: np.ndarray) -> list[float]:
    t0, env0 = _hp_envelope(r0_audio, win_s=0.25, step_s=0.05)
    t1, env1 = _hp_envelope(no_fx_audio, win_s=0.25, step_s=0.05)
    n = min(len(env0), len(env1))
    diff = env0[:n] - env1[:n]
    baseline = float(np.median(np.abs(diff)))
    thresh = max(0.015, baseline * 5.0)
    peaks: list[float] = []
    idx = 0
    while idx < n:
        if diff[idx] > thresh:
            j = idx
            while j < n and diff[j] > thresh * 0.4:
                j += 1
            best = idx + int(np.argmax(diff[idx:j]))
            t_peak = float(t0[best])
            if not peaks or t_peak - peaks[-1] >= 1.0:
                peaks.append(t_peak)
            idx = j
        else:
            idx += 1
    return peaks


def _window_hp_peak(audio: np.ndarray, center_s: float, radius_s: float = 0.35) -> tuple[float, float]:
    times, env = _hp_envelope(audio, win_s=0.20, step_s=0.02)
    lo = max(0.0, center_s - radius_s)
    hi = center_s + radius_s
    mask = (times >= lo) & (times <= hi)
    assert mask.any(), f"no audio window near t={center_s:.2f}s"
    sub_t = times[mask]
    sub_e = env[mask]
    best = int(np.argmax(sub_e))
    return float(sub_t[best]), float(sub_e[best])


def _assert_effect_matches_r0(
    actual_audio: np.ndarray, r0_audio: np.ndarray, no_fx_audio: np.ndarray, t_fx: float
) -> None:
    t_r0, e_r0 = _window_hp_peak(r0_audio, t_fx)
    _, e_no = _window_hp_peak(no_fx_audio, t_fx)
    t_act, e_act = _window_hp_peak(actual_audio, t_fx)
    gap = e_r0 - e_no
    assert gap > 0.01, f"R0 vs no-effect baseline had no audible effect near {t_fx:.2f}s (gap={gap:.5f})"
    assert abs(t_act - t_r0) <= 0.06, (
        f"effect time shifted near {t_fx:.2f}s: R0={t_r0:.3f}s vs edited={t_act:.3f}s"
    )
    assert abs(e_act - e_r0) <= 0.35 * gap and (e_act - e_no) >= 0.55 * gap, (
        f"effect level at {t_fx:.2f}s does not match R0: "
        f"actual={e_act:.5f}, R0={e_r0:.5f}, no_effect={e_no:.5f}"
    )


def _assert_effect_gone(
    actual_audio: np.ndarray, r0_audio: np.ndarray, no_fx_audio: np.ndarray, t_fx: float
) -> None:
    _, e_r0 = _window_hp_peak(r0_audio, t_fx)
    _, e_no = _window_hp_peak(no_fx_audio, t_fx)
    _, e_act = _window_hp_peak(actual_audio, t_fx)
    gap = e_r0 - e_no
    assert gap > 0.01, f"R0 vs no-effect baseline had no audible effect near {t_fx:.2f}s"
    assert (e_act - e_no) <= 0.25 * gap and (e_r0 - e_act) >= 0.65 * gap, (
        f"removed effect still audible near {t_fx:.2f}s: "
        f"actual={e_act:.5f}, R0={e_r0:.5f}, no_effect={e_no:.5f}"
    )


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_evidence(clip_path: Path) -> dict:
    ev_path = clip_path.with_suffix(".evidence.json")
    assert ev_path.is_file(), f"missing record file {ev_path}"
    data = json.loads(ev_path.read_text(encoding="utf-8"))
    assert data.get("clip_sha256") == _file_sha256(clip_path), "clip_sha256 does not match finished mp4"
    return data


def _headline_layers(ev: dict) -> list[dict]:
    return [
        layer
        for layer in (ev.get("layers") or [])
        if isinstance(layer, dict)
        and layer.get("adds_info") is True
        and (layer.get("role") == "hook_overlay" or layer.get("type") == "text_info")
    ]


def _sample_times(duration_s: float) -> list[float]:
    return [0.4, round(duration_s * 0.5, 2), max(0.6, round(duration_s - 0.4, 2))]


@dataclass
class ClipSnapshot:
    duration_s: float
    headline_frames: list[np.ndarray]
    caption_frames: list[np.ndarray]
    picture_seconds: list[int]
    audio: np.ndarray
    evidence: dict | None


def _snapshot_clip(
    clip_path: Path,
    *,
    caption_times: list[float],
    picture_times: list[float],
    require_evidence: bool = True,
) -> ClipSnapshot:
    dur, fps = _ffprobe_info(clip_path)
    hl_ts = _sample_times(dur)
    cap_ts = [t for t in caption_times if t < dur - 0.15]
    pic_ts = [t for t in picture_times if t < dur - 0.15]
    frames = _decode_frames_batch(clip_path, list(dict.fromkeys(hl_ts + cap_ts + pic_ts)), fps)
    hl_frames = [_crop(frames[t], HEADLINE_BAND).copy() for t in hl_ts]
    cap_frames = [_crop(frames[t], CAPTION_BAND).copy() for t in cap_ts]
    pic_secs = [_decode_source_second(frames[t]) for t in pic_ts]
    audio = _decode_audio(clip_path)
    ev = _read_evidence(clip_path) if require_evidence or clip_path.with_suffix(".evidence.json").is_file() else None
    return ClipSnapshot(dur, hl_frames, cap_frames, pic_secs, audio, ev)


def _assert_headline_matches(actual: list[np.ndarray], ref: list[np.ndarray], label: str = "headline") -> None:
    assert len(actual) == len(ref)
    for idx, (a, b) in enumerate(zip(actual, ref)):
        union_mae, iou, ink_a, ink_b = _ink_diff(a, b)
        assert ink_a > 0.02 and ink_b > 0.02, (
            f"{label} missing on sample frame {idx}: ink_a={ink_a:.4f}, ink_b={ink_b:.4f}"
        )
        assert union_mae <= 25.0 and iou >= 0.85, (
            f"{label} differed on sample frame {idx}: ink_union_mae={union_mae:.2f}, ink_iou={iou:.3f}"
        )


def _assert_headline_blank(frames: list[np.ndarray], label: str = "headline") -> None:
    for idx, a in enumerate(frames):
        frac = _ink_frac(a)
        assert frac < 0.003, f"{label} expected blank on sample frame {idx}, got ink_frac={frac:.4f}"


def _assert_headline_changed(actual: list[np.ndarray], ref: list[np.ndarray]) -> None:
    for idx, (a, b) in enumerate(zip(actual, ref)):
        union_mae, iou, ink_a, _ = _ink_diff(a, b)
        assert ink_a > 0.02, f"changed headline missing on sample frame {idx}: ink_a={ink_a:.4f}"
        assert union_mae >= 45.0 or iou <= 0.70, (
            f"headline did not visually change on sample frame {idx}: ink_union_mae={union_mae:.2f}, ink_iou={iou:.3f}"
        )


def _assert_captions_match(actual: list[np.ndarray], ref: list[np.ndarray]) -> None:
    assert actual and len(actual) == len(ref)
    for idx, (a, b) in enumerate(zip(actual, ref)):
        union_mae, iou, ink_a, ink_b = _ink_diff(a, b)
        assert ink_a > 0.001 and ink_b > 0.001, (
            f"captions missing on sample {idx}: ink_a={ink_a:.4f}, ink_b={ink_b:.4f}"
        )
        assert union_mae <= 25.0 and iou >= 0.80, (
            f"caption ink changed unexpectedly on sample {idx}: ink_union_mae={union_mae:.2f}, ink_iou={iou:.3f}"
        )


def _assert_captions_changed(actual: list[np.ndarray], ref: list[np.ndarray]) -> None:
    assert actual and len(actual) == len(ref)
    union_maes: list[float] = []
    ious: list[float] = []
    for idx, (a, b) in enumerate(zip(actual, ref)):
        union_mae, iou, ink_a, ink_b = _ink_diff(a, b)
        assert ink_a > 0.001 and ink_b > 0.001, (
            f"captions missing when checking style change on sample {idx}: ink_a={ink_a:.4f}, ink_b={ink_b:.4f}"
        )
        union_maes.append(union_mae)
        ious.append(iou)
    assert max(union_maes) >= 45.0 or min(ious) <= 0.65, (
        f"caption style change produced no visible ink difference: "
        f"ink_union_maes={[round(m, 2) for m in union_maes]}, ink_ious={[round(v, 3) for v in ious]}"
    )


@dataclass
class BaseRun:
    home: Path
    job_id: str
    job_dir: Path
    clip_path: Path
    snap: ClipSnapshot
    no_fx_audio: np.ndarray | None
    effect_times: list[float]
    caption_times: list[float]
    picture_times: list[float]


def _seed_and_run_automatic(
    root: Path,
    tag: str,
    media: Path,
    wav: Path,
    words: list[dict],
    clips: list[dict],
    duration_s: int,
    *,
    profile: str = "autoclip",
    autoclip_opts: dict | None = None,
    edits: list[dict] | None = None,
    allow_headline: bool = True,
    headline_optional: bool = False,
    payoff_sentence: int = 1,
    caption_times: list[float],
    picture_times: list[float],
) -> tuple[Path, str, Path, ClipSnapshot]:
    home = root / f"home_{tag}"
    mp = pytest.MonkeyPatch()
    model = _make_fake_model(edits=edits, allow_headline=allow_headline, payoff_sentence=payoff_sentence)
    _install_model_standins(mp, home, model)
    try:
        settings = config.Settings(profile=profile, caption_preset="beast", llm_mode="gemini")
        job = queue.create_job("file", str(media), json.dumps(settings.to_json()))
        shutil.copy2(wav, job.dir / "audio16k.wav")

        n_g = int(duration_s / 0.1)
        rms = [0.1] * n_g
        for w in words:
            for k in range(int(w["start"] / 0.1), min(n_g, int(w["end"] / 0.1) + 1)):
                rms[k] = 0.65
        curves = job.dir / "curves.json"
        curves.write_text(
            json.dumps(
                {"grid_sec": 0.1, "rms": rms, "dynamics": [0.2] * n_g, "energy": rms, "flux": [0.2] * n_g}
            ),
            encoding="utf-8",
        )
        word_end = float(words[-1]["end"])
        seed_map = {
            "ingest": {
                "media_path": str(media),
                "audio_path": str(job.dir / "audio16k.wav"),
                "title": "Studio Finals",
                "probe": {"duration_sec": float(duration_s), "width": SRC_W, "height": SRC_H, "fps": float(FPS)},
            },
            "asr": {
                "mode": "speech",
                "language": "en",
                "segments": [{"start": 0.0, "end": word_end, "words": words}],
                "word_count": len(words),
            },
            "research": {"status": "skipped", "reason": "non_publik"},
            "diarize": {
                "segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}],
                "turns": [{"start": 0.0, "end": word_end, "speaker": 0}],
            },
            "events": {"timeline": [], "curves_path": str(curves), "counts": {}},
            "candidates": {
                "candidates": [
                    {"start": c["start"], "end": c["end"], "curve_score": 0.9, "channel_scores": {}}
                    for c in clips
                ]
            },
            "score": {"clips": clips},
        }
        for stage in cli._stages(profile):  # noqa: SLF001 - seed upstream non-editing stages only
            if stage.name in seed_map:
                queue.write_checkpoint(job, stage.name, stage.schema_version, seed_map[stage.name])
                queue.mark_stage(job.id, stage.name, "done", stage.schema_version)

        argv = ["--jsonl", "resume", job.id, "--profile", profile, "--captions", "beast"]
        if profile == "autoclip":
            acfg = root / f"acfg_{tag}.json"
            acfg.write_text(json.dumps(autoclip_opts or {}), encoding="utf-8")
            argv += ["--autoclip-config", str(acfg)]
            if headline_optional:
                argv += ["--headline-optional"]

        rc, payload = _run_cli_json(argv)
        assert rc == 0 and payload.get("ok") is True, payload
        clip_path = job.dir / "clips" / "clip_00.mp4"
        assert clip_path.is_file(), f"R0 clip was not rendered: {clip_path}"
        snap = _snapshot_clip(
            clip_path,
            caption_times=caption_times,
            picture_times=picture_times,
            require_evidence=(profile == "autoclip"),
        )
        return home, job.id, job.dir, snap
    finally:
        mp.undo()


def _clone_home(base: BaseRun, dst: Path) -> tuple[Path, str, Path]:
    home = dst / "home"
    shutil.copytree(base.home, home)
    old_prefix = str(base.home)
    new_prefix = str(home)
    db_path = home / "jobs.db"
    if db_path.is_file():
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE jobs SET dir = replace(dir, ?, ?)", (old_prefix, new_prefix))
            conn.commit()
    job_dir = home / "jobs" / base.job_id
    for jf in job_dir.glob("*.json"):
        txt = jf.read_text(encoding="utf-8")
        # Inside JSON a Windows path is written with doubled backslashes.
        moved = txt.replace(json.dumps(old_prefix)[1:-1], json.dumps(new_prefix)[1:-1])
        if moved != txt:
            jf.write_text(moved, encoding="utf-8")
        assert Path(old_prefix).as_posix() not in moved.replace("\\\\", "/"), f"{jf.name} still points at the shared home"
    return home, base.job_id, job_dir


def _edit_context(home: Path, job_id: str, monkeypatch: pytest.MonkeyPatch) -> dict:
    _install_model_standins(monkeypatch, home, _make_fake_model())
    rc, payload = _run_cli_json(["edit", "context", job_id, "0"])
    assert rc == 0 and payload.get("ok") is True, payload
    return payload


def _save_edit(job_dir: Path, edit: dict) -> None:
    (job_dir / "clip_edits.json").write_text(json.dumps({"0": edit}, indent=1), encoding="utf-8")


def _render_clip(home: Path, job_id: str, monkeypatch: pytest.MonkeyPatch) -> dict:
    _install_model_standins(monkeypatch, home, _make_fake_model())
    rc, payload = _run_cli_json(["--jsonl", "edit", "render-clip", job_id, "0"])
    assert rc == 0 and payload.get("ok") is True, payload
    return payload


@pytest.fixture(scope="module")
def studio_media(tmp_path_factory) -> tuple[Path, Path, Path, list[dict]]:
    _need_captions()
    root = tmp_path_factory.mktemp("ed15_shared")
    words = (
        _span_words(
            ["Nobody", "guessed", "the", "final", "box", "yet", "and", "the", "prize", "waits!"],
            1.35,
            4.30,
        )
        + _span_words(
            ["Win", "$10,000", "right", "now", "before", "the", "final", "buzzer", "stops", "today."],
            4.65,
            7.70,
        )
    )
    media, wav = _make_synthetic_media(root / "studio.mp4", words, duration_s=10)
    return root, media, wav, words


def _single_clip_entry() -> list[dict]:
    return [
        {
            "start": 1.0,
            "end": 8.0,
            "score": 0.9,
            "composite": 0.9,
            "best_platform": "reels",
            "summary": "Box seven studio bonus round",
            "hook": "box",
            "title": "Box Seven",
            "music": {"mood": "upbeat", "duck_intensity": "medium"},
        }
    ]


@pytest.fixture(scope="module")
def standard_r0(studio_media) -> BaseRun:
    root, media, wav, words = studio_media
    clips = _single_clip_entry()
    base_opts = {
        "min_length_s": 4.5,
        "max_clips": 1,
        "two_layer_share": 0.0,
        "length_bucket": "auto",
        "caption_presets": ["beast"],
        "brief_text": "Live studio finals bonus prize round.",
        "paid_campaign": False,
        "graphics": False,
        "cutouts": False,
        "tighten": False,
    }
    cap_times = [1.8, 4.4]
    pic_times = [0.5, 2.5, 5.0]
    home, job_id, job_dir, snap = _seed_and_run_automatic(
        root,
        "r0",
        media,
        wav,
        words,
        clips,
        10,
        autoclip_opts={**base_opts, "sfx": True},
        caption_times=cap_times,
        picture_times=pic_times,
    )
    _, _, _, no_fx_snap = _seed_and_run_automatic(
        root,
        "nofx",
        media,
        wav,
        words,
        clips,
        10,
        autoclip_opts={**base_opts, "sfx": False},
        caption_times=cap_times,
        picture_times=pic_times,
    )
    fx_times = _find_effect_times(snap.audio, no_fx_snap.audio)
    assert len(fx_times) >= 2, f"R0 produced fewer than 2 audible sound effects: {fx_times}"
    assert snap.evidence is not None and _headline_layers(snap.evidence), "R0 missing headline layer"
    return BaseRun(
        home=home,
        job_id=job_id,
        job_dir=job_dir,
        clip_path=job_dir / "clips" / "clip_00.mp4",
        snap=snap,
        no_fx_audio=no_fx_snap.audio,
        effect_times=fx_times,
        caption_times=cap_times,
        picture_times=pic_times,
    )


@pytest.fixture(scope="module")
def multicut_r0(tmp_path_factory) -> BaseRun:
    _need_captions()
    root = tmp_path_factory.mktemp("ed15_multicut")
    w0 = _span_words(
        ["Nobody", "guessed", "the", "final", "box", "yet", "today!"],
        1.20,
        2.90,
    ) + _span_words(
        ["Pick", "one", "number", "before", "the", "buzzer", "stops."],
        3.15,
        4.85,
    )
    w1 = _span_words(
        ["Why", "did", "she", "trade", "for", "a", "key?"],
        10.20,
        11.90,
    ) + _span_words(
        ["The", "vault", "door", "swung", "open", "live", "tonight!"],
        12.15,
        13.85,
    )
    words = w0 + w1
    media, wav = _make_synthetic_media(root / "story.mp4", words, duration_s=16)
    clips = [
        {
            "start": 1.0,
            "end": 5.0,
            "score": 0.9,
            "composite": 0.9,
            "best_platform": "reels",
            "summary": "Box setup",
            "hook": "box",
            "title": "Box Setup",
            "music": {"mood": "upbeat", "duck_intensity": "medium"},
        },
        {
            "start": 10.0,
            "end": 14.0,
            "score": 0.88,
            "composite": 0.88,
            "best_platform": "reels",
            "summary": "Vault reveal",
            "hook": "key",
            "title": "Vault Reveal",
            "music": {"mood": "upbeat", "duck_intensity": "medium"},
        },
    ]
    edits = [
        {
            "relation": "setup_payoff",
            "reason": "Box seven setup connects directly to the mystery key reveal.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 1},
                {"moment": 1, "first_sentence": 0, "last_sentence": 1},
            ],
        }
    ]
    opts = {
        "min_length_s": 3.5,
        "max_clips": 1,
        "two_layer_share": 0.0,
        "length_bucket": "auto",
        "caption_presets": ["beast"],
        "brief_text": "Live studio finals bonus prize round.",
        "paid_campaign": False,
        "sfx": False,
        "graphics": False,
        "cutouts": False,
        "tighten": False,
    }
    cap_times = [1.8, 5.8]
    pic_times = [1.5, 6.0]
    home, job_id, job_dir, snap = _seed_and_run_automatic(
        root,
        "multi",
        media,
        wav,
        words,
        clips,
        16,
        autoclip_opts=opts,
        edits=edits,
        caption_times=cap_times,
        picture_times=pic_times,
    )
    assert snap.duration_s >= 7.0, f"expected multi-cut storyline clip >=7s, got {snap.duration_s:.2f}s"
    assert snap.picture_seconds[0] <= 5 and snap.picture_seconds[1] >= 10, (
        f"expected two separated source segments in R0, got {snap.picture_seconds}"
    )
    return BaseRun(
        home=home,
        job_id=job_id,
        job_dir=job_dir,
        clip_path=job_dir / "clips" / "clip_00.mp4",
        snap=snap,
        no_fx_audio=None,
        effect_times=[],
        caption_times=cap_times,
        picture_times=pic_times,
    )


@pytest.fixture(scope="module")
def no_headline_r0(studio_media) -> BaseRun:
    root, media, wav, words = studio_media
    clips = _single_clip_entry()
    opts = {
        "min_length_s": 4.5,
        "max_clips": 1,
        "two_layer_share": 0.0,
        "length_bucket": "auto",
        "caption_presets": ["beast"],
        "brief_text": "Live studio finals bonus prize round.",
        "paid_campaign": False,
        "sfx": False,
        "graphics": False,
        "cutouts": False,
        "tighten": False,
    }
    cap_times = [1.8, 4.4]
    pic_times = [0.5, 2.5, 5.0]
    home, job_id, job_dir, snap = _seed_and_run_automatic(
        root,
        "nohl",
        media,
        wav,
        words,
        clips,
        10,
        autoclip_opts=opts,
        allow_headline=False,
        headline_optional=True,
        caption_times=cap_times,
        picture_times=pic_times,
    )
    _assert_headline_blank(snap.headline_frames, label="R0 no-headline")
    assert snap.evidence is not None and snap.evidence.get("headline_missing") is True
    return BaseRun(
        home=home,
        job_id=job_id,
        job_dir=job_dir,
        clip_path=job_dir / "clips" / "clip_00.mp4",
        snap=snap,
        no_fx_audio=None,
        effect_times=[],
        caption_times=cap_times,
        picture_times=pic_times,
    )


@pytest.fixture(scope="module")
def default_profile_r0(studio_media) -> BaseRun:
    root, media, wav, words = studio_media
    clips = [{**_single_clip_entry()[0], "music": None}]
    cap_times = [1.8, 4.4]
    pic_times = [0.5, 2.5, 5.0]
    home, job_id, job_dir, snap = _seed_and_run_automatic(
        root,
        "default",
        media,
        wav,
        words,
        clips,
        10,
        profile="default",
        caption_times=cap_times,
        picture_times=pic_times,
    )
    _assert_headline_blank(snap.headline_frames, label="R0 default-profile")
    return BaseRun(
        home=home,
        job_id=job_id,
        job_dir=job_dir,
        clip_path=job_dir / "clips" / "clip_00.mp4",
        snap=snap,
        no_fx_audio=None,
        effect_times=[],
        caption_times=cap_times,
        picture_times=pic_times,
    )


# ---------------------------------------------------------------------------
# 1. Caption style only
# ---------------------------------------------------------------------------


def test_ed15_caption_style_only(standard_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, job_id, job_dir = _clone_home(standard_r0, tmp_path)
    ctx = _edit_context(home, job_id, monkeypatch)
    edit = copy.deepcopy(ctx["edit"])
    edit["caption_preset"] = "minimal"
    _save_edit(job_dir, edit)
    _render_clip(home, job_id, monkeypatch)

    edited = _snapshot_clip(
        job_dir / "clips" / "clip_00.mp4",
        caption_times=standard_r0.caption_times,
        picture_times=standard_r0.picture_times,
    )
    assert abs(edited.duration_s - standard_r0.snap.duration_s) <= 0.1
    assert edited.picture_seconds == standard_r0.snap.picture_seconds
    _assert_headline_matches(edited.headline_frames, standard_r0.snap.headline_frames)
    _assert_captions_changed(edited.caption_frames, standard_r0.snap.caption_frames)
    assert standard_r0.no_fx_audio is not None
    for t_fx in standard_r0.effect_times:
        _assert_effect_matches_r0(edited.audio, standard_r0.snap.audio, standard_r0.no_fx_audio, t_fx)
    assert edited.evidence is not None
    assert _headline_layers(edited.evidence)
    assert not edited.evidence.get("headline_missing")


# ---------------------------------------------------------------------------
# 2. No change at all
# ---------------------------------------------------------------------------


def test_ed15_no_change_at_all(standard_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, job_id, job_dir = _clone_home(standard_r0, tmp_path)
    ctx = _edit_context(home, job_id, monkeypatch)
    edit = copy.deepcopy(ctx["edit"])
    hl = edit.get("headline")
    assert isinstance(hl, dict) and hl.get("enabled") is True and str(hl.get("text") or "").strip(), edit
    assert edit.get("audio"), f"edit context did not list R0 effects: {edit}"

    _save_edit(job_dir, edit)
    _render_clip(home, job_id, monkeypatch)

    edited = _snapshot_clip(
        job_dir / "clips" / "clip_00.mp4",
        caption_times=standard_r0.caption_times,
        picture_times=standard_r0.picture_times,
    )
    assert abs(edited.duration_s - standard_r0.snap.duration_s) <= 0.1
    assert edited.picture_seconds == standard_r0.snap.picture_seconds
    _assert_headline_matches(edited.headline_frames, standard_r0.snap.headline_frames)
    _assert_captions_match(edited.caption_frames, standard_r0.snap.caption_frames)
    assert standard_r0.no_fx_audio is not None
    for t_fx in standard_r0.effect_times:
        _assert_effect_matches_r0(edited.audio, standard_r0.snap.audio, standard_r0.no_fx_audio, t_fx)
    assert edited.evidence is not None
    assert _headline_layers(edited.evidence)
    assert not edited.evidence.get("headline_missing")


# ---------------------------------------------------------------------------
# 3. Trim both ends
# ---------------------------------------------------------------------------


def test_ed15_trim_both_ends(standard_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, job_id, job_dir = _clone_home(standard_r0, tmp_path)
    ctx = _edit_context(home, job_id, monkeypatch)
    edit = copy.deepcopy(ctx["edit"])
    trim_start = 1.0
    trim_end = 1.0
    edit["start"] = round(float(edit["start"]) + trim_start, 3)
    edit["end"] = round(float(edit["end"]) - trim_end, 3)
    _save_edit(job_dir, edit)
    _render_clip(home, job_id, monkeypatch)

    expected_dur = standard_r0.snap.duration_s - trim_start - trim_end
    edited_clip = job_dir / "clips" / "clip_00.mp4"
    edited = _snapshot_clip(
        edited_clip,
        caption_times=[1.2, 2.8],
        picture_times=[0.5, 2.5],
    )
    assert abs(edited.duration_s - expected_dur) <= 0.1, (
        f"trimmed duration {edited.duration_s:.2f}s != expected {expected_dur:.2f}s"
    )
    r0_first_sec = standard_r0.snap.picture_seconds[0]
    r0_mid_sec = standard_r0.snap.picture_seconds[1]
    assert edited.picture_seconds[0] == r0_first_sec + 1, (
        f"trimmed start showed sec {edited.picture_seconds[0]}, expected {r0_first_sec + 1}"
    )
    assert edited.picture_seconds[1] == r0_mid_sec + 1, (
        f"trimmed middle showed sec {edited.picture_seconds[1]}, expected {r0_mid_sec + 1}"
    )
    _assert_headline_matches(edited.headline_frames, standard_r0.snap.headline_frames)
    assert edited.evidence is not None
    hls = _headline_layers(edited.evidence)
    assert hls and float(hls[0].get("end_s", 0.0)) >= edited.duration_s - 0.25


# ---------------------------------------------------------------------------
# 4. Headline changed
# ---------------------------------------------------------------------------


def test_ed15_headline_changed(standard_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, job_id, job_dir = _clone_home(standard_r0, tmp_path)
    ctx = _edit_context(home, job_id, monkeypatch)
    edit = copy.deepcopy(ctx["edit"])
    new_text = "WATCH THE MYSTERY BOX NOW"
    hl = dict(edit.get("headline") or {})
    hl["enabled"] = True
    hl["text"] = new_text
    edit["headline"] = hl
    _save_edit(job_dir, edit)
    _render_clip(home, job_id, monkeypatch)

    edited = _snapshot_clip(
        job_dir / "clips" / "clip_00.mp4",
        caption_times=standard_r0.caption_times,
        picture_times=standard_r0.picture_times,
    )
    assert abs(edited.duration_s - standard_r0.snap.duration_s) <= 0.1
    assert edited.picture_seconds == standard_r0.snap.picture_seconds
    _assert_headline_changed(edited.headline_frames, standard_r0.snap.headline_frames)
    _assert_captions_match(edited.caption_frames, standard_r0.snap.caption_frames)
    assert standard_r0.no_fx_audio is not None
    for t_fx in standard_r0.effect_times:
        _assert_effect_matches_r0(edited.audio, standard_r0.snap.audio, standard_r0.no_fx_audio, t_fx)
    assert edited.evidence is not None
    hls = _headline_layers(edited.evidence)
    assert hls and new_text.lower() in str(hls[0].get("text") or "").lower()
    assert not edited.evidence.get("headline_missing")


# ---------------------------------------------------------------------------
# 5. Headline switched off
# ---------------------------------------------------------------------------


def test_ed15_headline_switched_off(standard_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, job_id, job_dir = _clone_home(standard_r0, tmp_path)
    ctx = _edit_context(home, job_id, monkeypatch)
    edit = copy.deepcopy(ctx["edit"])
    hl = dict(edit.get("headline") or {})
    hl["enabled"] = False
    edit["headline"] = hl
    _save_edit(job_dir, edit)
    _render_clip(home, job_id, monkeypatch)

    edited = _snapshot_clip(
        job_dir / "clips" / "clip_00.mp4",
        caption_times=standard_r0.caption_times,
        picture_times=standard_r0.picture_times,
    )
    assert abs(edited.duration_s - standard_r0.snap.duration_s) <= 0.1
    assert edited.picture_seconds == standard_r0.snap.picture_seconds
    _assert_headline_blank(edited.headline_frames)
    _assert_captions_match(edited.caption_frames, standard_r0.snap.caption_frames)
    assert standard_r0.no_fx_audio is not None
    for t_fx in standard_r0.effect_times:
        _assert_effect_matches_r0(edited.audio, standard_r0.snap.audio, standard_r0.no_fx_audio, t_fx)
    assert edited.evidence is not None
    assert not _headline_layers(edited.evidence)
    assert edited.evidence.get("headline_missing") is True


# ---------------------------------------------------------------------------
# 6. One effect removed
# ---------------------------------------------------------------------------


def test_ed15_one_effect_removed(standard_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, job_id, job_dir = _clone_home(standard_r0, tmp_path)
    ctx = _edit_context(home, job_id, monkeypatch)
    edit = copy.deepcopy(ctx["edit"])
    audio_items = list(edit.get("audio") or [])
    sfx_indices = [i for i, item in enumerate(audio_items) if item.get("kind") == "sfx"]
    assert sfx_indices, f"edit context did not expose R0 sound effects: {audio_items}"

    removed = audio_items.pop(sfx_indices[0])
    removed_t = float(removed["start"])
    edit["audio"] = audio_items
    _save_edit(job_dir, edit)
    _render_clip(home, job_id, monkeypatch)

    edited = _snapshot_clip(
        job_dir / "clips" / "clip_00.mp4",
        caption_times=standard_r0.caption_times,
        picture_times=standard_r0.picture_times,
    )
    assert abs(edited.duration_s - standard_r0.snap.duration_s) <= 0.1
    assert edited.picture_seconds == standard_r0.snap.picture_seconds
    _assert_headline_matches(edited.headline_frames, standard_r0.snap.headline_frames)
    _assert_captions_match(edited.caption_frames, standard_r0.snap.caption_frames)
    assert standard_r0.no_fx_audio is not None
    _assert_effect_gone(edited.audio, standard_r0.snap.audio, standard_r0.no_fx_audio, removed_t)
    kept_other = [t_fx for t_fx in standard_r0.effect_times if abs(t_fx - removed_t) >= 1.0]
    assert kept_other, f"need at least one untouched effect to verify: {standard_r0.effect_times}"
    for t_fx in kept_other:
        _assert_effect_matches_r0(edited.audio, standard_r0.snap.audio, standard_r0.no_fx_audio, t_fx)


# ---------------------------------------------------------------------------
# 7. A clip of several cuts
# ---------------------------------------------------------------------------


def test_ed15_clip_of_several_cuts(multicut_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, job_id, job_dir = _clone_home(multicut_r0, tmp_path)
    ctx = _edit_context(home, job_id, monkeypatch)
    edit = copy.deepcopy(ctx["edit"])
    edit["caption_preset"] = "minimal"
    _save_edit(job_dir, edit)
    _render_clip(home, job_id, monkeypatch)

    edited = _snapshot_clip(
        job_dir / "clips" / "clip_00.mp4",
        caption_times=multicut_r0.caption_times,
        picture_times=multicut_r0.picture_times,
    )
    assert abs(edited.duration_s - multicut_r0.snap.duration_s) <= 0.1
    assert edited.picture_seconds == multicut_r0.snap.picture_seconds
    _assert_headline_matches(edited.headline_frames, multicut_r0.snap.headline_frames)
    _assert_captions_changed(edited.caption_frames, multicut_r0.snap.caption_frames)
    assert edited.evidence is not None
    assert _headline_layers(edited.evidence)


# ---------------------------------------------------------------------------
# 8. A clip without a headline
# ---------------------------------------------------------------------------


def test_ed15_clip_without_headline(no_headline_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, job_id, job_dir = _clone_home(no_headline_r0, tmp_path)
    ctx = _edit_context(home, job_id, monkeypatch)
    edit = copy.deepcopy(ctx["edit"])
    hl = edit.get("headline")
    assert not (isinstance(hl, dict) and hl.get("enabled") is True and str(hl.get("text") or "").strip())
    edit["caption_preset"] = "minimal"
    _save_edit(job_dir, edit)
    _render_clip(home, job_id, monkeypatch)

    edited = _snapshot_clip(
        job_dir / "clips" / "clip_00.mp4",
        caption_times=no_headline_r0.caption_times,
        picture_times=no_headline_r0.picture_times,
    )
    assert abs(edited.duration_s - no_headline_r0.snap.duration_s) <= 0.1
    assert edited.picture_seconds == no_headline_r0.snap.picture_seconds
    _assert_headline_blank(edited.headline_frames)
    _assert_captions_changed(edited.caption_frames, no_headline_r0.snap.caption_frames)
    assert edited.evidence is not None
    assert not _headline_layers(edited.evidence)
    assert edited.evidence.get("headline_missing") is True


# ---------------------------------------------------------------------------
# 9. A clip not made by the autoclip profile
# ---------------------------------------------------------------------------


def test_ed15_non_autoclip_profile_clip(
    default_profile_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, job_id, job_dir = _clone_home(default_profile_r0, tmp_path)
    ctx = _edit_context(home, job_id, monkeypatch)
    edit = copy.deepcopy(ctx["edit"])
    edit["caption_preset"] = "minimal"
    _save_edit(job_dir, edit)
    _render_clip(home, job_id, monkeypatch)

    edited = _snapshot_clip(
        job_dir / "clips" / "clip_00.mp4",
        caption_times=default_profile_r0.caption_times,
        picture_times=default_profile_r0.picture_times,
        require_evidence=False,
    )
    assert abs(edited.duration_s - default_profile_r0.snap.duration_s) <= 0.1
    assert edited.picture_seconds == default_profile_r0.snap.picture_seconds
    _assert_headline_blank(edited.headline_frames)
    _assert_captions_changed(edited.caption_frames, default_profile_r0.snap.caption_frames)


# ---------------------------------------------------------------------------
# 10. An old saved edit without the new values
# ---------------------------------------------------------------------------


def test_ed15_old_saved_edit_without_new_values(
    standard_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part A: legacy clip_edits.json with no headline and no audio keys -> missing aspects come from R0.
    home_a, job_id_a, job_dir_a = _clone_home(standard_r0, tmp_path / "absent")
    ctx_a = _edit_context(home_a, job_id_a, monkeypatch)
    legacy_a = {
        "start": ctx_a["edit"]["start"],
        "end": ctx_a["edit"]["end"],
        "caption_preset": "minimal",
        "camera_mode": None,
        "remove_dead_space": False,
        "disabled_cuts": [],
        "overlays": [],
    }
    _save_edit(job_dir_a, legacy_a)
    _render_clip(home_a, job_id_a, monkeypatch)

    edited_a = _snapshot_clip(
        job_dir_a / "clips" / "clip_00.mp4",
        caption_times=standard_r0.caption_times,
        picture_times=standard_r0.picture_times,
    )
    assert abs(edited_a.duration_s - standard_r0.snap.duration_s) <= 0.1
    assert edited_a.picture_seconds == standard_r0.snap.picture_seconds
    _assert_headline_matches(edited_a.headline_frames, standard_r0.snap.headline_frames)
    _assert_captions_changed(edited_a.caption_frames, standard_r0.snap.caption_frames)
    assert standard_r0.no_fx_audio is not None
    for t_fx in standard_r0.effect_times:
        _assert_effect_matches_r0(edited_a.audio, standard_r0.snap.audio, standard_r0.no_fx_audio, t_fx)

    # Part B: user explicitly set headline off in an old edit -> user's off setting wins, effects stay from R0.
    home_b, job_id_b, job_dir_b = _clone_home(standard_r0, tmp_path / "explicit_off")
    legacy_b = {
        **legacy_a,
        "caption_preset": "beast",
        "headline": {"enabled": False, "text": "", "start": 0.0, "end": 3.5},
    }
    _save_edit(job_dir_b, legacy_b)
    _render_clip(home_b, job_id_b, monkeypatch)

    edited_b = _snapshot_clip(
        job_dir_b / "clips" / "clip_00.mp4",
        caption_times=standard_r0.caption_times,
        picture_times=standard_r0.picture_times,
    )
    assert abs(edited_b.duration_s - standard_r0.snap.duration_s) <= 0.1
    _assert_headline_blank(edited_b.headline_frames)
    assert edited_b.evidence is not None and edited_b.evidence.get("headline_missing") is True
    for t_fx in standard_r0.effect_times:
        _assert_effect_matches_r0(edited_b.audio, standard_r0.snap.audio, standard_r0.no_fx_audio, t_fx)


# ---------------------------------------------------------------------------
# 11. Rendering twice gives the same result
# ---------------------------------------------------------------------------


def test_ed15_rendering_twice_gives_same_result(
    standard_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, job_id, job_dir = _clone_home(standard_r0, tmp_path)
    ctx = _edit_context(home, job_id, monkeypatch)
    edit = copy.deepcopy(ctx["edit"])
    edit["caption_preset"] = "minimal"
    _save_edit(job_dir, edit)

    _render_clip(home, job_id, monkeypatch)
    first = _snapshot_clip(
        job_dir / "clips" / "clip_00.mp4",
        caption_times=standard_r0.caption_times,
        picture_times=standard_r0.picture_times,
    )

    _render_clip(home, job_id, monkeypatch)
    second = _snapshot_clip(
        job_dir / "clips" / "clip_00.mp4",
        caption_times=standard_r0.caption_times,
        picture_times=standard_r0.picture_times,
    )

    assert abs(second.duration_s - first.duration_s) <= 0.05
    assert second.picture_seconds == first.picture_seconds
    _assert_headline_matches(second.headline_frames, first.headline_frames, label="second render headline")
    _assert_captions_match(second.caption_frames, first.caption_frames)
    n = min(len(first.audio), len(second.audio))
    assert float(np.sqrt(np.mean((first.audio[:n] - second.audio[:n]) ** 2))) <= 0.01
    assert first.evidence is not None and second.evidence is not None
    assert second.evidence.get("layers") == first.evidence.get("layers")
    assert second.evidence.get("headline_missing") == first.evidence.get("headline_missing")


# ---------------------------------------------------------------------------
# 12. Fixed-seed ED15 property test over random subsets of user changes
# ---------------------------------------------------------------------------


def test_ED15_random_user_changes_preserve_untouched_aspects(
    standard_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fixed-seed property test: draw random subsets of user changes from
    {caption_style, headline_text, headline_off, trim, remove_effect}, apply
    only those changes to what `edit context` returns, render, and verify every
    untouched aspect matches R0 while every changed aspect took effect."""
    rng = random.Random(20261228)
    valid_subsets: list[frozenset[str]] = []
    seen: set[frozenset[str]] = set()
    all_changes = ["caption_style", "headline_text", "headline_off", "trim", "remove_effect"]
    while len(valid_subsets) < 4:
        k = rng.randint(1, 3)
        chosen = frozenset(rng.sample(all_changes, k))
        if "headline_text" in chosen and "headline_off" in chosen:
            continue
        if chosen in seen:
            continue
        seen.add(chosen)
        valid_subsets.append(chosen)

    r0_first_sec = standard_r0.snap.picture_seconds[0]
    assert standard_r0.no_fx_audio is not None

    for trial, changes in enumerate(valid_subsets):
        home, job_id, job_dir = _clone_home(standard_r0, tmp_path / f"trial_{trial}")
        ctx = _edit_context(home, job_id, monkeypatch)
        edit = copy.deepcopy(ctx["edit"])

        removed_t: float | None = None
        if "caption_style" in changes:
            edit["caption_preset"] = "minimal"
        if "headline_text" in changes:
            hl = dict(edit.get("headline") or {})
            hl["enabled"] = True
            hl["text"] = f"BOX SEVEN PRIZE TRIAL {trial}"
            edit["headline"] = hl
        if "headline_off" in changes:
            hl = dict(edit.get("headline") or {})
            hl["enabled"] = False
            edit["headline"] = hl
        if "trim" in changes:
            edit["start"] = round(float(edit["start"]) + 1.0, 3)
            edit["end"] = round(float(edit["end"]) - 1.0, 3)
        if "remove_effect" in changes:
            audio_items = list(edit.get("audio") or [])
            sfx_idx = [i for i, item in enumerate(audio_items) if item.get("kind") == "sfx"]
            assert sfx_idx, f"trial {trial} ({sorted(changes)}): edit context exposed no sfx"
            removed = audio_items.pop(sfx_idx[0])
            removed_t = float(removed["start"])
            edit["audio"] = audio_items

        _save_edit(job_dir, edit)
        _render_clip(home, job_id, monkeypatch)

        edited = _snapshot_clip(
            job_dir / "clips" / "clip_00.mp4",
            caption_times=standard_r0.caption_times if "trim" not in changes else [1.2, 2.8],
            picture_times=standard_r0.picture_times if "trim" not in changes else [0.5, 3.0],
        )

        if "trim" not in changes:
            assert abs(edited.duration_s - standard_r0.snap.duration_s) <= 0.1, (trial, sorted(changes))
            assert edited.picture_seconds == standard_r0.snap.picture_seconds, (trial, sorted(changes))
        else:
            expected_dur = standard_r0.snap.duration_s - 2.0
            assert abs(edited.duration_s - expected_dur) <= 0.1, (trial, sorted(changes))
            assert edited.picture_seconds[0] >= r0_first_sec + 1, (trial, sorted(changes))

        if "headline_text" not in changes and "headline_off" not in changes:
            _assert_headline_matches(edited.headline_frames, standard_r0.snap.headline_frames)
            assert edited.evidence is not None and _headline_layers(edited.evidence)
        elif "headline_text" in changes:
            _assert_headline_changed(edited.headline_frames, standard_r0.snap.headline_frames)
            assert edited.evidence is not None and _headline_layers(edited.evidence)
        else:
            _assert_headline_blank(edited.headline_frames)
            assert edited.evidence is not None and edited.evidence.get("headline_missing") is True

        if "trim" not in changes:
            if "caption_style" not in changes:
                _assert_captions_match(edited.caption_frames, standard_r0.snap.caption_frames)
            else:
                _assert_captions_changed(edited.caption_frames, standard_r0.snap.caption_frames)

        if "trim" not in changes:
            if "remove_effect" not in changes:
                for t_fx in standard_r0.effect_times:
                    _assert_effect_matches_r0(edited.audio, standard_r0.snap.audio, standard_r0.no_fx_audio, t_fx)
            else:
                assert removed_t is not None
                _assert_effect_gone(edited.audio, standard_r0.snap.audio, standard_r0.no_fx_audio, removed_t)
                for t_fx in standard_r0.effect_times:
                    if abs(t_fx - removed_t) >= 1.0:
                        _assert_effect_matches_r0(edited.audio, standard_r0.snap.audio, standard_r0.no_fx_audio, t_fx)


# ---------------------------------------------------------------------------
# 13. Sensitivity check: _assert_captions_match rejects style change, 60px shift, missing
# ---------------------------------------------------------------------------


def test_ed15_caption_match_rejects_style_shift_and_missing(
    standard_r0: BaseRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify the caption match check fails when only style changes, when text
    moves by 60 px, or when captions disappear."""
    r0_caps = standard_r0.snap.caption_frames

    # 1. Only caption style changed (real rendered minimal vs R0 beast)
    home, job_id, job_dir = _clone_home(standard_r0, tmp_path)
    ctx = _edit_context(home, job_id, monkeypatch)
    edit = copy.deepcopy(ctx["edit"])
    edit["caption_preset"] = "minimal"
    _save_edit(job_dir, edit)
    _render_clip(home, job_id, monkeypatch)
    edited = _snapshot_clip(
        job_dir / "clips" / "clip_00.mp4",
        caption_times=standard_r0.caption_times,
        picture_times=standard_r0.picture_times,
        require_evidence=False,
    )
    with pytest.raises(AssertionError, match="caption ink changed unexpectedly"):
        _assert_captions_match(edited.caption_frames, r0_caps)

    # 2. Only caption text moved vertically by 60 px
    shifted = []
    for frame in r0_caps:
        out = np.full_like(frame, BG_RGB)
        out[60:, :, :] = frame[:-60, :, :]
        shifted.append(out)
    with pytest.raises(AssertionError, match="caption ink changed unexpectedly"):
        _assert_captions_match(shifted, r0_caps)

    # 3. Captions completely gone
    blank = [np.full_like(frame, BG_RGB) for frame in r0_caps]
    with pytest.raises(AssertionError, match="captions missing"):
        _assert_captions_match(blank, r0_caps)
