"""Director union-lock tests over synthetic ASD tracks and CameraStage cache version."""

import json

import numpy as np
import pytest

from publikclip_pipeline import config
from publikclip_pipeline.camera import director
from publikclip_pipeline.camera.asd import AsdAnalysis, ScoredTrack
from publikclip_pipeline.camera.stage import CameraStage
from publikclip_pipeline.jobs import queue
from tests.test_director import _two_speaker_analysis


class _Cam:
    def __init__(self, *, punch_in: bool = False, speaker_change: str = "cut"):
        self.speaker_change = speaker_change
        self.punch_in = punch_in
        self.punch_in_sensitivity = 1.0
        self.zoom_lock_per_scene = True


def _alternating_scores(n: int, block: int = 50, first: bool = True) -> list[float]:
    """Return +2/-2 speaking logits alternating every `block` frames (2 s at 25 fps)."""
    out: list[float] = []
    for i in range(n):
        even_block = (i // block) % 2 == 0
        speaking = even_block if first else not even_block
        out.append(2.0 if speaking else -2.0)
    return out


def _make_track(
    centres: list[float],
    scores: list[float],
    *,
    start: int = 0,
    centres_y: list[float] | None = None,
    areas: list[float] | None = None,
    x1s: list[float] | None = None,
    x2s: list[float] | None = None,
) -> ScoredTrack:
    n = len(centres)
    kwargs = dict(
        start=start,
        centres=list(centres),
        centres_y=list(centres_y) if centres_y is not None else [0.5] * n,
        areas=list(areas) if areas is not None else [0.04] * n,
        scores=list(scores),
    )
    if x1s is not None:
        kwargs["x1s"] = list(x1s)
    if x2s is not None:
        kwargs["x2s"] = list(x2s)
    return ScoredTrack(**kwargs)


def _const_box_track(
    x1: float,
    x2: float,
    scores: list[float],
    *,
    start: int = 0,
    cy: float = 0.5,
    with_edges: bool = True,
) -> ScoredTrack:
    n = len(scores)
    cx = (x1 + x2) / 2.0
    return _make_track(
        [cx] * n,
        scores,
        start=start,
        centres_y=[cy] * n,
        x1s=[x1] * n if with_edges else None,
        x2s=[x2] * n if with_edges else None,
    )


def _pair_analysis(
    box0: tuple[float, float],
    box1: tuple[float, float],
    *,
    n: int = 250,
    fps: int = 25,
    block: int = 50,
    cy: float = 0.5,
    with_edges: bool = True,
    scene_cuts: list[int] | None = None,
) -> AsdAnalysis:
    t0 = _const_box_track(
        box0[0], box0[1], _alternating_scores(n, block=block, first=True),
        cy=cy, with_edges=with_edges,
    )
    t1 = _const_box_track(
        box1[0], box1[1], _alternating_scores(n, block=block, first=False),
        cy=cy, with_edges=with_edges,
    )
    return AsdAnalysis(
        tracks=[t0, t1],
        frame_count=n,
        scene_cuts=list(scene_cuts or []),
        fps=fps,
    )


def _build(
    analysis: AsdAnalysis,
    *,
    src_w: int = 1280,
    src_h: int = 720,
    punch_in: bool = False,
    events: list[dict] | None = None,
    punch_line: float | None = None,
):
    clip_end = analysis.frame_count / analysis.fps
    return director.build_trajectory(
        analysis,
        [],
        list(events or []),
        np.zeros(0),
        0.1,
        0.0,
        clip_end,
        src_w,
        src_h,
        _Cam(punch_in=punch_in),
        punch_line=punch_line,
    )


def _box_pair_for_union(
    union_px: float,
    src_w: int,
    *,
    mid_frac: float = 0.46,
    box_w_frac: float = 0.05,
) -> tuple[tuple[float, float], tuple[float, float]]:
    half_u = (union_px / src_w) / 2.0
    left = mid_frac - half_u
    right = mid_frac + half_u
    return (left, left + box_w_frac), (right - box_w_frac, right)


# ---------------------------------------------------------------------------
# Controls (unchanged behaviour - must pass before and after implementation)
# ---------------------------------------------------------------------------


def test_control_existing_two_speaker_analysis_switches_without_box_edges():
    analysis = _two_speaker_analysis(250)
    traj = _build(analysis, src_w=1920, src_h=1080, punch_in=False)
    xs = [f[0] for f in traj.frames]
    assert np.abs(np.diff(xs)).max() > 300
    assert len(traj.cuts) >= 1


def test_control_close_tiles_without_box_edges_still_switch():
    """Without x1s/x2s, alternating speakers at 0.39 and 0.53 keep old switching behaviour."""
    analysis = _pair_analysis((0.36, 0.42), (0.50, 0.56), with_edges=False)
    traj = _build(analysis, src_w=1280, src_h=720, punch_in=False)
    xs = [f[0] for f in traj.frames]
    assert max(xs) - min(xs) > 50.0
    assert len(traj.cuts) >= 1


def test_control_punch_line_narrows_crop_and_tracks_centre_y():
    """HS5: a laugh alone keeps the base crop. A punch line permits a hard zoom step."""
    n = 250
    events = [{"type": "laugh", "start": 3.0, "end": 4.0, "confidence": 0.9}]

    def speaker(cy):
        track = _const_box_track(0.36, 0.42, [2.0] * n, cy=cy)
        return AsdAnalysis(tracks=[track], frame_count=n, scene_cuts=[], fps=25)

    laugh = _build(speaker(0.5), punch_in=True, events=events)
    assert all(w == pytest.approx(405.0, abs=0.5) for _, _, w, _ in laugh.frames)
    assert laugh.punches == []
    mid = _build(speaker(0.5), punch_in=True, punch_line=3.0)
    high = _build(speaker(0.3), punch_in=True, punch_line=3.0)
    first = 3 * 25
    assert mid.frames[first - 1][2] == pytest.approx(405.0, abs=0.5)
    assert 405.0 / 1.14 - 0.01 <= mid.frames[first][2] < 405.0
    assert high.frames[first][1] < mid.frames[first][1]
    assert len(mid.punches) == 1
    assert mid.punches[0]["end"] - mid.punches[0]["start"] >= 1.0


def test_control_shot_change_appears_in_cuts_without_box_edges():
    half = 125
    n = 250
    tracks = [
        _const_box_track(0.36, 0.42, _alternating_scores(half, block=40, first=True), start=0, with_edges=False),
        _const_box_track(0.50, 0.56, _alternating_scores(half, block=40, first=False), start=0, with_edges=False),
        _const_box_track(0.15, 0.25, _alternating_scores(half, block=40, first=True), start=half, with_edges=False),
        _const_box_track(0.75, 0.85, _alternating_scores(half, block=40, first=False), start=half, with_edges=False),
    ]
    analysis = AsdAnalysis(tracks=tracks, frame_count=n, scene_cuts=[half], fps=25)
    traj = _build(analysis, src_w=1280, src_h=720, punch_in=False)
    assert half in traj.cuts
    assert any(0 < c < half for c in traj.cuts)
    assert any(c > half for c in traj.cuts)


def test_control_one_track_walking_holds_one_crop_without_box_edges():
    n = 200
    centres = list(np.linspace(0.42, 0.55, n))
    analysis = AsdAnalysis(
        tracks=[_make_track(centres, [2.0] * n)],
        frame_count=n,
        scene_cuts=[],
        fps=25,
    )
    traj = _build(analysis, src_w=1280, src_h=720, punch_in=False)
    # HS3, HS4: the full slow walk fits in a single crop.
    assert traj.cuts == []
    assert all(frame == traj.frames[0] for frame in traj.frames)
    left, _, width, _ = traj.frames[0]
    assert all(left + 0.15 * width <= 1280 * cx <= left + 0.85 * width for cx in centres)


# ---------------------------------------------------------------------------
# Section 1: ScoredTrack gains x1s and x2s with empty-list defaults
# ---------------------------------------------------------------------------


def test_scored_track_box_edges_default_empty_and_isolated():
    t0 = _make_track([0.3] * 10, [1.0] * 10)
    t1 = _make_track([0.7] * 10, [-1.0] * 10)
    assert t0.x1s == []
    assert t0.x2s == []
    assert t0.x1s is not t1.x1s
    assert t0.x2s is not t1.x2s


def test_scored_track_accepts_x1s_and_x2s():
    x1s = [0.36, 0.37, 0.36]
    x2s = [0.42, 0.43, 0.42]
    t = ScoredTrack(
        start=5,
        centres=[0.39, 0.40, 0.39],
        centres_y=[0.5, 0.5, 0.5],
        areas=[0.04, 0.04, 0.04],
        scores=[2.0, 2.0, 2.0],
        x1s=x1s,
        x2s=x2s,
    )
    assert t.x1s == x1s
    assert t.x2s == x2s


# ---------------------------------------------------------------------------
# Section 2: Constant and Expected cases from ROUND-SPEC.md
# ---------------------------------------------------------------------------


def test_union_lock_margin_frac_constant():
    assert director.UNION_LOCK_MARGIN_FRAC == 0.05


def test_expected_two_tiles_1280x720_locks_every_frame():
    """Spec Expected 1: 1280x720, boxes 0.36..0.42 and 0.50..0.56 (union 256 px),
    speakers alternating every 2 s, no shot change."""
    n = 250
    analysis = _pair_analysis((0.36, 0.42), (0.50, 0.56), n=n, block=50, with_edges=True)
    traj = _build(analysis, src_w=1280, src_h=720, punch_in=False)

    min_x = 0.36 * 1280
    max_x = 0.56 * 1280
    expected_cx = (min_x + max_x) / 2.0  # 588.8 px (not snapped to 640.0)
    expected_x = expected_cx - 405.0 / 2.0

    xs = [f[0] for f in traj.frames]
    assert max(xs) - min(xs) < 1e-6
    assert xs[0] == pytest.approx(expected_x, abs=1e-2)
    for x, _y, w, _h in traj.frames:
        assert x + w / 2.0 == pytest.approx(expected_cx, abs=1e-2)
        assert x <= min_x and max_x <= x + w

    assert traj.cuts == []
    assert traj.union_locked == [[0, n]]


def test_expected_two_tiles_1280x720_holds_both_boxes_through_a_punch_line():
    """HS5 and HS10: a locked two-tile shot zooms on a punch line while keeping both boxes whole,
    and refuses the zoom when alternating quick turns occupy the shot."""
    n = 250
    min_x = 0.36 * 1280
    max_x = 0.56 * 1280
    expected_cx = (min_x + max_x) / 2.0

    # HS5: one person speaks while both tiles sit in the locked shot; punch line zooms and holds both boxes.
    one_talks = AsdAnalysis(
        tracks=[
            _const_box_track(0.36, 0.42, [2.0] * n, with_edges=True),
            _const_box_track(0.50, 0.56, [-2.0] * n, with_edges=True),
        ],
        frame_count=n,
        scene_cuts=[],
        fps=25,
    )
    traj_zoom = _build(one_talks, src_w=1280, src_h=720, punch_in=True, punch_line=3.0)
    assert traj_zoom.cuts == []
    assert traj_zoom.union_locked == [[0, n]]
    assert len(traj_zoom.punches) == 1
    ws_zoom = [f[2] for f in traj_zoom.frames]
    assert 405.0 / 1.14 - 0.01 <= min(ws_zoom) < 405.0
    assert max(ws_zoom) == pytest.approx(405.0, abs=0.5)
    for x, _y, w, _h in traj_zoom.frames:
        assert x <= min_x and max_x <= x + w

    # HS10 before HS5: alternating 2.0 s turns in the same shot permit no zoom step at all.
    quick_turns = _pair_analysis((0.36, 0.42), (0.50, 0.56), n=n, block=50, with_edges=True)
    traj_still = _build(quick_turns, src_w=1280, src_h=720, punch_in=True, punch_line=3.0)
    assert traj_still.cuts == []
    assert traj_still.union_locked == [[0, n]]
    assert traj_still.punches == []
    ws_still = [f[2] for f in traj_still.frames]
    assert min(ws_still) == pytest.approx(405.0, abs=0.5)
    assert max(ws_still) == pytest.approx(405.0, abs=0.5)
    for x, _y, w, _h in traj_still.frames:
        assert x + w / 2.0 == pytest.approx(expected_cx, abs=1e-2)
        assert x <= min_x and max_x <= x + w


def test_expected_wide_pair_1920x1080_not_locked():
    """Spec Expected 2: 1920x1080 (base crop 607.5), boxes 0.25..0.35 and 0.65..0.75
    (union 960 px): not locked, crop switches between speakers as today."""
    n = 250
    with_edges = _pair_analysis((0.25, 0.35), (0.65, 0.75), n=n, block=50, with_edges=True)
    without_edges = _pair_analysis((0.25, 0.35), (0.65, 0.75), n=n, block=50, with_edges=False)

    traj = _build(with_edges, src_w=1920, src_h=1080, punch_in=False)
    ref = _build(without_edges, src_w=1920, src_h=1080, punch_in=False)

    assert traj.union_locked == []
    assert traj.cuts == ref.cuts
    assert len(traj.cuts) >= 1
    assert np.allclose(traj.frames, ref.frames, atol=1e-6)
    xs = [f[0] for f in traj.frames]
    assert np.abs(np.diff(xs)).max() > 300.0


def test_expected_one_track_walking_not_locked():
    """Spec Expected 3: one track walking from 0.2 to 0.8: not locked."""
    n = 200
    centres = list(np.linspace(0.2, 0.8, n))
    x1s = [c - 0.03 for c in centres]
    x2s = [c + 0.03 for c in centres]
    scores = [2.0] * n

    with_edges = AsdAnalysis(
        tracks=[_make_track(centres, scores, x1s=x1s, x2s=x2s)],
        frame_count=n,
        scene_cuts=[],
        fps=25,
    )
    without_edges = AsdAnalysis(
        tracks=[_make_track(centres, scores)],
        frame_count=n,
        scene_cuts=[],
        fps=25,
    )

    traj = _build(with_edges, src_w=1280, src_h=720, punch_in=False)
    ref = _build(without_edges, src_w=1280, src_h=720, punch_in=False)

    # HS3, HS4, HS10: the single track never causes a group lock, whether
    # or not the detector knows its edges. The edges may change where it cuts.
    for result in (traj, ref):
        assert result.union_locked == []
        changes = [i for i in range(1, n) if result.frames[i] != result.frames[i - 1]]
        assert changes
        assert changes == result.cuts
        assert all(b - a >= 2.5 * result.fps for a, b in zip(changes, changes[1:]))
        assert result.frames[-1][0] - result.frames[0][0] > 400.0


def test_one_stationary_narrow_track_not_locked():
    """A single track never triggers union lock even when its box easily fits."""
    n = 150
    with_edges = AsdAnalysis(
        tracks=[_const_box_track(0.40, 0.46, [2.0] * n, with_edges=True)],
        frame_count=n,
        scene_cuts=[],
        fps=25,
    )
    without_edges = AsdAnalysis(
        tracks=[_const_box_track(0.40, 0.46, [2.0] * n, with_edges=False)],
        frame_count=n,
        scene_cuts=[],
        fps=25,
    )

    traj = _build(with_edges, src_w=1280, src_h=720, punch_in=False)
    ref = _build(without_edges, src_w=1280, src_h=720, punch_in=False)

    assert traj.union_locked == []
    assert np.allclose(traj.frames, ref.frames, atol=1e-6)
    assert traj.cuts == ref.cuts


def test_expected_shot_change_locks_first_scene_only():
    """Spec Expected 4: shot change in the middle with a fitting pair before it
    and a wide pair after it: first scene locked, second not, cuts contains the shot change."""
    half = 125
    n = 250
    # Scene 0 [0, 125): fitting pair (union 256 px)
    s0_t0 = _const_box_track(0.36, 0.42, _alternating_scores(half, block=40, first=True), start=0)
    s0_t1 = _const_box_track(0.50, 0.56, _alternating_scores(half, block=40, first=False), start=0)
    # Scene 1 [125, 250): wide pair (union 896 px)
    s1_t0 = _const_box_track(0.15, 0.25, _alternating_scores(half, block=40, first=True), start=half)
    s1_t1 = _const_box_track(0.75, 0.85, _alternating_scores(half, block=40, first=False), start=half)

    analysis = AsdAnalysis(
        tracks=[s0_t0, s0_t1, s1_t0, s1_t1],
        frame_count=n,
        scene_cuts=[half],
        fps=25,
    )
    traj = _build(analysis, src_w=1280, src_h=720, punch_in=False)

    expected_cx = (0.36 * 1280 + 0.56 * 1280) / 2.0
    scene0_xs = [f[0] for f in traj.frames[:half]]
    assert max(scene0_xs) - min(scene0_xs) < 1e-6
    assert traj.frames[0][0] + traj.frames[0][2] / 2.0 == pytest.approx(expected_cx, abs=1e-2)

    scene1_xs = [f[0] for f in traj.frames[half:]]
    assert np.abs(np.diff(scene1_xs)).max() > 300.0

    assert half in traj.cuts
    assert all(c >= half for c in traj.cuts)
    assert any(c > half for c in traj.cuts)
    assert traj.union_locked == [[0, half]]


def test_tracks_spanning_shot_cut_use_only_in_scene_frames():
    """Tracks that span a shot cut contribute only their frames inside each scene."""
    half = 125
    n = 250
    t0_x1 = [0.36] * half + [0.15] * half
    t0_x2 = [0.42] * half + [0.25] * half
    t1_x1 = [0.50] * half + [0.75] * half
    t1_x2 = [0.56] * half + [0.85] * half
    t0 = _make_track(
        [(a + b) / 2.0 for a, b in zip(t0_x1, t0_x2)],
        _alternating_scores(n, block=40, first=True),
        x1s=t0_x1,
        x2s=t0_x2,
    )
    t1 = _make_track(
        [(a + b) / 2.0 for a, b in zip(t1_x1, t1_x2)],
        _alternating_scores(n, block=40, first=False),
        x1s=t1_x1,
        x2s=t1_x2,
    )
    analysis = AsdAnalysis(tracks=[t0, t1], frame_count=n, scene_cuts=[half], fps=25)
    traj = _build(analysis, src_w=1280, src_h=720, punch_in=False)

    assert traj.union_locked == [[0, half]]
    assert half in traj.cuts
    assert not any(0 < c < half for c in traj.cuts)
    scene0_xs = [f[0] for f in traj.frames[:half]]
    assert max(scene0_xs) - min(scene0_xs) < 1e-6
    expected_cx = (0.36 * 1280 + 0.56 * 1280) / 2.0
    assert traj.frames[0][0] + traj.frames[0][2] / 2.0 == pytest.approx(expected_cx, abs=1e-2)
    scene1_xs = [f[0] for f in traj.frames[half:]]
    assert max(scene1_xs) - min(scene1_xs) > 300.0


def test_multiple_shot_scenes_union_locked_ranges():
    """Three scenes separated by scene_cuts: scenes 0 and 2 fit, scene 1 is wide."""
    seg = 100
    n = 300
    tracks = [
        _const_box_track(0.36, 0.42, _alternating_scores(seg, block=35, first=True), start=0),
        _const_box_track(0.50, 0.56, _alternating_scores(seg, block=35, first=False), start=0),
        _const_box_track(0.15, 0.25, _alternating_scores(seg, block=35, first=True), start=seg),
        _const_box_track(0.75, 0.85, _alternating_scores(seg, block=35, first=False), start=seg),
        _const_box_track(0.38, 0.44, _alternating_scores(seg, block=35, first=True), start=2 * seg),
        _const_box_track(0.50, 0.56, _alternating_scores(seg, block=35, first=False), start=2 * seg),
    ]
    analysis = AsdAnalysis(tracks=tracks, frame_count=n, scene_cuts=[seg, 2 * seg], fps=25)
    traj = _build(analysis, src_w=1280, src_h=720, punch_in=False)

    assert traj.union_locked == [[0, seg], [2 * seg, n]]
    assert seg in traj.cuts and 2 * seg in traj.cuts
    assert not any(0 < c < seg for c in traj.cuts)
    assert not any(2 * seg < c < n for c in traj.cuts)


def test_expected_within_one_margin_of_fitting_not_locked():
    """Spec Expected 5: union fits with one margin (0.93 * effective_w < effective_w)
    but exceeds the two-margin threshold (0.90 * effective_w): not locked."""
    src_w, src_h = 1280, 720
    effective_w = src_h * 9 / 16  # 405.0 (punch_in=False)
    union_px = 0.93 * effective_w  # between 0.90*w and 0.95*w: within one margin, not inside
    box0, box1 = _box_pair_for_union(union_px, src_w)

    analysis = _pair_analysis(box0, box1, n=250, block=50, with_edges=True)
    traj = _build(analysis, src_w=src_w, src_h=src_h, punch_in=False)

    assert traj.union_locked == []
    xs = [f[0] for f in traj.frames]
    assert max(xs) - min(xs) > 50.0


# ---------------------------------------------------------------------------
# Margin boundary on both sides and punch-ins on vs off
# ---------------------------------------------------------------------------


def test_margin_boundary_both_sides_punch_in_off():
    src_w, src_h = 1280, 720
    effective_w = src_h * 9 / 16  # 405.0
    threshold = effective_w * (1.0 - 2.0 * director.UNION_LOCK_MARGIN_FRAC)  # 364.5

    inside_boxes = _box_pair_for_union(threshold - 1.0, src_w)
    outside_boxes = _box_pair_for_union(threshold + 1.0, src_w)

    traj_in = _build(_pair_analysis(*inside_boxes, with_edges=True), src_w=src_w, src_h=src_h, punch_in=False)
    traj_out = _build(_pair_analysis(*outside_boxes, with_edges=True), src_w=src_w, src_h=src_h, punch_in=False)

    assert traj_in.union_locked == [[0, 250]]
    assert traj_in.cuts == []
    assert max(f[0] for f in traj_in.frames) - min(f[0] for f in traj_in.frames) < 1e-6

    assert traj_out.union_locked == []
    assert max(f[0] for f in traj_out.frames) - min(f[0] for f in traj_out.frames) > 50.0


def test_margin_boundary_both_sides_punch_in_on():
    src_w, src_h = 1280, 720
    base_w = src_h * 9 / 16  # 405.0
    effective_w = base_w / director.PUNCH_ZOOM
    threshold = effective_w * (1.0 - 2.0 * director.UNION_LOCK_MARGIN_FRAC)

    inside_boxes = _box_pair_for_union(threshold - 1.0, src_w)
    outside_boxes = _box_pair_for_union(threshold + 1.0, src_w)

    traj_in = _build(_pair_analysis(*inside_boxes, with_edges=True), src_w=src_w, src_h=src_h, punch_in=True)
    traj_out = _build(_pair_analysis(*outside_boxes, with_edges=True), src_w=src_w, src_h=src_h, punch_in=True)

    assert traj_in.union_locked == [[0, 250]]
    assert traj_in.cuts == []
    cxs_in = [f[0] + f[2] / 2.0 for f in traj_in.frames]
    assert max(cxs_in) - min(cxs_in) < 1e-6

    assert traj_out.union_locked == []
    cxs_out = [f[0] + f[2] / 2.0 for f in traj_out.frames]
    assert max(cxs_out) - min(cxs_out) > 50.0


def test_union_between_punched_and_unpunched_thresholds_depends_on_punch_in_flag():
    """A union strictly between 0.90*(base_w/PUNCH_ZOOM) and 0.90*base_w locks
    when punch_in is off and stays unlocked when punch_in is on."""
    src_w, src_h = 1280, 720
    base_w = src_h * 9 / 16
    margin_mult = 1.0 - 2.0 * director.UNION_LOCK_MARGIN_FRAC
    punched_limit = (base_w / director.PUNCH_ZOOM) * margin_mult
    unpunched_limit = base_w * margin_mult
    mid_union = (punched_limit + unpunched_limit) / 2.0

    boxes = _box_pair_for_union(mid_union, src_w)
    analysis = _pair_analysis(*boxes, with_edges=True)

    traj_off = _build(analysis, src_w=src_w, src_h=src_h, punch_in=False)
    traj_on = _build(analysis, src_w=src_w, src_h=src_h, punch_in=True)

    assert traj_off.union_locked == [[0, 250]]
    assert traj_off.cuts == []
    assert traj_on.union_locked == []
    assert max(f[0] for f in traj_on.frames) - min(f[0] for f in traj_on.frames) > 50.0


# ---------------------------------------------------------------------------
# Missing or partial box edges
# ---------------------------------------------------------------------------


def test_tracks_without_box_edges_empty_union_locked_and_old_behaviour():
    analysis = _pair_analysis((0.36, 0.42), (0.50, 0.56), with_edges=False)
    traj = _build(analysis, src_w=1280, src_h=720, punch_in=False)
    assert traj.union_locked == []
    xs = [f[0] for f in traj.frames]
    assert max(xs) - min(xs) > 50.0
    assert len(traj.cuts) >= 1


def test_only_one_track_with_box_edges_not_locked():
    """Locking requires at least two tracks with box edges in the scene."""
    n = 250
    t0 = _const_box_track(0.36, 0.42, _alternating_scores(n, block=50, first=True), with_edges=True)
    t1 = _const_box_track(0.50, 0.56, _alternating_scores(n, block=50, first=False), with_edges=False)
    analysis = AsdAnalysis(tracks=[t0, t1], frame_count=n, scene_cuts=[], fps=25)

    traj = _build(analysis, src_w=1280, src_h=720, punch_in=False)
    assert traj.union_locked == []
    xs = [f[0] for f in traj.frames]
    assert max(xs) - min(xs) > 50.0


def test_empty_tracks_not_locked():
    analysis = AsdAnalysis(tracks=[], frame_count=100, scene_cuts=[], fps=25)
    traj = _build(analysis, src_w=1280, src_h=720, punch_in=False)
    assert traj.union_locked == []


# ---------------------------------------------------------------------------
# Edge clamping, no centre-snap, centre-y preservation, multi-frame / 3-track union
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("punch_in", [False, True])
def test_locked_scene_clamps_inside_source_at_left_edge(punch_in):
    n = 250
    analysis = _pair_analysis((0.01, 0.06), (0.10, 0.15), n=n, block=50, with_edges=True)
    events = [{"type": "laugh", "start": 3.0, "end": 4.0, "confidence": 0.9}] if punch_in else []
    traj = _build(analysis, src_w=1280, src_h=720, punch_in=punch_in, events=events)

    assert traj.union_locked == [[0, n]]
    assert traj.cuts == []
    min_x = 0.01 * 1280
    max_x = 0.15 * 1280
    for x, y, w, h in traj.frames:
        assert x >= 0.0 and y >= 0.0
        assert x + w <= 1280.0 + 1e-6
        assert y + h <= 720.0 + 1e-6
        assert x == pytest.approx(0.0, abs=1e-2)
        assert x <= min_x and max_x <= x + w


@pytest.mark.parametrize("punch_in", [False, True])
def test_locked_scene_clamps_inside_source_at_right_edge(punch_in):
    n = 250
    analysis = _pair_analysis((0.85, 0.90), (0.94, 0.99), n=n, block=50, with_edges=True)
    events = [{"type": "laugh", "start": 3.0, "end": 4.0, "confidence": 0.9}] if punch_in else []
    traj = _build(analysis, src_w=1280, src_h=720, punch_in=punch_in, events=events)

    assert traj.union_locked == [[0, n]]
    assert traj.cuts == []
    min_x = 0.85 * 1280
    max_x = 0.99 * 1280
    for x, y, w, h in traj.frames:
        assert x >= 0.0 and y >= 0.0
        assert x + w <= 1280.0 + 1e-6
        assert y + h <= 720.0 + 1e-6
        assert x + w == pytest.approx(1280.0, abs=1e-2)
        assert x <= min_x and max_x <= x + w


def test_locked_scene_not_snapped_toward_middle_of_frame():
    """Union midpoint 0.48 (2% off frame centre 0.50) must stay at 0.48*1280, not snap to 640."""
    n = 200
    analysis = _pair_analysis((0.42, 0.46), (0.50, 0.54), n=n, block=50, with_edges=True)
    traj = _build(analysis, src_w=1280, src_h=720, punch_in=False)

    expected_cx = 0.48 * 1280  # 614.4 px, distinct from 640.0
    assert traj.union_locked == [[0, n]]
    for x, _y, w, _h in traj.frames:
        assert x + w / 2.0 == pytest.approx(expected_cx, abs=1e-2)


def test_locked_scene_preserves_centre_y_during_punch_in():
    """Centre y in a union-locked scene follows the unchanged rule."""
    n = 250
    events = [{"type": "laugh", "start": 3.0, "end": 4.0, "confidence": 0.9}]
    locked_analysis = _pair_analysis((0.36, 0.42), (0.50, 0.56), n=n, cy=0.30, with_edges=True)
    ref_analysis = _pair_analysis((0.36, 0.42), (0.50, 0.56), n=n, cy=0.30, with_edges=False)

    traj = _build(locked_analysis, src_w=1280, src_h=720, punch_in=True, events=events)
    ref = _build(ref_analysis, src_w=1280, src_h=720, punch_in=True, events=events)

    assert traj.union_locked == [[0, n]]
    for (_x, y, _w, h), (_rx, ry, _rw, rh) in zip(traj.frames, ref.frames):
        assert h == pytest.approx(rh, abs=1e-2)
        assert y == pytest.approx(ry, abs=1e-2)


def test_scene_union_spans_all_frames_of_tracks_in_scene():
    """min_x and max_x take extrema across every frame in the scene, not just frame 0."""
    n = 200
    # Frame-0 boxes: [0.40, 0.44] and [0.46, 0.50] (midpoint 0.45*1280 = 576.0).
    # Second-half drift expands union to [0.34, 0.58] (307.2 px <= 364.5, midpoint 0.46*1280 = 588.8).
    t0_x1 = [0.40] * 100 + [0.34] * 100
    t0_x2 = [0.44] * 100 + [0.38] * 100
    t1_x1 = [0.46] * 100 + [0.54] * 100
    t1_x2 = [0.50] * 100 + [0.58] * 100
    t0 = _make_track(
        [(a + b) / 2.0 for a, b in zip(t0_x1, t0_x2)],
        _alternating_scores(n, 50, True),
        x1s=t0_x1,
        x2s=t0_x2,
    )
    t1 = _make_track(
        [(a + b) / 2.0 for a, b in zip(t1_x1, t1_x2)],
        _alternating_scores(n, 50, False),
        x1s=t1_x1,
        x2s=t1_x2,
    )

    traj = _build(
        AsdAnalysis(tracks=[t0, t1], frame_count=n, scene_cuts=[], fps=25),
        src_w=1280,
        src_h=720,
        punch_in=False,
    )
    assert traj.union_locked == [[0, n]]
    assert traj.cuts == []
    assert traj.frames[0][0] + traj.frames[0][2] / 2.0 == pytest.approx(0.46 * 1280, abs=1e-2)


def test_scene_union_wide_midscene_drift_prevents_lock():
    """Tracks that fit at frame 0 but drift apart mid-scene exceed the union threshold."""
    n = 200
    t0_x1 = [0.40] * 100 + [0.20] * 100
    t0_x2 = [0.44] * 100 + [0.24] * 100
    t1_x1 = [0.46] * 100 + [0.76] * 100
    t1_x2 = [0.50] * 100 + [0.80] * 100
    t0 = _make_track(
        [(a + b) / 2.0 for a, b in zip(t0_x1, t0_x2)],
        _alternating_scores(n, 50, True),
        x1s=t0_x1,
        x2s=t0_x2,
    )
    t1 = _make_track(
        [(a + b) / 2.0 for a, b in zip(t1_x1, t1_x2)],
        _alternating_scores(n, 50, False),
        x1s=t1_x1,
        x2s=t1_x2,
    )
    traj = _build(
        AsdAnalysis(tracks=[t0, t1], frame_count=n, scene_cuts=[], fps=25),
        src_w=1280,
        src_h=720,
        punch_in=False,
    )
    assert traj.union_locked == []
    xs = [f[0] for f in traj.frames]
    assert max(xs) - min(xs) > 200.0


def test_three_tracks_fitting_union_locks():
    n = 200
    t0 = _const_box_track(0.36, 0.40, _alternating_scores(n, 50, True))
    t1 = _const_box_track(0.44, 0.48, [-2.0] * n)
    t2 = _const_box_track(0.52, 0.56, _alternating_scores(n, 50, False))
    analysis = AsdAnalysis(tracks=[t0, t1, t2], frame_count=n, scene_cuts=[], fps=25)

    traj = _build(analysis, src_w=1280, src_h=720, punch_in=False)
    expected_cx = (0.36 * 1280 + 0.56 * 1280) / 2.0
    assert traj.union_locked == [[0, n]]
    assert traj.cuts == []
    assert traj.frames[0][0] + traj.frames[0][2] / 2.0 == pytest.approx(expected_cx, abs=1e-2)


# ---------------------------------------------------------------------------
# Section 3: CameraStage.schema_version bump invalidates earlier cached trajectories
# ---------------------------------------------------------------------------


def test_camera_stage_schema_version_bump_invalidates_prior_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    job = queue.create_job("file", "/tmp/x.mp4", json.dumps(config.Settings().to_json()))

    # HS3: a checkpoint from the moving-camera schema cannot be reused.
    assert CameraStage.schema_version > 1
    queue.write_checkpoint(job, CameraStage.name, 1, {"trajectories": {"0": "old.json"}})
    assert queue.read_checkpoint(job, CameraStage.name, CameraStage.schema_version) is None

    queue.write_checkpoint(job, CameraStage.name, CameraStage.schema_version, {"trajectories": {"0": "new.json"}})
    assert queue.read_checkpoint(job, CameraStage.name, CameraStage.schema_version) == {
        "trajectories": {"0": "new.json"}
    }
