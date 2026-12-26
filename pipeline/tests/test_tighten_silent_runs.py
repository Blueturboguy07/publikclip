"""Unit tests for Section 1: tighten.silent_runs(curve, a, b).

Written from ROUND-SPEC.md only.
"""

from __future__ import annotations

import importlib
import math

import pytest


def _tighten():
    return importlib.import_module("publikclip_pipeline.autoclip_profile.tighten")


def _make_curve(
    duration: float,
    *,
    grid_sec: float = 0.1,
    default_rms: float = 0.0,
    spans: list[tuple[float, float, float]] = (),
) -> dict:
    """Build a level curve dict where frame i covers [i * grid_sec, (i + 1) * grid_sec).

    Each span (s, e, val) sets frames whose midpoint lies in [s, e) to val.
    """
    n = int(round(duration / grid_sec))
    rms = [default_rms] * n
    for s, e, val in spans:
        for i in range(n):
            mid = (i + 0.5) * grid_sec
            if s <= mid < e:
                rms[i] = val
    return {"grid_sec": grid_sec, "rms": rms}


def _assert_runs_approx(actual, expected) -> None:
    assert isinstance(actual, list)
    assert len(actual) == len(expected), (actual, expected)
    for got, exp in zip(actual, expected):
        assert isinstance(got, list)
        assert len(got) == 2
        assert got == pytest.approx(list(exp))


# ---------------------------------------------------------------------------
# Constants and public export
# ---------------------------------------------------------------------------


def test_section1_constants_and_export():
    t = _tighten()
    assert t.BLIP_MAX_S == 0.2
    assert t.MIN_SILENT_RUN_S == 0.3
    assert hasattr(t, "silent_runs")


# ---------------------------------------------------------------------------
# Controls: missing / empty curve and degenerate intervals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "curve",
    [
        None,
        {},
        {"grid_sec": 0.1},
        {"grid_sec": 0.1, "rms": []},
        {"grid_sec": 0.0, "rms": [0.0] * 20},
        {"grid_sec": -0.1, "rms": [0.0] * 20},
    ],
    ids=["none", "empty_dict", "no_rms_key", "empty_rms", "zero_grid", "neg_grid"],
)
def test_silent_runs_no_curve_returns_empty(curve):
    t = _tighten()
    assert t.silent_runs(curve, 0.0, 2.0) == []


def test_silent_runs_empty_inverted_or_out_of_range_interval():
    t = _tighten()
    curve = _make_curve(5.0, default_rms=0.0)
    assert t.silent_runs(curve, 2.0, 2.0) == []
    assert t.silent_runs(curve, 3.0, 2.0) == []
    assert t.silent_runs(curve, 6.0, 8.0) == []


# ---------------------------------------------------------------------------
# Threshold boundary (-40 dBFS) and frame clamping
# ---------------------------------------------------------------------------


def test_silent_runs_threshold_boundary_minus_40_dbfs():
    t = _tighten()
    # 20 * log10(0.01) == -40.0 <= GAP_SILENCE_DBFS -> silent.
    # rms == 0.0 -> silent.
    # rms == 0.0102 -> -39.83 dBFS > -40.0 -> loud.
    assert 20.0 * math.log10(0.01) <= t.GAP_SILENCE_DBFS
    assert 20.0 * math.log10(0.0102) > t.GAP_SILENCE_DBFS

    curve = _make_curve(
        3.0,
        default_rms=0.0,
        spans=[
            (0.0, 0.5, 0.0),
            (0.5, 1.0, 0.01),
            (1.0, 1.5, 0.0102),
            (1.5, 2.5, 0.005),
        ],
    )
    runs = t.silent_runs(curve, 0.0, 2.5)
    _assert_runs_approx(runs, [[0.0, 1.0], [1.5, 2.5]])


