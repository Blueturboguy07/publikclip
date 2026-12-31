"""FF3 and HS15 tests: headline/captions stay in HS15 safe area off faces; clean rejection in 'full'.

Derived strictly from FF3, FF1, and HS15 in docs/INVARIANTS.md and public signatures.
Renders short real MP4 pieces with burned ASS captions/headlines and measures drawn pixels directly.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from publikclip_pipeline.autoclip_profile import accents, render as render_mod, screen_plan
from publikclip_pipeline.captions import ass as ass_mod
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.camera import layouts
from publikclip_pipeline.render import ffmpeg_bin

SEED = 20261227
FPS = 12
SRC_W, SRC_H = 1920, 1080
OUT_W, OUT_H = 1080, 1920

HS15_Y_MIN = int(round(0.13 * OUT_H))       # 250
HS15_Y_MAX = int(round(0.80 * OUT_H))       # 1536
HS15_BTN_Y_TOP = int(round(0.45 * OUT_H))   # 864
HS15_BTN_X_MAX = int(round(0.88 * OUT_W))   # 950


def _prop(n: int = 30):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


def _words(text: str, start: float = 0.2, step: float = 0.22) -> list[dict]:
    out = []
    t = start
    for tok in text.split():
        out.append({
            "text": tok,
            "word": tok,
            "start": round(t, 3),
            "end": round(t + 0.18, 3),
            "speaker": "A",
            "part": 0,
            "_seg": 0,
        })
        t += step
    return out


def _traj_with_face(
    duration: float,
    layout: str,
    face_out_xyxy: tuple[float, float, float, float] | None,
) -> list[dict]:
    cw = SRC_H * 9.0 / 16.0 if layout == layouts.FULL else float(SRC_W)
    cx = (SRC_W - cw) / 2.0
    n = max(2, int(round(duration * FPS)))
    frames = [[round(cx, 2), 0.0, round(cw, 2), float(SRC_H)]] * n
    faces = {}
    if face_out_xyxy is not None:
        ox1, oy1, ox2, oy2 = face_out_xyxy
        sx1 = int(round(cx + (ox1 / OUT_W) * cw))
        sx2 = int(round(cx + (ox2 / OUT_W) * cw))
        sy1 = int(round((oy1 / OUT_H) * SRC_H))
        sy2 = int(round((oy2 / OUT_H) * SRC_H))
        faces = {str(f): [[sx1, sy1, sx2, sy2]] for f in range(n)}
    return [{
        "clip_start": 0.0,
        "clip_end": duration,
        "fps": FPS,
        "frames": frames,
        "cuts": [],
        "punches": [],
        "meta": {"faces": faces, "layout": layout},
    }]


def _sample_unit(duration: float = 3.0) -> tuple[dict, list[dict], dict, list]:
    words = _words("Wait until you hear what he actually told the label boss last night.", start=0.2, step=0.20)
    hook = {
        "text": "He told the label boss NO",
        "start": 0.0,
        "end": 2.4,
        "archetype": "bold_claim",
        "style": "headline",
    }
    unit = {
        "index": 0,
        "duration": duration,
        "mode": "speech",
        "segments": [{"start": 0.0, "end": duration}],
        "caption_preset": "viral_gold",
        "hook_overlay": hook,
        "headline": hook["text"],
    }
    pieces = accents.pieces_of(unit["segments"], None)
    return unit, words, hook, pieces


def test_ff3_clean_full_screen_places_headline_and_captions_inside_hs15_and_off_face():
    duration = 3.0
    unit, words, hook, pieces = _sample_unit(duration)
    # Face sits in middle band y=620..980, leaving top (y=250..500) and lower (y=1150..1500) clear
    trajs = _traj_with_face(duration, layouts.FULL, (340.0, 620.0, 740.0, 980.0))
    opts = AutoclipOptions(picture_layout="full", info_card=False, graphics=False)

    scr = screen_plan.arrange(
        unit, words, trajs, pieces, opts,
        hook=hook, captions=True, layout=layouts.FULL, last_resort=False,
    )
    assert scr is not None, "clean full layout with clear top and bottom should succeed"
    prob = screen_plan.full_picture_text_problem(scr, "", True, duration)
    assert not prob, f"unexpected full_picture_text_problem on clean frame: {prob}"

    info = screen_plan.boxes(scr, credit=False, total=duration)
    assert not info["outside"], f"HS15 violations reported on clean full frame: {info}"
    for item in info["boxes"]:
        x1, y1, x2, y2 = item["box"]
        assert y1 >= HS15_Y_MIN - 2, f"element above HS15 top bound: {box}"
        assert y2 <= HS15_Y_MAX + 2, f"element below HS15 bottom bound: {box}"
        if y1 < HS15_Y_MAX and y2 > HS15_BTN_Y_TOP:
            assert x2 <= HS15_BTN_X_MAX + 2, f"element intrudes into app button zone: {box}"


def test_ff3_face_blocking_top_and_bottom_rejected_in_full_and_fallback_in_auto():
    duration = 3.0
    unit, words, hook, pieces = _sample_unit(duration)
    # Giant close-up face covering nearly the entire HS15 vertical range (y=220..1520)
    trajs_full = _traj_with_face(duration, layouts.FULL, (140.0, 220.0, 940.0, 1520.0))
    opts_full = AutoclipOptions(picture_layout="full", info_card=False, graphics=False)

    scr_none = screen_plan.arrange(
        unit, words, trajs_full, pieces, opts_full,
        hook=hook, captions=True, layout=layouts.FULL, last_resort=False,
    )
    scr_forced = screen_plan.arrange(
        unit, words, trajs_full, pieces, opts_full,
        hook=hook, captions=True, layout=layouts.FULL, last_resort=True,
    )
    assert scr_none is None or screen_plan.full_picture_text_problem(scr_none, "", True, duration), (
        "FF3 breach: giant face covering HS15 safe area was accepted in full layout!"
    )
    assert scr_forced is not None
    prob = screen_plan.full_picture_text_problem(scr_forced, "", True, duration)
    assert prob, "FF3 breach: full_picture_text_problem failed to reject text covering a giant face!"

    # Under auto, BANDS layout opens clean top/bottom bands and succeeds
    opts_auto = AutoclipOptions(picture_layout="auto", info_card=False, graphics=False)
    trajs_bands = _traj_with_face(duration, layouts.BANDS, (280.0, 680.0, 800.0, 1220.0))
    scr_bands = screen_plan.arrange(
        unit, words, trajs_bands, pieces, opts_auto,
        hook=hook, captions=True, layout=layouts.BANDS, last_resort=False,
    )
    assert scr_bands is not None, "auto bands layout should still place headline and captions cleanly"


def test_ff3_rendered_full_clip_drawn_pixels_stay_inside_hs15_and_off_face(tmp_path: Path):
    """Render a real MP4 with ASS headline + captions on a flat dark-blue source and measure drawn pixels."""
    ff = ffmpeg_bin.ffmpeg()

    duration = 2.6
    unit, words, hook, pieces = _sample_unit(duration)
    face_box = (340.0, 640.0, 740.0, 1000.0)
    trajs = _traj_with_face(duration, layouts.FULL, face_box)
    opts = AutoclipOptions(picture_layout="full", info_card=False, graphics=False)

    scr = screen_plan.arrange(
        unit, words, trajs, pieces, opts,
        hook=hook, captions=True, layout=layouts.FULL, last_resort=False,
    )
    assert scr is not None
    assert not screen_plan.full_picture_text_problem(scr, "", True, duration)

    ass_text = render_mod.build_unit_ass(
        unit, [words], [[]], "viral_gold", False, "", screen=scr
    )
    ass_path = tmp_path / "unit.ass"
    ass_path.write_text(ass_text, encoding="utf-8")

    src = tmp_path / "flat_src.mp4"
    res = subprocess.run([
        ff, "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=#102030:s={SRC_W}x{SRC_H}:r={FPS}:d={duration:.2f}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={duration:.2f}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        str(src),
    ], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr

    out = tmp_path / "rendered_captions.mp4"
    render_mod.render_unit(
        str(src), out, [{"start": 0.0, "end": duration}], trajs, ass_path, ass_mod.FONTS_DIR,
        lufs=-14.0, true_peak=-1.0, src_w=SRC_W, src_h=SRC_H,
        source_fps=float(FPS), require_full=True,
    )
    assert out.is_file()

    dec = subprocess.run([
        ff, "-v", "error", "-i", str(out),
        "-vf", "fps=4", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ], capture_output=True, check=True)
    frame_bytes = OUT_W * OUT_H * 3
    n = len(dec.stdout) // frame_bytes
    assert n >= 2

    bg = np.array([16, 32, 48], dtype=np.int16)
    drawn_total = 0
    for i in range(n):
        rgb = np.frombuffer(dec.stdout[i * frame_bytes:(i + 1) * frame_bytes], dtype=np.uint8).reshape((OUT_H, OUT_W, 3))
        diff = np.abs(rgb.astype(np.int16) - bg).max(axis=2) > 35
        ys, xs = np.nonzero(diff)
        if len(ys) == 0:
            continue
        drawn_total += len(ys)
        assert int(ys.min()) >= HS15_Y_MIN - 12, f"drawn pixel above HS15 top at y={int(ys.min())}"
        assert int(ys.max()) <= HS15_Y_MAX + 12, f"drawn pixel below HS15 bottom at y={int(ys.max())}"
        btn_mask = (ys > HS15_BTN_Y_TOP) & (ys < HS15_Y_MAX)
        if btn_mask.any():
            assert int(xs[btn_mask].max()) <= HS15_BTN_X_MAX + 12, (
                f"drawn pixel intruded into app button zone at x={int(xs[btn_mask].max())}"
            )
        fx1, fy1, fx2, fy2 = (int(v) for v in face_box)
        face_hits = int(diff[fy1 + 10:fy2 - 10, fx1 + 10:fx2 - 10].sum())
        assert face_hits == 0, f"drawn text pixels overlapped face interior ({face_hits} px)"

    assert drawn_total > 500, "expected visible burned headline/caption pixels in rendered MP4"


@seed(SEED)
@_prop(25)
@given(
    face_y1=st.integers(min_value=180, max_value=900),
    face_h=st.integers(min_value=240, max_value=1300),
)
def test_ff3_property_full_never_accepts_hs15_violation(face_y1: int, face_h: int):
    duration = 2.5
    unit, words, hook, pieces = _sample_unit(duration)
    face_y2 = min(1750, face_y1 + face_h)
    trajs = _traj_with_face(duration, layouts.FULL, (180.0, float(face_y1), 900.0, float(face_y2)))
    opts = AutoclipOptions(picture_layout="full", info_card=False, graphics=False)

    scr = screen_plan.arrange(
        unit, words, trajs, pieces, opts,
        hook=hook, captions=True, layout=layouts.FULL, last_resort=False,
    )
    if scr is not None:
        prob = screen_plan.full_picture_text_problem(scr, "", True, duration)
        if not prob:
            info = screen_plan.boxes(scr, credit=False, total=duration)
            assert not info["outside"], f"accepted full screen with HS15 violations: {info}"
