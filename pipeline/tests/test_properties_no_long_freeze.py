"""Hypothesis and exhaustive property tests for FZ1 to FZ6 (no long frozen picture).

Written against ROUND-SPEC.md (public contract only).  Property names carry the
rule id.  Every Hypothesis test is derandomized with a modest example count.
Where the input space is small (cuts on a 0.1 s grid in a 3 s clip, up to four
cuts) the check is exhaustive instead of sampled.

Amended rules (orchestrator rulings): FZ8 live picture between holds (cuts in
[r - 1e-9, r + min_shot) after a release r are ignored), FZ9 (cut at 0 or at
duration ignored, duplicates once), FZ10 (1e-9 tolerance on the allowed test),
FZ11 (cap wins over the cut rate, window (r - 10, r]), FZ12 (spacing, the
reworded FZ3).

PICTURE: holds that touch merge into one frozen stretch, and that stretch is
bounded like a single hold; between two frozen stretches there must be at least
min_shot of live picture (FZ8).

Derived checks (not numbered in the spec, but implied by the release rule) are
named FZ2_tail_room, FZ2_accounting, FZ11_rate, FZ7_provenance, FZ8_live_gap
and PICTURE.
"""

from __future__ import annotations

import functools
import itertools
from typing import Iterable

from hypothesis import HealthCheck, given, settings, strategies as st

from publikclip_pipeline.autoclip_profile import probe
from publikclip_pipeline.autoclip_profile.probe import (
    MAX_CUTS_PER_10S,
    MIN_SHOT_S,
    plan_holds,
)

HOLD_MAX = 1.0  # HOLD_MAX_S from the spec
EPS = 1e-9
LOOSE = 1e-6

SETTINGS = settings(
    derandomize=True,
    max_examples=150,
    deadline=None,
    suppress_health_check=list(HealthCheck),
)


# ---------------------------------------------------------------------------
# Reference helpers, written from the spec only
# ---------------------------------------------------------------------------


def old_rule_all_allowed(sorted_cuts, duration, min_shot, max_per_10s) -> bool:
    """True when every cut is allowed under the old rule: the shot before it
    lasted at least min_shot, duration minus the cut is at least min_shot + 0.1,
    and fewer than max_per_10s kept times lie in the 10 s before it."""
    kept: list[float] = []
    last = 0.0
    for c in sorted_cuts:
        if c - last < min_shot:
            return False
        if duration - c < min_shot + 0.1:
            return False
        if sum(1 for k in kept if c - 10.0 < k <= c) >= max_per_10s:
            return False
        kept.append(c)
        last = c
    return True


def frozen_stretches(holds, tol=EPS):
    """Maximal stretches of frozen picture: holds that touch are merged."""
    out: list[list[float]] = []
    for a, b in sorted(holds):
        if out and a - out[-1][1] <= tol:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def picture_timeline(kept, holds, duration):
    """On-screen timeline from (kept, holds): list of (start, end, state)."""
    marks = sorted(set([0.0, duration] + [h[0] for h in holds] + [h[1] for h in holds]))
    segs = []
    for lo, hi in zip(marks, marks[1:]):
        if hi - lo <= 0:
            continue
        mid = 0.5 * (lo + hi)
        frozen = any(a <= mid < b for a, b in holds)
        segs.append((lo, hi, "frozen" if frozen else "live"))
    return segs


