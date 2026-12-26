"""Posting schedule rules PS1, PS2 and PS3 (docs/POSTING_SCHEDULE.md, owner decision 2026-12-22).

Written from the spec and its public contract only, before the module existed. Nothing here reads autoclip/src.
Expected values are the spec's own numbers written out by hand. If one of these fails, fix the code or change the
spec, never the number here. PS4 to PS9 have no function signature yet: see docs/POSTING_SCHEDULE_ACCEPTANCE.md.

The module is imported inside each call, so while it is missing every test here fails by name and the rest of the
suite still runs.
"""
from __future__ import annotations

import importlib
from datetime import date, timedelta

import pytest
from hypothesis import given, seed, settings, strategies as st

SEED = 20261222
HYP = settings(max_examples=500, deadline=None, database=None)
ONE_DAY = timedelta(days=1)
START = date(2026, 12, 22)  # yt_extra2 and yt_pebblo
W, P = "warmup", "paid"

# The spec's schedule, one row per n = day - start: (phase, warm-up target, paid target at 1 a day, paid at 2 a day).
# Every n below 0 is BEFORE and every n of 5 or more is AFTER.
BEFORE = ("none", 0, 0, 0)
FIRST_FIVE = [
    ("warmup", 2, 0, 0),
    ("warmup", 2, 0, 0),
    ("warmup", 2, 0, 0),
    ("mixed", 1, 1, 1),
    ("mixed", 1, 1, 1),
]
AFTER = ("paid", 0, 1, 2)


def phase(*a, **k):
    return importlib.import_module("autoclip.post.schedule").phase(*a, **k)


def day_targets(*a, **k):
    return importlib.import_module("autoclip.post.schedule").day_targets(*a, **k)


def next_kind(*a, **k):
    return importlib.import_module("autoclip.post.schedule").next_kind(*a, **k)


def follow(start: date, day: date, done=(), **k) -> list[str]:
    """Make every post next_kind asks for, starting from `done`. Returns only the new posts."""
    done, new = list(done), []
    while (kind := next_kind(start, day, list(done), **k)) is not None:
        done.append(kind)
        new.append(kind)
        assert len(new) <= 4, f"{day}: the day never completes, posts so far {done}"
    return new


def spec_row(n: int) -> tuple[str, int, int, int]:
    return BEFORE if n < 0 else (FIRST_FIVE + [AFTER])[min(n, 5)]


def spec_targets(n: int, paid_per_day: int) -> tuple[int, int]:
    row = spec_row(n)
    return row[1], row[1 + paid_per_day]


# ---------------------------------------------------------------------------
# The first 10 days, the way the owner would check them on a calendar.
# ---------------------------------------------------------------------------
TEN_DAYS = [
    # day,               phase,    posts in order at 2 a day, posts in order at 1 a day
    (date(2026, 12, 22), "warmup", [W, W], [W, W]),
    (date(2026, 12, 23), "warmup", [W, W], [W, W]),
    (date(2026, 12, 24), "warmup", [W, W], [W, W]),
    (date(2026, 12, 25), "mixed", [W, P], [W, P]),
    (date(2026, 12, 26), "mixed", [W, P], [W, P]),
    (date(2026, 12, 27), "paid", [P, P], [P]),
    (date(2026, 12, 28), "paid", [P, P], [P]),
    (date(2026, 12, 29), "paid", [P, P], [P]),
    (date(2026, 12, 30), "paid", [P, P], [P]),
    (date(2026, 12, 31), "paid", [P, P], [P]),
]


@pytest.mark.parametrize("day, want_phase, at_two, at_one", TEN_DAYS, ids=[f"day{i}" for i in range(1, 11)])
def test_first_ten_days_one_by_one(day, want_phase, at_two, at_one):
    assert phase(START, day) == want_phase
    for paid_per_day, posts in ((2, at_two), (1, at_one)):
        assert day_targets(START, day, paid_per_day) == {"warmup": posts.count(W), "paid": posts.count(P)}
        assert follow(START, day, paid_per_day=paid_per_day) == posts
        assert next_kind(START, day, posts, paid_per_day) is None


@pytest.mark.parametrize("paid_per_day, paid_total", [(2, 12), (1, 7)])
def test_first_ten_days_add_up(paid_per_day, paid_total):
    """6 + 2 warm-ups. Paid: 2 on the mixed days, then 5 days at 2 or at 1."""
    posts = []
    for i in range(10):
        posts += follow(START, START + i * ONE_DAY, paid_per_day=paid_per_day)
    assert (posts.count(W), posts.count(P)) == (8, paid_total)
    assert posts[:6] == [W] * 6, "no paid post before day 4"


