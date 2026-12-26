"""digest.build: pace against the $334 target and accounts that need the owner."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from conftest import make_campaign


@pytest.fixture
def env(make_env):
    e = make_env()
    e.seed.campaign(make_campaign(id="cr-1"))
    return e


def build(env) -> str:
    from autoclip import digest

    out = digest.build(env.conn, env.cfg)
    assert isinstance(out, str)
    return out


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def seed_activity(env):
    for i, acct in enumerate(("ig1", "ig1", "yt1")):
        pid = env.seed.post(acct, now_utc() - timedelta(hours=5 + 3 * i),
                            platform="youtube" if acct == "yt1" else "instagram")
        env.conn.execute(
            "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES (?,?,?,?,?,?)",
            (pid, now_utc().isoformat(), 400 * (i + 1), 10, 2, "public"),
        )
    env.conn.commit()


def test_digest_reports_pace_against_the_334_dollar_target(env):
    seed_activity(env)
    text = build(env)
    assert "334" in text
    assert "pace" in text.lower()


def test_digest_works_on_a_completely_empty_database(env):
    text = build(env)
    assert "334" in text and "pace" in text.lower()


def test_digest_covers_posts_and_views(env):
    seed_activity(env)
    low = build(env).lower()
    assert "post" in low and "view" in low


def test_digest_has_no_em_dash(env):
    seed_activity(env)
    env.seed.event("ig2", now_utc() - timedelta(hours=2), "login_required", "session expired")
    assert chr(0x2014) not in build(env)


@pytest.mark.parametrize("kind", ["login_required", "captcha", "challenge", "action_block"])
def test_account_with_an_unresolved_event_is_listed_for_the_owner(env, kind):
    seed_activity(env)
    before = build(env).count("ig2")
    env.seed.event("ig2", now_utc() - timedelta(hours=2), kind, "needs a human")
    after = build(env)
    assert after.count("ig2") > before, f"ig2 with unresolved {kind} must be listed for the owner"


def test_every_stuck_account_is_listed_not_just_the_first(env):
    env.seed.event("ig2", now_utc() - timedelta(hours=3), "captcha", "")
    env.seed.event("yt1", now_utc() - timedelta(hours=1), "login_required", "")
    text = build(env)
    assert "ig2" in text and "yt1" in text


def test_resolved_event_is_not_listed_any_more(env):
    base = build(env).count("ig2")
    env.seed.event("ig2", now_utc() - timedelta(hours=6), "login_required", "")
    flagged = build(env).count("ig2")
    env.seed.event("ig2", now_utc() - timedelta(hours=1), "resumed", "owner logged in")
    cleared = build(env).count("ig2")
    assert flagged > base
    assert cleared < flagged