def violations(cuts, duration, min_shot, max_per_10s, kept, holds):
    """Return {rule_id: [message, ...]} for one plan_holds result."""
    v: dict[str, list[str]] = {
        k: []
        for k in (
            "FZ1",
            "H2_strict",
            "FZ2",
            "FZ2_tail_room",
            "FZ2_accounting",
            "FZ12",
            "FZ11_rate",
            "FZ7_provenance",
            "FZ8_live_gap",
            "PICTURE",
        )
    }
    tail_allow = min_shot + 0.1

    # FZ1
    for a, b in holds:
        if not (0.0 <= a < b <= duration + EPS):
            v["FZ1"].append(f"hold ({a},{b}) outside 0 <= a < b <= {duration}")
            continue
        bound = HOLD_MAX + EPS
        if abs(b - duration) <= EPS:
            bound = HOLD_MAX + tail_allow + EPS
        if b - a > bound:
            v["FZ1"].append(f"hold ({a},{b}) length {b - a} > {bound}")

    # H2: strict bound.  A hold ending before the clip end is at most
    # HOLD_MAX_S + 1e-9; a hold ending at the clip end is longer than 1e-6
    # (FZ9b) and strictly shorter than HOLD_MAX_S + min_shot + 0.1.
    for a, b in holds:
        if abs(b - duration) <= EPS:
            if not (1e-6 < b - a < HOLD_MAX + min_shot + 0.1):
                v["H2_strict"].append(
                    f"final hold ({a},{b}) length {b - a} not in (1e-6, {HOLD_MAX + min_shot + 0.1})"
                )
        elif b - a > HOLD_MAX + 1e-9:
            v["H2_strict"].append(f"hold ({a},{b}) length {b - a} > {HOLD_MAX} + 1e-9")

    # FZ2
    for i in range(1, len(holds)):
        if holds[i - 1][1] > holds[i][0] + EPS:
            v["FZ2"].append(f"holds overlap or out of order: {holds[i - 1]} {holds[i]}")
    for i in range(1, len(kept)):
        if not kept[i] > kept[i - 1]:
            v["FZ2"].append(f"kept not strictly increasing: {kept}")
            break
    for k in kept:
        if not (0.0 < k < duration):
            v["FZ2"].append(f"kept {k} not in (0, {duration})")
    for k in kept:
        for a, b in holds:
            if a + EPS < k < b - EPS:
                v["FZ2"].append(f"kept {k} lies strictly inside hold ({a},{b})")

    # derived: live source returns only with room for a shot after it
    for k in kept:
        if duration - k < tail_allow - EPS:
            v["FZ2_tail_room"].append(f"kept {k}: tail {duration - k} < {tail_allow}")

    # derived: every source cut is kept, inside a hold [a, b), ignored at 0 or
    # at duration (FZ9), or ignored just after a release (FZ8)
    releases = [k for k in kept if any(abs(b - k) <= LOOSE for a, b in holds)]
    for c in cuts:
        ok = any(abs(c - k) <= LOOSE for k in kept)
        ok = ok or any(a - LOOSE <= c < b + LOOSE for a, b in holds)
        ok = ok or c <= LOOSE or c >= duration - LOOSE
        ok = ok or any(r - LOOSE <= c < r + min_shot + LOOSE for r in releases)
        if not ok:
            v["FZ2_accounting"].append(f"cut {c} neither kept, held nor ignored")

    # FZ8: after a release, no hold starts and no kept time falls inside the
    # ignore window [r, r + min_shot)
    for r in releases:
        for a, b in holds:
            if a >= r - EPS and a - r < min_shot - EPS:
                v["FZ8_live_gap"].append(f"hold ({a},{b}) starts {a - r} after release {r}")
        for k in kept:
            if k > r + EPS and k - r < min_shot - EPS:
                v["FZ8_live_gap"].append(f"kept {k} within min_shot after release {r}")

    # FZ12 (the reworded FZ3)
    def forced(k):
        return any(abs(b - k) <= EPS and abs((b - a) - HOLD_MAX) <= EPS for a, b in holds)

    floor = min(min_shot, HOLD_MAX) - EPS
    prev = 0.0
    for idx, k in enumerate(kept):
        gap = k - prev
        if gap < floor:
            v["FZ12"].append(f"kept {k}: gap {gap} < min(min_shot, cap) {floor}")
        elif gap < min_shot - EPS and not forced(k):
            v["FZ12"].append(f"kept {k}: gap {gap} < min_shot {min_shot} and not cap-forced")
        prev = k

    # FZ11: rate limit holds for every kept time that was not cap-forced
    for k in kept:
        if forced(k):
            continue
        n = sum(1 for j in kept if k - 10.0 + EPS < j <= k + EPS)
        if n > max_per_10s:
            v["FZ11_rate"].append(f"kept {k}: {n} kept in 10 s > {max_per_10s}")

    # FZ7 provenance: a kept time is a source cut or the end of a hold
    for k in kept:
        is_cut = any(abs(k - c) <= LOOSE for c in cuts)
        is_release = any(abs(k - b) <= LOOSE for a, b in holds)
        if not (is_cut or is_release):
            v["FZ7_provenance"].append(f"kept {k} is neither a source cut nor a hold end")

    # picture model: no frozen stretch longer than the FZ1 bound
    segs = picture_timeline(kept, holds, duration)
    for lo, hi, state in segs:
        if lo < -EPS or hi > duration + EPS:
            v["PICTURE"].append(f"segment ({lo},{hi}) outside clip")
    stretches = frozen_stretches(holds)
    for a, b in stretches:
        bound = HOLD_MAX + EPS
        if abs(b - duration) <= EPS:
            bound = HOLD_MAX + tail_allow + EPS
        if b - a > bound:
            v["PICTURE"].append(
                f"frozen stretch ({a},{b}) length {b - a} > {bound} (holds {holds}, kept {kept})"
            )
    for (a0, b0), (a1, b1) in zip(stretches, stretches[1:]):
        if a1 - b0 < min_shot - EPS:
            v["PICTURE"].append(
                f"only {a1 - b0} of live picture between frozen ({a0},{b0}) and ({a1},{b1}), "
                f"need min_shot {min_shot}"
            )
    return v


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------


