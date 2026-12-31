"""Derandomized Hypothesis property tests for NH1 to NH5 and NH3b (no frozen picture at all).

Written against ROUND-SPEC.md and the public probe contract only.
Every property asserts that it observed at least one generated case with cuts
under 0.8 s apart, and NH1 also asserts it observed at least one back-to-back
flash run.
"""

from __future__ import annotations

import numpy as np
from hypothesis import HealthCheck, assume, given, settings, strategies as st

from publikclip_pipeline.autoclip_profile import probe

FRAME_H = 36
FRAME_W = 64
EPS = 1e-9
MAX_DROP_S = probe.FLASH_MAX_FRAMES / probe.FPS

SETTINGS_KW = {
    "max_examples": 100,
    "deadline": None,
    "suppress_health_check": list(HealthCheck),
}


def _build_frames(shots: list[tuple[int, int]]) -> np.ndarray:
    parts = [np.full((count, FRAME_H, FRAME_W), level, dtype=np.uint8) for count, level in shots]
    return np.concatenate(parts, axis=0)


def _has_cuts_under_0_8s(window: np.ndarray) -> bool:
    """True if window has two non-flash cuts less than 0.8 s apart."""
    if len(window) < 2:
        return False
    flashes = probe.find_flashes(window)
    flash_frames: set[int] = set()
    for f, length in flashes:
        for k in range(f, f + length):
            flash_frames.add(k)
    diffs = np.abs(window[1:].astype(np.float32) - window[:-1].astype(np.float32)).mean(
        axis=(1, 2)
    )
    cut_frames = [
        i
        for i in range(1, len(window))
        if diffs[i - 1] >= probe.CUT_DIFF
        and i not in flash_frames
        and (i - 1) not in flash_frames
    ]
    return any((b - a) / probe.FPS < 0.8 for a, b in zip(cut_frames, cut_frames[1:]))


def _merged_flash_intervals(window: np.ndarray) -> list[tuple[float, float]]:
    flashes = probe.find_flashes(window)
    return list(
        probe.merge_intervals([(f / probe.FPS, (f + n) / probe.FPS) for f, n in flashes])
    )


def _expected_flash_drops(window: np.ndarray) -> list[tuple[float, float]]:
    return [
        (a, b)
        for a, b in _merged_flash_intervals(window)
        if b - a <= MAX_DROP_S + EPS
    ]


def _has_back_to_back_run(window: np.ndarray) -> bool:
    """True if touching or overlapping flashes merge longer than MAX_DROP_S."""
    return any(b - a > MAX_DROP_S + EPS for a, b in _merged_flash_intervals(window))


def _intervals_match(actual, expected, tol: float = EPS) -> bool:
    if len(actual) != len(expected):
        return False
    return all(
        abs(a0 - e0) <= tol and abs(a1 - e1) <= tol
        for (a0, a1), (e0, e1) in zip(actual, expected)
    )


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------


@st.composite
def shot_sequences(draw, min_shot_len: int = 1, allow_flashes: bool = True):
    """Generate a synthetic frame array from random shot lengths (1 to 60 frames),
    random levels, and optional random inserted 1-frame or 2-frame flashes."""
    n_shots = draw(st.integers(min_value=2, max_value=14))
    lengths = draw(
        st.lists(
            st.integers(min_value=min_shot_len, max_value=60),
            min_size=n_shots,
            max_size=n_shots,
        )
    )
    levels = draw(
        st.lists(
            st.integers(min_value=0, max_value=255),
            min_size=n_shots,
            max_size=n_shots,
        )
    )
    frames = _build_frames(list(zip(lengths, levels)))

    if allow_flashes and len(frames) >= 4:
        # Collect interior shot spans where a 1-frame or 2-frame flash sits cleanly
        # between matching neighbour frames.
        shot_spans: list[tuple[int, int]] = []
        offset = 0
        for length in lengths:
            shot_spans.append((offset, offset + length))
            offset += length

        n_flashes = draw(st.integers(min_value=0, max_value=4))
        for _ in range(n_flashes):
            fl_len = draw(st.integers(min_value=1, max_value=probe.FLASH_MAX_FRAMES))
            eligible = [
                (lo + 1, hi - fl_len - 1)
                for lo, hi in shot_spans
                if hi - lo >= fl_len + 2
            ]
            if eligible:
                lo, hi = draw(st.sampled_from(eligible))
                pos = draw(st.integers(min_value=lo, max_value=hi))
            else:
                pos = draw(st.integers(min_value=1, max_value=len(frames) - fl_len - 1))
            bg = int(frames[pos - 1, 0, 0])
            flash_level = (bg + 128) % 256
            frames[pos : pos + fl_len] = flash_level

    return frames


@st.composite
def windowed_sequences(draw, min_shot_len: int = 1, allow_flashes: bool = True):
    """Generate (frames, t0, t1) with window having at least 2 frames."""
    frames = draw(shot_sequences(min_shot_len=min_shot_len, allow_flashes=allow_flashes))
    n = len(frames)
    full = draw(st.booleans())
    if full or n <= 3:
        start_f, end_f = 0, n
    else:
        start_f = draw(st.integers(min_value=0, max_value=n - 2))
        end_f = draw(st.integers(min_value=start_f + 2, max_value=n))
    if not allow_flashes:
        assume(probe.find_flashes(frames[start_f:end_f]) == [])
    return frames, start_f / probe.FPS, end_f / probe.FPS


# ---------------------------------------------------------------------------
# Properties (NH1 to NH5)
# ---------------------------------------------------------------------------


