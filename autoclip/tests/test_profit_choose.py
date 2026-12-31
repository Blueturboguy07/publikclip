"""Tests for campaign profit selection rules PR4, PR5, PR7 (and PR12 math purity).

Written from docs/INVARIANTS.md (PR4, PR5, PR7, PR12).
Includes independent second reference implementations of PR4 and PR5 checked on 2,000 fixed-seed random tables.
"""

from __future__ import annotations

import math
import random
import time as time_mod

import pytest

from autoclip.profit.choose import (
    BOLD,
    DROP,
    FIRST_WINS,
    KEEP,
    MAX,
    STEADY,
    TEST,
    WAIT,
    WEEK_MAX,
    WINS,
    Row,
    arrange,
    states,
    value_of,
)


# ---------------------------------------------------------------------------
# Independent reference implementations written directly from PR4 and PR5 text
# ---------------------------------------------------------------------------

def ref_pr4_states(rows: list[Row], n: int = 6) -> dict[str, str]:
    """PR4 directly from rule text:
    bar = max{value(c) : m(c) < n} over candidates.
    m(c) >= n: keep if value(c) > bar or no c' has m(c') < n, else drop.
    m(c) < n: test while k(c) < max(18, 3n), else wait.
    """
    untested = [r.value for r in rows if r.measured < n]
    bar = max(untested) if untested else None
    ahead = max(18, 3 * n)
    out: dict[str, str] = {}
    for r in rows:
        if r.measured >= n:
            out[r.id] = KEEP if (bar is None or r.value > bar) else DROP
        else:
            out[r.id] = TEST if r.made < ahead else WAIT
    return out


def ref_pr5_arrange(rows: list[Row], n: int = 6, *, day_cap: bool = True) -> list[tuple[str, str]]:
    """PR5 directly from rule text:
    Keepers and tests take turns, each by value from high to low;
    the keepers go first when at most half of all clips made in the last 24 hours are theirs,
    else the tests (clips of a campaign that now waits or was dropped were test clips).
    Then waiting ones, then dropped ones.
    A campaign in test with half of a normal day's clips or more today, and any campaign
    with 30 clips in 7 days, goes behind the others of its side.
    """
    st = ref_pr4_states(rows, n)
    by = {
        s: sorted((r for r in rows if st[r.id] == s), key=lambda r: (-r.value, r.id))
        for s in (KEEP, TEST, WAIT, DROP)
    }
    total_today = sum(r.today for r in rows)
    normal_day = max(total_today, sum(r.recent for r in rows) / 7.0)
    half_day = 0.5 * normal_day if day_cap else math.inf

    def order_side(items: list[Row], check_day: bool) -> list[Row]:
        def behind(r: Row) -> bool:
            return r.recent >= 30 or (check_day and r.today > 0 and r.today >= half_day)
        return [r for r in items if not behind(r)] + [r for r in items if behind(r)]

    keepers = order_side(by[KEEP], check_day=False)
    testers = order_side(by[TEST], check_day=True)
    keep_today = sum(r.today for r in by[KEEP])
    if keepers and 2 * keep_today <= total_today:
        first, second = keepers, testers
    else:
        first, second = testers, keepers

    ordered: list[Row] = []
    for i in range(max(len(first), len(second))):
        if i < len(first):
            ordered.append(first[i])
        if i < len(second):
            ordered.append(second[i])
    ordered.extend(by[WAIT])
    ordered.extend(by[DROP])
    return [(r.id, st[r.id]) for r in ordered]