def test_paid_per_day_defaults_to_two():
    day6 = date(2026, 12, 27)
    assert day_targets(START, day6) == {"warmup": 0, "paid": 2}
    assert next_kind(START, day6, [P]) == P
    assert next_kind(START, day6, [P, P]) is None


# ---------------------------------------------------------------------------
# PS1: checked completely, not sampled.
# ---------------------------------------------------------------------------
def check_ps1(start: date, day: date, row) -> None:
    want_phase, warm, paid_at_one, paid_at_two = row
    where = f"start {start}, day {day}, n = {(day - start).days}"
    assert phase(start, day) == want_phase, where
    assert day_targets(start, day, 1) == {"warmup": warm, "paid": paid_at_one}, where
    assert day_targets(start, day, 2) == {"warmup": warm, "paid": paid_at_two}, where


def test_ps1_phase_every_day_for_fifty_years_each_side():
    """Walk the calendar one day at a time next to the spec's rows laid end to end."""
    side = 18_300
    rows = [BEFORE] * side + FIRST_FIVE + [AFTER] * side
    day = START - side * ONE_DAY
    for row in rows:
        check_ps1(START, day, row)
        day += ONE_DAY


def test_ps1_phase_every_start_date_for_eight_years():
    """The answer depends only on day - start: every start date in 2024 to 2031, 10 days before to 20 days after."""
    rows = [BEFORE] * 10 + FIRST_FIVE + [AFTER] * 16
    start = date(2024, 1, 1)
    while start.year < 2032:
        for i, row in enumerate(rows):
            check_ps1(start, start + (i - 10) * ONE_DAY, row)
        start += ONE_DAY


# ---------------------------------------------------------------------------
# PS2 and PS3: generated input. Half of the days fall near the start, where the rules change.
# ---------------------------------------------------------------------------
starts = st.dates(date(2020, 1, 1), date(2040, 12, 31))
offsets = st.one_of(st.integers(-3, 8), st.integers(-2000, 2000))
per_day = st.sampled_from([1, 2])
any_done = st.lists(st.sampled_from([W, P]), max_size=6)


@seed(SEED)
@HYP
@given(start=starts, n=offsets, paid_per_day=per_day, data=st.data())
def test_ps2_limit_property(start, n, paid_per_day, data):
    """From any day still inside its limits, posting whatever is asked for never goes over them."""
    warm, paid = spec_targets(n, paid_per_day)
    allowed = [W] * data.draw(st.integers(0, warm)) + [P] * data.draw(st.integers(0, paid))
    done = data.draw(st.permutations(allowed))
    day = start + n * ONE_DAY

    whole_day = done + follow(start, day, done, paid_per_day=paid_per_day)

    assert whole_day.count(W) <= warm
    assert whole_day.count(P) <= paid
    assert len(whole_day) <= 2


@seed(SEED)
@HYP
@given(start=starts, n=offsets, paid_per_day=per_day, done=any_done)
def test_ps3_next_kind_property(start, n, paid_per_day, done):
    """The answer for any sequence, however long and in any order, and the number of steps from an empty day."""
    warm, paid = spec_targets(n, paid_per_day)
    day = start + n * ONE_DAY

    got = next_kind(start, day, done, paid_per_day)

    if done.count(W) < warm:
        assert got == W
    elif done.count(P) < paid:
        assert got == P
    else:
        assert got is None
    assert follow(start, day, paid_per_day=paid_per_day) == [W] * warm + [P] * paid


# ---------------------------------------------------------------------------
# Edges.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("day", [date(2026, 12, 21), date(2026, 12, 1), date(2025, 12, 22)])
@pytest.mark.parametrize("paid_per_day", [1, 2])
def test_nothing_is_due_before_the_start(day, paid_per_day):
    assert phase(START, day) == "none"
    assert day_targets(START, day, paid_per_day) == {"warmup": 0, "paid": 0}
    for done in ([], [W], [P], [P, W]):
        assert next_kind(START, day, done, paid_per_day) is None


