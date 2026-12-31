"""Example tests for FZ1 to FZ6 (no long frozen picture) on plan_holds.

Written against ROUND-SPEC.md (public contract only) in the freeze-tests lane.
Every test name carries the rule id it checks.  Constants MIN_SHOT_S and
MAX_CUTS_PER_10S are imported from the module, never hard-coded.

Amended rules FZ8 to FZ12 (orchestrator rulings) are included:
  FZ8  after a release r, cuts c with r - 1e-9 <= c < r + min_shot are ignored;
  FZ9  a cut at 0 or at duration is ignored, duplicate cut times count once;
  FZ10 the allowed test uses a tolerance of 1e-9;
  FZ11 the cap wins over the cut rate, the rate window is (r - 10, r];
  FZ12 spacing: every kept gap (and the first kept time) is at least
       min(min_shot, HOLD_MAX_S) - 1e-9; below min_shot - 1e-9 only where a
       hold of length HOLD_MAX_S ends.

Readings pinned here (see the lane report):
  * release time r = min(earliest allowed time >= c, c + HOLD_MAX_S), where
    "allowed" uses the window (r - 10, r] for the cut-rate count;
  * a rejected cut at c starts a hold at c, the hold ends at r, and the live
    source returns at r (r is appended to kept) unless the tail after r is
    shorter than min_shot + 0.1, in which case the hold runs to duration;
  * a hold must be non-empty (a < b), so a cut at duration gives no hold.
"""

from __future__ import annotations

import pytest

from publikclip_pipeline.autoclip_profile import probe
from publikclip_pipeline.autoclip_profile.probe import (
    MAX_CUTS_PER_10S,
    MIN_SHOT_S,
    plan_holds,
)

HOLD_MAX = 1.0  # HOLD_MAX_S from the spec
TOL = 1e-6
EPS = 1e-9


def _plan(cuts, duration, **kw):
    kept, holds = plan_holds(list(cuts), duration, **kw)
    return list(kept), [tuple(h) for h in holds]


def _approx_list(actual, expected, tol=TOL):
    assert len(actual) == len(expected), (actual, expected)
    for a, e in zip(actual, expected):
        assert abs(a - e) <= tol, (actual, expected)


def _approx_holds(actual, expected, tol=TOL):
    assert len(actual) == len(expected), (actual, expected)
    for (a0, a1), (e0, e1) in zip(actual, expected):
        assert abs(a0 - e0) <= tol and abs(a1 - e1) <= tol, (actual, expected)


def _length(h):
    return h[1] - h[0]


def _check_basic(cuts, duration, kept, holds, min_shot):
    """Compact FZ1/FZ2 check used by the example tests."""
    for a, b in holds:
        assert 0.0 <= a < b <= duration + EPS, (a, b, duration)
        bound = HOLD_MAX + EPS
        if abs(b - duration) <= EPS:
            bound = HOLD_MAX + min_shot + 0.1 + EPS
        assert b - a <= bound, (a, b, bound)
    for i in range(1, len(holds)):
        assert holds[i - 1][1] <= holds[i][0] + EPS, holds
    for i in range(1, len(kept)):
        assert kept[i] > kept[i - 1], kept
    for k in kept:
        assert 0.0 < k < duration, (k, duration)


# ---------------------------------------------------------------------------
# Contract surface
# ---------------------------------------------------------------------------


def test_FZ1_hold_max_s_constant_is_one_second():
    assert probe.HOLD_MAX_S == 1.0


def test_contract_longest_hold_and_held_seconds_empty():
    assert probe.longest_hold([]) == 0.0
    assert probe.held_seconds([]) == 0.0


def test_contract_longest_hold_and_held_seconds_values():
    holds = [(0.5, 1.0), (2.0, 2.75), (5.0, 5.25)]
    assert probe.longest_hold(holds) == pytest.approx(0.75)
    assert probe.held_seconds(holds) == pytest.approx(1.5)


def test_contract_longest_hold_and_held_seconds_agree_with_plan():
    kept, holds = _plan([0.5], 16.5)
    assert probe.longest_hold(holds) == pytest.approx(max(_length(h) for h in holds))
    assert probe.held_seconds(holds) == pytest.approx(sum(_length(h) for h in holds))