@st.composite
def configs(draw):
    min_shot = draw(
        st.one_of(
            st.just(MIN_SHOT_S),
            st.sampled_from([0.1, 0.3, 0.8, 1.0, 1.5, 2.5]),
            st.floats(min_value=0.05, max_value=3.0, allow_nan=False),
        )
    )
    max_per = draw(
        st.one_of(
            st.just(MAX_CUTS_PER_10S),
            st.integers(min_value=1, max_value=4),
            st.integers(min_value=1, max_value=12),
        )
    )
    return min_shot, max_per


@st.composite
def clips(draw):
    duration = draw(
        st.one_of(
            st.sampled_from([0.5, 1.0, 1.6, 3.0, 5.0, 12.0, 16.5, 30.0]),
            st.floats(min_value=0.05, max_value=40.0, allow_nan=False),
        )
    )
    return duration


@st.composite
def cut_lists(draw, duration):
    size = draw(st.integers(min_value=0, max_value=25))
    cuts: list[float] = []
    for _ in range(size):
        kind = draw(st.integers(min_value=0, max_value=5))
        if kind == 0:
            t = draw(st.floats(min_value=0.0, max_value=duration, allow_nan=False))
        elif kind == 1:
            n = int(duration / 0.1)
            t = round(0.1 * draw(st.integers(min_value=0, max_value=n)), 10)
        elif kind == 2:
            t = round(0.3 * draw(st.integers(min_value=0, max_value=int(duration / 0.3))), 10)
        elif kind == 3:
            t = draw(st.sampled_from([0.0, duration, duration - 0.4, 0.5]))
        elif kind == 4 and cuts:
            t = draw(st.sampled_from(cuts))  # duplicate
        else:
            t = draw(st.floats(min_value=0.0, max_value=min(duration, 4.0), allow_nan=False))
        cuts.append(min(max(t, 0.0), duration))
    return cuts


@st.composite
def scenarios(draw):
    duration = draw(clips())
    min_shot, max_per = draw(configs())
    cuts = draw(cut_lists(duration))
    return cuts, duration, min_shot, max_per


@st.composite
def allowed_scenarios(draw):
    """Cut lists every cut of which is allowed under the old rule (built up
    sequentially, with margins so no boundary float decides the outcome)."""
    min_shot, max_per = draw(configs())
    duration = draw(st.floats(min_value=1.0, max_value=60.0, allow_nan=False))
    extras = draw(
        st.lists(
            st.one_of(
                st.floats(min_value=1e-4, max_value=3.0, allow_nan=False),
                st.sampled_from([0.5, 1.0, 2.0, 4.0]),
            ),
            max_size=14,
        )
    )
    cuts: list[float] = []
    t = 0.0
    for extra in extras:
        c = t + min_shot + extra
        if duration - c < min_shot + 0.1 + 1e-6:
            break
        if any(abs(c - k - 10.0) < 1e-6 for k in cuts):
            break
        if sum(1 for k in cuts if c - 10.0 < k <= c) >= max_per:
            break
        cuts.append(c)
        t = c
    return cuts, duration, min_shot, max_per


def _run(cuts, duration, min_shot, max_per):
    kept, holds = plan_holds(list(cuts), duration, min_shot, max_per)
    return list(kept), [tuple(h) for h in holds]


def _assert_rule(rule, scenario):
    cuts, duration, min_shot, max_per = scenario
    kept, holds = _run(*scenario)
    v = violations(sorted(cuts), duration, min_shot, max_per, kept, holds)
    assert not v[rule], (rule, scenario, kept, holds, v[rule][:3])


# ---------------------------------------------------------------------------
# Hypothesis properties
# ---------------------------------------------------------------------------


@SETTINGS
@given(scenarios())
def test_FZ1_hold_length_bound(scenario):
    _assert_rule("FZ1", scenario)