CALENDAR = {
    # (start, last warm-up day, first mixed day, last mixed day, first paid day)
    "month_end": (date(2027, 4, 29), date(2027, 5, 1), date(2027, 5, 2), date(2027, 5, 3), date(2027, 5, 4)),
    "year_end": (date(2026, 12, 30), date(2027, 1, 1), date(2027, 1, 2), date(2027, 1, 3), date(2027, 1, 4)),
    "over_leap_day": (date(2028, 2, 27), date(2028, 2, 29), date(2028, 3, 1), date(2028, 3, 2), date(2028, 3, 3)),
    "starts_on_leap_day": (date(2028, 2, 29), date(2028, 3, 2), date(2028, 3, 3), date(2028, 3, 4), date(2028, 3, 5)),
    "february_without_leap_day": (
        date(2027, 2, 27), date(2027, 3, 1), date(2027, 3, 2), date(2027, 3, 3), date(2027, 3, 4)),
    "2100_is_not_a_leap_year": (
        date(2100, 2, 27), date(2100, 3, 1), date(2100, 3, 2), date(2100, 3, 3), date(2100, 3, 4)),
}


@pytest.mark.parametrize("start, last_warm, first_mixed, last_mixed, first_paid", CALENDAR.values(), ids=CALENDAR)
def test_calendar_boundaries(start, last_warm, first_mixed, last_mixed, first_paid):
    assert phase(start, start - ONE_DAY) == "none"
    assert follow(start, start) == [W, W]
    assert (phase(start, last_warm), follow(start, last_warm)) == ("warmup", [W, W])
    assert (phase(start, first_mixed), follow(start, first_mixed)) == ("mixed", [W, P])
    assert (phase(start, last_mixed), follow(start, last_mixed)) == ("mixed", [W, P])
    assert (phase(start, first_paid), follow(start, first_paid)) == ("paid", [P, P])


DAY1, DAY4, DAY6 = date(2026, 12, 22), date(2026, 12, 25), date(2026, 12, 27)


@pytest.mark.parametrize("day, done, at_one, at_two", [
    # warm-up day, target 2 and 0
    (DAY1, [W], W, W),
    (DAY1, [W, W], None, None),
    (DAY1, [P], W, W),  # a paid post does not use up a warm-up
    (DAY1, [P, W], W, W),
    (DAY1, [W, P], W, W),
    (DAY1, [P, P], W, W),
    (DAY1, [W, W, W], None, None),
    # mixed day, target 1 and 1
    (DAY4, [W], P, P),
    (DAY4, [P], W, W),  # paid went out first, the warm-up is still due
    (DAY4, [W, P], None, None),
    (DAY4, [P, W], None, None),
    (DAY4, [W, W], P, P),  # one warm-up too many, the paid post is still due (PS3 as written)
    (DAY4, [P, P], W, W),
    (DAY4, [W, W, P, P], None, None),
    # paid day, target 0 and 1 or 2
    (DAY6, [P], None, P),
    (DAY6, [P, P], None, None),
    (DAY6, [W], P, P),  # a warm-up does not use up a paid post
    (DAY6, [W, P], None, P),
    (DAY6, [P, W], None, P),
    (DAY6, [W, W], P, P),
    (DAY6, [P, P, P], None, None),
])
def test_next_kind_with_posts_already_made(day, done, at_one, at_two):
    assert next_kind(START, day, done, 1) == at_one
    assert next_kind(START, day, done, 2) == at_two
    assert next_kind(START, day, tuple(done), 2) == at_two, "any sequence is accepted"


def test_done_today_is_not_changed():
    done = [P]
    next_kind(START, DAY4, done)
    assert done == [P]


# Invalid input. The spec states both errors without exceptions, so they hold in every phase, before the start too.
EVERY_PHASE = [date(2026, 12, 21), DAY1, DAY4, DAY6]


@pytest.mark.parametrize("day", EVERY_PHASE, ids=["none", "warmup", "mixed", "paid"])
@pytest.mark.parametrize("bad", [-2, -1, 0, 3, 100])
def test_paid_per_day_outside_one_and_two_is_refused(day, bad):
    with pytest.raises(ValueError):
        day_targets(START, day, bad)
    with pytest.raises(ValueError):
        next_kind(START, day, [], bad)


@pytest.mark.parametrize("day", EVERY_PHASE, ids=["none", "warmup", "mixed", "paid"])
@pytest.mark.parametrize("done", [["mixed"], ["none"], [""], ["Paid"], ["warm-up"], [W, "ad"], ["ad", W],
                                  [W, W, P, P, "ad"]])
def test_unknown_kind_in_done_today_is_refused(day, done):
    with pytest.raises(ValueError):
        next_kind(START, day, done)