# ---------------------------------------------------------------------------
# FZ5: the live cases
# ---------------------------------------------------------------------------


def test_FZ5_live_cut_at_half_second_in_16_5_second_clip():
    assert MIN_SHOT_S == 0.8 or MIN_SHOT_S > 0.5  # case needs a rejected cut at 0.5
    kept, holds = _plan([0.5], 16.5)
    assert probe.longest_hold(holds) <= 1.0 + EPS
    assert probe.held_seconds(holds) < 1.0
    _check_basic([0.5], 16.5, kept, holds, MIN_SHOT_S)


def test_FZ5_live_cut_at_half_second_exact_release_at_min_shot():
    kept, holds = _plan([0.5], 16.5, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [0.8])
    _approx_holds(holds, [(0.5, 0.8)])


def test_FZ5_live_cuts_3_and_3_5_in_12_second_clip():
    kept, holds = _plan([3.0, 3.5], 12.0)
    assert probe.longest_hold(holds) <= 1.0 + EPS
    _check_basic([3.0, 3.5], 12.0, kept, holds, MIN_SHOT_S)


def test_FZ5_live_cuts_3_and_3_5_exact_release_at_min_shot():
    kept, holds = _plan([3.0, 3.5], 12.0, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [3.0, 3.8])
    _approx_holds(holds, [(3.5, 3.8)])


def test_FZ10_release_at_3_8_after_kept_3_0_is_not_pushed_to_the_cap():
    # 3.8 - 3.0 is 0.7999999999999998 in floating point; with the 1e-9
    # tolerance it still counts as min_shot (0.8), so the release is 3.8 and
    # not the cap time 4.5
    kept, holds = _plan([3.0, 3.5], 12.0, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [3.0, 3.8], tol=1e-9)
    _approx_holds(holds, [(3.5, 3.8)], tol=1e-9)


def test_FZ10_cut_at_3_8_after_kept_3_0_is_allowed():
    kept, holds = _plan([3.0, 3.8], 12.0, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [3.0, 3.8], tol=1e-9)
    assert holds == []


# ---------------------------------------------------------------------------
# FZ1 and FZ2 on the other live-style cases
# ---------------------------------------------------------------------------


def test_FZ1_ten_cuts_0_3_seconds_apart():
    cuts = [round(0.3 * i, 10) for i in range(1, 11)]
    kept, holds = _plan(cuts, 12.0, min_shot=0.8, max_per_10s=10)
    _check_basic(cuts, 12.0, kept, holds, 0.8)
    assert probe.longest_hold(holds) <= HOLD_MAX + EPS
    # 0.3 is too soon: hold to the earliest allowed time 0.8 (cuts up to 1.6
    # are ignored, FZ8); 1.8 is allowed; 2.1 is too soon: hold to 2.6
    _approx_list(kept, [0.8, 1.8, 2.6])
    _approx_holds(holds, [(0.3, 0.8), (2.1, 2.6)])


def test_FZ2_ten_cuts_0_3_seconds_apart_picture_changes_keep_up():
    cuts = [round(0.3 * i, 10) for i in range(1, 11)]
    kept, holds = _plan(cuts, 12.0, min_shot=0.8, max_per_10s=10)
    # ten cuts 0.3 s apart over 3 s with min shot 0.8: at least two live returns
    assert len(kept) >= 2
    # FZ8: at least min_shot of live picture between the two holds
    assert holds[1][0] - holds[0][1] >= 0.8 - EPS


def test_FZ1_cut_0_4_seconds_before_the_end_holds_only_to_the_end():
    kept, holds = _plan([9.6], 10.0, min_shot=0.8, max_per_10s=10)
    assert kept == []
    _approx_holds(holds, [(9.6, 10.0)])
    assert _length(holds[0]) <= HOLD_MAX + 0.8 + 0.1 + EPS


def test_FZ1_cut_0_4_seconds_before_the_end_after_a_kept_cut():
    kept, holds = _plan([9.0, 9.6], 10.0, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [9.0])
    _approx_holds(holds, [(9.6, 10.0)])


