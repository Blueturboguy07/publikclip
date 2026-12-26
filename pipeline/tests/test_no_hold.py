"""Example tests for NH1 to NH5 and NH3b (no frozen picture at all) on Probe.cut_plan.

Written against ROUND-SPEC.md and the public probe contract only.
Test names carry the rule id they verify.
"""

from __future__ import annotations

import numpy as np
import pytest

from publikclip_pipeline.autoclip_profile import probe

FRAME_H = 36
FRAME_W = 64
EPS = 1e-9
MAX_DROP_S = probe.FLASH_MAX_FRAMES / probe.FPS


def _make_shots(shots: list[tuple[int, int]], dtype=np.uint8) -> np.ndarray:
    """Build a (n, 36, 64) synthetic gray frame array from (n_frames, level) shots."""
    if not shots:
        return np.empty((0, FRAME_H, FRAME_W), dtype=dtype)
    parts = [np.full((count, FRAME_H, FRAME_W), level, dtype=dtype) for count, level in shots]
    return np.concatenate(parts, axis=0)


def _insert_flash(frames: np.ndarray, start_frame: int, length: int, level: int) -> np.ndarray:
    """Return a copy of frames with a constant-level flash inserted."""
    out = frames.copy()
    out[start_frame : start_frame + length] = level
    return out


def _make_probe(frames: np.ndarray | None, start: float = 0.0) -> probe.Probe:
    return probe.Probe(media="synthetic.mp4", start=start, frames=frames)


def _expected_flash_drops(flashes: list[tuple[int, int]]) -> list[tuple[float, float]]:
    merged = probe.merge_intervals(
        [(f / probe.FPS, (f + n) / probe.FPS) for f, n in flashes]
    )
    return [(a, b) for a, b in merged if b - a <= MAX_DROP_S + EPS]


def _approx_intervals(actual, expected, tol: float = EPS) -> None:
    assert len(actual) == len(expected), (actual, expected)
    for (a0, a1), (e0, e1) in zip(actual, expected):
        assert abs(a0 - e0) <= tol and abs(a1 - e1) <= tol, (actual, expected)


# ---------------------------------------------------------------------------
# Contract surface and None cases
# ---------------------------------------------------------------------------


def test_contract_probe_constants():
    assert probe.FPS == 25
    assert probe.FLASH_MAX_FRAMES == 2
    assert probe.CUT_DIFF == 22.0


def test_no_video_frames_none_returns_none():
    p = _make_probe(None)
    assert p.cut_plan(0.0, 5.0) is None


def test_no_video_empty_frames_returns_none():
    p = _make_probe(_make_shots([]))
    assert p.cut_plan(0.0, 5.0) is None


def test_window_fewer_than_two_frames_returns_none():
    one_frame = _make_shots([(1, 80)])
    assert _make_probe(one_frame).cut_plan(0.0, 1.0) is None

    many_frames = _make_shots([(100, 80)])
    p = _make_probe(many_frames)
    assert p.cut_plan(1.0, 1.0) is None
    assert p.cut_plan(1.0, 1.0 + 1.0 / probe.FPS) is None
    assert p.cut_plan(5.0, 6.0) is None


# ---------------------------------------------------------------------------
# NH2, NH4: fast cuts play through with no drops and no holds
# ---------------------------------------------------------------------------


def test_NH2_NH4_ten_cuts_0_3s_apart_over_5s_gives_no_drop_and_zero_hold():
    # 10 cuts spaced 7 or 8 frames apart (0.28 s / 0.32 s, mean 0.30 s) inside 5.0 s (125 frames).
    lengths = [8, 7, 8, 7, 8, 7, 8, 7, 8, 7, 50]
    assert sum(lengths) == 125
    shots = [(n, 30 if i % 2 == 0 else 210) for i, n in enumerate(lengths)]
    frames = _make_shots(shots)

    assert probe.find_flashes(frames) == []

    plan = _make_probe(frames).cut_plan(0.0, 5.0)
    assert plan is not None
    assert plan["drop"] == []
    assert plan["held_s"] == 0.0
    assert plan["longest_hold_s"] == 0.0
    assert plan["source_cuts"] == 10
    assert plan["kept_cuts"] == 10