@SETTINGS
@given(scenarios())
def test_H2_strict_hold_length_bounds(scenario):
    _assert_rule("H2_strict", scenario)


@SETTINGS
@given(scenarios())
def test_FZ13_hold_measures_for_generated_plans(scenario):
    cuts, duration, min_shot, max_per = scenario
    kept, holds = _run(*scenario)
    longest = probe.longest_hold(holds)
    held = probe.held_seconds(holds)
    if not holds:
        assert longest == 0.0 and held == 0.0, (scenario, longest, held)
        return
    assert longest <= held + 1e-9, (scenario, holds, longest, held)
    assert held <= min(duration, len(holds) * longest) + 1e-9, (scenario, holds, longest, held)
    assert abs(longest - max(b - a for a, b in holds)) <= 1e-12
    assert abs(held - sum(b - a for a, b in holds)) <= 1e-9


@SETTINGS
@given(scenarios())
def test_FZ2_order_disjointness_and_ranges(scenario):
    _assert_rule("FZ2", scenario)


@SETTINGS
@given(scenarios())
def test_FZ2_tail_room_for_every_kept_time(scenario):
    _assert_rule("FZ2_tail_room", scenario)


@SETTINGS
@given(scenarios())
def test_FZ2_accounting_every_cut_kept_or_held(scenario):
    _assert_rule("FZ2_accounting", scenario)


@SETTINGS
@given(scenarios())
def test_FZ12_spacing(scenario):
    _assert_rule("FZ12", scenario)


@SETTINGS
@given(scenarios())
def test_FZ11_rate_limit_for_non_forced_kept_times(scenario):
    _assert_rule("FZ11_rate", scenario)


@SETTINGS
@given(scenarios())
def test_FZ8_live_picture_after_every_release(scenario):
    _assert_rule("FZ8_live_gap", scenario)


@SETTINGS
@given(scenarios())
def test_FZ7_provenance_kept_is_cut_or_release(scenario):
    _assert_rule("FZ7_provenance", scenario)


@SETTINGS
@given(scenarios())
def test_PICTURE_no_frozen_stretch_beyond_the_fz1_bound(scenario):
    _assert_rule("PICTURE", scenario)


@SETTINGS
@given(scenarios())
def test_FZ9b_every_final_hold_is_longer_than_a_microsecond(scenario):
    cuts, duration, min_shot, max_per = scenario
    kept, holds = _run(cuts, duration, min_shot, max_per)
    for a, b in holds:
        if abs(b - duration) <= EPS:
            assert b - a > 1e-6 - EPS, (scenario, holds)


@SETTINGS
@given(scenarios())
def test_FZ9_cut_at_zero_is_ignored(scenario):
    cuts, duration, min_shot, max_per = scenario
    assert _run(cuts + [0.0], duration, min_shot, max_per) == _run(
        cuts, duration, min_shot, max_per
    )
    assert _run(cuts + [5e-10], duration, min_shot, max_per) == _run(
        cuts, duration, min_shot, max_per
    )


@SETTINGS
@given(scenarios())
def test_FZ9_cut_at_duration_is_ignored(scenario):
    cuts, duration, min_shot, max_per = scenario
    assert _run(cuts + [duration], duration, min_shot, max_per) == _run(
        cuts, duration, min_shot, max_per
    )


@SETTINGS
@given(scenarios())
def test_FZ9_duplicate_cut_times_count_once(scenario):
    cuts, duration, min_shot, max_per = scenario
    assert _run(cuts + cuts, duration, min_shot, max_per) == _run(
        sorted(set(cuts)), duration, min_shot, max_per
    )


@SETTINGS
@given(
    st.floats(min_value=0.0, max_value=20.0, allow_nan=False),
    st.sampled_from([0.1, 0.3, 0.75, 0.8, 1.0, 1.5]),
    st.floats(min_value=0.0, max_value=3.0, allow_nan=False),
)
def test_FZ10_allowed_test_tolerates_float_noise(first_extra, min_shot, extra):
    # a cut exactly min_shot after a kept cut is allowed, whatever the float noise
    first = min_shot + first_extra
    second = first + min_shot
    duration = second + min_shot + 0.1 + 1.0 + extra
    kept, holds = plan_holds([first, second], duration, min_shot, 10)
    assert holds == [], (first, second, min_shot, kept, holds)
    assert len(kept) == 2 and abs(kept[0] - first) <= EPS and abs(kept[1] - second) <= EPS


