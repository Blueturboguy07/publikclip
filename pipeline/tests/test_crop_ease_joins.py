"""Tests for easing vertical crop steps across tightening joins.

Written from ROUND-SPEC.md and existing timeline/render test helpers only.
"""

from __future__ import annotations

import copy
import inspect
import json
import re
import subprocess
from pathlib import Path

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.edits import timeline as tl
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin, renderer
from publikclip_pipeline.render.stage import RenderStage
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_tighten_render import (
    FPS,
    SRC_H,
    SRC_W,
    _FixedStage,
    _normalise_ffmpeg_args,
    _tightened_words,
)
from tests.test_tighten_stage import (
    BRIEF_TEXT,
    _FakeSpokenClient,
    _clean_four_sentences,
    _score_clip,
    build_curves,
)


def _import_ease():
    from publikclip_pipeline.autoclip_profile.render import (
        JOIN_EASE_MIN_JUMP_FRAC,
        JOIN_EASE_S,
        ease_crop_at_joins,
    )

    return ease_crop_at_joins, JOIN_EASE_S, JOIN_EASE_MIN_JUMP_FRAC


def _smoothstep(u: float) -> float:
    return u * u * (3.0 - 2.0 * u)


def _max_smoothstep_step(delta: float, ease_s: float, fps: float) -> float:
    n = int(round(ease_s * fps))
    max_ds = max(_smoothstep((i + 1) / n) - _smoothstep(i / n) for i in range(n))
    return abs(delta) * max_ds


def _const_source_for_ranges(
    ranges: list[list[float]],
    xs: list[float],
    fps: float,
    *,
    clip_start: float,
    y: float = 0.0,
    w: float = 608.0,
    h: float = 1080.0,
) -> list[list[float]]:
    """Build a per-source-frame trajectory and remap it onto kept ranges via TimeRemap."""
    assert len(ranges) == len(xs)
    end_t = max(b for _a, b in ranges)
    n_src = int(round((end_t - clip_start) * fps)) + int(fps)
    src: list[list[float]] = []
    for i in range(n_src):
        t = clip_start + i / fps
        x_val = xs[-1]
        for (a, b), xv in zip(ranges, xs):
            if t < b - 1e-9:
                x_val = xv
                break
        src.append([float(x_val), float(y), float(w), float(h)])
    return tl.TimeRemap(ranges).remap_trajectory(src, fps, clip_start=clip_start)


# ---------------------------------------------------------------------------
# Unit tests: constants and ease_crop_at_joins
# ---------------------------------------------------------------------------


def test_constants_match_spec():
    _ease, join_ease_s, min_jump_frac = _import_ease()
    assert join_ease_s == pytest.approx(0.5)
    assert min_jump_frac == pytest.approx(0.04)


def test_expected_case_1_eases_large_step_across_join():
    ease_crop_at_joins, join_ease_s, _min_frac = _import_ease()
    ranges = [[10.0, 12.0], [13.5, 16.0]]
    fps = 30.0
    frames_out = _const_source_for_ranges(
        ranges, [100.0, 400.0], fps, clip_start=10.0, y=0.0, w=608.0, h=1080.0
    )
    assert len(frames_out) == 135
    assert frames_out[59][0] == pytest.approx(100.0)
    assert frames_out[60][0] == pytest.approx(400.0)

    out = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=10.0)

    assert len(out) == len(frames_out)
    # Frames before the join are untouched.
    for k in range(60):
        assert out[k] == pytest.approx([100.0, 0.0, 608.0, 1080.0])

    # At the join frame (60), result equals before (100).
    assert out[60][0] == pytest.approx(100.0)

    # Every frame across the 0.5 s ease window (frames 60..74) follows smoothstep.
    ease_frames = int(round(join_ease_s * fps))
    assert ease_frames == 15
    for i in range(ease_frames):
        u = (i / fps) / join_ease_s
        expected_x = 100.0 + (400.0 - 100.0) * _smoothstep(u)
        assert out[60 + i][0] == pytest.approx(expected_x, abs=1e-4)
        assert out[60 + i][1:] == pytest.approx([0.0, 608.0, 1080.0])

    # Half way (0.25 s, between frames 67 and 68) is about 250 and monotonic.
    assert 220.0 <= out[67][0] <= 255.0
    assert 245.0 <= out[68][0] <= 280.0
    assert (out[67][0] + out[68][0]) / 2.0 == pytest.approx(250.0, abs=1.0)
    xs_ease = [out[k][0] for k in range(60, 76)]
    assert all(a < b for a, b in zip(xs_ease, xs_ease[1:]))

    # Frame 75 (0.5 s after join) and all later frames are untouched at 400.
    for k in range(75, len(out)):
        assert out[k] == pytest.approx([400.0, 0.0, 608.0, 1080.0])


def test_expected_case_2_cut_inside_removed_span_leaves_join_alone():
    ease_crop_at_joins, _ease_s, _min_frac = _import_ease()
    ranges = [[10.0, 12.0], [13.5, 16.0]]
    fps = 30.0
    frames_out = _const_source_for_ranges(
        ranges, [100.0, 400.0], fps, clip_start=10.0, y=0.0, w=608.0, h=1080.0
    )

    # Removed source span relative to clip_start 10.0 is source frames 60 to 105.
    for cut_idx in (61, 80, 104):
        out = ease_crop_at_joins(frames_out, ranges, fps, cuts=[cut_idx], clip_start=10.0)
        assert out[59][0] == pytest.approx(100.0)
        assert out[60][0] == pytest.approx(400.0)
        assert out == frames_out


def test_expected_case_3_small_move_under_threshold_leaves_join_alone():
    ease_crop_at_joins, _ease_s, _min_frac = _import_ease()
    ranges = [[10.0, 12.0], [13.5, 16.0]]
    fps = 30.0
    # 20 px is under 4 percent of 608 px (24.32 px).
    frames_out = _const_source_for_ranges(
        ranges, [100.0, 120.0], fps, clip_start=10.0, y=0.0, w=608.0, h=1080.0
    )

    out = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=10.0)
    assert out[59][0] == pytest.approx(100.0)
    assert out[60][0] == pytest.approx(120.0)
    assert out == frames_out


def test_threshold_exact_boundary_and_negative_pan_direction():
    ease_crop_at_joins, join_ease_s, min_frac = _import_ease()
    ranges = [[0.0, 2.0], [3.5, 6.0]]
    fps = 30.0

    # With width 500, 0.04 * 500 == 20.0 exactly. "at most 0.04 of width" leaves it alone.
    exact_frames = _const_source_for_ranges(
        ranges, [100.0, 100.0 + 500.0 * min_frac], fps, clip_start=0.0, w=500.0
    )
    out_exact = ease_crop_at_joins(exact_frames, ranges, fps)
    assert out_exact[60][0] == pytest.approx(120.0)
    assert out_exact == exact_frames

    # Strictly above 0.04 of width triggers easing.
    above_frames = _const_source_for_ranges(
        ranges, [100.0, 121.0], fps, clip_start=0.0, w=500.0
    )
    out_above = ease_crop_at_joins(above_frames, ranges, fps)
    assert out_above[60][0] == pytest.approx(100.0)
    assert out_above[75][0] == pytest.approx(121.0)

    # Negative horizontal move (panning left): small move left alone, large move eased downward.
    small_left = _const_source_for_ranges(ranges, [400.0, 380.0], fps, clip_start=0.0, w=608.0)
    assert ease_crop_at_joins(small_left, ranges, fps)[60][0] == pytest.approx(380.0)

    large_left = _const_source_for_ranges(ranges, [400.0, 100.0], fps, clip_start=0.0, w=608.0)
    out_left = ease_crop_at_joins(large_left, ranges, fps)
    assert out_left[60][0] == pytest.approx(400.0)
    for i in range(int(round(join_ease_s * fps))):
        u = (i / fps) / join_ease_s
        assert out_left[60 + i][0] == pytest.approx(400.0 + (100.0 - 400.0) * _smoothstep(u), abs=1e-4)
    assert out_left[75][0] == pytest.approx(100.0)