def _random_table(rng: random.Random, n: int, *, allow_wait_drop_today: bool = True, allow_exact_half: bool = True) -> list[Row]:
    k = rng.randint(1, 14)
    ahead = max(18, 3 * n)
    rows: list[Row] = []
    for i in range(k):
        measured = rng.choice([0, 1, n - 1, n, n + 1, rng.randint(0, n + 6)])
        made = max(measured, rng.choice([measured, ahead - 1, ahead, ahead + 2, rng.randint(measured, ahead + 8)]))
        recent = rng.choice([0, 5, 29, 30, 31, rng.randint(0, 40)])
        today = rng.choice([0, 1, 2, 4, 8, rng.randint(0, 12)])
        if not allow_wait_drop_today and (measured >= n or made >= ahead):
            # Keep today clips on KEEP/TEST only when testing clean tables
            pass
        val = round(rng.choice([0.0, 0.5, 1.0, 2.0, 2.0, 5.0, rng.uniform(0.0, 20.0)]), 2)
        rows.append(Row(f"c{i:02d}", val, float(measured), float(made), float(recent), float(today)))
    if not allow_wait_drop_today:
        st = ref_pr4_states(rows, n)
        rows = [
            Row(r.id, r.value, r.measured, r.made, r.recent, 0.0 if st[r.id] in (WAIT, DROP) else r.today)
            for r in rows
        ]
    if not allow_exact_half:
        for _ in range(10):
            total_t = sum(r.today for r in rows)
            half = 0.5 * max(total_t, sum(r.recent for r in rows) / 7.0)
            hit = next((i for i, r in enumerate(rows) if r.today > 0 and abs(r.today - half) < 1e-6), None)
            if hit is None:
                break
            r = rows[hit]
            rows[hit] = Row(r.id, r.value, r.measured, r.made, r.recent, r.today + 0.13)
    return rows


# ---------------------------------------------------------------------------
# PR4: 2,000 random tables + exact limits + sequences + order invariance
# ---------------------------------------------------------------------------

def test_pr4_states_matches_reference_on_2000_random_tables() -> None:
    """PR4: compare choose.states against independent rule-text reference on 2,000 seeded random tables."""
    rng = random.Random(4004)
    for _ in range(2_000):
        n = rng.choice([1, 3, 6, 8, 10])
        ahead = max(18, 3 * n)
        rows = _random_table(rng, n)
        assert states(rows, n=n, ahead=ahead) == ref_pr4_states(rows, n=n)


def test_pr4_exact_limits_and_neighbors() -> None:
    """PR4: exact limits and +/- 1 step for measured=n, value=bar, made=max(18, 3n), and no-untested case."""
    # measured at n-1, n, n+1; value at bar-eps, bar, bar+eps
    rows = [
        Row("untested_bar", value=5.0, measured=5, made=5),      # m = n-1 -> TEST, sets bar = 5.0
        Row("exact_bar", value=5.0, measured=6, made=6),         # m = n, value == bar -> DROP
        Row("above_bar", value=5.0001, measured=6, made=6),      # m = n, value > bar -> KEEP
        Row("below_bar", value=4.9999, measured=7, made=7),      # m = n+1, value < bar -> DROP
        Row("made_17", value=2.0, measured=2, made=17),          # k = 17 < 18 -> TEST
        Row("made_18", value=2.0, measured=2, made=18),          # k = 18 >= 18 -> WAIT
        Row("made_19", value=2.0, measured=2, made=19),          # k = 19 >= 18 -> WAIT
    ]
    st = states(rows, n=6, ahead=max(18, 3 * 6))
    assert st == {
        "untested_bar": TEST,
        "exact_bar": DROP,
        "above_bar": KEEP,
        "below_bar": DROP,
        "made_17": TEST,
        "made_18": WAIT,
        "made_19": WAIT,
    }

    # Waiting campaign (m < n, k >= 18) STILL sets bar because m(c) < n!
    rows_wait_bar = [
        Row("waiter", value=9.0, measured=3, made=20),
        Row("mature_mid", value=7.0, measured=6, made=6),
        Row("mature_top", value=9.5, measured=6, made=6),
    ]
    assert states(rows_wait_bar, n=6, ahead=18) == {
        "waiter": WAIT,
        "mature_mid": DROP,
        "mature_top": KEEP,
    }

    # When NO campaign has m(c) < n, every campaign is KEEP (even value == 0.0)
    all_mature = [
        Row("a", value=0.0, measured=6, made=6),
        Row("b", value=10.0, measured=12, made=12),
    ]
    assert states(all_mature, n=6, ahead=18) == {"a": KEEP, "b": KEEP}

    # Custom n=8 -> max(18, 3*8) = 24; boundary at 23, 24, 25
    rows_n8 = [
        Row("k23", value=3.0, measured=7, made=23),
        Row("k24", value=3.0, measured=7, made=24),
        Row("k25", value=3.0, measured=7, made=25),
    ]
    assert states(rows_n8, n=8, ahead=max(18, 3 * 8)) == {"k23": TEST, "k24": WAIT, "k25": WAIT}