@SETTINGS
@given(clips(), configs())
def test_FZ4_no_cuts_gives_empty_result(duration, cfg):
    min_shot, max_per = cfg
    assert plan_holds([], duration, min_shot, max_per) == ([], [])


@SETTINGS
@given(allowed_scenarios())
def test_FZ4_identity_on_inputs_every_cut_of_which_was_allowed(scenario):
    cuts, duration, min_shot, max_per = scenario
    # sanity of the generator against the stated old rule
    assert old_rule_all_allowed(sorted(cuts), duration, min_shot, max_per)
    kept, holds = _run(*scenario)
    assert holds == [], (scenario, kept, holds)
    assert len(kept) == len(cuts), (scenario, kept)
    for k, c in zip(kept, sorted(cuts)):
        assert abs(k - c) <= EPS, (scenario, kept)


@SETTINGS
@given(scenarios())
def test_FZ4_identity_whenever_the_old_rule_allows_every_cut(scenario):
    cuts, duration, min_shot, max_per = scenario
    ordered = sorted(cuts)
    # avoid inputs where a float boundary decides what "allowed" means
    last = 0.0
    kept_probe: list[float] = []
    for c in ordered:
        for edge in (c - last - min_shot, duration - c - (min_shot + 0.1)):
            if abs(edge) < LOOSE:
                return
        if any(abs(c - k - 10.0) < LOOSE for k in kept_probe):
            return
        kept_probe.append(c)
        last = c
    if not old_rule_all_allowed(ordered, duration, min_shot, max_per):
        return
    kept, holds = _run(*scenario)
    assert holds == [], (scenario, kept, holds)
    assert len(kept) == len(ordered)
    for k, c in zip(kept, ordered):
        assert abs(k - c) <= EPS


@SETTINGS
@given(scenarios())
def test_FZ6_total_never_raises_and_returns_lists(scenario):
    cuts, duration, min_shot, max_per = scenario
    kept, holds = plan_holds(list(cuts), duration, min_shot, max_per)
    assert isinstance(list(kept), list) and isinstance(list(holds), list)
    for h in holds:
        assert len(h) == 2


@SETTINGS
@given(scenarios(), st.randoms(use_true_random=False))
def test_FZ6_input_order_does_not_matter(scenario, rnd):
    cuts, duration, min_shot, max_per = scenario
    shuffled = list(cuts)
    rnd.shuffle(shuffled)
    assert plan_holds(shuffled, duration, min_shot, max_per) == plan_holds(
        sorted(cuts), duration, min_shot, max_per
    )


@SETTINGS
@given(
    st.floats(min_value=0.0, max_value=3.0, allow_nan=False),
    st.floats(min_value=1.0, max_value=40.0, allow_nan=False),
)
def test_FZ5_single_early_cut_never_freezes_more_than_one_second(cut, duration):
    kept, holds = plan_holds([cut], duration, MIN_SHOT_S, MAX_CUTS_PER_10S)
    for a, b in holds:
        limit = HOLD_MAX + EPS
        if abs(b - duration) <= EPS:
            limit = HOLD_MAX + MIN_SHOT_S + 0.1 + EPS
        assert b - a <= limit, (cut, duration, holds)
    assert sum(b - a for a, b in holds) <= HOLD_MAX + MIN_SHOT_S + 0.1 + EPS


# ---------------------------------------------------------------------------
# Exhaustive checks on a small grid: cuts on a 0.1 s grid in a 3 s clip,
# up to four cuts (duplicates allowed).  min_shot values are chosen off the
# grid so no float boundary decides allowed or not.
# ---------------------------------------------------------------------------

GRID = [round(0.1 * i, 10) for i in range(0, 31)]


def _grid_lists(max_len: int) -> Iterable[tuple[float, ...]]:
    for n in range(0, max_len + 1):
        yield from itertools.combinations_with_replacement(GRID, n)


@functools.lru_cache(maxsize=None)
def _exhaustive(min_shot, max_per, max_len):
    duration = 3.0
    failures: dict[str, tuple] = {}
    fz4_checked = 0
    for cuts in _grid_lists(max_len):
        kept, holds = plan_holds(list(cuts), duration, min_shot, max_per)
        kept, holds = list(kept), [tuple(h) for h in holds]
        v = violations(list(cuts), duration, min_shot, max_per, kept, holds)
        for rule, msgs in v.items():
            if msgs and rule not in failures:
                failures[rule] = (cuts, kept, holds, msgs[0])
        if old_rule_all_allowed(list(cuts), duration, min_shot, max_per):
            fz4_checked += 1
            same = (
                holds == []
                and len(kept) == len(cuts)
                and all(abs(k - c) <= EPS for k, c in zip(kept, cuts))
            )
            if not same and "FZ4" not in failures:
                failures["FZ4"] = (cuts, kept, holds, "not identity")
    return failures, fz4_checked