def test_blends_all_numeric_components_position_and_size():
    ease_crop_at_joins, join_ease_s, _min_frac = _import_ease()
    ranges = [[0.0, 2.0], [3.5, 6.0]]
    fps = 20.0  # 0.5 s == 10 frames, exact midpoint at i == 5
    before = [100.0, 20.0, 608.0, 1080.0]
    after = [400.0, 140.0, 500.0, 900.0]
    frames_out = [list(before) for _ in range(40)] + [list(after) for _ in range(50)]

    out = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=0.0)

    assert out[40] == pytest.approx(before)
    for i in range(10):
        s = _smoothstep((i / fps) / join_ease_s)
        expected = [before[c] + (after[c] - before[c]) * s for c in range(4)]
        assert out[40 + i] == pytest.approx(expected, abs=1e-4)
    # Exact midpoint i == 5 has s(0.5) == 0.5 across all 4 components.
    assert out[45] == pytest.approx([250.0, 80.0, 554.0, 990.0], abs=1e-4)
    # At 0.5 s (frame 50) and onward, frames are untouched.
    for k in range(50, len(out)):
        assert out[k] == pytest.approx(after)


def test_blends_toward_moving_tracked_crop_after_join():
    ease_crop_at_joins, join_ease_s, _min_frac = _import_ease()
    ranges = [[0.0, 2.0], [3.5, 6.0]]
    fps = 30.0
    before = [100.0, 10.0, 608.0, 1080.0]
    tracked_second = [
        [400.0 + 4.0 * i, 10.0 + 1.0 * i, 608.0, 1080.0] for i in range(75)
    ]
    frames_out = [list(before) for _ in range(60)] + [list(f) for f in tracked_second]

    out = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=0.0)

    for i in range(15):
        s = _smoothstep((i / fps) / join_ease_s)
        expected = [before[c] + (tracked_second[i][c] - before[c]) * s for c in range(4)]
        assert out[60 + i] == pytest.approx(expected, abs=1e-4)

    # Frame 74 approaches tracked_second[14] (x=456), not static 400, so arriving at frame 75 (x=460) has no jump.
    assert out[74][0] > 445.0
    assert out[75] == pytest.approx(tracked_second[15])
    assert abs(out[75][0] - out[74][0]) < 15.0


def test_cut_outside_removed_span_and_clip_start_offset():
    ease_crop_at_joins, _ease_s, _min_frac = _import_ease()
    ranges = [[10.0, 12.0], [13.5, 16.0]]
    fps = 30.0
    frames_out = _const_source_for_ranges(
        ranges, [100.0, 400.0], fps, clip_start=10.0, y=0.0, w=608.0, h=1080.0
    )

    # Cuts strictly inside kept range 0 (frame 20) or kept range 1 (frame 130) do not suppress easing.
    out_kept_cuts = ease_crop_at_joins(frames_out, ranges, fps, cuts=[20, 130], clip_start=10.0)
    assert out_kept_cuts[60][0] == pytest.approx(100.0)
    assert out_kept_cuts[75][0] == pytest.approx(400.0)

    # Cut index 380 would fall inside [12.0*30, 13.5*30] = [360, 405] only if clip_start=10.0 were ignored.
    out_abs_cut = ease_crop_at_joins(frames_out, ranges, fps, cuts=[380], clip_start=10.0)
    assert out_abs_cut[60][0] == pytest.approx(100.0)

    # With default clip_start=0.0 on ranges starting at 0.0, cut 80 falls inside [60, 105] and suppresses easing.
    ranges_zero = [[0.0, 2.0], [3.5, 6.0]]
    frames_zero = _const_source_for_ranges(ranges_zero, [100.0, 400.0], fps, clip_start=0.0)
    out_zero = ease_crop_at_joins(frames_zero, ranges_zero, fps, cuts=(80,))
    assert out_zero[60][0] == pytest.approx(400.0)


def test_several_joins_mixed_eased_cut_and_small_jump():
    ease_crop_at_joins, join_ease_s, _min_frac = _import_ease()
    ranges = [[0.0, 2.0], [3.5, 5.5], [7.0, 9.0], [10.5, 12.5]]
    fps = 30.0
    # Join 1 at output frame 60: 100 -> 400 (no cut, large move -> eased)
    # Join 2 at output frame 120: 400 -> 750 (cut at source frame 185 inside [165, 210] -> untouched)
    # Join 3 at output frame 180: 750 -> 765 (move 15 <= 0.04 * 608 -> untouched)
    frames_out = _const_source_for_ranges(
        ranges, [100.0, 400.0, 750.0, 765.0], fps, clip_start=0.0, w=608.0
    )

    out = ease_crop_at_joins(frames_out, ranges, fps, cuts=[185], clip_start=0.0)

    # Join 1 eased.
    assert out[59][0] == pytest.approx(100.0)
    assert out[60][0] == pytest.approx(100.0)
    assert out[67][0] == pytest.approx(100.0 + 300.0 * _smoothstep((7 / fps) / join_ease_s), abs=1e-4)
    assert out[75][0] == pytest.approx(400.0)

    # Join 2 preserved as hard cut.
    assert out[119][0] == pytest.approx(400.0)
    assert out[120][0] == pytest.approx(750.0)

    # Join 3 left alone because move is under 4 percent of width.
    assert out[179][0] == pytest.approx(750.0)
    assert out[180][0] == pytest.approx(765.0)


def test_several_joins_all_eased_with_cumulative_offsets():
    ease_crop_at_joins, join_ease_s, _min_frac = _import_ease()
    # Non-uniform kept lengths: 1.33 s, 1.67 s, 1.50 s, 2.00 s at 30 fps -> joins at 40, 90, 135.
    ranges = [[1.0, 2.33], [3.5, 5.17], [6.5, 8.0], [9.0, 11.0]]
    fps = 30.0
    xs = [100.0, 420.0, 740.0, 200.0]
    frames_out = _const_source_for_ranges(ranges, xs, fps, clip_start=1.0, w=608.0)

    out = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=1.0)

    joins = [
        (round(1.33 * fps), 100.0, 420.0),
        (round((1.33 + 1.67) * fps), 420.0, 740.0),
        (round((1.33 + 1.67 + 1.50) * fps), 740.0, 200.0),
    ]
    ease_frames = int(round(join_ease_s * fps))
    assert ease_frames == 15
    for j_idx, x_before, x_after in joins:
        assert out[j_idx - 1][0] == pytest.approx(x_before)
        assert out[j_idx][0] == pytest.approx(x_before)
        for i in range(ease_frames):
            s = _smoothstep((i / fps) / join_ease_s)
            assert out[j_idx + i][0] == pytest.approx(x_before + (x_after - x_before) * s, abs=1e-4)
        assert out[j_idx + ease_frames][0] == pytest.approx(x_after)