def test_NH1_drop_equals_merged_flash_intervals():
    saw_fast_cuts = False
    saw_back_to_back = False

    @settings(derandomize=True, **SETTINGS_KW)
    @given(windowed_sequences())
    def check(case):
        nonlocal saw_fast_cuts, saw_back_to_back
        frames, t0, t1 = case
        window = frames[round(t0 * probe.FPS) : round(t1 * probe.FPS)]
        if _has_cuts_under_0_8s(window):
            saw_fast_cuts = True
        if _has_back_to_back_run(window):
            saw_back_to_back = True

        plan = probe.Probe(media="synthetic.mp4", start=0.0, frames=frames).cut_plan(t0, t1)
        assert plan is not None
        expected = _expected_flash_drops(window)
        assert _intervals_match(plan["drop"], expected), (
            t0,
            t1,
            plan["drop"],
            expected,
        )

    check()
    assert saw_fast_cuts, "property never exercised a case with cuts under 0.8 s apart"
    assert saw_back_to_back, "property never exercised a case with a back-to-back flash run"


def test_NH2_held_is_zero_and_kept_cuts_equals_source_cuts():
    saw_fast_cuts = False

    @settings(derandomize=True, **SETTINGS_KW)
    @given(windowed_sequences())
    def check(case):
        nonlocal saw_fast_cuts
        frames, t0, t1 = case
        window = frames[round(t0 * probe.FPS) : round(t1 * probe.FPS)]
        if _has_cuts_under_0_8s(window):
            saw_fast_cuts = True

        plan = probe.Probe(media="synthetic.mp4", start=0.0, frames=frames).cut_plan(t0, t1)
        assert plan is not None
        assert plan["held_s"] == 0.0, plan
        assert plan["longest_hold_s"] == 0.0, plan
        assert plan["kept_cuts"] == plan["source_cuts"], plan

    check()
    assert saw_fast_cuts, "property never exercised a case with cuts under 0.8 s apart"


def test_NH3_every_drop_interval_at_most_0_08s():
    saw_fast_cuts = False

    @settings(derandomize=True, **SETTINGS_KW)
    @given(windowed_sequences())
    def check(case):
        nonlocal saw_fast_cuts
        frames, t0, t1 = case
        window = frames[round(t0 * probe.FPS) : round(t1 * probe.FPS)]
        if _has_cuts_under_0_8s(window):
            saw_fast_cuts = True

        plan = probe.Probe(media="synthetic.mp4", start=0.0, frames=frames).cut_plan(t0, t1)
        assert plan is not None
        dur = len(window) / probe.FPS
        for a, b in plan["drop"]:
            assert 0.0 <= a < b <= dur + EPS, (a, b, dur)
            assert b - a <= MAX_DROP_S + EPS, (a, b, MAX_DROP_S)
        n_flashes = len(probe.find_flashes(window))
        total_drop = sum(b - a for a, b in plan["drop"])
        assert total_drop <= n_flashes * MAX_DROP_S + EPS, (plan["drop"], n_flashes)

    check()
    assert saw_fast_cuts, "property never exercised a case with cuts under 0.8 s apart"


def test_NH4_flash_free_window_has_empty_drop():
    saw_fast_cuts = False

    @settings(derandomize=True, **SETTINGS_KW)
    @given(windowed_sequences(min_shot_len=3, allow_flashes=False))
    def check(case):
        nonlocal saw_fast_cuts
        frames, t0, t1 = case
        window = frames[round(t0 * probe.FPS) : round(t1 * probe.FPS)]
        assert probe.find_flashes(window) == []
        if _has_cuts_under_0_8s(window):
            saw_fast_cuts = True

        plan = probe.Probe(media="synthetic.mp4", start=0.0, frames=frames).cut_plan(t0, t1)
        assert plan is not None
        assert plan["drop"] == [], plan
        assert plan["held_s"] == 0.0, plan
        assert plan["longest_hold_s"] == 0.0, plan
        assert plan["kept_cuts"] == plan["source_cuts"], plan

    check()
    assert saw_fast_cuts, "property never exercised a case with cuts under 0.8 s apart"


def test_NH5_flashes_and_cut_rate_match_window():
    saw_fast_cuts = False

    @settings(derandomize=True, **SETTINGS_KW)
    @given(windowed_sequences())
    def check(case):
        nonlocal saw_fast_cuts
        frames, t0, t1 = case
        window = frames[round(t0 * probe.FPS) : round(t1 * probe.FPS)]
        if _has_cuts_under_0_8s(window):
            saw_fast_cuts = True

        plan = probe.Probe(media="synthetic.mp4", start=0.0, frames=frames).cut_plan(t0, t1)
        assert plan is not None
        flashes = probe.find_flashes(window)
        assert plan["flashes"] == len(flashes), (plan["flashes"], flashes)
        assert plan["source_cuts"] >= 0
        dur = len(window) / probe.FPS
        expected_rate = plan["source_cuts"] * 10.0 / dur
        if plan["source_cuts"] == 0:
            assert plan["source_cuts_per_10s"] == 0.0
        else:
            # Allow for rounding (for example 1 or 2 decimal places) in source_cuts_per_10s.
            assert abs(plan["source_cuts_per_10s"] - expected_rate) <= 0.05 + 1e-6, (
                plan["source_cuts_per_10s"],
                expected_rate,
            )

    check()
    assert saw_fast_cuts, "property never exercised a case with cuts under 0.8 s apart"