def test_NH2_NH4_cut_0_2s_before_window_end_gives_no_drop():
    # 4.8 s shot + 0.2 s tail shot (5 frames at 25 fps): old tail hold is gone.
    frames = _make_shots([(120, 40), (5, 200)])
    assert len(frames) == 125

    plan = _make_probe(frames).cut_plan(0.0, 5.0)
    assert plan is not None
    assert plan["drop"] == []
    assert plan["held_s"] == 0.0
    assert plan["longest_hold_s"] == 0.0
    assert plan["source_cuts"] == 1
    assert plan["kept_cuts"] == 1


def test_NH4_burst_over_rate_limit_gives_no_drop_and_zero_hold():
    # 15 cuts inside 5.0 s (exceeds old 10 cuts per 10 s cap and 0.8 s min shot).
    lengths = [7] * 15 + [20]
    assert sum(lengths) == 125
    shots = [(n, 25 if i % 2 == 0 else 205) for i, n in enumerate(lengths)]
    frames = _make_shots(shots)

    assert probe.find_flashes(frames) == []

    plan = _make_probe(frames).cut_plan(0.0, 5.0)
    assert plan is not None
    assert plan["drop"] == []
    assert plan["held_s"] == 0.0
    assert plan["longest_hold_s"] == 0.0
    assert plan["source_cuts"] == 15
    assert plan["kept_cuts"] == 15


# ---------------------------------------------------------------------------
# NH1, NH3: flashes are removed and bounded by FLASH_MAX_FRAMES / FPS
# ---------------------------------------------------------------------------


def test_NH1_NH3_one_1frame_flash_and_one_2frame_flash():
    # 4.0 s constant shot with one 1-frame flash at frame 25 and one 2-frame flash at frame 60.
    frames = _make_shots([(100, 40)])
    frames = _insert_flash(frames, 25, 1, 220)
    frames = _insert_flash(frames, 60, 2, 220)

    flashes = probe.find_flashes(frames)
    assert flashes == [(25, 1), (60, 2)]

    plan = _make_probe(frames).cut_plan(0.0, 4.0)
    assert plan is not None

    expected = [(25 / probe.FPS, 26 / probe.FPS), (60 / probe.FPS, 62 / probe.FPS)]
    _approx_intervals(plan["drop"], expected)
    for a, b in plan["drop"]:
        assert b - a <= MAX_DROP_S + EPS
    assert sum(b - a for a, b in plan["drop"]) <= len(flashes) * MAX_DROP_S + EPS
    assert plan["held_s"] == 0.0
    assert plan["longest_hold_s"] == 0.0
    assert plan["source_cuts"] == 0
    assert plan["kept_cuts"] == 0


def test_NH1_NH2_NH3_fast_cuts_plus_flashes_drops_only_flashes():
    # Fast cuts (0.28 s / 0.32 s apart) and a short 0.2 s tail, plus one 1-frame
    # flash and one 2-frame flash inside a 4.0 s (100-frame) window.
    shots = [
        (30, 30),   # 0..29: flash at 10 (len 1)
        (7, 190),   # 30..36
        (8, 30),    # 37..44
        (7, 190),   # 45..51
        (8, 30),    # 52..59
        (35, 190),  # 60..94: flash at 72 (len 2)
        (5, 30),    # 95..99: 0.2 s tail cut
    ]
    frames = _make_shots(shots)
    assert len(frames) == 100
    frames = _insert_flash(frames, 10, 1, 220)
    frames = _insert_flash(frames, 72, 2, 20)

    flashes = probe.find_flashes(frames)
    assert flashes == [(10, 1), (72, 2)]
    expected_drop = _expected_flash_drops(flashes)

    plan = _make_probe(frames).cut_plan(0.0, 4.0)
    assert plan is not None
    _approx_intervals(plan["drop"], expected_drop)
    for a, b in plan["drop"]:
        assert b - a <= MAX_DROP_S + EPS
    assert plan["held_s"] == 0.0
    assert plan["longest_hold_s"] == 0.0
    assert plan["source_cuts"] == 6
    assert plan["kept_cuts"] == 6


def test_NH1_NH3_three_frame_shot_is_not_a_flash_and_not_dropped():
    # 3 frames exceeds FLASH_MAX_FRAMES (2), so it counts as 2 cuts and is not dropped.
    frames = _make_shots([(30, 40), (3, 220), (67, 40)])
    assert probe.find_flashes(frames) == []

    plan = _make_probe(frames).cut_plan(0.0, 4.0)
    assert plan is not None
    assert plan["drop"] == []
    assert plan["source_cuts"] == 2
    assert plan["kept_cuts"] == 2
    assert plan["held_s"] == 0.0
    assert plan["longest_hold_s"] == 0.0