def test_range_shorter_than_ease_time():
    ease_crop_at_joins, _ease_s, _min_frac = _import_ease()
    fps = 24.0

    # Short final range: 0.25 s (< JOIN_EASE_S = 0.5 s) == 6 frames.
    ranges_end = [[10.0, 12.0], [13.5, 13.75]]
    frames_end = _const_source_for_ranges(ranges_end, [100.0, 400.0], fps, clip_start=10.0, w=608.0)
    assert len(frames_end) == 54

    out_end = ease_crop_at_joins(frames_end, ranges_end, fps, cuts=(), clip_start=10.0)
    assert len(out_end) == 54
    assert out_end[48][0] == pytest.approx(100.0)
    # Midpoint of 0.25 s range (i = 3, t = 0.125 s, u = 0.5) reaches x = 250.0 (not ~147 from 0.5 s ease).
    assert out_end[51][0] == pytest.approx(250.0, abs=1e-4)
    for i in range(6):
        s = _smoothstep((i / fps) / 0.25)
        assert out_end[48 + i][0] == pytest.approx(100.0 + 300.0 * s, abs=1e-4)

    # Short middle range (0.25 s) must not spill its easing into the following range.
    ranges_mid = [[0.0, 1.0], [2.0, 2.25], [4.0, 6.0]]
    frames_mid = _const_source_for_ranges(ranges_mid, [100.0, 400.0, 700.0], fps, clip_start=0.0, w=608.0)
    assert len(frames_mid) == 78
    # Cut at source frame 72 falls inside removed span [2.25, 4.0] (frames 54..96), so join 2 stays at 700.
    out_mid = ease_crop_at_joins(frames_mid, ranges_mid, fps, cuts=[72], clip_start=0.0)
    assert len(out_mid) == 78
    assert out_mid[24][0] == pytest.approx(100.0)
    assert out_mid[27][0] == pytest.approx(250.0, abs=1e-4)
    for i in range(6):
        s = _smoothstep((i / fps) / 0.25)
        assert out_mid[24 + i][0] == pytest.approx(100.0 + 300.0 * s, abs=1e-4)
    assert out_mid[30][0] == pytest.approx(700.0)


def test_short_middle_range_second_join_starts_from_blended_before():
    ease_crop_at_joins, join_ease_s, _min_frac = _import_ease()
    fps = 20.0
    # Lengths 1.0 s, 0.25 s (< JOIN_EASE_S = 0.5 s), 2.0 s: exact in binary float and exact frame counts (20, 5, 40).
    ranges = [[0.0, 1.0], [2.0, 2.25], [4.0, 6.0]]
    frames_out = _const_source_for_ranges(
        ranges, [100.0, 400.0, 700.0], fps, clip_start=0.0, y=0.0, w=608.0, h=1080.0
    )
    assert len(frames_out) == 65
    assert frames_out[19][0] == pytest.approx(100.0)
    assert frames_out[20][0] == pytest.approx(400.0)
    assert frames_out[24][0] == pytest.approx(400.0)
    assert frames_out[25][0] == pytest.approx(700.0)

    out = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=0.0)
    assert len(out) == 65

    # Join 1 at frame 20 eases over min(0.5, 0.25) = 0.25 s (5 frames: 20..24).
    ease1 = min(join_ease_s, 0.25)
    for i in range(5):
        expected_x = 100.0 + (400.0 - 100.0) * _smoothstep((i / fps) / ease1)
        assert out[20 + i][0] == pytest.approx(expected_x, abs=1e-4)
        assert out[20 + i][1:] == pytest.approx([0.0, 608.0, 1080.0])

    # Frame 24 (last frame before join 2) is partly blended: u = 4/5 = 0.8, s(0.8) = 0.896, x = 368.8.
    blended_before = 100.0 + (400.0 - 100.0) * _smoothstep(4.0 / 5.0)
    assert blended_before == pytest.approx(368.8)
    assert 100.0 < blended_before < 400.0
    assert out[24][0] == pytest.approx(blended_before, abs=1e-4)

    # (a) At the second join (frame 25), the output frame equals the blended output frame before it (not 400, not 100).
    assert out[25][0] == pytest.approx(out[24][0], abs=1e-9)
    assert out[25][0] == pytest.approx(blended_before, abs=1e-4)

    # (b) After the second join, blend runs from blended_before (368.8) to 700.0 over 0.5 s (10 frames: 25..34).
    ease2 = min(join_ease_s, 2.0)
    for i in range(10):
        expected_x = blended_before + (700.0 - blended_before) * _smoothstep((i / fps) / ease2)
        assert out[25 + i][0] == pytest.approx(expected_x, abs=1e-4)
        assert out[25 + i][1:] == pytest.approx([0.0, 608.0, 1080.0])
    # Exact midpoint i = 5 (u = 0.5): 368.8 + (700 - 368.8) * 0.5 = 534.4 (not 550.0).
    assert out[30][0] == pytest.approx(534.4, abs=1e-4)
    for k in range(35, len(out)):
        assert out[k] == pytest.approx([700.0, 0.0, 608.0, 1080.0])

    # (c) No two consecutive output frames differ in x by more than the largest step allowed by the smoothstep.
    max_step_1 = _max_smoothstep_step(400.0 - 100.0, ease1, fps)
    max_step_2 = _max_smoothstep_step(700.0 - blended_before, ease2, fps)
    for k in range(24):
        assert abs(out[k + 1][0] - out[k][0]) <= max_step_1 + 1e-4
    for k in range(24, len(out) - 1):
        assert abs(out[k + 1][0] - out[k][0]) <= max_step_2 + 1e-4
    overall_max_step = max(max_step_1, max_step_2)
    for k in range(len(out) - 1):
        assert abs(out[k + 1][0] - out[k][0]) <= overall_max_step + 1e-4


def test_consecutive_short_middle_ranges_chain_blended_before():
    ease_crop_at_joins, join_ease_s, _min_frac = _import_ease()
    fps = 32.0
    # Lengths 1.0 s, 0.125 s, 0.25 s, 2.0 s: exact in binary float and exact frame counts (32, 4, 8, 64).
    ranges = [[0.0, 1.0], [2.0, 2.125], [3.0, 3.25], [4.0, 6.0]]
    frames_out = _const_source_for_ranges(
        ranges, [100.0, 400.0, 700.0, 200.0], fps, clip_start=0.0, y=0.0, w=608.0, h=1080.0
    )
    assert len(frames_out) == 108

    out = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=0.0)
    assert len(out) == 108

    # Join 1 at frame 32 over 0.125 s (4 frames: 32..35): 100 -> 400.
    ease1 = min(join_ease_s, 0.125)
    for i in range(4):
        assert out[32 + i][0] == pytest.approx(100.0 + 300.0 * _smoothstep((i / fps) / ease1), abs=1e-4)
    before2 = 100.0 + 300.0 * _smoothstep(3.0 / 4.0)  # 353.125 exact
    assert before2 == pytest.approx(353.125)
    assert out[35][0] == pytest.approx(before2, abs=1e-4)

    # Join 2 at frame 36 over 0.25 s (8 frames: 36..43): 353.125 -> 700.
    assert out[36][0] == pytest.approx(out[35][0], abs=1e-9)
    ease2 = min(join_ease_s, 0.25)
    for i in range(8):
        expected_x = before2 + (700.0 - before2) * _smoothstep((i / fps) / ease2)
        assert out[36 + i][0] == pytest.approx(expected_x, abs=1e-4)
    before3 = before2 + (700.0 - before2) * _smoothstep(7.0 / 8.0)  # 685.09521484375 exact
    assert before3 == pytest.approx(685.09521484375)
    assert out[43][0] == pytest.approx(before3, abs=1e-4)

    # Join 3 at frame 44 over 0.5 s (16 frames: 44..59): 685.09521484375 -> 200.
    assert out[44][0] == pytest.approx(out[43][0], abs=1e-9)
    ease3 = min(join_ease_s, 2.0)
    for i in range(16):
        expected_x = before3 + (200.0 - before3) * _smoothstep((i / fps) / ease3)
        assert out[44 + i][0] == pytest.approx(expected_x, abs=1e-4)
    for k in range(60, len(out)):
        assert out[k] == pytest.approx([200.0, 0.0, 608.0, 1080.0])

    # Max smoothstep step holds in every ease window and overall (no hard step at any join).
    max_step_1 = _max_smoothstep_step(400.0 - 100.0, ease1, fps)
    max_step_2 = _max_smoothstep_step(700.0 - before2, ease2, fps)
    max_step_3 = _max_smoothstep_step(200.0 - before3, ease3, fps)
    for k in range(35):
        assert abs(out[k + 1][0] - out[k][0]) <= max_step_1 + 1e-4
    for k in range(35, 43):
        assert abs(out[k + 1][0] - out[k][0]) <= max_step_2 + 1e-4
    for k in range(43, len(out) - 1):
        assert abs(out[k + 1][0] - out[k][0]) <= max_step_3 + 1e-4


