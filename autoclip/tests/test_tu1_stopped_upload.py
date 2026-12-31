"""TU1 rule 2: an upload that stands still, or shows no amount, fails. The rule, the fake page and the timing are described in tu1kit.py."""
from __future__ import annotations

import pytest

from tu1kit import (LATE, SLACK, T, assert_gave_up, bot,  # noqa: F401
                    guards, shown, steps)

# ------------------------------------------------------------------------------------- 2: standing still or no amount
@pytest.mark.parametrize("first, points", [
    pytest.param(shown(1730), [], id="stands_still_from_the_start"),
    pytest.param("Uploading...", [], id="no_amount"),
    pytest.param("", [], id="empty_status"),
])
def test_tu1_2_nothing_moving_fails_after_T_and_at_most_one_more(bot, first, points):
    _, error, took, evidence = bot.upload(first=first, steps=steps(*points), finish=LATE)
    assert_gave_up(bot, error, evidence)
    assert T - 0.2 <= took <= 2 * T + SLACK, f"gave up after {took:.2f}s with T={T}"


def test_tu1_2_an_upload_that_stops_halfway_fails(bot):
    moved = [(0.6, 3000), (1.2, 6000), (1.8, 9000)]
    _, error, took, evidence = bot.upload(first=shown(1730), steps=steps(*moved), finish=int(8 * T * 1000))
    assert_gave_up(bot, error, evidence)
    last = 1.8 * T
    assert last + T - 0.2 <= took <= last + 2 * T + SLACK, f"gave up after {took:.2f}s, last movement at {last}s"


def test_tu1_2_standing_still_at_first_for_longer_than_two_T_fails(bot):
    _, error, took, evidence = bot.upload(first=shown(1730), steps=steps((3.0, 9000), (3.5, 12000)),
                                          finish=int(4 * T * 1000))
    assert_gave_up(bot, error, evidence)
    assert took <= 2 * T + SLACK, f"gave up after {took:.2f}s"


def test_tu1_2_text_that_changes_without_the_amount_is_not_progress(bot):
    lines = [[int(0.5 * i * T * 1000), f"{shown(1730)} {'.' * (i % 4)}"] for i in range(1, 12)]
    _, error, took, evidence = bot.upload(first=shown(1730), steps=lines, finish=LATE)
    assert_gave_up(bot, error, evidence)
    assert took <= 2 * T + SLACK, f"gave up after {took:.2f}s"
