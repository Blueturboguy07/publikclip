"""TU1 rules 3 and 4: never past 25 minutes, a block stops the wait; and made up progress. The rule, the fake page and the timing are described in tu1kit.py."""
from __future__ import annotations

import time

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from tu1kit import (SHORT, SLACK, STALL, T, B, assert_gave_up,  # noqa: F401
                    assert_posted, bot, guards, shown, steps, tk)

# ------------------------------------------------------------------------------------------------ 3: never past 25 min
class FastClock:
    """The bot's clock, `speed` times faster than the wall clock, so that 25 minutes take seconds."""

    def __init__(self, speed: float):
        self.speed, self.real_mono, self.real_wall = speed, time.monotonic(), time.time()

    def monotonic(self):
        return self.real_mono + (time.monotonic() - self.real_mono) * self.speed

    perf_counter = monotonic

    def time(self):
        return self.real_wall + (time.monotonic() - self.real_mono) * self.speed

    def sleep(self, seconds):
        time.sleep(seconds / self.speed)

    def __getattr__(self, name):
        return getattr(time, name)


def test_tu1_3_an_upload_that_never_stops_moving_is_given_up_at_25_minutes(bot, monkeypatch):
    speed, bot_t = 100.0, 120.0  # the default T; 25 minutes are 15 seconds here
    monkeypatch.setattr(tk, "time", FastClock(speed))
    _, error, took, evidence = bot.upload(timeout_s=bot_t, first=shown(1000), tick=100, finish=40_000)  # a bot with no limit would post here, not hang
    assert_gave_up(bot, error, evidence)
    waited = took * speed
    assert 25 * 60 - bot_t <= waited <= 25 * 60 + SLACK * speed, f"waited {waited / 60:.1f} minutes"


# ------------------------------------------------------------------------------------ 4: a block stops the wait at once
@pytest.mark.parametrize("kind", ["captcha", "login", "warning", "security_dialog"])
def test_tu1_4_a_block_during_the_wait_stops_it_at_once(bot, kind):
    moving = [(0.5 * i, 1730 + 500 * i) for i in range(1, 20)]
    at = 2.3 * T
    _, error, took, evidence = bot.upload(first=shown(1730), steps=steps(*moving), finish=int(10 * T * 1000),
                                          block=int(at * 1000), block_kind=kind)
    assert isinstance(error, B.BlockedError), f"expected a block, got {error!r}"
    assert at - 0.2 <= took <= at + SLACK, f"stopped after {took:.2f}s, block shown at {at}s"
    assert "post_click" not in bot.site.event_names() and "block_touched" not in bot.site.event_names()
    assert evidence.is_dir() and any(evidence.iterdir())


# ------------------------------------------------------------------------------------- property: made up progress lines
@st.composite
def progress(draw):
    """(points, finish in T, stalls): strictly growing amounts, pauses short, and in half the cases one stall."""
    n = draw(st.integers(3, 6))
    kb = draw(st.integers(100, 1500))
    first, at, points = kb, 0.0, []
    stall_before = draw(st.one_of(st.none(), st.integers(0, n - 1)))
    for i in range(n):
        stalled = i == stall_before
        at += draw(st.floats(STALL, STALL + 0.4)) if stalled else draw(st.floats(0.25, SHORT))
        kb += draw(st.integers(40, 2500))
        points.append((round(at, 2), kb))
    return first, points, round(at + 0.3, 2), stall_before


def test_tu1_property_made_up_progress(bot):
    seen = {"moving": 0, "stalling": 0}

    @seed(20261230)
    @settings(max_examples=6, deadline=None, database=None, suppress_health_check=list(HealthCheck))
    @given(progress())
    def check(case):
        first, points, finish, stall_before = case
        outcome, error, took, evidence = bot.upload(first=shown(first), steps=steps(*points),
                                                    finish=int(finish * T * 1000))
        if stall_before is None:
            seen["moving"] += 1
            assert_posted(bot, outcome, error)
        else:
            seen["stalling"] += 1
            last = points[stall_before - 1][0] if stall_before else 0.0
            assert_gave_up(bot, error, evidence)
            assert took <= (last + 2) * T + SLACK, f"gave up after {took:.2f}s, last movement at {last * T}s"

    check()
    assert min(seen.values()) >= 2, f"the property did not reach both kinds: {seen}"