def _exhaustive_rule(rule, min_shot, max_per, max_len):
    failures, _ = _exhaustive(min_shot, max_per, max_len)
    assert rule not in failures, (rule, min_shot, max_per, failures[rule])


# default-like config (min_shot just off the 0.1 grid)
def test_FZ1_exhaustive_grid_default_like():
    _exhaustive_rule("FZ1", 0.75, MAX_CUTS_PER_10S, 4)


def test_FZ2_exhaustive_grid_default_like():
    _exhaustive_rule("FZ2", 0.75, MAX_CUTS_PER_10S, 4)


def test_FZ12_exhaustive_grid_default_like():
    _exhaustive_rule("FZ12", 0.75, MAX_CUTS_PER_10S, 4)


def test_FZ4_exhaustive_grid_default_like():
    failures, checked = _exhaustive(0.75, MAX_CUTS_PER_10S, 4)
    assert checked >= 20
    assert "FZ4" not in failures, failures.get("FZ4")


def test_FZ8_exhaustive_grid_default_like():
    _exhaustive_rule("FZ8_live_gap", 0.75, MAX_CUTS_PER_10S, 4)


def test_H2_exhaustive_grid_default_like():
    _exhaustive_rule("H2_strict", 0.75, MAX_CUTS_PER_10S, 4)


def test_H2_exhaustive_grid_tight_rate_and_long_min_shot():
    _exhaustive_rule("H2_strict", 0.35, 2, 4)
    _exhaustive_rule("H2_strict", 1.55, MAX_CUTS_PER_10S, 3)


def test_FZ13_exhaustive_grid_hold_measures():
    for min_shot, max_per, max_len in ((0.75, MAX_CUTS_PER_10S, 4), (0.35, 2, 4)):
        for cuts in _grid_lists(max_len):
            kept, holds = plan_holds(list(cuts), 3.0, min_shot, max_per)
            holds = [tuple(h) for h in holds]
            longest = probe.longest_hold(holds)
            held = probe.held_seconds(holds)
            if not holds:
                assert longest == 0.0 and held == 0.0
                continue
            assert longest <= held + 1e-9, (cuts, holds)
            assert held <= min(3.0, len(holds) * longest) + 1e-9, (cuts, holds)


def test_PICTURE_exhaustive_grid_default_like():
    _exhaustive_rule("PICTURE", 0.75, MAX_CUTS_PER_10S, 4)


def test_FZ2_accounting_and_tail_exhaustive_grid_default_like():
    failures, _ = _exhaustive(0.75, MAX_CUTS_PER_10S, 4)
    assert "FZ2_accounting" not in failures, failures.get("FZ2_accounting")
    assert "FZ2_tail_room" not in failures, failures.get("FZ2_tail_room")
    assert "FZ7_provenance" not in failures, failures.get("FZ7_provenance")


# short shots with a tight cut rate, so the rate window decides releases
def test_FZ1_FZ2_FZ12_FZ11_FZ8_exhaustive_grid_tight_rate():
    failures, checked = _exhaustive(0.35, 2, 4)
    for rule in (
        "FZ1",
        "FZ2",
        "FZ12",
        "FZ11_rate",
        "FZ8_live_gap",
        "FZ2_accounting",
        "FZ2_tail_room",
    ):
        assert rule not in failures, (rule, failures[rule])
    assert checked >= 20
    assert "FZ4" not in failures, failures.get("FZ4")


def test_PICTURE_exhaustive_grid_tight_rate():
    _exhaustive_rule("PICTURE", 0.35, 2, 4)


# min_shot longer than the hold cap: releases are cap-forced
def test_FZ1_FZ2_FZ12_FZ8_exhaustive_grid_min_shot_longer_than_cap():
    failures, _ = _exhaustive(1.55, MAX_CUTS_PER_10S, 3)
    for rule in ("FZ1", "FZ2", "FZ12", "FZ8_live_gap", "FZ2_accounting", "FZ2_tail_room"):
        assert rule not in failures, (rule, failures[rule])


def test_PICTURE_exhaustive_grid_min_shot_longer_than_cap():
    _exhaustive_rule("PICTURE", 1.55, MAX_CUTS_PER_10S, 3)
