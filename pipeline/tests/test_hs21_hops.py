"""HS21: no crop hold under 1 s when a neighbour can stand there (docs/INVARIANTS.md).

Derived directly from HS21, HS4, HS8, HS10, and HS19 in docs/INVARIANTS.md.
Includes independent duration, HS4, HS10, and HS19 checkers (never calling still.py helpers).
No network, no AI call, no real video; only synthetic faces, holds, marks, and brightness maps.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass

import numpy as np
import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from publikclip_pipeline.camera import asd as asd_mod
from publikclip_pipeline.camera import director, still
from publikclip_pipeline.camera.tiles import whole as whole_frame
from publikclip_pipeline.config import CameraSettings, Settings

FPS = 25
SRC_W, SRC_H = 1920, 1080
CROP_W = SRC_H * 9.0 / 16.0  # 607.5
CROP_H = float(SRC_H)
SEED = 20261227


def _prop(n: int = 40):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


# ---------------------------------------------------------------------------
# Independent calculators (never using still.py's helpers)
# ---------------------------------------------------------------------------

def _indep_kept_mask(n: int, fps: int, clip_start: float, keep_ranges: list[list[float]] | None) -> np.ndarray:
    if not keep_ranges:
        return np.ones(n, dtype=bool)
    kept = np.zeros(n, dtype=bool)
    for f in range(n):
        t = clip_start + f / fps
        if any(a - 1e-9 <= t < b + 1e-9 for a, b in keep_ranges):
            kept[f] = True
    return kept


def _indep_same_crop(a: list[float], b: list[float], tol: float = 0.5) -> bool:
    return all(abs(float(x) - float(y)) <= tol for x, y in zip(a, b))


@dataclass(frozen=True)
class CropRun:
    start: int       # inclusive source frame
    end: int         # exclusive source frame
    box: tuple[float, float, float, float]
    kept_frames: int
    dur_s: float     # true finished duration = kept_frames / fps


def _indep_crop_runs(frames: list[list[float]], kept: np.ndarray, fps: int = FPS) -> list[CropRun]:
    """Extract contiguous runs of identical crop boxes on the finished clip."""
    if not frames:
        return []
    runs: list[CropRun] = []
    i = 0
    n = len(frames)
    while i < n:
        j = i + 1
        while j < n and _indep_same_crop(frames[j], frames[i]):
            j += 1
        kcount = int(kept[i:j].sum())
        box = tuple(float(v) for v in frames[i])
        runs.append(CropRun(start=i, end=j, box=box, kept_frames=kcount, dur_s=kcount / fps))
        i = j
    # Merge adjacent runs separated only by 0-kept-frame runs if needed; filter to visible runs for finished clip.
    visible = [r for r in runs if r.kept_frames > 0]
    merged: list[CropRun] = []
    for r in visible:
        if merged and _indep_same_crop(list(merged[-1].box), list(r.box)):
            prev = merged[-1]
            kc = prev.kept_frames + r.kept_frames
            merged[-1] = CropRun(start=prev.start, end=r.end, box=prev.box, kept_frames=kc, dur_s=kc / fps)
        else:
            merged.append(r)
    return merged


def _indep_mark_cut(box: tuple[float, float, float, float], marks: list[list[float]]) -> bool:
    bx, by, bw, bh = box
    bx2, by2 = bx + bw, by + bh
    for mx0, my0, mx1, my1 in marks:
        overlaps = mx0 < bx2 and mx1 > bx and my0 < by2 and my1 > by
        inside = mx0 >= bx - 1e-6 and mx1 <= bx2 + 1e-6 and my0 >= by - 1e-6 and my1 <= by2 + 1e-6
        if overlaps and not inside:
            return True
    return False


def _indep_box_cuts_face(
    box: tuple[float, float, float, float],
    face: tuple[float, float, float, float],
    src_w: int = SRC_W,
    src_h: int = SRC_H,
) -> bool:
    bx, by, bw, bh = box
    bx2, by2 = bx + bw, by + bh
    fx0, fy0, fx1, fy1 = face
    if fx1 <= bx or fx0 >= bx2 or fy1 <= by or fy0 >= by2:
        return False
    cut_x = ((fx0 < bx and bx > 0.5) or (fx1 > bx2 and bx2 < src_w - 0.5)) and (fx1 - fx0 <= 0.98 * bw)
    cut_y = ((fy0 < by and by > 0.5) or (fy1 > by2 and by2 < src_h - 0.5)) and (fy1 - fy0 <= 0.98 * bh)
    return cut_x or cut_y


def _indep_face_inside(
    box: tuple[float, float, float, float],
    face: tuple[float, float, float, float],
) -> bool:
    bx, by, bw, bh = box
    fx0, fy0, fx1, fy1 = face
    return fx0 >= bx - 0.5 and fx1 <= bx + bw + 0.5 and fy0 >= by - 0.5 and fy1 <= by + bh + 0.5


def _indep_whole_width(box: tuple[float, float, float, float], src_w: int = SRC_W) -> bool:
    return box[2] >= src_w - 1.0


def _indep_can_hold_stand(
    cand_box: tuple[float, float, float, float],
    cand_whole: bool,
    run_holds: list[still.Hold],
    faces_by_frame: dict[int, list[list[int]]] | None,
    marks: list[list[float]],
    kept: np.ndarray,
    src_w: int = SRC_W,
    src_h: int = SRC_H,
) -> bool:
    """Independent check of HS10 + framed-face-inside + HS19 + whole-width rule for one candidate crop."""
    if cand_whole or _indep_whole_width(cand_box, src_w):
        return False
    if _indep_mark_cut(cand_box, marks):
        return False
    for h in run_holds:
        for f in range(h.start, h.end):
            if not kept[f]:
                continue
            if h.person is not None and not np.isnan(h.person.x1[f]):
                pface = (float(h.person.x1[f]), float(h.person.y1[f]), float(h.person.x2[f]), float(h.person.y2[f]))
                if not _indep_face_inside(cand_box, pface) or _indep_box_cuts_face(cand_box, pface, src_w, src_h):
                    return False
            if faces_by_frame:
                for fx0, fy0, fx1, fy1 in faces_by_frame.get(f, ()):
                    if fx1 - fx0 < 0.04 * src_w:
                        continue
                    if _indep_box_cuts_face(cand_box, (float(fx0), float(fy0), float(fx1), float(fy1)), src_w, src_h):
                        return False
    return True


def _indep_hs4_ok_after_adopt(
    holds: list[still.Hold],
    i0: int,
    i1: int,
    cand: still.Hold,
    from_prev: bool,
    w: float,
    h: float,
) -> bool:
    """Independent HS4 check: adopting `cand` across holds[i0:i1] must not create or leave an unjustified
    non-picture cut. Note: the disappearing boundary between the short hold and `cand` ceases to be a cut!"""
    cand_box = (cand.crop[0], cand.crop[1], w, h)
    if from_prev:
        # Cut at i0 disappears (holds[i0-1] and holds[i0:i1] now share cand's crop).
        # Surviving boundary is at i1 (if i1 < len(holds)).
        if i1 < len(holds):
            nxt = holds[i1]
            nxt_box = (nxt.crop[0], nxt.crop[1], w, h)
            if not _indep_same_crop(list(cand_box), list(nxt_box)):
                if nxt.why not in ("picture",):
                    return False
    else:
        # Cut at i1 disappears (holds[i0:i1] and holds[i1] now share cand's crop).
        # Surviving boundary is at i0 (if i0 > 0).
        if i0 > 0:
            prv = holds[i0 - 1]
            prv_box = (prv.crop[0], prv.crop[1], w, h)
            if not _indep_same_crop(list(prv_box), list(cand_box)):
                if holds[i0].why not in ("picture",):
                    return False
    return True


# ---------------------------------------------------------------------------
# Synthetic builders
# ---------------------------------------------------------------------------

def _make_person(
    n: int,
    x_center: float | np.ndarray,
    *,
    face_w: float = 140.0,
    face_h: float = 200.0,
    y_center: float = 420.0,
    active: tuple[int, int] | None = None,
) -> still.Person:
    if isinstance(x_center, (int, float)):
        cx = np.full(n, float(x_center), dtype=float)
    else:
        cx = np.asarray(x_center, dtype=float).copy()
    cy = np.full(n, y_center, dtype=float)
    x1 = cx - face_w / 2.0
    x2 = cx + face_w / 2.0
    y1 = cy - face_h / 2.0
    y2 = cy + face_h / 2.0
    score = np.full(n, 2.0, dtype=float)
    if active is not None:
        a, b = active
        for arr in (cx, cy, x1, x2, y1, y2, score):
            arr[:a] = np.nan
            arr[b:] = np.nan
    return still.Person(tracks=[0], cx=cx, cy=cy, x1=x1, x2=x2, y1=y1, y2=y2, score=score)


def _make_track(
    start: int,
    length: int,
    cx_norm: float | list[float],
    *,
    cy_norm: float = 0.42,
    w_norm: float = 0.08,
    score: float | list[float] = 2.5,
) -> asd_mod.ScoredTrack:
    cxs = [float(cx_norm)] * length if isinstance(cx_norm, (int, float)) else [float(v) for v in cx_norm]
    scs = [float(score)] * length if isinstance(score, (int, float)) else [float(v) for v in score]
    return asd_mod.ScoredTrack(
        start=start,
        centres=cxs,
        centres_y=[cy_norm] * length,
        areas=[w_norm * 0.18] * length,
        scores=scs,
        x1s=[max(0.0, x - w_norm / 2.0) for x in cxs],
        x2s=[min(1.0, x + w_norm / 2.0) for x in cxs],
    )


def _faces_from_tracks(tracks: list[asd_mod.ScoredTrack], n: int) -> dict[int, list[list[int]]]:
    out: dict[int, list[list[int]]] = {}
    for t in tracks:
        for k in range(len(t.centres)):
            f = t.start + k
            if not 0 <= f < n:
                continue
            x1 = int(round(t.x1s[k] * SRC_W))
            x2 = int(round(t.x2s[k] * SRC_W))
            cy = t.centres_y[k] * SRC_H
            fh = 0.18 * SRC_H
            out.setdefault(f, []).append([x1, int(round(cy - fh / 2.0)), x2, int(round(cy + fh / 2.0))])
    return out


def _cam_settings(punch_in: bool = False, speaker_change: str = "cut") -> Settings:
    return Settings(camera=CameraSettings(speaker_change=speaker_change, punch_in=punch_in))


# ---------------------------------------------------------------------------
# 1. Exact boundary tables on drop_short_holds
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "mid_frames, should_drop",
    [
        (24, True),   # 0.96 s < 1.0 s -> must adopt neighbour
        (25, False),  # 1.00 s >= 1.0 s -> must stay
        (26, False),  # 1.04 s >= 1.0 s -> must stay
    ],
)
def test_hs21_duration_boundary_096_100_104(mid_frames: int, should_drop: bool):
    """Rule: holds lasting under 1.0 s adopt a neighbour; 1.0 s and longer stay."""
    n = 50 + mid_frames + 50
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    holds = [
        still.Hold(start=0, end=50, crop=(100.0, 0.0), person=None, why="start"),
        still.Hold(start=50, end=50 + mid_frames, crop=(600.0, 0.0), person=None, why="picture"),
        still.Hold(start=50 + mid_frames, end=n, crop=(1100.0, 0.0), person=None, why="picture"),
    ]
    out = still.drop_short_holds(holds, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    adopted = abs(out[1].crop[0] - 100.0) < 1e-6
    assert adopted is should_drop, (
        f"mid_frames={mid_frames} ({mid_frames / FPS:.2f} s): expected drop={should_drop}, got crop={out[1].crop}"
    )


def test_hs21_preceding_tried_before_following():
    """Rule: the preceding crop is tried before the following one when both are valid."""
    n = 120
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    holds = [
        still.Hold(start=0, end=50, crop=(100.0, 0.0), person=None, why="start"),
        still.Hold(start=50, end=65, crop=(500.0, 0.0), person=None, why="picture"),  # 0.60 s
        still.Hold(start=65, end=n, crop=(1000.0, 0.0), person=None, why="picture"),
    ]
    out = still.drop_short_holds(holds, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    assert out[1].crop == (100.0, 0.0), f"Preceding crop (100.0) must beat following (1000.0), got {out[1].crop}"


def test_hs21_falls_back_to_following_when_preceding_cuts_face_or_mark():
    """When preceding crop cuts a face (HS10) or mark (HS19), the following crop is used."""
    n = 120
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    # Face at x=[650, 790] during short hold [50..65):
    # prev crop [100, 707.5] cuts face; next crop [500, 1107.5] holds face cleanly!
    faces = {f: [[650, 320, 790, 520]] for f in range(50, 65)}
    p_mid = _make_person(n, 720.0, face_w=140.0, active=(50, 65))
    holds = [
        still.Hold(start=0, end=50, crop=(100.0, 0.0), person=None, why="start"),
        still.Hold(start=50, end=65, crop=(520.0, 0.0), person=p_mid, why="picture"),
        still.Hold(start=65, end=n, crop=(500.0, 0.0), person=None, why="picture"),
    ]
    out = still.drop_short_holds(holds, faces, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    assert out[1].crop == (500.0, 0.0), f"Expected fallback to following crop 500.0, got {out[1].crop}"

    # Same for burned-in mark: prev crop [100, 707.5] cuts mark [650, 750]; next crop [800, 1407.5] leaves mark outside.
    marks = [[650.0, 40.0, 750.0, 120.0]]
    holds_m = [
        still.Hold(start=0, end=50, crop=(100.0, 0.0), person=None, why="start"),
        still.Hold(start=50, end=65, crop=(20.0, 0.0), person=None, why="picture"),
        still.Hold(start=65, end=n, crop=(800.0, 0.0), person=None, why="picture"),
    ]
    out_m = still.drop_short_holds(holds_m, None, marks, tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    assert out_m[1].crop == (800.0, 0.0), f"Expected fallback to following crop 800.0 avoiding mark, got {out_m[1].crop}"


def test_hs21_stays_when_neighbour_drops_framed_face_outside():
    """Rule: keeping neighbour must keep any framed face inside the picture."""
    n = 120
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    # Framed face sits at x=[850, 990] (center 920): wholly outside prev [0, 607.5] AND wholly outside next [1300, 1907.5].
    p_mid = _make_person(n, 920.0, face_w=140.0, active=(50, 65))
    holds = [
        still.Hold(start=0, end=50, crop=(0.0, 0.0), person=None, why="start"),
        still.Hold(start=50, end=65, crop=(620.0, 0.0), person=p_mid, why="picture"),
        still.Hold(start=65, end=n, crop=(1300.0, 0.0), person=None, why="picture"),
    ]
    out = still.drop_short_holds(holds, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    assert out[1].crop == (620.0, 0.0), "Must stay because neither neighbour keeps the framed face inside"


def test_hs21_whole_width_never_adopted_and_stays_as_is():
    """Rule: a whole-width hold is never adopted, and a whole-width hold stays as it is."""
    n = 120
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)

    # Case A: short hold is whole-width -> stays as whole-width.
    holds_a = [
        still.Hold(start=0, end=50, crop=(100.0, 0.0), person=None, why="start"),
        still.Hold(start=50, end=65, crop=(0.0, 0.0), person=None, why="picture", whole=True),
        still.Hold(start=65, end=n, crop=(900.0, 0.0), person=None, why="picture"),
    ]
    out_a = still.drop_short_holds(holds_a, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    assert out_a[1].whole is True and out_a[1].crop == (0.0, 0.0)

    # Case B: preceding hold is whole-width -> never adopted, falls back to following normal crop!
    holds_b = [
        still.Hold(start=0, end=50, crop=(0.0, 0.0), person=None, why="start", whole=True),
        still.Hold(start=50, end=65, crop=(400.0, 0.0), person=None, why="picture"),
        still.Hold(start=65, end=n, crop=(900.0, 0.0), person=None, why="picture"),
    ]
    out_b = still.drop_short_holds(holds_b, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    assert out_b[1].whole is False and out_b[1].crop == (900.0, 0.0)

    # Case C: both neighbours are whole-width -> short hold stays as it is.
    holds_c = [
        still.Hold(start=0, end=50, crop=(0.0, 0.0), person=None, why="start", whole=True),
        still.Hold(start=50, end=65, crop=(400.0, 0.0), person=None, why="picture"),
        still.Hold(start=65, end=n, crop=(0.0, 0.0), person=None, why="picture", whole=True),
    ]
    out_c = still.drop_short_holds(holds_c, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    assert out_c[1].whole is False and out_c[1].crop == (400.0, 0.0)


def test_hs21_first_and_last_crop_of_clip():
    """Short first hold adopts following; short last hold adopts preceding."""
    n = 100
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    holds = [
        still.Hold(start=0, end=15, crop=(100.0, 0.0), person=None, why="start"),      # 0.60 s first crop
        still.Hold(start=15, end=85, crop=(600.0, 0.0), person=None, why="picture"),   # 2.80 s middle
        still.Hold(start=85, end=100, crop=(1100.0, 0.0), person=None, why="picture"), # 0.60 s last crop
    ]
    out = still.drop_short_holds(holds, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    assert out[0].crop == (600.0, 0.0), f"First short crop should adopt following (600.0), got {out[0].crop}"
    assert out[2].crop == (600.0, 0.0), f"Last short crop should adopt preceding (600.0), got {out[2].crop}"


def test_hs21_several_short_crops_in_a_row():
    """Several consecutive short crops (< 1 s each) chain into one valid >= 1 s hold."""
    n = 120
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    # Three 0.4 s holds at start followed by a 3.6 s hold: 0.4 + 0.4 + 0.4 = 1.2 s or merged with 3.6 s.
    holds = [
        still.Hold(start=0, end=10, crop=(100.0, 0.0), person=None, why="start"),
        still.Hold(start=10, end=20, crop=(400.0, 0.0), person=None, why="picture"),
        still.Hold(start=20, end=30, crop=(700.0, 0.0), person=None, why="picture"),
        still.Hold(start=30, end=120, crop=(1000.0, 0.0), person=None, why="picture"),
    ]
    out = still.drop_short_holds(holds, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    frames = [[*h.crop, CROP_W, CROP_H] for h in out for _ in range(h.start, h.end)]
    runs = _indep_crop_runs(frames, kept, FPS)
    assert all(r.dur_s >= 1.0 - 1e-9 for r in runs), f"Remaining short runs: {runs}"


def test_hs21_short_speaker_or_leave_hold_at_clip_end_or_before_picture_cut():
    """Rule: a short (<1 s) speaker or leave hold MUST adopt the preceding crop when doing so eliminates
    the cut cleanly (leaving only clip end or a picture cut), cuts no face, keeps framed face inside,
    and cuts no mark (HS4 is not broken when the cut disappears!)."""
    n = 120
    tout = np.arange(n, dtype=float) / FPS
    kept = np.ones(n, dtype=bool)
    # Person stays wholly inside crop A = [200, 807.5] (face at x=[640, 780], near right edge so plan_holds
    # triggered a 'leave' cut at frame 105, only 0.6 s before clip end!).
    # Keeping crop A over [105..120) cuts NO face, keeps framed face wholly inside [200, 807.5],
    # cuts no mark, and eliminates the cut at 105 completely (0 cuts remain -> HS4 holds!).
    p = _make_person(n, 700.0, face_w=140.0)
    faces = {f: [[630, 320, 770, 520]] for f in range(n)}
    holds_leave_end = [
        still.Hold(start=0, end=105, crop=(200.0, 0.0), person=p, why="start"),
        still.Hold(start=105, end=120, crop=(400.0, 0.0), person=p, why="leave"),  # 0.60 s before end
    ]
    out_leave = still.drop_short_holds(holds_leave_end, faces, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    assert out_leave[1].crop == (200.0, 0.0), (
        f"Short 0.60 s 'leave' hold at clip end should adopt preceding crop (200.0) which holds the face "
        f"and eliminates the cut completely; got {out_leave[1].crop}"
    )

    # Also test short 'start' hold [0..15) before a 'speaker' hold [15..120) whose crop holds everyone in [0..15):
    # Adopting hold 1 eliminates the cut at frame 15 completely -> 0 cuts remain -> HS4 holds!
    holds_start_before_speaker = [
        still.Hold(start=0, end=15, crop=(100.0, 0.0), person=None, why="start"),    # 0.60 s
        still.Hold(start=15, end=120, crop=(400.0, 0.0), person=None, why="speaker"),
    ]
    out_start = still.drop_short_holds(holds_start_before_speaker, None, (), tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    assert out_start[0].crop == (400.0, 0.0), (
        f"Short 0.60 s first hold before a 'speaker' hold should adopt following crop (400.0) which "
        f"eliminates the cut completely; got {out_start[0].crop}"
    )


def test_hs21_heavy_pause_removal_preserves_exact_1s_hold():
    """With >50% of source frames removed by keep_ranges, a hold lasting exactly 1.00 s (25 kept frames)
    on the finished clip is NOT under 1.0 s and must NOT be dropped."""
    # Source clip 10.0 s (250 frames).
    # Shot 1: [0.0, 1.0) = 25 kept frames = 1.00 s (exact threshold -> must stay!)
    # Shot 2: [1.0, 2.0) = 25 kept frames = 1.00 s
    # Removed pause: [2.0, 9.0) = 175 frames removed (>50% of clip!)
    # Shot 3: [9.0, 10.0) = 25 kept frames = 1.00 s
    t0 = _make_track(0, 25, cx_norm=0.20)
    t1 = _make_track(25, 25, cx_norm=0.80)
    t2 = _make_track(225, 25, cx_norm=0.50)
    analysis = asd_mod.AsdAnalysis(
        tracks=[t0, t1, t2], frame_count=250, scene_cuts=[25, 50], fps=FPS,
        faces=_faces_from_tracks([t0, t1, t2], 250),
    )
    # Give shot 1 no faces so neighbour CAN stand there if mistakenly treated as < 1.0 s!
    analysis_nof = asd_mod.AsdAnalysis(tracks=[t1, t2], frame_count=250, scene_cuts=[25, 50], fps=FPS,
                                       faces=_faces_from_tracks([t1, t2], 250))
    traj = director.build_trajectory(
        analysis_nof, [], [], np.zeros(10), 1.0, 0.0, 10.0, SRC_W, SRC_H, _cam_settings(),
        keep_ranges=[[0.0, 2.0], [9.0, 10.0]],
    )
    # Shot 1 (frames 0..24) lasts 25 kept frames = 1.00 s (>= 1.0 s). Its default center crop (~656)
    # differs from shot 2's crop (~1232). It MUST stay distinct from shot 2!
    assert not _indep_same_crop(traj.frames[10], traj.frames[35]), (
        f"Shot 1 lasts exactly 1.00 s (25 kept frames) on finished clip, must NOT be dropped under heavy pause removal; "
        f"got shot1={traj.frames[10]}, shot2={traj.frames[35]}"
    )


# ---------------------------------------------------------------------------
# 2. High-level tests through director.build_trajectory
# ---------------------------------------------------------------------------

def test_hs21_build_trajectory_drops_short_picture_hold_and_catches_unwired():
    """Highest-level test: 0.6 s middle shot with no blocking face adopts preceding shot crop."""
    # Shot 1 [0..50): face at x=0.25 (crop ~176); Shot 2 [50..65) (0.6 s): no face (would default to center 656);
    # Shot 3 [65..125): face at x=0.75 (crop ~1136).
    t0 = _make_track(0, 50, cx_norm=0.25)
    t2 = _make_track(65, 60, cx_norm=0.75)
    analysis = asd_mod.AsdAnalysis(
        tracks=[t0, t2], frame_count=125, scene_cuts=[50, 65], fps=FPS,
        faces=_faces_from_tracks([t0, t2], 125),
    )
    traj = director.build_trajectory(
        analysis, [], [], np.zeros(10), 1.0,
        0.0, 5.0, SRC_W, SRC_H, _cam_settings(),
    )
    # Shot 2 [50..65) MUST adopt shot 1's crop (preceding tried before following).
    assert _indep_same_crop(traj.frames[55], traj.frames[25]), (
        f"Short 0.6 s shot 2 should adopt shot 1's crop {traj.frames[25]}, got {traj.frames[55]}"
    )
    kept = np.ones(125, dtype=bool)
    runs = _indep_crop_runs(traj.frames, kept, FPS)
    assert all(r.dur_s >= 1.0 - 1e-9 for r in runs), f"Unexpected short crop runs: {runs}"


def test_hs21_build_trajectory_keep_ranges_finished_vs_source_time():
    """Shot lasting 2.0 s in source but only 0.60 s on finished clip (< 1.0 s) is dropped;
    shot lasting 2.0 s in source and 1.04 s on finished clip (>= 1.0 s) stays."""
    t0 = _make_track(0, 50, cx_norm=0.20)
    t2 = _make_track(100, 75, cx_norm=0.80)
    # Shot 2 is [50..100) (2.0 s in source, no face -> defaults to center ~656).
    analysis = asd_mod.AsdAnalysis(
        tracks=[t0, t2], frame_count=175, scene_cuts=[50, 100], fps=FPS,
        faces=_faces_from_tracks([t0, t2], 175),
    )
    # Case A: keep [0.0, 2.60] and [4.0, 7.0] -> shot 2 has only 0.60 s kept -> must adopt shot 1.
    traj_a = director.build_trajectory(
        analysis, [], [], np.zeros(10), 1.0, 0.0, 7.0, SRC_W, SRC_H, _cam_settings(),
        keep_ranges=[[0.0, 2.60], [4.0, 7.0]],
    )
    assert _indep_same_crop(traj_a.frames[55], traj_a.frames[25]), (
        f"Shot 2 has 0.60 s finished duration -> should adopt shot 1 ({traj_a.frames[25]}), got {traj_a.frames[55]}"
    )

    # Case B: keep [0.0, 3.04] and [4.0, 7.0] -> shot 2 has 1.04 s kept -> must stay at center.
    traj_b = director.build_trajectory(
        analysis, [], [], np.zeros(10), 1.0, 0.0, 7.0, SRC_W, SRC_H, _cam_settings(),
        keep_ranges=[[0.0, 3.04], [4.0, 7.0]],
    )
    assert not _indep_same_crop(traj_b.frames[55], traj_b.frames[25]), (
        f"Shot 2 has 1.04 s finished duration -> must stay distinct from shot 1"
    )


def test_hs21_build_trajectory_several_people_and_leaving_person():
    """Several people across shots AND a person who only leaves the picture (no speaker switch)."""
    # Part A: Two people speaking in turn across 3 shots, with a 0.6 s reaction shot in the middle
    # where person 0 is still inside shot 1's crop -> middle shot adopts shot 1.
    t0_s1 = _make_track(0, 50, cx_norm=0.22, score=3.0)
    t1_s1 = _make_track(0, 50, cx_norm=0.78, score=-2.0)
    t0_s2 = _make_track(50, 15, cx_norm=0.25, score=-1.0)  # 0.6 s shot, face inside shot 1's crop
    t1_s3 = _make_track(65, 60, cx_norm=0.78, score=3.0)
    tracks = [t0_s1, t1_s1, t0_s2, t1_s3]
    analysis = asd_mod.AsdAnalysis(
        tracks=tracks, frame_count=125, scene_cuts=[50, 65], fps=FPS,
        faces=_faces_from_tracks(tracks, 125),
    )
    turns = [
        {"start": 0.0, "end": 2.0, "speaker": "A"},
        {"start": 2.6, "end": 5.0, "speaker": "B"},
    ]
    traj = director.build_trajectory(
        analysis, turns, [], np.zeros(10), 1.0, 0.0, 5.0, SRC_W, SRC_H, _cam_settings(),
    )
    kept = np.ones(125, dtype=bool)
    runs = _indep_crop_runs(traj.frames, kept, FPS)
    assert all(r.dur_s >= 1.0 - 1e-9 for r in runs), f"Expected no <1 s run, got {runs}"

    # Part B: A single person who slowly walks right until leaving the middle 80 % near the end of the clip,
    # triggering a short (< 1 s) 'leave' hold before clip end while the face is still wholly inside the first crop!
    # At x=0.25 (480 px), crop is [176.25, 783.75]. Middle 80 % ends at 176.25 + 0.90*607.5 = 723.0 px.
    # Move person from 480 px to 690 px (face right edge = 690 + 60 = 750 px, wholly inside [176.25, 783.75]
    # with >30 px to spare, yet > 723 px so plan_holds triggers a leave cut!).
    n2 = 120
    xs = [0.25] * 100 + [0.355] * 20  # 0.355 * 1920 = 681.6, width 0.06*1920=115.2 -> [624, 739] wholly inside [176, 784]
    t_walk = _make_track(0, n2, cx_norm=xs, w_norm=0.06, score=2.5)
    analysis_walk = asd_mod.AsdAnalysis(
        tracks=[t_walk], frame_count=n2, scene_cuts=[], fps=FPS,
        faces=_faces_from_tracks([t_walk], n2),
    )
    traj_walk = director.build_trajectory(
        analysis_walk, [{"start": 0.0, "end": 4.8, "speaker": "A"}], [], np.zeros(10), 1.0,
        0.0, 4.8, SRC_W, SRC_H, _cam_settings(),
    )
    runs_walk = _indep_crop_runs(traj_walk.frames, np.ones(n2, dtype=bool), FPS)
    for r in runs_walk:
        if r.dur_s < 1.0 - 1e-9:
            # Check independently if the previous run's box holds the face cleanly!
            idx = runs_walk.index(r)
            if idx > 0:
                prev_box = runs_walk[idx - 1].box
                all_inside = all(
                    _indep_face_inside(prev_box, tuple(float(v) for v in fb))
                    and not _indep_box_cuts_face(prev_box, tuple(float(v) for v in fb))
                    for f in range(r.start, r.end)
                    for fb in analysis_walk.faces.get(f, ())
                )
                assert not all_inside, (
                    f"Short leave hold {r} (< 1.0 s) remained even though preceding crop {prev_box} "
                    f"keeps the face wholly inside and cuts no face!"
                )


def test_hs21_build_trajectory_dark_all_over_shot_still_drops_short_hold():
    """Shots that are dark all over stay dark under HS20, and HS21 still drops a < 1 s hold when neighbour fits."""
    t0 = _make_track(0, 50, cx_norm=0.25)
    t2 = _make_track(65, 60, cx_norm=0.75)
    analysis = asd_mod.AsdAnalysis(
        tracks=[t0, t2], frame_count=125, scene_cuts=[50, 65], fps=FPS,
        faces=_faces_from_tracks([t0, t2], 125),
    )
    all_dark = np.full((90, 160), 5, dtype=np.uint8)
    traj = director.build_trajectory(
        analysis, [], [], np.zeros(10), 1.0, 0.0, 5.0, SRC_W, SRC_H, _cam_settings(),
        dark_samples={25: all_dark, 57: all_dark, 95: all_dark},
    )
    assert _indep_same_crop(traj.frames[57], traj.frames[25])


def test_hs21_follow_and_pan_cameras_unchanged():
    """Rule: clips that follow the action are completely unchanged."""
    t0 = _make_track(0, 50, cx_norm=0.20)
    t1 = _make_track(50, 15, cx_norm=0.50)
    t2 = _make_track(65, 60, cx_norm=0.80)
    analysis = asd_mod.AsdAnalysis(
        tracks=[t0, t1, t2], frame_count=125, scene_cuts=[50, 65], fps=FPS,
        faces=_faces_from_tracks([t0, t1, t2], 125),
    )
    traj_follow = director.build_trajectory(
        analysis, [], [], np.zeros(10), 1.0, 0.0, 5.0, SRC_W, SRC_H, _cam_settings(), follow=True,
    )
    assert traj_follow.meta.get("camera") != "still"
    # Verify follow camera actually moved onto shot 2's face near x=0.50 (was NOT overwritten by shot 1's crop).
    mid_cx = traj_follow.frames[57][0] + traj_follow.frames[57][2] / 2.0
    assert abs(mid_cx - 0.50 * SRC_W) < 200.0, f"Follow camera was altered: mid_cx={mid_cx}"


def test_hs21_determinism():
    """HS8: same inputs give the exact same plan twice."""
    t0 = _make_track(0, 50, cx_norm=0.25)
    t2 = _make_track(65, 60, cx_norm=0.75)
    analysis = asd_mod.AsdAnalysis(
        tracks=[t0, t2], frame_count=125, scene_cuts=[50, 65], fps=FPS,
        faces=_faces_from_tracks([t0, t2], 125),
    )
    a = director.build_trajectory(analysis, [], [], np.zeros(10), 1.0, 0.0, 5.0, SRC_W, SRC_H, _cam_settings())
    b = director.build_trajectory(analysis, [], [], np.zeros(10), 1.0, 0.0, 5.0, SRC_W, SRC_H, _cam_settings())
    assert a.frames == b.frames
    assert a.cuts == b.cuts


# ---------------------------------------------------------------------------
# 3. Property tests (seeded Hypothesis) with fully independent oracle
# ---------------------------------------------------------------------------

@seed(SEED)
@_prop(45)
@given(
    n_holds=st.integers(min_value=2, max_value=6),
    data=st.data(),
)
def test_hs21_property_no_short_crop_remains_when_neighbour_can_stand(n_holds: int, data):
    """Independent property check over random multi-hold timelines (with picture cuts, whole-width holds,
    marks, faces, and removed pauses):
    1) No crop hold under 1.0 s on the finished clip remains when preceding or following neighbour could stand there.
    2) Nothing HS4, HS10, or HS19 allowed before drop_short_holds is broken after.
    3) Whole-width holds stay whole-width and are never adopted by non-whole holds.
    """
    durations = [data.draw(st.integers(min_value=6, max_value=45)) for _ in range(n_holds)]
    total = sum(durations)
    kept = np.ones(total, dtype=bool)
    # Optionally remove a short pause (keeping > 60 % of frames so clip stays non-trivial).
    if data.draw(st.booleans()) and total > 30:
        p0 = data.draw(st.integers(min_value=0, max_value=total - 15))
        plen = data.draw(st.integers(min_value=3, max_value=min(12, total - p0 - 1)))
        kept[p0 : p0 + plen] = False

    # Build monotonic output timeline tout from kept frames (dt = 1/FPS).
    tout = np.zeros(total, dtype=float)
    acc = 0.0
    for f in range(total):
        tout[f] = acc
        if kept[f]:
            acc += 1.0 / FPS

    has_mark = data.draw(st.booleans())
    marks: list[list[float]] = []
    if has_mark:
        mx = data.draw(st.integers(min_value=50, max_value=1650))
        marks = [[float(mx), 40.0, float(mx + 120), 120.0]]

    holds: list[still.Hold] = []
    faces_by_frame: dict[int, list[list[int]]] = {}
    pos = 0
    for k, d in enumerate(durations):
        end = pos + d
        is_whole = data.draw(st.sampled_from([False, False, False, True]))
        if is_whole:
            x = 0.0
            person = None
        else:
            x = float(data.draw(st.integers(min_value=0, max_value=int(SRC_W - CROP_W))))
            # Avoid pre-existing mark cut on original hold so we test "never breaks what HS19 allowed before"
            if _indep_mark_cut((x, 0.0, CROP_W, CROP_H), marks):
                x = 0.0 if not _indep_mark_cut((0.0, 0.0, CROP_W, CROP_H), marks) else float(SRC_W - CROP_W)
            has_p = data.draw(st.booleans())
            if has_p:
                fcx = x + data.draw(st.floats(min_value=120.0, max_value=CROP_W - 120.0))
                person = _make_person(total, fcx, face_w=120.0, active=(pos, end))
                for f in range(pos, end):
                    faces_by_frame[f] = [[int(fcx - 60), 320, int(fcx + 60), 520]]
            else:
                person = None
        why = "start" if k == 0 else "picture"
        holds.append(still.Hold(start=pos, end=end, crop=(x, 0.0), person=person, why=why, whole=is_whole))
        pos = end

    # Record pre-existing HS10 / HS19 compliance of every original hold.
    before_whole = [h.whole for h in holds]
    before_mark_ok = [
        h.whole or not _indep_mark_cut((h.crop[0], h.crop[1], CROP_W, CROP_H), marks) for h in holds
    ]
    before_face_ok = []
    for h in holds:
        if h.whole or h.person is None:
            before_face_ok.append(True)
        else:
            box = (h.crop[0], h.crop[1], CROP_W, CROP_H)
            ok = all(
                _indep_face_inside(box, (float(h.person.x1[f]), float(h.person.y1[f]),
                                         float(h.person.x2[f]), float(h.person.y2[f])))
                for f in range(h.start, h.end)
                if kept[f] and not np.isnan(h.person.x1[f])
            )
            before_face_ok.append(ok)

    out = still.drop_short_holds(copy.deepcopy(holds), faces_by_frame, marks, tout, kept, CROP_W, CROP_H, SRC_W, SRC_H)
    assert len(out) == len(holds)

    # Check 1: Whole-width holds stayed whole-width, and non-whole holds never became whole-width.
    for k, h in enumerate(out):
        assert h.whole is before_whole[k], f"Hold {k} whole flag changed: {before_whole[k]} -> {h.whole}"

    # Check 2: Nothing HS10 or HS19 allowed before is broken after.
    for k, h in enumerate(out):
        if h.whole:
            continue
        box = (h.crop[0], h.crop[1], CROP_W, CROP_H)
        if before_mark_ok[k]:
            assert not _indep_mark_cut(box, marks), f"Hold {k} newly cut mark {marks} with box {box}"
        if before_face_ok[k] and h.person is not None:
            for f in range(h.start, h.end):
                if kept[f] and not np.isnan(h.person.x1[f]):
                    pface = (float(h.person.x1[f]), float(h.person.y1[f]),
                             float(h.person.x2[f]), float(h.person.y2[f]))
                    assert _indep_face_inside(box, pface), f"Hold {k} frame {f} dropped framed face {pface} from {box}"
                    assert not _indep_box_cuts_face(box, pface), f"Hold {k} frame {f} cut framed face {pface}"

    # Check 3: Independent oracle - no remaining non-whole crop run < 1.0 s has a valid neighbour.
    # Group `out` into maximal constant-crop runs.
    idx = 0
    while idx < len(out):
        j = idx + 1
        while j < len(out) and out[j].whole == out[idx].whole and (
            out[j].whole or _indep_same_crop([*out[j].crop, CROP_W, CROP_H], [*out[idx].crop, CROP_W, CROP_H])
        ):
            j += 1
        kcount = int(kept[out[idx].start : out[j - 1].end].sum())
        dur_s = kcount / FPS
        if 0 < kcount and dur_s < 1.0 - 1e-9 and not out[idx].whole:
            # Test preceding then following neighbour independently.
            if idx > 0:
                prv = out[idx - 1]
                prv_box = (prv.crop[0], prv.crop[1], CROP_W, CROP_H)
                if (
                    _indep_hs4_ok_after_adopt(out, idx, j, prv, True, CROP_W, CROP_H)
                    and _indep_can_hold_stand(prv_box, prv.whole, out[idx:j], faces_by_frame, marks, kept)
                ):
                    pytest.fail(
                        f"Short run [{idx}:{j}] ({dur_s:.2f} s) remained even though preceding hold {prv.crop} could stand there"
                    )
            if j < len(out):
                nxt = out[j]
                nxt_box = (nxt.crop[0], nxt.crop[1], CROP_W, CROP_H)
                if (
                    _indep_hs4_ok_after_adopt(out, idx, j, nxt, False, CROP_W, CROP_H)
                    and _indep_can_hold_stand(nxt_box, nxt.whole, out[idx:j], faces_by_frame, marks, kept)
                ):
                    pytest.fail(
                        f"Short run [{idx}:{j}] ({dur_s:.2f} s) remained even though following hold {nxt.crop} could stand there"
                    )
        idx = j
