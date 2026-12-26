"""Account event ordering for pacing.next_slot (SPEC section 4 and ASSUMPTIONS.md A7).

Several events over days, inserted in different orders: the stop ends 48 h after the LATEST
blocking event (challenge or action_block) by event time, not by insert order; a `resumed`
that comes after a block ends it early and starts half volume; a `resumed` that comes before
a block, or belongs to another account, changes nothing.
"""
from __future__ import annotations

import itertools
from datetime import timedelta

import pytest

from conftest import at
from test_pacing import assert_allowed_now, assert_blocked_until, slot


@pytest.fixture
def env(make_env):
    return make_env()


def seed_in_order(env, events, order, account="ig1"):
    for i in order:
        when, kind = events[i]
        env.seed.event(account, when, kind)


ORDERS_3 = list(itertools.permutations(range(3)))


# ---------------------------------------------------------------- two blocking events
@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_two_challenges_the_block_ends_48h_after_the_later_one(env, order):
    events = [(at(5, 6), "challenge"), (at(6, 6), "challenge")]
    seed_in_order(env, events, order)
    now = at(7, 12)  # 54 h after the first, 30 h after the second
    assert_blocked_until(slot(env, "ig1", now), at(8, 6))


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_two_challenges_the_account_is_free_after_the_later_ones_48h(env, order):
    events = [(at(5, 6), "challenge"), (at(6, 6), "challenge")]
    seed_in_order(env, events, order)
    now = at(8, 8)  # 50 h after the second
    assert_allowed_now(slot(env, "ig1", now), now)


@pytest.mark.parametrize("order", ORDERS_3)
def test_three_blocking_events_over_days_use_the_latest_in_any_insert_order(env, order):
    events = [(at(4, 6), "challenge"), (at(5, 6), "action_block"), (at(6, 10), "challenge")]
    seed_in_order(env, events, order)
    assert_blocked_until(slot(env, "ig1", at(8, 9)), at(8, 10))
    now = at(8, 12)
    assert_allowed_now(slot(env, "ig1", now), now)


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_challenge_then_a_later_action_block_the_block_follows_the_later_event(env, order):
    events = [(at(5, 6), "challenge"), (at(5, 20), "action_block")]
    seed_in_order(env, events, order)
    assert_blocked_until(slot(env, "ig1", at(7, 12)), at(7, 20))  # first one alone would have ended at 7,6


# ---------------------------------------------------------------- challenge, resumed, challenge
@pytest.mark.parametrize("order", ORDERS_3)
def test_challenge_resumed_challenge_the_second_challenge_blocks_again(env, order):
    events = [(at(5, 6), "challenge"), (at(5, 10), "resumed"), (at(6, 6), "challenge")]
    seed_in_order(env, events, order)
    now = at(7, 12)  # first block would be over (and resumed too); second runs to day 8, 06:00
    assert_blocked_until(slot(env, "ig1", now), at(8, 6))


@pytest.mark.parametrize("order", ORDERS_3)
def test_challenge_resumed_challenge_is_free_after_the_second_ones_48h(env, order):
    events = [(at(5, 6), "challenge"), (at(5, 10), "resumed"), (at(6, 6), "challenge")]
    seed_in_order(env, events, order)
    now = at(8, 8)
    assert_allowed_now(slot(env, "ig1", now), now)


# ---------------------------------------------------------------- challenge, resumed, action_block
@pytest.mark.parametrize("order", ORDERS_3)
def test_challenge_resumed_action_block_the_block_comes_from_the_action_block(env, order):
    events = [(at(4, 6), "challenge"), (at(4, 12), "resumed"), (at(5, 8), "action_block")]
    seed_in_order(env, events, order)
    assert_blocked_until(slot(env, "ig1", at(6, 20)), at(7, 8))
    now = at(7, 10)
    assert_allowed_now(slot(env, "ig1", now), now)


