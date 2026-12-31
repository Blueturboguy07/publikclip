"""Digest for the fleet: an account idle for 12 h or more with nothing to post is a job for the owner."""
from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import make_campaign
from fleetkit import LANES, ONE, fleet_accounts, post_at, ready
from loopkit import utcnow

IDLE_WORDS = ("idle", "nothing to post", "no clip", "nothing ready", "nothing to")


def needs_section(text: str) -> str:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if "need" in line.lower():
            return "\n".join(lines[i:])
    return ""


@pytest.fixture
def env(make_env):
    e = make_env(fleet_accounts())
    e.seed.campaign(make_campaign(id="cr-1"))
    return e


def settle(env, tmp_path, idle_account, idle_hours):
    """Every account posted 5 h ago, except `idle_account`, whose last post was `idle_hours` ago."""
    for acc in LANES:
        hours = idle_hours if acc == idle_account else 5
        path = ready(env, tmp_path, "last", acc, 50, ONE)
        env.conn.execute("UPDATE clips SET status='posted' WHERE path=?", (str(path),))
        env.conn.commit()
        post_at(env, acc, utcnow() - timedelta(hours=hours), path, f"k-last-{acc}")


def section(env) -> str:
    from autoclip import digest

    out = digest.build(env.conn, env.cfg)
    assert chr(0x2014) not in out
    return needs_section(out)


def test_an_account_idle_for_14_hours_with_nothing_to_post_is_listed_for_the_owner(env, tmp_path):
    settle(env, tmp_path, "ig_b", 14)
    text = section(env)
    lines = [ln.lower() for ln in text.splitlines() if "ig_b" in ln]
    assert lines, f"ig_b has posted nothing for 14 h and has nothing ready, but is not in the needs-you section:\n{text}"
    assert any(w in ln for ln in lines for w in IDLE_WORDS), f"the line must say it is idle: {lines}"
    for other in ("ig_a", "yt_a", "yt_b"):
        assert other not in text, f"{other} posted 5 h ago and is healthy, it must not be listed"


def test_an_account_idle_for_less_than_12_hours_is_not_listed(env, tmp_path):
    settle(env, tmp_path, "ig_b", 9)
    assert "ig_b" not in section(env)


def test_an_account_with_a_ready_clip_waiting_is_not_reported_as_having_nothing_to_post(env, tmp_path):
    settle(env, tmp_path, "ig_b", 14)
    ready(env, tmp_path, "waiting", "ig_b", 80, ONE)
    assert "ig_b" not in section(env)