def test_FZ1_short_tail_after_release_runs_the_hold_to_duration():
    # release would be at 0.8, tail 0.7 < min_shot + 0.1, so hold to the end
    kept, holds = _plan([0.5], 1.5, min_shot=0.8, max_per_10s=10)
    assert kept == []
    _approx_holds(holds, [(0.5, 1.5)])
    assert _length(holds[0]) <= HOLD_MAX + 0.8 + 0.1 + EPS


def test_FZ1_final_hold_never_exceeds_cap_plus_min_shot_plus_tenth():
    for cut in [0.1, 0.3, 0.5, 0.7]:
        kept, holds = _plan([cut], 1.6, min_shot=0.8, max_per_10s=10)
        for h in holds:
            assert _length(h) <= HOLD_MAX + 0.8 + 0.1 + EPS


# ---------------------------------------------------------------------------
# FZ1, FZ11 and FZ12: bursts and the cut-rate limit
# ---------------------------------------------------------------------------


def test_FZ11_burst_exceeding_cut_rate_is_capped_at_hold_max():
    # three cuts per 10 s allowed; the fourth cut at 1.6 must wait for the
    # window to clear (t = 11.0) but the cap forces release at 2.6
    cuts = [1.0, 1.2, 1.4, 1.6, 1.8]
    kept, holds = _plan(cuts, 30.0, min_shot=0.1, max_per_10s=3)
    _check_basic(cuts, 30.0, kept, holds, 0.1)
    _approx_list(kept, [1.0, 1.2, 1.4, 2.6])
    _approx_holds(holds, [(1.6, 2.6)])
    assert probe.longest_hold(holds) <= HOLD_MAX + EPS


def test_FZ12_burst_release_forced_by_cap_may_be_sooner_than_min_shot():
    # min_shot 2.5 is longer than the cap: 3.0 is allowed, 3.5 is rejected,
    # earliest allowed time is 5.5 but the cap forces release at 4.5
    kept, holds = _plan([3.0, 3.5], 20.0, min_shot=2.5, max_per_10s=10)
    _approx_list(kept, [3.0, 4.5])
    _approx_holds(holds, [(3.5, 4.5)])
    gap = kept[1] - kept[0]
    assert gap >= min(2.5, HOLD_MAX) - EPS


def test_FZ12_first_kept_forced_by_cap_is_at_least_min_of_min_shot_and_cap():
    kept, holds = _plan([0.5], 20.0, min_shot=2.5, max_per_10s=10)
    _approx_list(kept, [1.5])
    _approx_holds(holds, [(0.5, 1.5)])
    assert kept[0] >= min(2.5, HOLD_MAX) - EPS


def test_FZ11_release_waits_for_rate_window_when_that_is_within_the_cap():
    # two cuts per 10 s allowed.  At 9.9 the window (-0.1, 9.9] holds both
    # earlier kept times, so release waits until 0.5 leaves the window: 10.5.
    kept, holds = _plan([0.5, 1.0, 9.9], 20.0, min_shot=0.1, max_per_10s=2)
    _approx_list(kept, [0.5, 1.0, 10.5])
    _approx_holds(holds, [(9.9, 10.5)])


def test_FZ12_kept_gaps_for_default_config_burst():
    cuts = [round(0.2 * i, 10) for i in range(1, 40)]
    kept, holds = _plan(cuts, 12.0)
    for i in range(1, len(kept)):
        assert kept[i] - kept[i - 1] >= min(MIN_SHOT_S, HOLD_MAX) - EPS
    if kept:
        assert kept[0] >= min(MIN_SHOT_S, HOLD_MAX) - EPS
    assert probe.longest_hold(holds) <= HOLD_MAX + EPS or holds[-1][1] == 12.0


# ---------------------------------------------------------------------------
# FZ8: live picture between holds
# ---------------------------------------------------------------------------


def test_FZ8_cut_just_after_release_is_ignored():
    kept, holds = _plan([0.5, 0.85], 16.5, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [0.8])
    _approx_holds(holds, [(0.5, 0.8)])


