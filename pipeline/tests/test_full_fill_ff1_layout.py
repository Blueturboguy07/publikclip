"""FF1 tests: picture_layout='full' locks full 9:16 with no blur/border fallback; 'auto' unchanged.

Derived strictly from FF1, HS10, and HS15 in docs/INVARIANTS.md and public signatures.
Renders short real MP4 pieces with ffmpeg and measures decoded pixels directly.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np
import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from publikclip_pipeline.autoclip_profile import render as render_mod
from publikclip_pipeline.jobs.queue import StageError
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.autoclip_profile.stage import options_fingerprint
from publikclip_pipeline.camera import layouts
from publikclip_pipeline.render import ffmpeg_bin

SEED = 20261227
FPS = 12
SRC_W, SRC_H = 1920, 1080
OUT_W, OUT_H = 1080, 1920


def _prop(n: int = 35):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


def _ff() -> tuple[str, str]:
    return ffmpeg_bin.ffmpeg(), ffmpeg_bin.ffprobe()


def _make_crisp_source(out: Path, duration: float = 2.0) -> Path:
    """Create a 1920x1080 organic full-bleed textured source (sharp detail to all edges)."""
    ff, _ = _ff()
    vf = (
        f"color=c=gray:s={SRC_W}x{SRC_H}:r={FPS}:d={duration},"
        "geq="
        "r='128 + 65*sin(X/19 + T*2)*cos(Y/23 - T) + 35*sin((X+Y)/9)':"
        "g='128 + 60*cos(X/17 - T*1.5)*sin(Y/19 + T) + 35*cos((X-Y)/11)':"
        "b='128 + 62*sin(X/29 + Y/13 + T) + 35*sin((2*X-Y)/13)',"
        "noise=alls=14:allf=t+u,format=yuv420p"
    )
    cmd = [
        ff, "-v", "error", "-y",
        "-f", "lavfi", "-i", vf,
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={duration}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        str(out),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    return out


def _probe_size(mp4: Path) -> tuple[int, int]:
    _, fp = _ff()
    res = subprocess.run(
        [fp, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "json", str(mp4)],
        capture_output=True, text=True, check=True,
    )
    info = json.loads(res.stdout)["streams"][0]
    return int(info["width"]), int(info["height"])


def _decode_rgb_frames(mp4: Path, sample_fps: int = 4) -> list[np.ndarray]:
    ff, _ = _ff()
    w, h = _probe_size(mp4)
    res = subprocess.run(
        [ff, "-v", "error", "-i", str(mp4),
         "-vf", f"fps={sample_fps}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    )
    frame_bytes = w * h * 3
    raw = res.stdout
    n = len(raw) // frame_bytes
    assert n >= 1, f"no frames decoded from {mp4}"
    return [
        np.frombuffer(raw[i * frame_bytes:(i + 1) * frame_bytes], dtype=np.uint8).reshape((h, w, 3))
        for i in range(n)
    ]


def _sharpness(rgb: np.ndarray) -> float:
    gray = rgb.astype(np.float32).mean(axis=2)
    gx = np.abs(np.diff(gray, axis=1)).mean()
    gy = np.abs(np.diff(gray, axis=0)).mean()
    return float(gx + gy)


def _edge_border_flatness(rgb: np.ndarray, strip_px: int = 24) -> dict[str, float]:
    gray = rgb.astype(np.float32).mean(axis=2)
    return {
        "top": float(gray[:strip_px, :].std()),
        "bottom": float(gray[-strip_px:, :].std()),
        "left": float(gray[:, :strip_px].std()),
        "right": float(gray[:, -strip_px:].std()),
    }


def _make_trajectory(
    duration: float = 2.0,
    layout: str = layouts.FULL,
    crop_w: float | None = None,
    crop_h: float | None = None,
    faces_xyxy: list[list[float]] | None = None,
) -> list[dict]:
    cw = crop_w if crop_w is not None else (SRC_H * 9.0 / 16.0)
    ch = crop_h if crop_h is not None else float(SRC_H)
    cx = max(0.0, (SRC_W - cw) / 2.0)
    n_frames = max(2, int(round(duration * FPS)))
    frames = [[round(cx, 2), 0.0, round(cw, 2), round(ch, 2)] for _ in range(n_frames)]
    meta: dict = {"layout": layout}
    if faces_xyxy is not None:
        meta["faces"] = {str(f): [list(b) for b in faces_xyxy] for f in range(n_frames)}
    return [{
        "clip_start": 0.0,
        "clip_end": duration,
        "fps": FPS,
        "frames": frames,
        "cuts": [],
        "punches": [],
        "meta": meta,
    }]


def test_ff1_options_default_and_fingerprint():
    opts = AutoclipOptions()
    assert opts.picture_layout == "auto"
    assert options_fingerprint({"picture_layout": "auto"}) != options_fingerprint({"picture_layout": "full"})


def test_ff1_render_full_produces_sharp_full_bleed_pixels_no_blur_or_borders(tmp_path: Path):
    src = _make_crisp_source(tmp_path / "src.mp4", duration=2.0)
    out = tmp_path / "out_full.mp4"
    segs = [{"start": 0.0, "end": 2.0}]
    trajs = _make_trajectory(duration=2.0, layout=layouts.FULL)

    render_mod.render_unit(
        str(src), out, segs, trajs, None, None,
        lufs=-14.0, true_peak=-1.0, src_w=SRC_W, src_h=SRC_H,
        source_fps=float(FPS), require_full=True,
    )

    assert out.is_file()
    assert _probe_size(out) == (OUT_W, OUT_H)

    frames = _decode_rgb_frames(out, sample_fps=4)
    for frame in frames:
        top_sharp = _sharpness(frame[:260, :, :])
        mid_sharp = _sharpness(frame[650:1270, :, :])
        bot_sharp = _sharpness(frame[1660:, :, :])
        assert top_sharp >= 0.55 * mid_sharp, (
            f"top strip looks blurred in full layout: top={top_sharp:.2f} vs mid={mid_sharp:.2f}"
        )
        assert bot_sharp >= 0.55 * mid_sharp, (
            f"bottom strip looks blurred in full layout: bot={bot_sharp:.2f} vs mid={mid_sharp:.2f}"
        )
        flat = _edge_border_flatness(frame, strip_px=24)
        for side, std_val in flat.items():
            assert std_val > 8.0, f"solid border detected on {side} edge in full layout: std={std_val:.2f}"


def test_ff1_auto_bands_layout_still_renders_blurred_bands_as_before(tmp_path: Path):
    """FF1: automatic layout ('auto') must look as before, including blurred bands when chosen."""
    src = _make_crisp_source(tmp_path / "src_auto.mp4", duration=2.0)
    out = tmp_path / "out_bands.mp4"
    segs = [{"start": 0.0, "end": 2.0}]
    # Bands layout: full-width 16:9 crop placed in center with blurred background top/bottom
    trajs = _make_trajectory(duration=2.0, layout=layouts.BANDS, crop_w=float(SRC_W), crop_h=float(SRC_H))

    render_mod.render_unit(
        str(src), out, segs, trajs, None, None,
        lufs=-14.0, true_peak=-1.0, src_w=SRC_W, src_h=SRC_H,
        source_fps=float(FPS), require_full=False,
    )

    assert out.is_file()
    assert _probe_size(out) == (OUT_W, OUT_H)
    frames = _decode_rgb_frames(out, sample_fps=4)
    top_sharp = np.mean([_sharpness(f[:240, :, :]) for f in frames])
    mid_sharp = np.mean([_sharpness(f[700:1220, :, :]) for f in frames])
    bot_sharp = np.mean([_sharpness(f[1680:, :, :]) for f in frames])
    assert top_sharp < 0.55 * mid_sharp, f"auto bands top strip not blurred: top={top_sharp:.2f} mid={mid_sharp:.2f}"
    assert bot_sharp < 0.55 * mid_sharp, f"auto bands bottom strip not blurred: bot={bot_sharp:.2f} mid={mid_sharp:.2f}"


@pytest.mark.parametrize("bad_layout", [layouts.BANDS, layouts.TALL])
def test_ff1_require_full_rejects_bands_or_tall_cleanly(tmp_path: Path, bad_layout: str):
    src = _make_crisp_source(tmp_path / "src_bad.mp4", duration=1.5)
    out = tmp_path / f"out_{bad_layout}.mp4"
    segs = [{"start": 0.0, "end": 1.5}]
    trajs = _make_trajectory(
        duration=1.5,
        layout=bad_layout,
        crop_w=float(SRC_W) if bad_layout == layouts.BANDS else 900.0,
    )
    prob = render_mod.full_picture_problem(trajs, SRC_H)
    assert prob, f"full_picture_problem missed non-full layout={bad_layout!r}"

    with pytest.raises(Exception):
        render_mod.render_unit(
            str(src), out, segs, trajs, None, None,
            lufs=-14.0, true_peak=-1.0, src_w=SRC_W, src_h=SRC_H,
            source_fps=float(FPS), require_full=True,
        )
    assert not out.exists() or out.stat().st_size == 0


def test_ff1_wide_fallback_crop_rejected_and_clean_full_accepted():
    # Whole-frame fallback crop (crop_h > src_h triggers tiles.is_whole -> wide blurred letterbox fallback)
    whole_fallback = _make_trajectory(
        duration=1.5, layout=layouts.FULL, crop_w=float(SRC_W), crop_h=float(SRC_H) * 1.6
    )
    assert render_mod.full_picture_problem(whole_fallback, SRC_H), (
        "full_picture_problem failed to reject whole-frame fallback crop in full mode"
    )

    clean_full = _make_trajectory(
        duration=1.5, layout=layouts.FULL, crop_w=SRC_H * 9.0 / 16.0, crop_h=float(SRC_H),
        faces_xyxy=[[820.0, 320.0, 1080.0, 620.0]],
    )
    assert not render_mod.full_picture_problem(clean_full, SRC_H), (
        f"clean full trajectory falsely rejected: {render_mod.full_picture_problem(clean_full, SRC_H)}"
    )


@seed(SEED)
@_prop(35)
@given(
    layout=st.sampled_from([layouts.FULL, layouts.TALL, layouts.BANDS]),
    whole_pad=st.booleans(),
)
def test_ff1_property_full_picture_problem_matches_independent_model(layout: str, whole_pad: bool):
    """Independent FF1 model: only layout=='full' without whole-frame letterbox padding passes."""
    crop_h = float(SRC_H) * 1.5 if whole_pad else float(SRC_H)
    crop_w = float(SRC_W) if (whole_pad or layout == layouts.BANDS) else (SRC_H * 9.0 / 16.0)
    trajs = _make_trajectory(duration=1.0, layout=layout, crop_w=crop_w, crop_h=crop_h)
    problem = render_mod.full_picture_problem(trajs, SRC_H)

    expected_ok = (layout == layouts.FULL) and (not whole_pad)
    if expected_ok:
        assert not problem, f"clean full trajectory rejected: {problem}"
    else:
        assert problem, f"invalid full-mode trajectory (layout={layout}, whole_pad={whole_pad}) not rejected"



def _make_multi_speaker_source(out: Path, duration: float = 6.0) -> Path:
    """1280x720 textured 3-speaker studio source with high-detail zones across left, center, and right."""
    ff, _ = _ff()
    vf = (
        f"color=c=gray:s=320x180:r={FPS}:d={duration},"
        "geq="
        "r='128 + 60*sin(X/5 + T*2.0)*cos(Y/6) + 30*sin((X+Y)/3)':"
        "g='128 + 55*cos(X/6 - T*1.5)*sin(Y/5) + 30*cos((X-Y)/4)':"
        "b='128 + 60*sin(X/7 + Y/4 + T) + 25*sin((2*X-Y)/3)',"
        f"scale={SRC_W}:{SRC_H}:flags=neighbor,setsar=1,noise=alls=14:allf=t+u,format=yuv420p"
    )
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-f", "lavfi", "-i", vf,
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            "-c:a", "aac", "-shortest", str(out),
        ],
        check=True,
    )
    return out


def test_ff1_multi_speaker_multi_piece_camera_path_stays_full_bleed_every_piece(tmp_path: Path):
    """FF1 spread-out evidence: a clip with 3 speakers and 4 camera-path pieces must render
    sharp full-bleed pixels across EVERY piece under require_full=True, and reject if even
    one interior camera-path piece falls back to blurred bands.
    """
    src = _make_multi_speaker_source(tmp_path / "three_speakers.mp4", duration=6.0)
    cw = round(SRC_H * 9.0 / 16.0, 2)  # 405.0 inside 1280x720
    ch = float(SRC_H)
    segs = [
        {"start": 0.0, "end": 1.5},
        {"start": 1.5, "end": 3.0},
        {"start": 3.0, "end": 4.5},
        {"start": 4.5, "end": 6.0},
    ]
    # 4 camera-path pieces across 3 distinct speakers (left cx=40, right cx=830, center cx=438, pan 438->80)
    n_piece = int(round(1.5 * FPS))
    trajs_full = [
        {
            "clip_start": 0.0, "clip_end": 1.5, "fps": FPS,
            "frames": [[40.0 + i * 1.0, 0.0, cw, ch] for i in range(n_piece)],
            "cuts": [], "punches": [], "meta": {"layout": layouts.FULL, "speaker": 0},
        },
        {
            "clip_start": 1.5, "clip_end": 3.0, "fps": FPS,
            "frames": [[830.0 - i * 1.0, 0.0, cw, ch] for i in range(n_piece)],
            "cuts": [0], "punches": [], "meta": {"layout": layouts.FULL, "speaker": 1},
        },
        {
            "clip_start": 3.0, "clip_end": 4.5, "fps": FPS,
            "frames": [[438.0, 0.0, cw, ch] for _ in range(n_piece)],
            "cuts": [0], "punches": [], "meta": {"layout": layouts.FULL, "speaker": 2},
        },
        {
            "clip_start": 4.5, "clip_end": 6.0, "fps": FPS,
            "frames": [[round(438.0 - i * (358.0 / max(1, n_piece - 1)), 2), 0.0, cw, ch] for i in range(n_piece)],
            "cuts": [0], "punches": [], "meta": {"layout": layouts.FULL, "speaker": 0},
        },
    ]
    assert not render_mod.full_picture_problem(trajs_full, SRC_H)

    out_mp4 = tmp_path / "multi_piece_full.mp4"
    render_mod.render_unit(
        str(src), out_mp4, segs, trajs_full, None, None,
        lufs=-14.0, true_peak=-1.0, src_w=SRC_W, src_h=SRC_H, require_full=True,
    )
    assert out_mp4.exists()
    assert _probe_size(out_mp4) == (1080, 1920)

    frames = _decode_rgb_frames(out_mp4, sample_fps=2)
    assert len(frames) >= 8, f"expected frames across all 4 camera pieces, got {len(frames)}"
    for idx, rgb in enumerate(frames):
        top_s = _sharpness(rgb[:220, :, :])
        mid_s = _sharpness(rgb[760:1160, :, :])
        bot_s = _sharpness(rgb[-220:, :, :])
        assert top_s > 0.40 * mid_s and bot_s > 0.40 * mid_s, (
            f"FF1 breach on multi-piece frame {idx}: top/bottom blur band (top={top_s:.2f}, mid={mid_s:.2f}, bot={bot_s:.2f})"
        )
        flat = _edge_border_flatness(rgb)
        for side, sd in flat.items():
            assert sd > 8.0, f"FF1 breach on multi-piece frame {idx}: flat {side} border (std={sd:.2f})"

    # Poison ONLY ONE interior camera-path piece (piece 2, speaker 2) to layout="bands"
    trajs_one_bad = [dict(t, meta=dict(t["meta"])) for t in trajs_full]
    trajs_one_bad[2]["meta"]["layout"] = layouts.BANDS
    prob = render_mod.full_picture_problem(trajs_one_bad, SRC_H)
    assert prob.strip(), "FF1 breach: full_picture_problem missed an interior 'bands' piece in a 4-piece camera path"
    with pytest.raises(StageError):
        render_mod.render_unit(
            str(src), tmp_path / "multi_piece_bad.mp4",
            segs, trajs_one_bad, None, None,
            lufs=-14.0, true_peak=-1.0, src_w=SRC_W, src_h=SRC_H, require_full=True,
        )