def test_short_middle_range_second_join_skipped_when_within_threshold_of_blended_before():
    ease_crop_at_joins, join_ease_s, min_frac = _import_ease()
    fps = 20.0
    crop_w = 608.0
    ranges = [[0.0, 1.0], [2.0, 2.25], [4.0, 6.0]]
    # Join 1 eases 100 -> 400 over 0.25 s, ending at blended x = 368.8 on frame 24.
    # Range 2 has x = 350.0:
    # - move from blended 368.8 is 18.8 <= 0.04 * 608 = 24.32 (join 2 left alone)
    # - move from un-eased 400.0 would be 50.0 > 24.32 (would wrongly ease if input frame were read)
    frames_out = _const_source_for_ranges(
        ranges, [100.0, 400.0, 350.0], fps, clip_start=0.0, y=0.0, w=crop_w, h=1080.0
    )
    assert len(frames_out) == 65

    blended_before = 100.0 + (400.0 - 100.0) * _smoothstep(4.0 / 5.0)
    assert abs(350.0 - blended_before) <= min_frac * crop_w
    assert abs(350.0 - 400.0) > min_frac * crop_w

    out = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=0.0)
    assert len(out) == 65

    # Join 1 is eased across frames 20..24.
    ease1 = min(join_ease_s, 0.25)
    for i in range(5):
        expected_x = 100.0 + (400.0 - 100.0) * _smoothstep((i / fps) / ease1)
        assert out[20 + i][0] == pytest.approx(expected_x, abs=1e-4)
    assert out[24][0] == pytest.approx(blended_before, abs=1e-4)

    # Join 2 at frame 25 is left alone at 350.0 because its move from 368.8 is within threshold.
    for k in range(25, len(out)):
        assert out[k] == pytest.approx([350.0, 0.0, crop_w, 1080.0])


def test_short_middle_range_second_join_eased_when_move_from_blended_exceeds_threshold():
    ease_crop_at_joins, join_ease_s, min_frac = _import_ease()
    fps = 20.0
    crop_w = 608.0
    ranges = [[0.0, 1.0], [2.0, 2.25], [4.0, 6.0]]
    # Join 1 eases 100 -> 400 over 0.25 s, ending at blended x = 368.8 on frame 24.
    # Range 2 has x = 410.0:
    # - move from un-eased 400.0 is 10.0 <= 24.32 (would wrongly skip join 2 if un-eased input were read)
    # - move from blended 368.8 is 41.2 > 24.32 (must ease join 2 from 368.8 to 410.0)
    frames_out = _const_source_for_ranges(
        ranges, [100.0, 400.0, 410.0], fps, clip_start=0.0, y=0.0, w=crop_w, h=1080.0
    )
    assert len(frames_out) == 65

    blended_before = 100.0 + (400.0 - 100.0) * _smoothstep(4.0 / 5.0)
    assert abs(410.0 - 400.0) <= min_frac * crop_w
    assert abs(410.0 - blended_before) > min_frac * crop_w

    out = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=0.0)
    assert len(out) == 65

    assert out[24][0] == pytest.approx(blended_before, abs=1e-4)
    assert out[25][0] == pytest.approx(out[24][0], abs=1e-9)

    ease2 = min(join_ease_s, 2.0)
    for i in range(10):
        expected_x = blended_before + (410.0 - blended_before) * _smoothstep((i / fps) / ease2)
        assert out[25 + i][0] == pytest.approx(expected_x, abs=1e-4)
    for k in range(35, len(out)):
        assert out[k] == pytest.approx([410.0, 0.0, crop_w, 1080.0])

    max_step_2 = _max_smoothstep_step(410.0 - blended_before, ease2, fps)
    for k in range(24, len(out) - 1):
        assert abs(out[k + 1][0] - out[k][0]) <= max_step_2 + 1e-4


def test_noop_cases_return_unchanged_copy():
    ease_crop_at_joins, _ease_s, _min_frac = _import_ease()

    # Empty input.
    empty: list[list[float]] = []
    out_empty = ease_crop_at_joins(empty, [[0.0, 2.0], [3.5, 6.0]], 30.0)
    assert out_empty == []
    assert out_empty is not empty

    # One range (even if the trajectory contains a step inside that single range).
    one_range_frames = [[100.0, 0.0, 608.0, 1080.0]] * 30 + [[400.0, 0.0, 608.0, 1080.0]] * 30
    out_one = ease_crop_at_joins(one_range_frames, [[10.0, 12.0]], 30.0, clip_start=10.0)
    assert out_one == one_range_frames
    assert out_one is not one_range_frames
    assert all(a is not b for a, b in zip(out_one, one_range_frames))

    # Empty ranges.
    out_no_ranges = ease_crop_at_joins(one_range_frames, [], 30.0)
    assert out_no_ranges == one_range_frames
    assert out_no_ranges is not one_range_frames
    assert all(a is not b for a, b in zip(out_no_ranges, one_range_frames))

    # fps <= 0 (0 and negative).
    two_ranges = [[0.0, 1.0], [2.5, 3.5]]
    for bad_fps in (0.0, -30.0):
        out_bad = ease_crop_at_joins(one_range_frames, two_ranges, bad_fps)
        assert out_bad == one_range_frames
        assert out_bad is not one_range_frames
        assert all(a is not b for a, b in zip(out_bad, one_range_frames))


def test_input_not_mutated_and_preserves_length_and_format():
    ease_crop_at_joins, _ease_s, _min_frac = _import_ease()
    ranges = [[10.0, 12.0], [13.5, 16.0]]
    fps = 30.0
    frames_out = _const_source_for_ranges(
        ranges, [100.0, 400.0], fps, clip_start=10.0, y=12.5, w=608.0, h=1080.0
    )
    snapshot = copy.deepcopy(frames_out)

    eased = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=10.0)

    assert frames_out == snapshot
    assert eased is not frames_out
    assert isinstance(eased, list)
    assert len(eased) == len(frames_out)
    for orig, new in zip(frames_out, eased):
        assert type(new) is type(orig)
        assert len(new) == len(orig) == 4
        assert new is not orig

    # Mutating the returned frames must not affect the original input.
    eased[0][0] = -999.0
    eased[60][0] = -888.0
    eased[-1][0] = -777.0
    assert frames_out == snapshot


# ---------------------------------------------------------------------------
# Render integration helpers and tests
# ---------------------------------------------------------------------------


class _ScriptedCameraStage(queue.Stage):
    """Writes a deterministic source-window trajectory given a frame builder callback."""

    name = "camera"
    schema_version = 1

    def __init__(self, build_fn):
        self._build_fn = build_fn
        self.written: dict[str, dict] = {}

    def run(self, ctx):
        plan = ctx.prior["autoclip"]
        probe = ctx.prior["ingest"]["probe"]
        sw, sh = probe["width"], probe["height"]
        crop_w = sh * 9 / 16
        trajs: dict[str, str] = {}
        for i in plan["order"]:
            u = plan["units"][str(i)]
            u_start = float(u["segments"][0]["start"])
            u_end = float(u["segments"][0]["end"])
            n = int(round((u_end - u_start) * FPS)) + FPS * 2
            frames, cuts = self._build_fn(u_start, u_end, n, sw, sh, crop_w)
            traj = {"fps": FPS, "frames": frames, "cuts": list(cuts), "punches": []}
            tp = ctx.job_dir / f"traj_{i}.json"
            tp.write_text(json.dumps(traj))
            trajs[str(i)] = str(tp)
            self.written[str(i)] = traj
        return {"trajectories": trajs}