def test_FZ8_cut_exactly_at_release_is_ignored():
    kept, holds = _plan([0.5, 0.8], 16.5, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [0.8])
    _approx_holds(holds, [(0.5, 0.8)])


def test_FZ8_cut_one_second_in_does_not_start_a_second_hold():
    kept, holds = _plan([0.5, 1.0, 1.5], 16.5, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [0.8])
    _approx_holds(holds, [(0.5, 0.8)])


def test_FZ8_cut_a_full_min_shot_after_release_is_allowed_again():
    # release at 0.8; 1.6 = 0.8 + min_shot is outside the ignore window
    kept, holds = _plan([0.5, 1.6], 16.5, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [0.8, 1.6], tol=1e-9)
    _approx_holds(holds, [(0.5, 0.8)])


def test_FZ8_cut_just_inside_the_ignore_window_is_ignored():
    kept, holds = _plan([0.5, 1.55], 16.5, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [0.8])
    _approx_holds(holds, [(0.5, 0.8)])


def test_FZ8_two_holds_are_separated_by_at_least_min_shot_of_live_picture():
    cuts = [0.5, 1.7, 1.9, 4.0, 4.2, 4.5, 8.0]
    kept, holds = _plan(cuts, 16.5, min_shot=0.8, max_per_10s=10)
    _check_basic(cuts, 16.5, kept, holds, 0.8)
    for (a0, b0), (a1, b1) in zip(holds, holds[1:]):
        assert a1 - b0 >= 0.8 - EPS, holds


def test_FZ8_the_ignore_window_does_not_apply_after_an_allowed_cut():
    # 3.0 is allowed (no hold), so 3.3 is rejected and starts a hold as before
    kept, holds = _plan([3.0, 3.3], 12.0, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [3.0, 3.8])
    _approx_holds(holds, [(3.3, 3.8)])


# ---------------------------------------------------------------------------
# FZ4: unchanged behaviour
# ---------------------------------------------------------------------------


def test_FZ4_no_cuts_gives_empty_result():
    assert _plan([], 16.5) == ([], [])
    assert _plan([], 0.5) == ([], [])
    assert _plan([], 30.0, min_shot=2.0, max_per_10s=1) == ([], [])


def test_FZ4_well_spaced_cuts_are_all_kept_with_no_holds():
    cuts = [2.0, 5.0, 8.0]
    kept, holds = _plan(cuts, 12.0)
    _approx_list(kept, cuts, tol=EPS)
    assert holds == []


def test_FZ4_well_spaced_cuts_default_config_longer_clip():
    cuts = [2.5, 5.0, 8.0, 11.0, 14.0, 20.0, 27.5]
    kept, holds = _plan(cuts, 30.0)
    _approx_list(kept, cuts, tol=EPS)
    assert holds == []


def test_FZ4_cut_exactly_min_shot_after_previous_is_allowed():
    cuts = [1.0, 2.0]  # exactly one second apart, min_shot 0.5
    kept, holds = _plan(cuts, 12.0, min_shot=0.5, max_per_10s=10)
    _approx_list(kept, cuts, tol=EPS)
    assert holds == []


def test_FZ4_rate_limit_allows_exactly_max_minus_one_in_window_then_next():
    # max 3 per 10 s: the third cut still sees only two kept in the window
    cuts = [1.0, 2.0, 3.0]
    kept, holds = _plan(cuts, 30.0, min_shot=0.5, max_per_10s=3)
    _approx_list(kept, cuts, tol=EPS)
    assert holds == []


def test_FZ4_single_allowed_cut():
    kept, holds = _plan([5.0], 12.0)
    _approx_list(kept, [5.0], tol=EPS)
    assert holds == []


# ---------------------------------------------------------------------------
# FZ6: total on awkward input
# ---------------------------------------------------------------------------


def test_FZ6_empty_list_does_not_raise():
    kept, holds = plan_holds([], 5.0)
    assert list(kept) == [] and list(holds) == []