def test_silent_runs_clamps_to_a_b_and_uses_half_open_frames():
    t = _tighten()
    # All silent on [0.0, 2.0]: fractional bounds clamp exactly to [a, b].
    all_silent = _make_curve(2.0, default_rms=0.0)
    _assert_runs_approx(t.silent_runs(all_silent, 0.23, 0.87), [[0.23, 0.87]])

    # Frame 2 covers [0.2, 0.3) (loud); frames 3..8 cover [0.3, 0.9) (silent).
    partial = _make_curve(2.0, default_rms=0.0, spans=[(0.2, 0.3, 0.1)])
    _assert_runs_approx(t.silent_runs(partial, 0.23, 0.87), [[0.3, 0.87]])

    # Half-open boundary check: frame 2 [0.2, 0.3) is silent, frame 3 [0.3, 0.4) is loud,
    # frames 4..7 [0.4, 0.8) are silent, frame 8 [0.8, 0.9) is loud, frame 9 [0.9, 1.0) is silent.
    # For [0.3, 0.9], frame 2 does NOT overlap [0.3, 0.9] and frame 9 does NOT overlap [0.3, 0.9],
    # so neither edge loud frame may be bridged!
    edge_curve = _make_curve(
        2.0,
        default_rms=0.0,
        spans=[(0.3, 0.4, 0.1), (0.8, 0.9, 0.1)],
    )
    _assert_runs_approx(t.silent_runs(edge_curve, 0.3, 0.9), [[0.4, 0.8]])


# ---------------------------------------------------------------------------
# MIN_SILENT_RUN_S = 0.3 filtering
# ---------------------------------------------------------------------------


def test_silent_runs_min_length_03_boundary():
    t = _tighten()
    # Exact 0.3 s silent run ([0.0, 0.3] and [1.0, 1.3]) is returned.
    c_exact = _make_curve(
        3.0,
        default_rms=0.1,
        spans=[(0.0, 0.3, 0.0), (1.0, 1.3, 0.0)],
    )
    _assert_runs_approx(t.silent_runs(c_exact, 0.0, 2.0), [[0.0, 0.3], [1.0, 1.3]])

    # Clamped 0.29 s run ([0.01, 0.30]) and 0.20 s run ([1.0, 1.2]) are dropped.
    c_short = _make_curve(
        3.0,
        default_rms=0.1,
        spans=[(0.0, 0.3, 0.0), (1.0, 1.2, 0.0)],
    )
    assert t.silent_runs(c_short, 0.01, 2.0) == []

    # Raw 2.0 s silent curve clamped to a 0.25 s window returns [].
    c_all = _make_curve(2.0, default_rms=0.0)
    assert t.silent_runs(c_all, 0.25, 0.50) == []


# ---------------------------------------------------------------------------
# BLIP_MAX_S = 0.2 bridging and never bridging edges
# ---------------------------------------------------------------------------


def test_silent_runs_blip_bridging_up_to_02_and_not_above():
    t = _tighten()
    # 1 loud frame (0.1 s) between silent runs -> merges into one run.
    c_1frame = _make_curve(3.0, default_rms=0.0, spans=[(1.0, 1.1, 0.1)])
    _assert_runs_approx(t.silent_runs(c_1frame, 0.0, 2.5), [[0.0, 2.5]])

    # 2 loud frames (0.2 s, exact BLIP_MAX_S on [1.0, 1.2]) -> merges into one run.
    c_2frames = _make_curve(3.0, default_rms=0.0, spans=[(1.0, 1.2, 0.1)])
    _assert_runs_approx(t.silent_runs(c_2frames, 0.0, 2.5), [[0.0, 2.5]])

    # 3 loud frames (0.3 s > BLIP_MAX_S) -> NOT merged, two runs in order.
    c_3frames = _make_curve(3.0, default_rms=0.0, spans=[(1.0, 1.3, 0.1)])
    _assert_runs_approx(t.silent_runs(c_3frames, 0.0, 2.5), [[0.0, 1.0], [1.3, 2.5]])


