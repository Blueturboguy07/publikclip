"""Clipster refuses a post while the account's connection has expired. The bot asks again every half hour until the post
is a day old (Clipster's own limit), not every minute with a browser open."""
from __future__ import annotations

from datetime import timedelta

from autoclip import loop
from test_clipster_in_loop import NOW, env, seed_camp  # noqa: F401
from test_selfheal_loop import install_submit


def test_the_next_try_is_half_an_hour_away_until_the_post_is_a_day_old():
    assert loop._next_reconnect_try(NOW - timedelta(hours=1), NOW) + timedelta(minutes=loop.SUBMIT_RETRY_MIN) == NOW + timedelta(minutes=30)
    assert loop._next_reconnect_try(NOW - timedelta(hours=25), NOW) > NOW + timedelta(days=365)


def test_the_submit_stage_waits_between_reconnect_refusals(env, monkeypatch):  # noqa: F811
    seed_camp(env.conn, "clipster-r", source="clipster", status="joined")
    env.seed.post("ig1", NOW - timedelta(minutes=5), campaign_id="clipster-r", key="k-r", status="published",
                  post_url="https://www.instagram.com/reel/CRR1/", verified_public=1)
    stub = install_submit(monkeypatch, ("needs_oauth_link", "clipster: connect OAuth social account for platform first"))
    for minutes, calls in ((0, 1), (2, 1), (20, 1), (31, 2), (40, 2)):
        loop.submit_stage(env.conn, env.cfg, now=NOW + timedelta(minutes=minutes))
        assert len(stub.calls) == calls, f"after {minutes} minutes"
    loop.submit_stage(env.conn, env.cfg, now=NOW + timedelta(hours=25))
    seen = len(stub.calls)
    loop.submit_stage(env.conn, env.cfg, now=NOW + timedelta(hours=48))
    assert len(stub.calls) == seen