def test_FZ6_duplicate_cuts_do_not_raise_and_obey_invariants():
    for cuts in ([3.0, 3.0], [3.0, 3.0, 3.0, 3.0], [0.5, 0.5, 4.0, 4.0]):
        kept, holds = _plan(cuts, 12.0)
        _check_basic(cuts, 12.0, kept, holds, MIN_SHOT_S)


def test_FZ9_duplicate_of_an_allowed_cut_counts_once():
    kept, holds = _plan([3.0, 3.0], 12.0, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [3.0], tol=EPS)
    assert holds == []


def test_FZ9_many_duplicates_count_once():
    kept, holds = _plan([3.0, 3.0, 3.0, 3.0], 12.0, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [3.0], tol=EPS)
    assert holds == []


def test_FZ9_duplicates_give_the_same_result_as_the_single_cut():
    for cuts in ([0.5], [3.0, 3.5], [0.5, 0.85], [1.0, 1.2, 1.4, 1.6, 1.8]):
        doubled = [c for c in cuts for _ in range(2)]
        assert _plan(doubled, 16.5, min_shot=0.8, max_per_10s=10) == _plan(
            cuts, 16.5, min_shot=0.8, max_per_10s=10
        )


def test_FZ9_duplicate_of_a_rejected_cut_starts_one_hold():
    kept, holds = _plan([0.5, 0.5], 16.5, min_shot=0.8, max_per_10s=10)
    _approx_list(kept, [0.8])
    _approx_holds(holds, [(0.5, 0.8)])


def test_FZ9_cut_at_zero_is_ignored():
    kept, holds = _plan([0.0], 12.0, min_shot=0.8, max_per_10s=10)
    assert kept == [] and holds == []


def test_FZ9_cut_at_zero_does_not_disturb_the_other_cuts():
    with_zero = _plan([0.0, 3.0, 3.5], 12.0, min_shot=0.8, max_per_10s=10)
    without = _plan([3.0, 3.5], 12.0, min_shot=0.8, max_per_10s=10)
    assert with_zero == without


def test_FZ9_cut_within_a_nanosecond_of_zero_is_ignored():
    kept, holds = _plan([5e-10], 12.0, min_shot=0.8, max_per_10s=10)
    assert kept == [] and holds == []


def test_FZ9_cut_at_duration_is_ignored():
    kept, holds = _plan([10.0], 10.0, min_shot=0.8, max_per_10s=10)
    assert kept == [] and holds == []


def test_FZ9_cut_at_duration_does_not_disturb_the_other_cuts():
    with_end = _plan([4.0, 10.0], 10.0, min_shot=0.8, max_per_10s=10)
    without = _plan([4.0], 10.0, min_shot=0.8, max_per_10s=10)
    assert with_end == without
    _approx_list(with_end[0], [4.0], tol=EPS)
    assert with_end[1] == []


def test_FZ9_cut_within_a_nanosecond_of_duration_is_ignored():
    kept, holds = _plan([10.0 - 5e-10], 10.0, min_shot=0.8, max_per_10s=10)
    assert kept == [] and holds == []


def test_FZ9_cuts_at_zero_and_duration_together():
    kept, holds = _plan([0.0, 10.0], 10.0, min_shot=0.8, max_per_10s=10)
    assert kept == [] and holds == []


def test_FZ6_unsorted_input_is_sorted_first():
    a = _plan([8.0, 2.0, 5.0], 12.0)
    b = _plan([2.0, 5.0, 8.0], 12.0)
    assert a == b


def test_FZ6_unsorted_burst_gives_same_result_as_sorted():
    sorted_cuts = [0.5, 0.7, 3.0, 3.5, 9.0]
    shuffled = [9.0, 0.7, 3.5, 0.5, 3.0]
    assert _plan(shuffled, 16.5) == _plan(sorted_cuts, 16.5)


def test_FZ6_unsorted_input_obeys_invariants():
    cuts = [3.5, 3.0, 12.0, 0.0, 0.5, 0.5, 6.0]
    kept, holds = _plan(cuts, 12.0)
    _check_basic(cuts, 12.0, kept, holds, MIN_SHOT_S)