def _panning_across_two_pauses(
    *,
    cut_in_first_pause: bool = False,
    cut_source_times: list[float] | None = None,
    offset_s: float = 0.0,
):
    """Smooth pan across pause 1 [5.0, 7.0] + offset_s (x: 100 -> 460) and pause 2 [13.0, 14.5] + offset_s (x: 460 -> 760)."""
    p1_a = 5.0 + offset_s
    p1_b = 6.9 + offset_s
    p2_a = 13.0 + offset_s
    p2_b = 14.4 + offset_s

    def _build(u_start, _u_end, n, _sw, sh, crop_w):
        frames: list[list[float]] = []
        for idx in range(n):
            t_src = u_start + idx / FPS
            if t_src <= p1_a:
                x = 100.0
            elif t_src < p1_b:
                x = 100.0 + (460.0 - 100.0) * ((t_src - p1_a) / (p1_b - p1_a))
            elif t_src <= p2_a:
                x = 460.0
            elif t_src < p2_b:
                x = 460.0 + (760.0 - 460.0) * ((t_src - p2_a) / (p2_b - p2_a))
            else:
                x = 760.0
            frames.append([x, 0.0, crop_w, float(sh)])
        if cut_source_times is not None:
            cuts = [int(round((t_cut - u_start) * FPS)) for t_cut in cut_source_times]
        elif cut_in_first_pause:
            cuts = [int(round((6.0 + offset_s - u_start) * FPS))]
        else:
            cuts = []
        return frames, cuts

    return _build


def _shifted_tightened_words(unit_start: float) -> list[dict]:
    """Shift _tightened_words() (which starts at 2.00 s) so the first word starts at unit_start."""
    shift = unit_start - 2.0
    return [
        {
            **w,
            "start": round(float(w["start"]) + shift, 4),
            "end": round(float(w["end"]) + shift, 4),
        }
        for w in _tightened_words()
    ]


def _step_at_source_times(steps: list[tuple[float, float]]):
    """Piecewise constant x(t_src) trajectory with no camera cuts."""

    def _build(u_start, _u_end, n, _sw, sh, crop_w):
        frames: list[list[float]] = []
        for idx in range(n):
            t_src = u_start + idx / FPS
            x = steps[0][1]
            for t_step, x_val in steps:
                if t_src >= t_step - 1e-9:
                    x = x_val
            frames.append([x, 0.0, crop_w, float(sh)])
        return frames, []

    return _build


def _extract_cmd_file_texts(cmd: list[str], home: Path) -> list[str]:
    texts: list[str] = []
    seen: set[Path] = set()
    for tok in cmd:
        for m in re.finditer(r"sendcmd=f='([^']+)'", tok):
            raw_path = m.group(1).replace(r"\:", ":")
            p = Path(raw_path)
            if p.exists() and p not in seen:
                seen.add(p)
                texts.append(p.read_text(encoding="utf-8"))
    if not texts:
        for p in sorted(home.rglob("*.cmd")):
            if p not in seen:
                seen.add(p)
                texts.append(p.read_text(encoding="utf-8"))
    return texts