def test_silent_runs_blip_bridging_respects_custom_grid_sec():
    t = _tighten()
    # Finer 0.05 s grid: 4 loud frames = 0.20 s merges; 5 loud frames = 0.25 s splits.
    c_merge = _make_curve(2.0, grid_sec=0.05, default_rms=0.0, spans=[(1.0, 1.2, 0.1)])
    _assert_runs_approx(t.silent_runs(c_merge, 0.0, 2.0), [[0.0, 2.0]])

    c_split = _make_curve(2.0, grid_sec=0.05, default_rms=0.0, spans=[(1.0, 1.25, 0.1)])
    _assert_runs_approx(t.silent_runs(c_split, 0.0, 2.0), [[0.0, 1.0], [1.25, 2.0]])


def test_silent_runs_merges_multiple_blips_before_min_length_filter():
    t = _tighten()
    # Two short silent runs (0.2 s each) separated by a 0.1 s loud blip merge to 0.5 s >= 0.3 s.
    c_merge_ok = _make_curve(
        3.0,
        default_rms=0.1,
        spans=[(0.5, 0.7, 0.0), (0.8, 1.0, 0.0)],
    )
    _assert_runs_approx(t.silent_runs(c_merge_ok, 0.0, 2.0), [[0.5, 1.0]])

    # Merged total is only 0.25 s < 0.3 s -> dropped.
    c_merge_short = _make_curve(
        3.0,
        default_rms=0.1,
        spans=[(0.5, 0.6, 0.0), (0.7, 0.8, 0.0)],
    )
    assert t.silent_runs(c_merge_short, 0.5, 0.75) == []

    # Two consecutive 0.1 s blips inside a longer silent region merge everything into one run.
    c_two_blips = _make_curve(
        3.0,
        default_rms=0.0,
        spans=[(0.4, 0.5, 0.1), (0.7, 0.8, 0.1)],
    )
    _assert_runs_approx(t.silent_runs(c_two_blips, 0.0, 1.2), [[0.0, 1.2]])


def test_silent_runs_never_bridges_loud_stretch_at_start_or_end():
    t = _tighten()
    # Loud 0.1 s at start of [1.0, 3.0] and 0.1 s at end of [1.0, 3.0], even though
    # frames before 1.0 and after 3.0 are silent.
    curve = _make_curve(
        4.0,
        default_rms=0.0,
        spans=[(1.0, 1.1, 0.1), (2.9, 3.0, 0.1)],
    )
    _assert_runs_approx(t.silent_runs(curve, 1.0, 3.0), [[1.1, 2.9]])


# ---------------------------------------------------------------------------
# Real-footage cases from ROUND-SPEC.md
# ---------------------------------------------------------------------------


def test_silent_runs_real_case_b_sound_then_silence_with_one_blip():
    t = _tighten()
    # Gap 1049.119 to 1051.941: sound for the first 1.1 s (1049.1..1050.2),
    # then silent to the end except one loud frame (1051.0..1051.1).
    curve = _make_curve(
        1055.0,
        grid_sec=0.1,
        default_rms=0.0,
        spans=[(1049.1, 1050.2, 0.1), (1051.0, 1051.1, 0.05)],
    )
    runs = t.silent_runs(curve, 1049.119, 1051.941)
    _assert_runs_approx(runs, [[1050.2, 1051.941]])


def test_silent_runs_real_case_loud_gap_with_short_dips():
    t = _tighten()
    # Level about -22 dB throughout with silent dips shorter than 0.3 s.
    amp_minus_22 = 10.0 ** (-22.0 / 20.0)
    curve = _make_curve(
        20.0,
        grid_sec=0.1,
        default_rms=amp_minus_22,
        spans=[(10.3, 10.4, 0.0), (11.0, 11.2, 0.0), (12.1, 12.2, 0.0)],
    )
    assert t.silent_runs(curve, 10.0, 13.0) == []