def test_FZ6_defaults_come_from_module_constants():
    # calling with explicit constants equals calling with defaults
    cuts = [0.5, 0.9, 3.0, 3.2, 8.0]
    assert _plan(cuts, 16.5) == _plan(
        cuts, 16.5, min_shot=MIN_SHOT_S, max_per_10s=MAX_CUTS_PER_10S
    )


def test_FZ6_tiny_clip_shorter_than_min_shot():
    kept, holds = _plan([0.1, 0.2], 0.5)
    _check_basic([0.1, 0.2], 0.5, kept, holds, MIN_SHOT_S)


def test_FZ6_min_shot_larger_than_clip():
    kept, holds = _plan([1.0, 2.0, 3.0], 5.0, min_shot=10.0, max_per_10s=1)
    _check_basic([1.0, 2.0, 3.0], 5.0, kept, holds, 10.0)


# ---------------------------------------------------------------------------
# Boundary behaviours pinned after a mutation run (G1 to G5).  Defaults:
# min_shot 0.8, max_per_10s 10.  Expected values that are inputs are compared
# with exact equality.
#
# G6 follows FZ9b (orchestrator ruling): a final hold (c, D) is emitted iff
# D - c > 1e-6; a shorter one is dropped and the cut ignored.
# ---------------------------------------------------------------------------


def test_G1_cut_at_one_nanosecond_is_ignored():
    # FZ9: a cut at c <= 1e-9 is ignored, the boundary included
    assert plan_holds([1e-9], 5.0) == ([], [])


def test_G2_cut_one_nanosecond_short_of_min_shot_is_allowed():
    # FZ10: c - last >= min_shot - 1e-9 counts as allowed, the boundary included
    c = 0.8 - 1e-9
    assert plan_holds([c], 5.0) == ([c], [])


def test_G3_rate_window_edge_half_a_nanosecond_inside_tolerance():
    # FZ10 and FZ11: the window is (r - 10, r] with the tolerance in favour of
    # "allowed", so 1.0 has left the window for r = 11.0 - 5e-10 and only one
    # kept time (2.0) counts against max_per_10s = 2
    cuts = [1.0, 2.0, 11.0 - 5e-10]
    assert plan_holds(cuts, 30.0, max_per_10s=2) == (cuts, [])


def test_G4_rate_window_edge_exactly_one_nanosecond_inside_tolerance():
    # FZ10 and FZ11: same as G3 at exactly the 1e-9 tolerance (inclusive).
    # Float rounding decides this boundary by a few 1e-15, so the spec only
    # supports it on the reading that the tolerance edge is inclusive.
    cuts = [1.0, 2.0, 11.0 - 1e-9]
    assert plan_holds(cuts, 30.0, max_per_10s=2) == (cuts, [])


def test_G5_tail_exactly_min_shot_plus_a_tenth_keeps_the_release():
    # release at 0.4 leaves 0.9 - 0.4 = 0.5 = min_shot + 0.1: not shorter, so
    # the live source returns at 0.4 and the hold does not run to duration
    kept, holds = plan_holds([0.2], 0.9, min_shot=0.4)
    assert (kept, holds) == ([0.4], [(0.2, 0.4)])


def test_G6_final_hold_shorter_than_a_microsecond_is_dropped():
    # FZ9b: D - c = 5e-7 is not above 1e-6, so no hold and the cut is ignored
    assert plan_holds([4.9999995], 5.0) == ([], [])


def test_G6_final_hold_longer_than_a_microsecond_is_emitted():
    # FZ9b: D - c = 1e-5 is above 1e-6, so the final hold is emitted
    kept, holds = plan_holds([4.99999], 5.0)
    assert kept == []
    assert len(holds) == 1
    assert holds[0][0] == 4.99999
    assert abs(holds[0][1] - 5.0) <= 1e-12


def test_H4_cut_within_a_nanosecond_after_the_last_kept_time_is_skipped():
    # FZ9 (duplicate of the last kept time): 3.0 + 5e-10 is the same cut within
    # the 1e-9 tolerance, so it starts no hold
    assert plan_holds([3.0, 3.0 + 5e-10], 10.0) == ([3.0], [])
