"""HS20: no mostly-black crop hold when the shot is not dark (docs/INVARIANTS.md).

Derived directly from HS20, HS4, HS8, HS10, and HS19 in docs/INVARIANTS.md.
No network, no AI call, no real video; only synthetic faces, holds, marks, and brightness maps.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from publikclip_pipeline.camera import asd as asd_mod
from publikclip_pipeline.camera import director, still
from publikclip_pipeline.camera.stage import CameraStage, _sample_gray_frames
from publikclip_pipeline.config import CameraSettings, Settings

FPS = 25
SRC_W, SRC_H = 1920, 1080
CROP_W = SRC_H * 9.0 / 16.0  # 607.5 for 1920x1080
CROP_H = float(SRC_H)
GRAY_H, GRAY_W = 90, 160
SEED = 20261226


def _prop(n: int = 35):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


# ---------------------------------------------------------------------------
# Independent HS20 / HS10 / HS19 / HS4 calculators (never using still.py helpers)
# ---------------------------------------------------------------------------

def _indep_black_share(gray: np.ndarray, x: float, y: float, w: float, h: float, src_w: int, src_h: int) -> float:
    """Fraction of pixels strictly darker than luma 20 inside the crop box."""
    gh, gw = gray.shape[:2]
    ix0 = max(0, min(gw - 1, int(round(x * gw / src_w))))
    ix1 = max(ix0 + 1, min(gw, int(round((x + w) * gw / src_w))))
    iy0 = max(0, min(gh - 1, int(round(y * gh / src_h))))
    iy1 = max(iy0 + 1, min(gh, int(round((y + h) * gh / src_h))))
    patch = gray[iy0:iy1, ix0:ix1]
    return float((patch < 20).mean())


def _indep_mean_black_share(
    samples: dict[int, np.ndarray], f0: int, f1: int, box: tuple[float, float, float, float],
    src_w: int, src_h: int,
) -> float:
    grays = [g for f, g in samples.items() if f0 <= f < f1]
    assert grays, "no gray samples in range"
    return float(np.mean([_indep_black_share(g, *box, src_w, src_h) for g in grays]))


def _indep_mark_cut(box: tuple[float, float, float, float], marks: list[list[float]]) -> bool:
    """HS19: a mark is cut when it overlaps the crop but is neither wholly inside nor wholly outside."""
    bx, by, bw, bh = box
    bx2, by2 = bx + bw, by + bh
    for mx0, my0, mx1, my1 in marks:
        overlaps = mx0 < bx2 and mx1 > bx and my0 < by2 and my1 > by
        inside = mx0 >= bx - 1e-6 and mx1 <= bx2 + 1e-6 and my0 >= by - 1e-6 and my1 <= by2 + 1e-6
        if overlaps and not inside:
            return True
    return False


def _indep_face_cut(box: tuple[float, float, float, float], face: tuple[float, float, float, float], src_w: int) -> bool:
    """HS10: face overlaps the crop and its left or right edge crosses a non-source-border crop edge."""
    bx, by, bw, bh = box
    bx2, by2 = bx + bw, by + bh
    fx0, fy0, fx1, fy1 = face
    if fx1 <= bx or fx0 >= bx2 or fy1 <= by or fy0 >= by2:
        return False
    cut_left = fx0 < bx and bx > 0.5
    cut_right = fx1 > bx2 and bx2 < src_w - 0.5
    return cut_left or cut_right


def _indep_face_inside(box: tuple[float, float, float, float], face: tuple[float, float, float, float]) -> bool:
    bx, by, bw, bh = box
    fx0, fy0, fx1, fy1 = face
    return fx0 >= bx - 1.0 and fx1 <= bx + bw + 1.0 and fy0 >= by - 1.0 and fy1 <= by + bh + 1.0


# ---------------------------------------------------------------------------
# Synthetic builders
# ---------------------------------------------------------------------------

def _make_band_gray(
    dark_frac_at_left: float = 0.0,
    dark_luma: int = 10,
    bright_luma: int = 180,
    w: int = GRAY_W,
    h: int = GRAY_H,
) -> np.ndarray:
    """Grayscale image with a dark vertical band on the left and bright on the right."""
    img = np.full((h, w), bright_luma, dtype=np.uint8)
    cut = int(round(dark_frac_at_left * w))
    if cut > 0:
        img[:, :cut] = dark_luma
    return img


def _make_patch_gray(
    x_box_px: tuple[float, float],
    black_share: float,
    *,
    elsewhere_black_share: float = 0.0,
    dark_luma: int = 10,
    bright_luma: int = 180,
    src_w: int = SRC_W,
) -> np.ndarray:
    """Create a 100x200 grayscale image where `x_box_px` has an exact `black_share`
    and outside columns have `elsewhere_black_share`. Uses exact integer row counts (H=100)."""
    h, w = 100, 320
    img = np.full((h, w), bright_luma, dtype=np.uint8)
    else_rows = int(round(elsewhere_black_share * h))
    if else_rows > 0:
        img[:else_rows, :] = dark_luma
    ix0 = max(0, min(w - 1, int(round(x_box_px[0] * w / src_w))))
    ix1 = max(ix0 + 1, min(w, int(round(x_box_px[1] * w / src_w))))
    img[:, ix0:ix1] = bright_luma
    dark_rows = int(round(black_share * h))
    if dark_rows > 0:
        img[:dark_rows, ix0:ix1] = dark_luma
    return img


def _make_person(n: int, x_center: float, face_w: float = 140.0, face_h: float = 200.0, y_center: float = 420.0) -> still.Person:
    cx = np.full(n, x_center, dtype=float)
    cy = np.full(n, y_center, dtype=float)
    x1 = cx - face_w / 2.0
    x2 = cx + face_w / 2.0
    y1 = cy - face_h / 2.0
    y2 = cy + face_h / 2.0
    score = np.full(n, 2.0, dtype=float)
    return still.Person(tracks=[0], cx=cx, cy=cy, x1=x1, x2=x2, y1=y1, y2=y2, score=score)


def _make_track(
    start: int,
    length: int,
    cx_norm: float,
    *,
    cy_norm: float = 0.42,
    w_norm: float = 0.08,
    score: float = 2.5,
) -> asd_mod.ScoredTrack:
    return asd_mod.ScoredTrack(
        start=start,
        centres=[cx_norm] * length,
        centres_y=[cy_norm] * length,
        areas=[w_norm * 0.18] * length,
        scores=[score] * length,
        x1s=[max(0.0, cx_norm - w_norm / 2.0)] * length,
        x2s=[min(1.0, cx_norm + w_norm / 2.0)] * length,
    )


def _faces_from_tracks(
    tracks: list[asd_mod.ScoredTrack],
    n: int,
    src_w: int = SRC_W,
    src_h: int = SRC_H,
) -> dict[int, list[list[int]]]:
    out: dict[int, list[list[int]]] = {}
    for t in tracks:
        for k in range(len(t.centres)):
            f = t.start + k
            if not 0 <= f < n:
                continue
            x1 = int(round(t.x1s[k] * src_w))
            x2 = int(round(t.x2s[k] * src_w))
            cy = t.centres_y[k] * src_h
            fh = 0.18 * src_h
            y1 = int(round(cy - fh / 2.0))
            y2 = int(round(cy + fh / 2.0))
            out.setdefault(f, []).append([x1, y1, x2, y2])
    return out


def _cam_settings(punch_in: bool = False, speaker_change: str = "cut") -> Settings:
    return Settings(camera=CameraSettings(speaker_change=speaker_change, punch_in=punch_in))


# ---------------------------------------------------------------------------
# 1. Exact boundary tables on avoid_black_holds (unit precision)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "dur_s, should_replace",
    [
        (0.49, False),
        (0.50, True),
        (0.52, True),
    ],
)
def test_hs20_duration_boundary_direct(dur_s: float, should_replace: bool):
    """Rule: holds lasting 0.5 s or longer on the finished clip are replaced; under 0.5 s stay."""
    # Construct exact tout spanning dur_s across 10 frames (dt = dur_s / 10).
    n = 10
    dt = dur_s / n
    tout = np.arange(n, dtype=float) * dt
    kept = np.ones(n, dtype=bool)
    gray = _make_patch_gray((0.0, CROP_W), black_share=0.80, elsewhere_black_share=0.0)
    holds = [still.Hold(start=0, end=n, crop=(0.0, 0.0), person=None, why="start")]

    out = still.avoid_black_holds(holds, {5: gray}, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    moved = abs(out[0].crop[0] - 0.0) > 1.0
    assert moved is should_replace, f"dur_s={dur_s}: expected replaced={should_replace}, got crop={out[0].crop}"


@pytest.mark.parametrize(
    "cur_share, cand_share, should_replace",
    [
        # Current black share boundary (60 %)
        (0.59, 0.00, False),
        (0.60, 0.00, True),
        (0.61, 0.00, True),
        # Target black share boundary (strictly under 50 %)
        (0.85, 0.50, False),
        (0.85, 0.49, True),
        # Drop boundary (at least 25 percentage points lower)
        (0.65, 0.41, False),  # drop = 24 pp < 25 pp, even though 41 % < 50 %
        (0.65, 0.40, True),   # drop = 25 pp >= 25 pp and 40 % < 50 %
        (0.70, 0.46, False),  # drop = 24 pp < 25 pp
        (0.70, 0.45, True),   # drop = 25 pp >= 25 pp and 45 % < 50 %
    ],
)
def test_hs20_black_share_and_drop_boundaries(cur_share: float, cand_share: float, should_replace: bool):
    """Rule: current >= 60 % black, replacement < 50 % black AND at least 25 percentage points lower."""
    n = 25  # 1.0 s at 25 fps
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    gray = _make_patch_gray((0.0, CROP_W), black_share=cur_share, elsewhere_black_share=cand_share)
    holds = [still.Hold(start=0, end=n, crop=(0.0, 0.0), person=None, why="start")]

    out = still.avoid_black_holds(holds, {12: gray}, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    moved = abs(out[0].crop[0] - 0.0) > 1.0
    assert moved is should_replace, (
        f"cur={cur_share:.2f}, cand={cand_share:.2f}: expected replaced={should_replace}, got crop={out[0].crop}"
    )
    if should_replace:
        new_share = _indep_black_share(gray, out[0].crop[0], out[0].crop[1], CROP_W, CROP_H, SRC_W, SRC_H)
        assert new_share < 0.50
        assert cur_share - new_share >= 0.25 - 1e-6


@pytest.mark.parametrize(
    "luma, should_replace",
    [
        (19, True),   # strictly darker than 20 -> counts as black
        (20, False),  # brightness 20 -> NOT darker than 20
        (21, False),
    ],
)
def test_hs20_brightness_threshold_20(luma: int, should_replace: bool):
    """Rule: darker than brightness 20 of 255 (19 is black, 20 is not)."""
    n = 25
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    gray = _make_patch_gray((0.0, CROP_W), black_share=0.90, elsewhere_black_share=0.0, dark_luma=luma)
    holds = [still.Hold(start=0, end=n, crop=(0.0, 0.0), person=None, why="start")]

    out = still.avoid_black_holds(holds, {12: gray}, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    moved = abs(out[0].crop[0] - 0.0) > 1.0
    assert moved is should_replace, f"luma={luma}: expected replaced={should_replace}, got crop={out[0].crop}"


def test_hs20_non_picture_bounded_holds_untouched():
    """Rule: only a hold bounded by picture cuts (or clip ends) is replaced (HS4)."""
    n = 75
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    gray = _make_patch_gray((0.0, CROP_W), black_share=0.95, elsewhere_black_share=0.0)
    samples = {10: gray, 35: gray, 60: gray}

    # Hold 0 ends on a speaker cut; Hold 1 starts on a speaker cut and ends on a leave cut; Hold 2 starts on a leave cut.
    holds = [
        still.Hold(start=0, end=25, crop=(0.0, 0.0), person=None, why="start"),
        still.Hold(start=25, end=50, crop=(0.0, 0.0), person=None, why="speaker"),
        still.Hold(start=50, end=75, crop=(0.0, 0.0), person=None, why="leave"),
    ]
    out = still.avoid_black_holds(holds, samples, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    for idx, h in enumerate(out):
        assert h.crop == (0.0, 0.0), f"Hold {idx} (not bounded by picture cuts) must stay untouched, got {h.crop}"


def test_hs20_prefers_crop_still_holding_framed_face():
    """Rule: prefers a crop that still holds the framed face when one meets the brightness limit."""
    n = 30
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    # Framed face stands at x=[510, 610] (center 560).
    # Current crop x=[0, 607.5] is 75 % dark because x in [0, 480] is pitch black!
    # Shifting crop to x=[480, 1087.5] holds the face completely AND has 0..25 % black (bright!),
    # while x=[1200, 1807.5] is 0 % black but drops the face.
    # Make x in [0, 460] dark (luma 5), x in [460, 1150] 30 % dark (still < 50 % and drop >= 25 pp),
    # and x in [1150, 1920] 0 % dark (brightest, but drops the face).
    h, w = 100, 320
    gray = np.full((h, w), 180, dtype=np.uint8)
    c1 = int(round(460 * w / SRC_W))
    c2 = int(round(1150 * w / SRC_W))
    gray[:, :c1] = 5          # 100 % dark on far left -> crop [0, 607.5] is ~76 % dark
    gray[:30, c1:c2] = 5      # 30 % dark around the face (< 50 %, drop ~46 pp >= 25 pp)
    # c2..w is 0 % dark (no face there)

    person = _make_person(n, x_center=560.0, face_w=100.0)
    faces = {f: [[510, 320, 610, 520]] for f in range(n)}
    holds = [still.Hold(start=0, end=n, crop=(0.0, 0.0), person=person, why="start")]

    out = still.avoid_black_holds(holds, {15: gray}, faces, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    new_box = (out[0].crop[0], out[0].crop[1], CROP_W, CROP_H)
    assert _indep_face_inside(new_box, (510.0, 320.0, 610.0, 520.0)), (
        f"Expected replacement to still hold framed face [510, 610], got crop x=[{new_box[0]:.1f}, {new_box[0] + CROP_W:.1f}]"
    )
    assert _indep_black_share(gray, *new_box, SRC_W, SRC_H) < 0.50


def test_hs20_drops_framed_face_when_no_face_holding_crop_is_bright_enough():
    """When no crop holding the framed face meets the brightness limit, pick a bright crop elsewhere."""
    n = 30
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    # Entire left 1200 px is pitch black; framed face is at x=300 (deep in black).
    # Right side [1200, 1920] is bright (width 720 > 607.5).
    gray = _make_band_gray(dark_frac_at_left=1200.0 / SRC_W, dark_luma=5, bright_luma=200)
    person = _make_person(n, x_center=300.0, face_w=100.0)
    faces = {f: [[250, 320, 350, 520]] for f in range(n)}
    holds = [still.Hold(start=0, end=n, crop=(0.0, 0.0), person=person, why="start")]

    out = still.avoid_black_holds(holds, {15: gray}, faces, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    new_box = (out[0].crop[0], out[0].crop[1], CROP_W, CROP_H)
    assert new_box[0] > 900.0
    assert _indep_black_share(gray, *new_box, SRC_W, SRC_H) < 0.50
    assert not _indep_face_cut(new_box, (250.0, 320.0, 350.0, 520.0), SRC_W)


def test_hs20_source_no_wider_than_crop_stays():
    """Rule: when the source is no wider than the crop (e.g. 1080x1920 vertical), the hold stays."""
    n = 25
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    gray = np.full((160, 90), 5, dtype=np.uint8)
    holds = [still.Hold(start=0, end=n, crop=(0.0, 0.0), person=None, why="start")]

    out = still.avoid_black_holds(holds, {12: gray}, None, (), tout, kept, 1080.0, 1920.0, 1080, 1920)
    assert out[0].crop == (0.0, 0.0)


def test_hs20_whole_width_hold_stays():
    """A whole-width hold has no horizontal room to slide and stays untouched."""
    n = 25
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    gray = _make_patch_gray((0.0, CROP_W), black_share=0.95, elsewhere_black_share=0.0)
    holds = [still.Hold(start=0, end=n, crop=(0.0, 0.0), person=None, why="start", whole=True)]

    out = still.avoid_black_holds(holds, {12: gray}, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    assert out[0].crop == (0.0, 0.0) and out[0].whole is True


def test_hs20_heavy_pause_removal_still_measures_finished_duration_accurately():
    """Finished duration must reflect kept frames even when >50% of source frames are removed by keep_ranges."""
    # Source clip is 10.0 s (250 frames), keep_ranges keeps only 2.0 s total:
    # Shot 1: [0.0, 0.52) kept (13 frames = 0.52 s >= 0.50 s)
    # Removed pause: [0.52, 8.52) (200 frames removed -> >50% of clip!)
    # Shot 2: [8.52, 10.0) kept (37 frames = 1.48 s)
    n = 250
    analysis = asd_mod.AsdAnalysis(tracks=[], frame_count=n, scene_cuts=[13], fps=FPS, faces={})
    # Shot 1 default crop (no faces) is centered at (1920 - 607.5)/2 = 656.25.
    # Make center [656, 1264] pitch black (95 %) and left/right bright (0 %).
    center_x = (SRC_W - CROP_W) / 2.0
    gray = _make_patch_gray((center_x, center_x + CROP_W), black_share=0.95, elsewhere_black_share=0.0)
    dark_samples = {6: gray, 225: np.full((90, 160), 180, dtype=np.uint8)}

    traj = director.build_trajectory(
        analysis, [], [], np.zeros(10), 1.0, 0.0, 10.0, SRC_W, SRC_H, _cam_settings(),
        keep_ranges=[[0.0, 0.52], [8.52, 10.0]],
        dark_samples=dark_samples,
    )
    # Shot 1 lasts 13 kept frames = 0.52 s >= 0.50 s on the finished clip -> MUST be replaced!
    x0 = traj.frames[6][0]
    share = _indep_black_share(gray, x0, traj.frames[6][1], CROP_W, CROP_H, SRC_W, SRC_H)
    assert share < 0.50, (
        f"Shot 1 has 13 kept frames (0.52 s >= 0.50 s on finished clip) despite heavy pause removal, "
        f"expected bright replacement (<0.50 black), got x={x0:.1f} with black share={share:.2f}"
    )


# ---------------------------------------------------------------------------
# 2. High-level tests through director.build_trajectory
# ---------------------------------------------------------------------------

def test_hs20_build_trajectory_replaces_black_shot_and_wires_avoid_black():
    """Highest-level trajectory test: dark shot (>=0.5 s) is moved to bright region; catches unwired director."""
    n = 100  # 4.0 s: shot 1 [0..50) has face at x=0.20 (crop ~80.25), shot 2 [50..100) has no face
    t0 = _make_track(0, 50, cx_norm=0.20)
    analysis = asd_mod.AsdAnalysis(
        tracks=[t0], frame_count=n, scene_cuts=[50], fps=FPS,
        faces=_faces_from_tracks([t0], n),
    )
    # Shot 2 without dark_samples inherits shot 1's crop near x=80.25 ([80.25, 687.75]).
    # Make left half [0, 900] pitch black (100 % dark) and right half [900, 1920] bright (0 % dark).
    gray_shot2 = _make_band_gray(dark_frac_at_left=900.0 / SRC_W, dark_luma=5, bright_luma=200)
    gray_shot1 = np.full((100, 320), 180, dtype=np.uint8)
    samples = {25: gray_shot1, 75: gray_shot2}

    traj_plain = director.build_trajectory(
        analysis, [{"start": 0.0, "end": 4.0, "speaker": "A"}], [], np.zeros(10), 1.0,
        0.0, 4.0, SRC_W, SRC_H, _cam_settings(), dark_samples=None,
    )
    traj_avoid = director.build_trajectory(
        analysis, [{"start": 0.0, "end": 4.0, "speaker": "A"}], [], np.zeros(10), 1.0,
        0.0, 4.0, SRC_W, SRC_H, _cam_settings(), dark_samples=samples,
    )
    # Without dark_samples, shot 2 sits in the dark left region; with dark_samples, shot 2 moves right to bright region.
    plain_box = tuple(traj_plain.frames[75])
    avoid_box = tuple(traj_avoid.frames[75])
    assert _indep_black_share(gray_shot2, *plain_box, SRC_W, SRC_H) >= 0.60
    assert _indep_black_share(gray_shot2, *avoid_box, SRC_W, SRC_H) < 0.50
    # HS4: still camera holds one constant crop over the whole shot [50..100).
    for f in range(50, 100):
        assert traj_avoid.frames[f] == traj_avoid.frames[50]


def test_hs20_build_trajectory_keep_ranges_finished_vs_source_time():
    """Removed pauses reduce finished duration below 0.5 s -> hold stays; above 0.5 s -> hold replaced."""
    n = 150  # 6.0 s clip, two shots: [0..75) (3.0 s) and [75..150) (3.0 s)
    # Put a face in shot 1 at x=0.50 (960 px) -> default crop ~656, and a face in shot 2 at x=0.85 -> crop ~1312
    # (shot 2's crop excludes shot 1's face, so HS21 cannot overwrite shot 1 with shot 2).
    t0 = _make_track(0, 75, cx_norm=0.50)
    t1 = _make_track(75, 75, cx_norm=0.85)
    analysis = asd_mod.AsdAnalysis(
        tracks=[t0, t1], frame_count=n, scene_cuts=[75], fps=FPS,
        faces=_faces_from_tracks([t0, t1], n),
    )
    center_x = (SRC_W - CROP_W) / 2.0
    # Make [550, 1280] pitch black (covers default crop [656, 1264]), while [0, 550] and [1280, 1920] are bright.
    gray_dark = _make_patch_gray((550.0, 1280.0), black_share=0.95, elsewhere_black_share=0.0)
    gray_bright = np.full((100, 320), 180, dtype=np.uint8)
    samples = {5: gray_dark, 10: gray_dark, 35: gray_dark, 110: gray_bright}

    # Shot 1 has source duration 3.0 s, but keep_ranges keeps only [0.0, 0.44] = 11 frames (0.44 s < 0.5 s)
    # plus all of shot 2 [3.0, 6.0] (3.0 s) so median dt is 1/25.
    traj_short = director.build_trajectory(
        analysis, [], [], np.zeros(10), 1.0, 0.0, 6.0, SRC_W, SRC_H, _cam_settings(),
        keep_ranges=[[0.0, 0.44], [3.0, 6.0]],
        dark_samples=samples,
    )
    assert abs(traj_short.frames[5][0] - center_x) < 2.0, "Finished hold 0.44 s < 0.5 s must stay"

    # Now keep [0.0, 0.56] = 14 frames (0.56 s >= 0.5 s) of shot 1 -> must replace with a bright region.
    traj_long = director.build_trajectory(
        analysis, [], [], np.zeros(10), 1.0, 0.0, 6.0, SRC_W, SRC_H, _cam_settings(),
        keep_ranges=[[0.0, 0.56], [3.0, 6.0]],
        dark_samples=samples,
    )
    assert _indep_black_share(gray_dark, *traj_long.frames[5], SRC_W, SRC_H) < 0.50


def test_hs20_build_trajectory_respects_faces_and_marks():
    """Replacement must cut neither a detected face (HS10) nor a burned-in mark (HS19)."""
    n = 50  # 2.0 s single shot, no tracked speaker -> default crop in center
    center_x = (SRC_W - CROP_W) / 2.0
    gray = _make_patch_gray((center_x, center_x + CROP_W), black_share=0.95, elsewhere_black_share=0.0)
    marks = [[580.0, 40.0, 680.0, 120.0]]
    faces = {f: [[1450, 320, 1590, 520]] for f in range(n)}
    analysis = asd_mod.AsdAnalysis(tracks=[], frame_count=n, scene_cuts=[], fps=FPS, faces=faces)

    traj = director.build_trajectory(
        analysis, [], [], np.zeros(10), 1.0, 0.0, 2.0, SRC_W, SRC_H, _cam_settings(),
        marks=marks, dark_samples={25: gray},
    )
    box = tuple(traj.frames[25])
    assert _indep_black_share(gray, *box, SRC_W, SRC_H) < 0.50
    assert not _indep_mark_cut(box, marks), f"Replacement {box} cut burned-in mark {marks}"
    assert not _indep_face_cut(box, (1450.0, 320.0, 1590.0, 520.0), SRC_W), f"Replacement {box} cut face"


def test_hs20_build_trajectory_stays_when_all_bright_regions_cut_face_or_mark():
    """If every bright candidate cuts a face or mark, the original dark hold must stay."""
    n = 50
    center_x = (SRC_W - CROP_W) / 2.0
    gray = _make_patch_gray((center_x, center_x + CROP_W), black_share=0.95, elsewhere_black_share=0.0)
    # Place marks wider than CROP_W (607.5) on both bright sides (leaving center [656, 1264] completely clear)
    # so NO bright crop can avoid cutting a mark!
    marks = [
        [0.0, 40.0, 650.0, 120.0],
        [1270.0, 40.0, 1920.0, 120.0],
    ]
    analysis = asd_mod.AsdAnalysis(tracks=[], frame_count=n, scene_cuts=[], fps=FPS, faces={})

    traj = director.build_trajectory(
        analysis, [], [], np.zeros(10), 1.0, 0.0, 2.0, SRC_W, SRC_H, _cam_settings(),
        marks=marks, dark_samples={25: gray},
    )
    box = tuple(traj.frames[25])
    assert not _indep_mark_cut(box, marks), f"Crop {box} must never cut a mark"
    assert abs(box[0] - center_x) < 2.0


def test_hs20_whole_shot_dark_stays_unchanged():
    """Rule: when the whole shot is dark, the hold stays."""
    n = 50
    t0 = _make_track(0, n, cx_norm=0.25)
    analysis = asd_mod.AsdAnalysis(
        tracks=[t0], frame_count=n, scene_cuts=[], fps=FPS, faces=_faces_from_tracks([t0], n),
    )
    all_dark = np.full((90, 160), 5, dtype=np.uint8)
    traj_plain = director.build_trajectory(
        analysis, [{"start": 0.0, "end": 2.0, "speaker": "A"}], [], np.zeros(10), 1.0,
        0.0, 2.0, SRC_W, SRC_H, _cam_settings(), dark_samples=None,
    )
    traj_dark = director.build_trajectory(
        analysis, [{"start": 0.0, "end": 2.0, "speaker": "A"}], [], np.zeros(10), 1.0,
        0.0, 2.0, SRC_W, SRC_H, _cam_settings(), dark_samples={12: all_dark, 25: all_dark, 38: all_dark},
    )
    assert traj_dark.frames == traj_plain.frames


def test_hs20_follow_and_pan_cameras_unchanged():
    """Rule: clips that follow the action (follow=True or speaker_change='pan') are completely unchanged."""
    n = 50
    t0 = _make_track(0, n, cx_norm=0.50)
    analysis = asd_mod.AsdAnalysis(
        tracks=[t0], frame_count=n, scene_cuts=[], fps=FPS, faces=_faces_from_tracks([t0], n),
    )
    center_x = (SRC_W - CROP_W) / 2.0
    gray = _make_patch_gray((center_x, center_x + CROP_W), black_share=0.95, elsewhere_black_share=0.0)

    for follow, mode in [(True, "cut"), (False, "pan")]:
        t1 = director.build_trajectory(
            analysis, [], [], np.zeros(10), 1.0, 0.0, 2.0, SRC_W, SRC_H, _cam_settings(speaker_change=mode),
            follow=follow, dark_samples=None,
        )
        t2 = director.build_trajectory(
            analysis, [], [], np.zeros(10), 1.0, 0.0, 2.0, SRC_W, SRC_H, _cam_settings(speaker_change=mode),
            follow=follow, dark_samples={25: gray},
        )
        assert t2.frames == t1.frames, f"follow={follow}, mode={mode} must ignore dark_samples"


def test_hs20_determinism():
    """HS8: same inputs give the exact same plan twice."""
    n = 75
    t0 = _make_track(0, 75, cx_norm=0.22)
    analysis = asd_mod.AsdAnalysis(
        tracks=[t0], frame_count=n, scene_cuts=[35], fps=FPS, faces=_faces_from_tracks([t0], n),
    )
    gray = _make_band_gray(dark_frac_at_left=0.55, dark_luma=5, bright_luma=200)
    samples = {15: gray, 55: gray}

    a = director.build_trajectory(
        analysis, [{"start": 0.0, "end": 3.0, "speaker": "A"}], [], np.zeros(10), 1.0,
        0.0, 3.0, SRC_W, SRC_H, _cam_settings(), dark_samples=samples,
    )
    b = director.build_trajectory(
        analysis, [{"start": 0.0, "end": 3.0, "speaker": "A"}], [], np.zeros(10), 1.0,
        0.0, 3.0, SRC_W, SRC_H, _cam_settings(), dark_samples=samples,
    )
    assert a.frames == b.frames
    assert a.cuts == b.cuts


# ---------------------------------------------------------------------------
# 3. Wiring tests for camera/stage.py (_sample_gray_frames + CameraStage.run)
# ---------------------------------------------------------------------------

def test_hs20_sample_gray_frames_skips_short_shots_and_samples_long_shots(monkeypatch):
    """_sample_gray_frames samples shots >= 0.5 s and skips shots < 0.5 s (no real video)."""
    import cv2

    class _FakeCap:
        def __init__(self, _media):
            self.pos = 0

        def isOpened(self):
            return True

        def get(self, prop):
            if prop == cv2.CAP_PROP_FPS:
                return 25.0
            return 0.0

        def set(self, prop, val):
            if prop == cv2.CAP_PROP_POS_FRAMES:
                self.pos = int(val)
            return True

        def grab(self):
            self.pos += 1
            return True

        def read(self):
            frame = np.full((180, 320, 3), 120, dtype=np.uint8)
            return True, frame

        def release(self):
            pass

    monkeypatch.setattr(cv2, "VideoCapture", _FakeCap)
    # Shot 1: 11 frames (0.44 s < 0.5 s) -> skipped
    # Shot 2: 20 frames (0.80 s >= 0.5 s, < 2 s) -> 1 midpoint sample
    # Shot 3: 60 frames (2.40 s >= 2 s) -> 3 samples (1/4, 1/2, 3/4)
    shots = [(0, 11), (11, 31), (31, 91)]
    out = _sample_gray_frames("fake.mp4", 0.0, 91 / 25.0, shots, 25, 91)
    assert all(f >= 11 for f in out), f"Short shot < 0.5 s should not be sampled: {sorted(out)}"
    assert any(11 <= f < 31 for f in out)
    assert sum(1 for f in out if 31 <= f < 91) == 3
    for g in out.values():
        assert g.shape == (90, 160)


def test_hs20_camera_stage_wires_dark_samples_to_director(tmp_path: Path, monkeypatch):
    """If stage.py stops passing dark_samples to build_trajectory, this test fails visibly."""
    from publikclip_pipeline.camera import detect as detect_mod, stage as stage_mod

    n = 50
    center_x = (SRC_W - CROP_W) / 2.0
    gray = _make_patch_gray((center_x, center_x + CROP_W), black_share=0.95, elsewhere_black_share=0.0)
    analysis = asd_mod.AsdAnalysis(tracks=[], frame_count=n, scene_cuts=[], fps=FPS, faces={})

    monkeypatch.setattr(stage_mod.registry, "ensure", lambda *a, **k: Path("fake.onnx"))
    monkeypatch.setattr(detect_mod, "FaceDetector", lambda *a, **k: object())
    monkeypatch.setattr(asd_mod, "AsdModel", lambda *a, **k: object())
    monkeypatch.setattr(asd_mod, "analyze_clip", lambda *a, **kw: analysis)
    monkeypatch.setattr(stage_mod.marks_mod, "find", lambda *a, **kw: [])
    monkeypatch.setattr(stage_mod.tiles, "find", lambda *a, **kw: {})
    monkeypatch.setattr(stage_mod, "_sample_gray_frames", lambda *a, **kw: {25: gray})

    curves_path = tmp_path / "curves.json"
    curves_path.write_text(json.dumps({"rms": [0.1] * 20, "dynamics": [0.1] * 20, "grid_sec": 0.1}))

    prior = {
        "ingest": {"media_path": "fake.mp4", "probe": {"width": SRC_W, "height": SRC_H, "duration": 10.0}},
        "diarize": {"turns": [], "segments": []},
        "events": {"timeline": [], "curves_path": str(curves_path)},
        "score": {"clips": [{"start": 0.0, "end": 2.0}]},
    }
    ctx = SimpleNamespace(
        job=SimpleNamespace(dir=tmp_path, id="cam1"),
        job_dir=tmp_path,
        settings=_cam_settings(),
        prior=prior,
        emit=lambda *a, **k: None,
    )
    res = CameraStage().run(ctx)
    traj_data = json.loads(Path(res["trajectories"]["0"]).read_text())
    box = tuple(traj_data["frames"][25])
    assert _indep_black_share(gray, *box, SRC_W, SRC_H) < 0.50, (
        f"CameraStage did not wire dark_samples into build_trajectory: got box={box}"
    )


# ---------------------------------------------------------------------------
# 4. Property tests (seeded Hypothesis)
# ---------------------------------------------------------------------------

@seed(SEED)
@_prop(35)
@given(
    dark_left=st.floats(min_value=0.0, max_value=1.0),
    dark_val=st.integers(min_value=0, max_value=40),
    bright_val=st.integers(min_value=80, max_value=240),
    has_mark=st.booleans(),
    mark_x=st.integers(min_value=80, max_value=1500),
    has_face=st.booleans(),
    face_x=st.integers(min_value=120, max_value=1700),
    dur_frames=st.integers(min_value=8, max_value=40),
)
def test_hs20_property_invariants(
    dark_left: float,
    dark_val: int,
    bright_val: int,
    has_mark: bool,
    mark_x: int,
    has_face: bool,
    face_x: int,
    dur_frames: int,
):
    """For arbitrary brightness maps, marks, faces, and durations:
    - Never introduces a cut face (HS10) or cut mark (HS19)
    - Never replaces a hold < 0.5 s or < 60 % black
    - Any replacement achieves < 50 % black and >= 25 pp drop
    - Never adds a mid-hold crop change (HS4)
    """
    n = dur_frames
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    gray = _make_band_gray(dark_frac_at_left=dark_left, dark_luma=dark_val, bright_luma=bright_val)
    marks = [[float(mark_x), 40.0, float(mark_x + 120), 120.0]] if has_mark else []
    face_box = (float(face_x - 60), 320.0, float(face_x + 60), 520.0)
    faces = {f: [[int(v) for v in face_box]] for f in range(n)} if has_face else None

    orig_x = 0.0
    orig_box = (orig_x, 0.0, CROP_W, CROP_H)
    orig_dark = _indep_black_share(gray, *orig_box, SRC_W, SRC_H)
    holds = [still.Hold(start=0, end=n, crop=(orig_x, 0.0), person=None, why="start")]
    out = still.avoid_black_holds(holds, {n // 2: gray}, faces, marks, tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)

    assert len(out) == 1
    new_box = (out[0].crop[0], out[0].crop[1], CROP_W, CROP_H)
    moved = abs(new_box[0] - orig_x) > 1e-6

    if moved:
        assert dur_frames / FPS >= 0.5 - 1e-9, f"Moved hold shorter than 0.5 s ({dur_frames / FPS:.2f} s)"
        assert orig_dark >= 0.60 - 0.02, f"Moved hold whose original dark share was {orig_dark:.3f} < 0.60"
        new_dark = _indep_black_share(gray, *new_box, SRC_W, SRC_H)
        assert new_dark < 0.50 + 0.02, f"Replacement dark share {new_dark:.3f} not < 0.50"
        assert orig_dark - new_dark >= 0.25 - 0.02, f"Drop {orig_dark - new_dark:.3f} < 0.25"
        assert not _indep_mark_cut(new_box, marks), f"Replacement cut mark {marks}"
        if has_face:
            assert not _indep_face_cut(new_box, face_box, SRC_W), f"Replacement cut face {face_box}"