def test_pr4_lifecycle_sequence_test_wait_keep_drop_keep() -> None:
    """PR4: one campaign transitions test -> wait -> keep -> drop -> keep over time."""
    rival = Row("rival", value=4.0, measured=2, made=2)
    # 1. Start: test
    assert states([Row("c", 5.0, measured=0, made=0), rival], n=6, ahead=18)["c"] == TEST
    # 2. Made 18 clips before 6 measured: wait
    assert states([Row("c", 5.0, measured=3, made=18), rival], n=6, ahead=18)["c"] == WAIT
    # 3. 6 clips measured, value 5.0 > bar 4.0: keep
    assert states([Row("c", 5.0, measured=6, made=18), rival], n=6, ahead=18)["c"] == KEEP
    # 4. New untested campaign raises bar to 7.0: drop
    hot = Row("hot", value=7.0, measured=1, made=1)
    assert states([Row("c", 5.0, measured=6, made=18), rival, hot], n=6, ahead=18)["c"] == DROP
    # 5. Campaign c improves to 8.0 (or hot finishes testing): keep again
    assert states([Row("c", 8.0, measured=8, made=18), rival, hot], n=6, ahead=18)["c"] == KEEP
    hot_done = Row("hot", value=7.0, measured=6, made=6)
    assert states([Row("c", 5.0, measured=8, made=18), rival, hot_done], n=6, ahead=18)["c"] == KEEP


# ---------------------------------------------------------------------------
# PR5: 2,000 random tables + exact limits + turn-taking + day/week caps
# ---------------------------------------------------------------------------

def test_pr5_arrange_matches_reference_on_2000_random_tables_full() -> None:
    """PR5: compare choose.arrange against independent rule-text reference on 2,000 unrestricted random tables."""
    rng = random.Random(5005)
    for idx in range(2_000):
        n = rng.choice([2, 4, 6, 8])
        ahead = max(18, 3 * n)
        rows = _random_table(rng, n, allow_wait_drop_today=True, allow_exact_half=True)
        got = arrange(rows, n=n, ahead=ahead)
        want = ref_pr5_arrange(rows, n=n)
        assert got == want, f"PR5 mismatch on table {idx} (n={n}): rows={rows}\ngot ={got}\nwant={want}"


def test_pr5_arrange_matches_reference_on_2000_clean_tables() -> None:
    """PR5: compare choose.arrange against reference on 2,000 random tables without wait/drop today or exact-half ties."""
    rng = random.Random(5006)
    for idx in range(2_000):
        n = rng.choice([2, 4, 6, 8])
        ahead = max(18, 3 * n)
        rows = _random_table(rng, n, allow_wait_drop_today=False, allow_exact_half=False)
        got = arrange(rows, n=n, ahead=ahead)
        want = ref_pr5_arrange(rows, n=n)
        assert got == want, f"PR5 clean mismatch on table {idx}: got={got} want={want}"


def test_pr5_fewer_24h_clips_side_goes_first_even_with_wait_drop_today() -> None:
    """PR5: keepers go first when at most half of ALL 24h clips are theirs (wait/drop count as test clips), else tests."""
    # Direct comparison without wait/drop: 4/5 > 1/2 -> TEST first; 1/5 <= 1/2 -> KEEP first; 2/4 == 1/2 -> KEEP first
    rows_test_fewer = [
        Row("k1", value=10.0, measured=6, made=6, recent=6, today=4),
        Row("t1", value=8.0, measured=2, made=2, recent=2, today=1),
    ]
    assert arrange(rows_test_fewer) == [("t1", TEST), ("k1", KEEP)]

    rows_keep_fewer = [
        Row("k1", value=10.0, measured=6, made=6, recent=6, today=1),
        Row("t1", value=8.0, measured=2, made=2, recent=2, today=4),
    ]
    assert arrange(rows_keep_fewer) == [("k1", KEEP), ("t1", TEST)]

    rows_exact_half = [
        Row("k1", value=10.0, measured=6, made=6, recent=6, today=2),
        Row("t1", value=8.0, measured=2, made=2, recent=2, today=2),
    ]
    assert arrange(rows_exact_half) == [("k1", KEEP), ("t1", TEST)]

    # Exact boundary WITH WAIT/DROP clips (they count in total as test clips):
    # KEEP=6, TEST=2, WAIT=4 -> total=12, 2*6 == 12 (at most half) -> KEEP first
    rows_wait_at_half = [
        Row("k1", value=10.0, measured=6, made=6, recent=6, today=6),
        Row("t1", value=8.0, measured=2, made=2, recent=2, today=2),
        Row("w1", value=7.0, measured=2, made=18, recent=18, today=4),
    ]
    assert arrange(rows_wait_at_half)[0] == ("k1", KEEP)

    # KEEP=7, TEST=2, WAIT=4 -> total=13, 2*7 > 13 (over half) -> TEST first
    rows_wait_over_half = [
        Row("k1", value=10.0, measured=6, made=6, recent=6, today=7),
        Row("t1", value=8.0, measured=2, made=2, recent=2, today=2),
        Row("w1", value=7.0, measured=2, made=18, recent=18, today=4),
    ]
    assert arrange(rows_wait_over_half)[0] == ("t1", TEST)

    # KEEP=5, TEST=1, WAIT=10 -> total=16, 2*5 <= 16 (at most half) -> KEEP first
    rows_with_wait = [
        Row("k1", value=10.0, measured=6, made=6, recent=6, today=5),
        Row("t1", value=8.0, measured=2, made=2, recent=2, today=1),
        Row("w1", value=7.0, measured=2, made=18, recent=18, today=10),
    ]
    assert arrange(rows_with_wait)[0] == ("k1", KEEP)