@pytest.mark.parametrize("order", ORDERS_3)
def test_action_block_resumed_challenge_the_block_comes_from_the_challenge(env, order):
    events = [(at(5, 6), "action_block"), (at(5, 9), "resumed"), (at(6, 10), "challenge")]
    seed_in_order(env, events, order)
    assert_blocked_until(slot(env, "ig1", at(8, 0)), at(8, 10))


# ---------------------------------------------------------------- resumed ends the stop early
@pytest.mark.parametrize("kind", ["challenge", "action_block"])
def test_resumed_ends_the_stop_early(env, kind):
    env.seed.event("ig1", at(5, 6), kind)
    env.seed.event("ig1", at(5, 9), "resumed")
    now = at(5, 13)  # 7 h after the event, 41 h before the 48 h would have ended
    assert_allowed_now(slot(env, "ig1", now), now)


def test_without_the_resumed_event_the_same_moment_is_still_blocked_control(env):
    env.seed.event("ig1", at(5, 6), "challenge")
    assert_blocked_until(slot(env, "ig1", at(5, 13)), at(7, 6))


def test_resumed_starts_half_volume_in_the_first_band(env):
    env.seed.event("yt1", at(5, 6), "challenge")
    env.seed.event("yt1", at(5, 9), "resumed")
    env.seed.post("yt1", at(5, 10), platform="youtube")
    assert_blocked_until(slot(env, "yt1", at(5, 14)), at(6, 0))  # cap 2 halved to 1


def test_same_post_without_a_challenge_is_fine_control(env):
    env.seed.post("yt1", at(5, 10), platform="youtube")
    now = at(5, 14)
    assert_allowed_now(slot(env, "yt1", now), now)


def test_half_volume_still_applies_two_days_after_resuming(env):
    env.seed.event("yt1", at(5, 6), "challenge")
    env.seed.event("yt1", at(5, 9), "resumed")
    env.seed.post("yt1", at(7, 6), platform="youtube")
    assert_blocked_until(slot(env, "yt1", at(7, 12)), at(8, 0))


def test_resumed_starts_half_volume_in_the_second_band(env):
    env.seed.event("yt1", at(8, 6), "challenge")
    env.seed.event("yt1", at(8, 10), "resumed")
    env.seed.post("yt1", at(8, 11), platform="youtube")
    env.seed.post("yt1", at(8, 15), platform="youtube")
    assert_blocked_until(slot(env, "yt1", at(8, 19)), at(9, 0))  # cap 3 halved to at most 2


def test_second_band_without_a_challenge_allows_a_third_post_control(env):
    env.seed.post("yt1", at(8, 11), platform="youtube")
    env.seed.post("yt1", at(8, 15), platform="youtube")
    now = at(8, 19)
    assert_allowed_now(slot(env, "yt1", now), now)


# ---------------------------------------------------------------- events that must not count
def test_a_resumed_before_the_challenge_does_not_cancel_it(env):
    env.seed.event("ig1", at(5, 4), "resumed")
    env.seed.event("ig1", at(5, 8), "challenge")
    assert_blocked_until(slot(env, "ig1", at(6, 12)), at(7, 8))


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_resumed_from_another_account_does_not_end_this_accounts_block(env, order):
    ig1 = (at(5, 6), "challenge")
    other = (at(5, 9), "resumed")
    for i in order:
        env.seed.event("ig1" if i == 0 else "ig2", *( (ig1, other)[i] ))
    assert_blocked_until(slot(env, "ig1", at(5, 12)), at(7, 6))
    now = at(5, 12)
    assert_allowed_now(slot(env, "ig2", now), now)


def test_challenge_on_another_account_between_events_changes_nothing(env):
    env.seed.event("ig1", at(5, 6), "challenge")
    env.seed.event("ig2", at(6, 6), "challenge")
    now = at(7, 12)  # ig1: 54 h after its own challenge
    assert_allowed_now(slot(env, "ig1", now), now)
    assert_blocked_until(slot(env, "ig2", now), at(8, 6))