def test_NH1_subwindow_drop_matches_flashes_in_window_only():
    # 6.0 s total (150 frames): flashes at frame 10, frame 50, frame 120.
    # Window [1.0, 4.0) slices frames 25..100, so only frame 50 (window index 25) is inside.
    frames = _make_shots([(150, 50)])
    frames = _insert_flash(frames, 10, 1, 230)
    frames = _insert_flash(frames, 50, 1, 230)
    frames = _insert_flash(frames, 120, 2, 230)

    t0, t1 = 1.0, 4.0
    window = frames[round(t0 * probe.FPS) : round(t1 * probe.FPS)]
    flashes = probe.find_flashes(window)
    assert flashes == [(25, 1)]
    expected = _expected_flash_drops(flashes)

    plan = _make_probe(frames).cut_plan(t0, t1)
    assert plan is not None
    _approx_intervals(plan["drop"], expected)
    assert plan["held_s"] == 0.0
    assert plan["longest_hold_s"] == 0.0


def test_NH3b_back_to_back_flashes_are_not_dropped():
    # Two touching 2-frame flashes merge to 4 frames (0.16 s > 0.08 s) and are not dropped.
    frames = _make_shots([(25, 40), (2, 220), (2, 40), (71, 220)])
    assert len(frames) == 100

    flashes = probe.find_flashes(frames)
    assert flashes == [(25, 2), (27, 2)]

    plan = _make_probe(frames).cut_plan(0.0, 4.0)
    assert plan is not None
    assert plan["drop"] == []
    assert plan["flashes"] == len(flashes)
    assert plan["held_s"] == 0.0
    assert plan["longest_hold_s"] == 0.0
    assert plan["kept_cuts"] == plan["source_cuts"]

    # An isolated flash elsewhere in the same window is still dropped while the
    # back-to-back run remains undropped.
    frames_with_isolated = _insert_flash(frames, 60, 1, 40)
    flashes_with_isolated = probe.find_flashes(frames_with_isolated)
    assert flashes_with_isolated == [(25, 2), (27, 2), (60, 1)]

    plan_with_isolated = _make_probe(frames_with_isolated).cut_plan(0.0, 4.0)
    assert plan_with_isolated is not None
    _approx_intervals(plan_with_isolated["drop"], [(60 / probe.FPS, 61 / probe.FPS)])
    assert plan_with_isolated["flashes"] == len(flashes_with_isolated)
    assert plan_with_isolated["held_s"] == 0.0
    assert plan_with_isolated["longest_hold_s"] == 0.0
    assert plan_with_isolated["kept_cuts"] == plan_with_isolated["source_cuts"]


# ---------------------------------------------------------------------------
# NH5: output schema and unchanged counts / rates
# ---------------------------------------------------------------------------


def test_NH5_cut_plan_keys_and_well_spaced_cut_rate():
    # 4 well-spaced cuts in 5.0 s (at 1.0, 2.0, 3.0, 4.0 s): 8.0 source cuts per 10 s.
    shots = [(25, 30), (25, 190), (25, 30), (25, 190), (25, 30)]
    frames = _make_shots(shots)

    plan = _make_probe(frames).cut_plan(0.0, 5.0)
    assert plan is not None
    expected_keys = {
        "flashes",
        "source_cuts",
        "kept_cuts",
        "source_cuts_per_10s",
        "held_s",
        "longest_hold_s",
        "drop",
    }
    assert expected_keys.issubset(plan.keys())
    assert plan["flashes"] == 0
    assert plan["source_cuts"] == 4
    assert plan["kept_cuts"] == 4
    assert plan["source_cuts_per_10s"] == pytest.approx(8.0)
    assert plan["held_s"] == 0.0
    assert plan["longest_hold_s"] == 0.0
    assert plan["drop"] == []


def test_NH5_float_frames_and_flash_count_supported():
    frames = _make_shots([(50, 40), (50, 200)], dtype=np.float32)
    frames = _insert_flash(frames, 20, 1, 220)

    plan = _make_probe(frames).cut_plan(0.0, 4.0)
    assert plan is not None
    _approx_intervals(plan["drop"], [(20 / probe.FPS, 21 / probe.FPS)])
    assert plan["flashes"] == 1
    assert plan["source_cuts"] == 1
    assert plan["kept_cuts"] == 1
    assert plan["source_cuts_per_10s"] == pytest.approx(2.5)
    assert plan["held_s"] == 0.0
    assert plan["longest_hold_s"] == 0.0