def test_pr5_day_half_and_week_30_exact_boundaries() -> None:
    """PR5: exact limits for 'half of a normal day's clips or more today' (TEST) and '30 clips in 7 days'."""
    # Week limit: 29 stays in front, 30 and 31 go behind others of their side
    rows_week = [
        Row("k_30", value=20.0, measured=6, made=30, recent=30, today=0),
        Row("k_31", value=19.0, measured=6, made=31, recent=31, today=0),
        Row("k_29", value=15.0, measured=6, made=29, recent=29, today=0),
        Row("t_30", value=12.0, measured=2, made=10, recent=30, today=0),
        Row("t_29", value=10.0, measured=2, made=10, recent=29, today=0),
    ]
    res = arrange(rows_week, day_cap=False)
    keep_ids = [cid for cid, s in res if s == KEEP]
    test_ids = [cid for cid, s in res if s == TEST]
    assert keep_ids == ["k_29", "k_30", "k_31"]
    assert test_ids == ["t_29", "t_30"]

    # Day limit: over half of normal day (total=10, half=5): 6 goes behind others of TEST side
    rows_over = [
        Row("t_6", value=20.0, measured=1, made=6, recent=6, today=6),
        Row("t_2a", value=10.0, measured=1, made=2, recent=2, today=2),
        Row("t_2b", value=5.0, measured=1, made=2, recent=2, today=2),
    ]
    assert [cid for cid, _ in arrange(rows_over)] == ["t_2a", "t_2b", "t_6"]

    # Exact half (today=4, total=8, recent/7 < 8 -> normal day = 8, half = 4): half OR MORE -> goes behind!
    rows_exact_half = [
        Row("t_half", value=20.0, measured=1, made=4, recent=4, today=4),
        Row("t_2a", value=10.0, measured=1, made=2, recent=2, today=2),
        Row("t_2b", value=5.0, measured=1, made=2, recent=2, today=2),
    ]
    assert [cid for cid, _ in arrange(rows_exact_half)] == ["t_2a", "t_2b", "t_half"]

    # Strictly below half (today=3, total=8, normal day = 8, half = 4): stays first!
    rows_below_half = [
        Row("t_below", value=20.0, measured=1, made=3, recent=3, today=3),
        Row("t_3", value=10.0, measured=1, made=3, recent=3, today=3),
        Row("t_2", value=5.0, measured=1, made=2, recent=2, today=2),
    ]
    assert [cid for cid, _ in arrange(rows_below_half)] == ["t_below", "t_3", "t_2"]


def test_pr5_turn_taking_and_order_invariance() -> None:
    """PR5: interleaving turns, wait before drop, tie-break by id, and permutation invariance of input."""
    rows = [
        Row("k1", value=12.0, measured=6, made=6, today=0),
        Row("k2", value=10.0, measured=6, made=6, today=0),
        Row("k3", value=9.0, measured=6, made=6, today=0),
        Row("t1", value=8.0, measured=1, made=1, today=0),
        Row("t2", value=7.0, measured=1, made=1, today=0),
        Row("w1", value=6.0, measured=1, made=18, today=0),
        Row("w2", value=5.0, measured=1, made=18, today=0),
        Row("d1", value=4.0, measured=6, made=6, today=0),
        Row("d2", value=3.0, measured=6, made=6, today=0),
    ]
    expected = [
        ("k1", KEEP), ("t1", TEST),
        ("k2", KEEP), ("t2", TEST),
        ("k3", KEEP),
        ("w1", WAIT), ("w2", WAIT),
        ("d1", DROP), ("d2", DROP),
    ]
    assert arrange(rows) == expected
    rng = random.Random(123)
    for _ in range(20):
        shuffled = list(rows)
        rng.shuffle(shuffled)
        assert arrange(shuffled) == expected
    assert arrange([]) == []


