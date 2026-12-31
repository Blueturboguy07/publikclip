"""`autoclip resume-account <id>` (SPEC section 4: after a challenge, stop 48 h, resume at half volume).

The owner runs the CLI after clearing the challenge by hand. It must end the stop early and the
account must then post at half volume (ASSUMPTIONS.md A7, A21): first band cap 2 becomes 1, second
band cap 3 becomes at most 2, for at least 3 days. The clock is frozen at a known moment
(loopclock.py) so the `resumed` event the CLI writes lines up with the seeded history.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import at
from loopclock import FakeClock
from test_pacing import assert_allowed_now, assert_blocked_until, slot


@pytest.fixture
def env(make_env):
    return make_env()


def run_cli(*argv):
    from autoclip import cli

    try:
        return cli.main(list(argv))
    except SystemExit as exc:
        return exc.code


def resumed_rows(env, account):
    return env.rows("SELECT account_id, kind FROM account_events WHERE account_id=? AND kind='resumed'", (account,))


def challenged(env, monkeypatch, day, hour=12, account="ig1"):
    """Clock at `day` `hour`:00, a challenge two hours earlier. Returns the clock."""
    clock = FakeClock(at(day, hour)).install(monkeypatch)
    env.seed.event(account, at(day, hour - 2), "challenge", "checkpoint page")
    return clock


def test_before_the_cli_the_challenge_stop_is_in_force(env, monkeypatch):
    challenged(env, monkeypatch, 12)
    assert_blocked_until(slot(env, "ig1", at(12, 12)), at(14, 10))


@pytest.mark.parametrize("day", [5, 12])
def test_resume_account_ends_the_stop_early(env, monkeypatch, day):
    challenged(env, monkeypatch, day)
    code = run_cli("resume-account", "ig1")
    assert code in (0, None), f"resume-account exited with {code!r}"
    assert len(resumed_rows(env, "ig1")) == 1, "the CLI must record a resumed event for the account"
    now = at(day, 12)
    assert_allowed_now(slot(env, "ig1", now), now)


def test_resumed_first_band_account_posts_at_half_volume(env, monkeypatch):
    challenged(env, monkeypatch, 5, account="yt1")
    env.seed.post("yt1", at(5, 1), platform="youtube")  # one post earlier today, before the challenge
    run_cli("resume-account", "yt1")
    now = at(5, 12)
    assert_blocked_until(slot(env, "yt1", now), at(6, 0))  # full volume (cap 2) would allow a second one


def test_resumed_second_band_account_posts_at_half_volume(env, monkeypatch):
    challenged(env, monkeypatch, 12, account="yt1")
    env.seed.post("yt1", at(12, 1), platform="youtube")
    env.seed.post("yt1", at(12, 5), platform="youtube")
    run_cli("resume-account", "yt1")
    assert_blocked_until(slot(env, "yt1", at(12, 12)), at(13, 0))  # full volume (cap 3) would allow a third


def test_half_volume_lasts_beyond_the_day_of_the_resume(env, monkeypatch):
    clock = challenged(env, monkeypatch, 5, account="yt1")
    run_cli("resume-account", "yt1")
    clock.set(at(7, 14))  # two days later, still the first band
    env.seed.post("yt1", at(7, 3), platform="youtube")
    assert_blocked_until(slot(env, "yt1", at(7, 14)), at(8, 0))


def test_resuming_one_account_does_not_end_another_accounts_stop(env, monkeypatch):
    challenged(env, monkeypatch, 12)
    run_cli("resume-account", "ig2")
    assert resumed_rows(env, "ig1") == []
    assert_blocked_until(slot(env, "ig1", at(12, 12)), at(14, 10))


def test_resume_account_for_an_unknown_id_resumes_nobody(env, monkeypatch):
    challenged(env, monkeypatch, 12)
    run_cli("resume-account", "no-such-account")
    assert env.rows("SELECT * FROM account_events WHERE kind='resumed'") == []
    assert_blocked_until(slot(env, "ig1", at(12, 12)), at(14, 10))


def test_resumed_account_posts_again_with_a_normal_gap_after_the_resume(env, monkeypatch):
    """The 3 h spacing and the 15 min machine gap still apply to a resumed account."""
    challenged(env, monkeypatch, 12)
    env.seed.post("ig1", at(12, 11, 50))  # ten minutes before the clock: spacing still blocks
    run_cli("resume-account", "ig1")
    assert_blocked_until(slot(env, "ig1", at(12, 12)), at(12, 14, 50))