def _render_autoclip_capture(
    work_dir: Path,
    words: list[dict],
    clips: list[dict],
    *,
    autoclip_opts: dict,
    duration_s: float,
    camera_stage: _ScriptedCameraStage,
    scenes: list[float] | None = None,
) -> dict:
    """Run AutoclipStage -> camera_stage -> RenderStage with mocked ffmpeg, capturing ffmpeg args and crop .cmd text."""
    work_dir.mkdir(parents=True, exist_ok=True)
    home = work_dir / "home"
    mp = pytest.MonkeyPatch()
    mp.setenv("PUBLIKCLIP_HOME", str(home))
    mp.setattr(llm_mod, "make_client", lambda *a, **k: _FakeSpokenClient())
    mp.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    mp.setattr(ffmpeg_bin, "ffmpeg", lambda: "ffmpeg")
    mp.setattr(ffmpeg_bin, "supports_captions", lambda: True)
    mp.setattr(renderer, "_vt_checked", None)
    mp.setattr(
        renderer,
        "verify_output",
        lambda _out, expected_dur, *_a, **_k: {
            "ok": True,
            "streams": True,
            "duration": float(expected_dur),
            "width": 1080,
            "height": 1920,
        },
    )

    ffmpeg_cmds: list[list[str]] = []
    crop_cmd_texts: list[str] = []
    real_run = subprocess.run

    def fake_run(cmd, *a, **kw):
        if isinstance(cmd, (list, tuple)) and cmd and "ffmpeg" in Path(str(cmd[0])).name.lower():
            str_cmd = [str(x) for x in cmd]
            target = str_cmd[-1]
            if target.endswith(".mp4"):
                ffmpeg_cmds.append(str_cmd)
                crop_cmd_texts.extend(_extract_cmd_file_texts(str_cmd, home))
            if target and not target.startswith("-") and target != "-":
                p = Path(target)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"fake-video")
            is_pcm = "f32le" in str_cmd
            empty = b"" if is_pcm else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=empty, stderr=empty)
        return real_run(cmd, *a, **kw)

    mp.setattr(subprocess, "run", fake_run)
    try:
        media = work_dir / "source.mp4"
        media.write_bytes(b"fake-source")
        curves = work_dir / "curves.json"
        curves.write_text(json.dumps(build_curves(words, duration_s)))
        opts = {
            "min_length_s": 8.0,
            "max_clips": 1,
            "two_layer_share": 0.0,
            "length_bucket": "15-25",
            "caption_presets": ["beast"],
            "brief_text": BRIEF_TEXT,
            "paid_campaign": False,  # HS2: non-empty brief_text implies paid_campaign unless False.
            **autoclip_opts,
        }
        settings = config.Settings(profile="autoclip", autoclip=opts)
        job = queue.create_job("file", str(media), json.dumps(settings.to_json()))
        if scenes is not None:
            (job.dir / "scenes.json").write_text(json.dumps(list(scenes)), encoding="utf-8")
        word_end = float(words[-1]["end"])
        stages = [
            _FixedStage(
                "ingest",
                {
                    "media_path": str(media),
                    "title": "Game Show Live",
                    "probe": {"duration_sec": duration_s, "width": SRC_W, "height": SRC_H},
                },
            ),
            _FixedStage(
                "asr",
                {
                    "mode": "speech",
                    "segments": [{"start": 0.0, "end": word_end, "words": words}],
                    "word_count": len(words),
                },
            ),
            _FixedStage(
                "diarize",
                {"segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}]},
            ),
            _FixedStage("events", {"timeline": [], "curves_path": str(curves)}),
            _FixedStage(
                "candidates",
                {
                    "candidates": [
                        {"start": c["start"], "end": c["end"], "curve_score": 0.85, "channel_scores": {}}
                        for c in clips
                    ]
                },
            ),
            _FixedStage("score", {"clips": clips}),
            AutoclipStage(),
            camera_stage,
            RenderStage(),
        ]
        stage_results = queue.run_stages(job, stages, lambda *_a: None)
        autoclip_data = stage_results["autoclip"]
        uid = str(autoclip_data["order"][0])
        unit = autoclip_data["units"][uid]
        return {
            "job": job,
            "job_dir": home / "jobs" / job.id,
            "unit": unit,
            "traj": camera_stage.written[uid],
            "ffmpeg_cmds": ffmpeg_cmds,
            "crop_cmd_texts": crop_cmd_texts,
        }
    finally:
        mp.undo()


def _parse_crop_x_commands(cmd_text: str) -> list[tuple[float, int]]:
    out: list[tuple[float, int]] = []
    for line in cmd_text.splitlines():
        m = re.match(r"^\s*([0-9.]+)\s+crop@\S+\s+x\s+(-?\d+)\s*;?\s*$", line)
        if m:
            out.append((float(m.group(1)), int(m.group(2))))
    return out


def _x_at(x_cmds: list[tuple[float, int]], t: float) -> int:
    val = x_cmds[0][1]
    for ts, x in x_cmds:
        if ts <= t + 1e-4:
            val = x
        else:
            break
    return val


def test_render_tightened_unit_crop_commands_ease_at_joins_instead_of_stepping(tmp_path):
    words = _tightened_words()
    cam = _ScriptedCameraStage(_panning_across_two_pauses(cut_in_first_pause=False))
    res = _render_autoclip_capture(
        tmp_path / "tight_pan",
        words,
        [_score_clip(2.00, 26.00)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        duration_s=30.0,
        camera_stage=cam,
    )

    ranges = res["unit"]["keep_ranges"]
    assert len(ranges) == 3
    assert res["unit"]["tightening"]["cuts_n"] == 2
    assert len(res["crop_cmd_texts"]) == 1

    x_cmds = _parse_crop_x_commands(res["crop_cmd_texts"][0])
    assert x_cmds

    join1_t = ranges[0][1] - ranges[0][0]
    join2_t = join1_t + (ranges[1][1] - ranges[1][0])

    for join_t, x_before, x_after in ((join1_t, 100, 460), (join2_t, 460, 760)):
        # Crop does not step at the join frame.
        assert _x_at(x_cmds, join_t - 1.0 / FPS) == x_before
        assert _x_at(x_cmds, join_t) == x_before

        # Smooth intermediate commands appear across the 0.5 s ease window.
        in_window = [
            (ts, xv)
            for ts, xv in x_cmds
            if join_t - 1e-4 <= ts <= join_t + 0.5 + 1.5 / FPS
        ]
        intermediate_xs = [xv for _ts, xv in in_window if x_before < xv < x_after]
        assert len(intermediate_xs) >= 5, f"expected eased ramp at join {join_t}s, got {in_window}"
        assert all(a <= b for a, b in zip(intermediate_xs, intermediate_xs[1:]))

        # Midpoint around join_t + 0.25 s is near the halfway x value.
        mid_expected = (x_before + x_after) / 2.0
        assert abs(_x_at(x_cmds, join_t + 0.25) - mid_expected) <= 60.0

        # No single step across the join approaches the raw un-eased jump.
        seq_xs = [x_before] + [xv for _ts, xv in in_window]
        max_step = max(abs(b - a) for a, b in zip(seq_xs, seq_xs[1:]))
        assert max_step <= 80, f"stepped crop ({max_step} px) at join {join_t}s: {in_window}"

        # Reaches the tracked target once the 0.5 s ease finishes.
        assert _x_at(x_cmds, join_t + 0.5 + 1.0 / FPS) == x_after


def _assert_join_eased(
    x_cmds: list[tuple[float, int]],
    join_t: float,
    x_before: int,
    x_after: int,
) -> None:
    """Assert that sendcmd x commands ease smoothly across join_t rather than stepping."""
    assert _x_at(x_cmds, join_t - 1.0 / FPS) == x_before
    assert _x_at(x_cmds, join_t) == x_before

    in_window = [
        (ts, xv)
        for ts, xv in x_cmds
        if join_t - 1e-4 <= ts <= join_t + 0.5 + 1.5 / FPS
    ]
    lo, hi = min(x_before, x_after), max(x_before, x_after)
    intermediate_xs = [xv for _ts, xv in in_window if lo < xv < hi]
    assert len(intermediate_xs) >= 5, f"expected eased ramp at join {join_t}s, got {in_window}"
    if x_after > x_before:
        assert all(a <= b for a, b in zip(intermediate_xs, intermediate_xs[1:]))
    else:
        assert all(a >= b for a, b in zip(intermediate_xs, intermediate_xs[1:]))

    mid_expected = (x_before + x_after) / 2.0
    assert abs(_x_at(x_cmds, join_t + 0.25) - mid_expected) <= 60.0

    seq_xs = [x_before] + [xv for _ts, xv in in_window]
    max_step = max(abs(b - a) for a, b in zip(seq_xs, seq_xs[1:]))
    assert max_step <= 80, f"stepped crop ({max_step} px) at join {join_t}s: {in_window}"

    assert _x_at(x_cmds, join_t + 0.5 + 1.0 / FPS) == x_after


def _assert_join_not_eased(
    x_cmds: list[tuple[float, int]],
    join_t: float,
    x_before: int,
    x_after: int,
) -> None:
    """Assert that sendcmd x commands jump directly at join_t without easing."""
    assert _x_at(x_cmds, join_t - 1.0 / FPS) == x_before
    assert _x_at(x_cmds, join_t) == x_after
    lo, hi = min(x_before, x_after), max(x_before, x_after)
    intermediate_xs = [
        xv
        for ts, xv in x_cmds
        if join_t - 1e-4 <= ts <= join_t + 0.5 + 1.5 / FPS and lo < xv < hi
    ]
    assert intermediate_xs == [], (
        f"expected hard step at join {join_t}s, got intermediates {intermediate_xs}"
    )
    assert _x_at(x_cmds, join_t + 0.25) == x_after
    assert _x_at(x_cmds, join_t + 0.5 + 1.0 / FPS) == x_after


def test_render_tightened_unit_eases_when_trajectory_cuts_have_index_in_removed_span_without_shot_changes(
    tmp_path,
):
    words = _tightened_words()
    cam = _ScriptedCameraStage(_panning_across_two_pauses(cut_in_first_pause=True))
    res = _render_autoclip_capture(
        tmp_path / "tight_traj_cut_no_shot_change",
        words,
        [_score_clip(2.00, 26.00)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        duration_s=30.0,
        camera_stage=cam,
    )

    ranges = res["unit"]["keep_ranges"]
    assert len(ranges) == 3
    assert len(res["crop_cmd_texts"]) == 1

    # Confirm the trajectory cuts list genuinely has an index inside the first removed span.
    u_start = float(res["unit"]["start"])
    lo_idx = int(round((ranges[0][1] - u_start) * FPS))
    hi_idx = int(round((ranges[1][0] - u_start) * FPS))
    assert any(lo_idx < c < hi_idx for c in res["traj"]["cuts"])

    x_cmds = _parse_crop_x_commands(res["crop_cmd_texts"][0])
    join1_t = ranges[0][1] - ranges[0][0]
    join2_t = join1_t + (ranges[1][1] - ranges[1][0])

    # No shot change data exists for the unit: trajectory cuts alone must not block easing.
    _assert_join_eased(x_cmds, join1_t, 100, 460)
    _assert_join_eased(x_cmds, join2_t, 460, 760)


def test_render_tightened_unit_eases_when_trajectory_cuts_have_tracker_flicker_in_removed_spans(
    tmp_path,
):
    words = _tightened_words()
    # Mirrors real-footage tracker jumps [135, 309, 313, 481, 491]: flicker pair 4 frames apart
    # inside pause 1 (5.80 s and 5.96 s at 25 fps), another inside pause 2 (13.76 s), plus
    # jumps outside removed spans, with no shot change data supplied to the job.
    cam = _ScriptedCameraStage(
        _panning_across_two_pauses(cut_source_times=[3.20, 5.80, 5.96, 13.76, 18.00, 18.40])
    )
    res = _render_autoclip_capture(
        tmp_path / "tight_tracker_flicker",
        words,
        [_score_clip(2.00, 26.00)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        duration_s=30.0,
        camera_stage=cam,
    )

    ranges = res["unit"]["keep_ranges"]
    assert len(ranges) == 3
    assert len(res["crop_cmd_texts"]) == 1

    u_start = float(res["unit"]["start"])
    traj_cuts = res["traj"]["cuts"]
    assert len(traj_cuts) == 6
    p1_lo = int(round((ranges[0][1] - u_start) * FPS))
    p1_hi = int(round((ranges[1][0] - u_start) * FPS))
    p1_cuts = [c for c in traj_cuts if p1_lo < c < p1_hi]
    assert len(p1_cuts) == 2 and p1_cuts[1] - p1_cuts[0] == 4
    p2_lo = int(round((ranges[1][1] - u_start) * FPS))
    p2_hi = int(round((ranges[2][0] - u_start) * FPS))
    assert any(p2_lo < c < p2_hi for c in traj_cuts)

    x_cmds = _parse_crop_x_commands(res["crop_cmd_texts"][0])
    join1_t = ranges[0][1] - ranges[0][0]
    join2_t = join1_t + (ranges[1][1] - ranges[1][0])

    _assert_join_eased(x_cmds, join1_t, 100, 460)
    _assert_join_eased(x_cmds, join2_t, 460, 760)


def test_ease_crop_at_joins_signature_preserved():
    ease_crop_at_joins, _ease_s, _min_frac = _import_ease()
    sig = inspect.signature(ease_crop_at_joins)
    assert list(sig.parameters.keys()) == ["frames_out", "ranges", "fps", "cuts", "clip_start"]
    assert sig.parameters["cuts"].default == ()
    assert sig.parameters["clip_start"].default == 0.0


def test_section1_real_footage_case_no_shot_change_eases_and_shot_change_exempts():
    """Function-level verification of the real-footage finding from ROUND-SPEC section 1:
    removed span 1105.407..1107.248 (1.841 s), 21.9 percent crop-width step, tracker jumps
    [135, 309, 313, 481, 491] vs a real shot change at 1106.0."""
    ease_crop_at_joins, join_ease_s, _min_frac = _import_ease()
    fps = 25.0
    clip_start = 1094.007
    ranges = [[1094.007, 1105.407], [1107.248, 1120.0]]
    crop_w = 608.0
    x0 = 200.0
    x1 = x0 + 0.219 * crop_w  # 21.9 percent of crop width (~133.152 px)

    frames_out = _const_source_for_ranges(
        ranges, [x0, x1], fps, clip_start=clip_start, y=0.0, w=crop_w, h=1080.0
    )
    # Locate the raw step index in frames_out.
    step_idx = next(i for i in range(1, len(frames_out)) if frames_out[i][0] > x0 + 1.0)
    assert frames_out[step_idx - 1][0] == pytest.approx(x0)
    assert frames_out[step_idx][0] == pytest.approx(x1)

    # Confirm the real-footage tracker jumps [135, 309, 313, 481, 491] have 309 and 313 inside
    # the removed span [1105.407, 1107.248] relative to clip_start at 25 fps.
    span_lo = (1105.407 - clip_start) * fps
    span_hi = (1107.248 - clip_start) * fps
    tracker_cuts = [135, 309, 313, 481, 491]
    assert [c for c in tracker_cuts if span_lo < c < span_hi] == [309, 313]

    # Case 1: No shot change in the removed span (tracker jumps are NOT passed to ease_crop_at_joins).
    out_eased = ease_crop_at_joins(frames_out, ranges, fps, cuts=(), clip_start=clip_start)
    ease_frames = int(round(join_ease_s * fps))
    window_xs = [out_eased[k][0] for k in range(step_idx - 1, step_idx + ease_frames + 2)]
    intermediate = [xv for xv in window_xs if x0 + 1.0 < xv < x1 - 1.0]
    assert len(intermediate) >= 8
    assert all(a <= b + 1e-9 for a, b in zip(window_xs, window_xs[1:]))
    max_step = max(abs(b - a) for a, b in zip(window_xs, window_xs[1:]))
    assert max_step < (x1 - x0) * 0.25
    assert out_eased[step_idx + ease_frames + 1][0] == pytest.approx(x1)

    # Default cuts (no shot change data at all) produces the same eased trajectory.
    out_default = ease_crop_at_joins(frames_out, ranges, fps, clip_start=clip_start)
    assert out_default == out_eased

    # Case 2: Shot change at 1106.0 inside the removed span, converted to a frame index relative
    # to clip_start at fps -> join is NOT eased.
    shot_change_idx = int(round((1106.0 - clip_start) * fps))
    assert span_lo < shot_change_idx < span_hi
    out_with_shot = ease_crop_at_joins(
        frames_out, ranges, fps, cuts=[shot_change_idx], clip_start=clip_start
    )
    assert out_with_shot == frames_out
    assert out_with_shot[step_idx - 1][0] == pytest.approx(x0)
    assert out_with_shot[step_idx][0] == pytest.approx(x1)

    # Case 3: Shot changes only outside the removed span (at 1100.0 and 1112.0) -> join IS eased.
    outside_shot_indices = [int(round((t - clip_start) * fps)) for t in (1100.0, 1112.0)]
    out_outside = ease_crop_at_joins(
        frames_out, ranges, fps, cuts=outside_shot_indices, clip_start=clip_start
    )
    assert out_outside == out_eased


def test_faked_render_restores_vt_checked_and_does_not_poison_later_probe(tmp_path, monkeypatch):
    """Section 2 regression guard: faked subprocess.run renders must restore renderer._vt_checked
    so a later videotoolbox_available() call in the same session still runs a real probe."""
    monkeypatch.setattr(renderer, "_vt_checked", None)
    before = renderer._vt_checked
    assert before is None

    words = _tightened_words()
    cam = _ScriptedCameraStage(_panning_across_two_pauses(cut_in_first_pause=False))
    _render_autoclip_capture(
        tmp_path / "vt_no_leak",
        words,
        [_score_clip(2.00, 26.00)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        duration_s=30.0,
        camera_stage=cam,
    )

    assert renderer._vt_checked == before

    probe_calls: list[list[str]] = []

    def failing_vt_probe(cmd, *a, **kw):
        probe_calls.append([str(x) for x in cmd])
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"no videotoolbox")

    monkeypatch.setattr(ffmpeg_bin, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", failing_vt_probe)
    assert renderer.videotoolbox_available() is False
    assert len(probe_calls) == 1
    assert "h264_videotoolbox" in probe_calls[0]


@pytest.mark.parametrize("initial", [False, True])
def test_faked_render_preserves_existing_vt_checked_value(tmp_path, monkeypatch, initial):
    """Section 2 regression guard: whatever value renderer._vt_checked held before a faked render
    is restored afterwards."""
    monkeypatch.setattr(renderer, "_vt_checked", initial)
    before = renderer._vt_checked

    words = _tightened_words()
    cam = _ScriptedCameraStage(_panning_across_two_pauses(cut_in_first_pause=False))
    _render_autoclip_capture(
        tmp_path / f"vt_preserve_{initial}",
        words,
        [_score_clip(2.00, 26.00)],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        duration_s=30.0,
        camera_stage=cam,
    )

    assert renderer._vt_checked is before


def test_render_one_range_unit_keeps_same_crop_commands_and_ffmpeg_args(tmp_path):
    words, end_t = _clean_four_sentences(2.0)
    clips = [_score_clip(2.0, round(end_t + 0.2, 4))]
    step_builder = _step_at_source_times([(0.0, 80.0), (10.0, 780.0)])

    res_off = _render_autoclip_capture(
        tmp_path / "one_range_off",
        copy.deepcopy(words),
        copy.deepcopy(clips),
        autoclip_opts={"tighten": False},
        duration_s=24.0,
        camera_stage=_ScriptedCameraStage(step_builder),
    )
    res_on = _render_autoclip_capture(
        tmp_path / "one_range_on",
        copy.deepcopy(words),
        copy.deepcopy(clips),
        autoclip_opts={"tighten": True},
        duration_s=24.0,
        camera_stage=_ScriptedCameraStage(step_builder),
    )

    assert res_on["unit"]["tightening"]["cuts_n"] == 0
    assert len(res_on["unit"]["keep_ranges"]) == 1
    assert res_off["crop_cmd_texts"]
    assert res_on["crop_cmd_texts"] == res_off["crop_cmd_texts"]

    x_cmds = _parse_crop_x_commands(res_on["crop_cmd_texts"][0])
    assert x_cmds == [(0.0, 80), (8.0, 780)]

    run_dirs = [tmp_path / "one_range_off", tmp_path / "one_range_on"]
    job_dirs = [res_off["job_dir"], res_on["job_dir"]]
    cmds_off = _normalise_ffmpeg_args(res_off["ffmpeg_cmds"], job_dirs, run_dirs)
    cmds_on = _normalise_ffmpeg_args(res_on["ffmpeg_cmds"], job_dirs, run_dirs)
    assert cmds_off
    assert cmds_on == cmds_off


def test_render_tightening_off_gives_same_crop_commands_as_before(tmp_path):
    words = _tightened_words()
    step_builder = _step_at_source_times([(0.0, 100.0), (5.0, 460.0), (13.0, 760.0)])
    cam = _ScriptedCameraStage(step_builder)
    res = _render_autoclip_capture(
        tmp_path / "tighten_off",
        words,
        [_score_clip(2.00, 26.00)],
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        duration_s=30.0,
        camera_stage=cam,
    )

    assert res["unit"].get("keep_ranges") is None
    assert len(res["crop_cmd_texts"]) == 1

    boxes = renderer.crop_boxes(res["traj"]["frames"], SRC_W, SRC_H)
    expected_lines = [
        line.replace("crop@c ", "crop@c0 ")
        for line in renderer.sendcmd_lines(boxes, FPS)
    ]
    actual_lines = [line for line in res["crop_cmd_texts"][0].splitlines() if line.strip()]
    assert actual_lines == expected_lines

    x_cmds = _parse_crop_x_commands(res["crop_cmd_texts"][0])
    assert x_cmds == [(0.0, 100), (3.0, 460), (11.0, 760)]


# ---------------------------------------------------------------------------
# Render-path tests for tightened units starting well after source time 0
# ---------------------------------------------------------------------------


def _render_nonzero_start_unit(
    work_dir: Path,
    unit_start: float,
    *,
    scenes: list[float] | None,
) -> tuple[dict, list[tuple[float, int]], float, float]:
    """Render a tightened 2-join unit shifted to start at unit_start with job scenes data."""
    words = _shifted_tightened_words(unit_start)
    shift = unit_start - 2.0
    cam = _ScriptedCameraStage(_panning_across_two_pauses(offset_s=shift))
    res = _render_autoclip_capture(
        work_dir,
        words,
        [_score_clip(unit_start, round(unit_start + 24.0, 4))],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        duration_s=round(unit_start + 30.0, 4),
        camera_stage=cam,
        scenes=scenes,
    )
    ranges = res["unit"]["keep_ranges"]
    assert float(res["unit"]["start"]) == pytest.approx(unit_start, abs=1e-4)
    assert len(ranges) == 3
    assert len(res["crop_cmd_texts"]) == 1
    assert res["traj"]["cuts"] == []

    x_cmds = _parse_crop_x_commands(res["crop_cmd_texts"][0])
    join1_t = ranges[0][1] - ranges[0][0]
    join2_t = join1_t + (ranges[1][1] - ranges[1][0])
    return res, x_cmds, join1_t, join2_t


@pytest.mark.parametrize("unit_start", [40.0, 1041.636])
def test_render_nonzero_start_shot_change_in_removed_span_not_eased(tmp_path, unit_start):
    shot_t = round(unit_start + 3.8, 4)
    res, x_cmds, join1_t, join2_t = _render_nonzero_start_unit(
        tmp_path / f"nz_removed1_{unit_start}",
        unit_start,
        scenes=[shot_t],
    )
    ranges = res["unit"]["keep_ranges"]
    assert ranges[0][1] < shot_t < ranges[1][0]

    # Join 1 spans the source shot change: hard step preserved without easing.
    _assert_join_not_eased(x_cmds, join1_t, 100, 460)
    # Join 2 has no shot change in its removed span: eases smoothly.
    _assert_join_eased(x_cmds, join2_t, 460, 760)


@pytest.mark.parametrize("unit_start", [40.0, 1041.636])
def test_render_nonzero_start_shot_change_in_second_removed_span_only_skips_second_join(
    tmp_path,
    unit_start,
):
    shot_t = round(unit_start + 11.8, 4)
    res, x_cmds, join1_t, join2_t = _render_nonzero_start_unit(
        tmp_path / f"nz_removed2_{unit_start}",
        unit_start,
        scenes=[shot_t],
    )
    ranges = res["unit"]["keep_ranges"]
    assert ranges[1][1] < shot_t < ranges[2][0]

    # Join 1 has no shot change in its removed span: eases smoothly.
    _assert_join_eased(x_cmds, join1_t, 100, 460)
    # Join 2 spans the source shot change: hard step preserved without easing.
    _assert_join_not_eased(x_cmds, join2_t, 460, 760)


@pytest.mark.parametrize("unit_start", [40.0, 1041.636])
@pytest.mark.parametrize(
    "case",
    [
        "kept_range_0",
        "kept_range_1",
        "kept_range_2",
        "outside_relative_to_zero",
        "outside_plus_unit_start",
    ],
)
def test_render_nonzero_start_shot_change_in_kept_range_or_outside_unit_still_eased(
    tmp_path,
    unit_start,
    case,
):
    if case == "kept_range_0":
        scenes = [round(unit_start + 1.5, 4)]
    elif case == "kept_range_1":
        scenes = [round(unit_start + 7.5, 4)]
    elif case == "kept_range_2":
        scenes = [round(unit_start + 16.0, 4)]
    elif case == "outside_relative_to_zero":
        # Relative offsets of the two removed spans; would land inside them if taken relative to unit_start.
        scenes = [3.8, 11.8]
    else:
        # Shifted by an extra +unit_start; would land inside the removed spans if offset was applied wrongly.
        scenes = [round(2.0 * unit_start + 3.8, 4), round(2.0 * unit_start + 11.8, 4)]

    res, x_cmds, join1_t, join2_t = _render_nonzero_start_unit(
        tmp_path / f"nz_{case}_{unit_start}",
        unit_start,
        scenes=scenes,
    )
    ranges = res["unit"]["keep_ranges"]
    u_start = float(res["unit"]["start"])
    u_end = float(res["unit"]["end"])

    if case == "kept_range_0":
        assert ranges[0][0] < scenes[0] < ranges[0][1]
    elif case == "kept_range_1":
        assert ranges[1][0] < scenes[0] < ranges[1][1]
    elif case == "kept_range_2":
        assert ranges[2][0] < scenes[0] < ranges[2][1]
    elif case == "outside_relative_to_zero":
        assert all(t < u_start for t in scenes)
        assert ranges[0][1] < u_start + scenes[0] < ranges[1][0]
        assert ranges[1][1] < u_start + scenes[1] < ranges[2][0]
    else:
        assert all(t > u_end for t in scenes)
        assert ranges[0][1] < scenes[0] - u_start < ranges[1][0]
        assert ranges[1][1] < scenes[1] - u_start < ranges[2][0]

    _assert_join_eased(x_cmds, join1_t, 100, 460)
    _assert_join_eased(x_cmds, join2_t, 460, 760)


@pytest.mark.parametrize("unit_start", [40.0, 1041.636])
@pytest.mark.parametrize("boundary", ["unit_start", "unit_end", "both"])
def test_render_nonzero_start_shot_change_at_unit_start_or_end_still_eased(
    tmp_path,
    unit_start,
    boundary,
):
    expected_end = round(unit_start + 24.1, 4)
    if boundary == "unit_start":
        scenes = [unit_start]
    elif boundary == "unit_end":
        scenes = [expected_end]
    else:
        scenes = [unit_start, expected_end]

    res, x_cmds, join1_t, join2_t = _render_nonzero_start_unit(
        tmp_path / f"nz_boundary_{boundary}_{unit_start}",
        unit_start,
        scenes=scenes,
    )
    assert float(res["unit"]["start"]) == pytest.approx(unit_start, abs=1e-9)
    assert float(res["unit"]["end"]) == pytest.approx(expected_end, abs=1e-9)

    _assert_join_eased(x_cmds, join1_t, 100, 460)
    _assert_join_eased(x_cmds, join2_t, 460, 760)