# ---------------------------------------------------------------------------
# PR7: Profiles (max, steady, bold, wins, unknown) and boundaries
# ---------------------------------------------------------------------------

def test_pr7_profile_formulas_and_boundaries() -> None:
    """PR7: exact formula for max, steady, bold, wins, unknown name, and wins=7/8/9 & paid_usd=2.99/3.00/3.01."""
    usd, p, paid = 2.0, 0.25, 8.0
    assert value_of(usd, p, paid, MAX, wins=0) == pytest.approx(2.0)
    assert value_of(usd, p, paid, STEADY, wins=0) == pytest.approx(usd * (p ** 0.6))
    assert value_of(usd, p, paid, BOLD, wins=0) == pytest.approx(usd * (p ** -0.35))

    # wins profile: p * min(paid_usd, 3.0) for wins < 8, then usd for wins >= 8
    assert FIRST_WINS == 8
    assert value_of(usd, p, 2.99, WINS, wins=0) == pytest.approx(p * 2.99)
    assert value_of(usd, p, 3.00, WINS, wins=7) == pytest.approx(p * 3.00)
    assert value_of(usd, p, 3.01, WINS, wins=7) == pytest.approx(p * 3.00)
    assert value_of(usd, p, 8.00, WINS, wins=7) == pytest.approx(p * 3.00)
    assert value_of(usd, p, 8.00, WINS, wins=8) == pytest.approx(usd)
    assert value_of(usd, p, 8.00, WINS, wins=9) == pytest.approx(usd)

    # Unknown names act as max
    for bogus in ("", "turbo", "MAX", None, 42):
        assert value_of(usd, p, paid, bogus, wins=0) == pytest.approx(usd)  # type: ignore[arg-type]


def test_pr7_risk_ordering_steady_vs_bold_vs_max() -> None:
    """PR7: steady prefers higher p at equal usd; bold prefers lower p (bigger hits) at equal usd."""
    # Both have usd = 4.0: safe pays $5 at p=0.8; lottery pays $40 at p=0.1
    assert value_of(4.0, 0.8, 5.0, MAX) == pytest.approx(value_of(4.0, 0.1, 40.0, MAX))
    assert value_of(4.0, 0.8, 5.0, STEADY) > value_of(4.0, 0.1, 40.0, STEADY)
    assert value_of(4.0, 0.1, 40.0, BOLD) > value_of(4.0, 0.8, 5.0, BOLD)
    assert value_of(4.0, 0.8, 5.0, WINS, wins=0) > value_of(4.0, 0.1, 40.0, WINS, wins=0)


def test_pr7_zero_probability_pays_zero_in_all_profiles() -> None:
    """PR7: when p_paid == 0 (cannot pay), value must be 0 in every profile including wins."""
    for prof in (MAX, STEADY, BOLD, WINS, "unknown"):
        v = value_of(0.0, 0.0, 10.0, prof, wins=0)
        assert v == 0.0, f"PR7 violated for profile={prof}: expected 0.0, got {v}"


def test_pr12_choose_is_pure_no_clock_no_random(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR12: choose.py never reads the clock or random numbers and is deterministic."""
    def forbid(*args, **kwargs):
        raise AssertionError("clock or random called inside pure choose math")

    monkeypatch.setattr(random, "random", forbid)
    monkeypatch.setattr(time_mod, "time", forbid)
    monkeypatch.setattr(time_mod, "monotonic", forbid)

    rows = [Row("a", 5.0, 6, 6, 2, 1), Row("b", 4.0, 1, 1, 1, 1)]
    assert arrange(rows) == arrange(rows)
    assert value_of(3.0, 0.5, 6.0, STEADY) == value_of(3.0, 0.5, 6.0, STEADY)
    assert WEEK_MAX == 30
