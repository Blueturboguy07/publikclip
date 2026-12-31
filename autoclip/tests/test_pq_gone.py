"""PQ1, gone posts: a post the public reading shows as gone is never due.

Rule: if kv `views_refresh:post:<id>` holds `offline = true` (the JSON object of docs/INVARIANTS.md CR10), the post is
not in `due_reads`, whatever its age and tries. With the mark taken off it is due again by the same rules. Earlier reads
stay and still count. A missing or unreadable mark means not gone.
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

import pqkit as K
from pqkit import NOW, add_post, pq, reading, rec, rows, world

SEED = 20261230


@pytest.fixture
def env(make_env):
    e = make_env(K.ACCOUNTS)
    K.campaign(e.conn)
    return e


def mark(conn, pid, raw=None, *, offline=True):
    """What the public reading stores for a post (CR10)."""
    from autoclip import db

    if raw is None:
        value = {"offline": offline}
        if offline:
            value.update(gone_reason="Video unavailable", gone_since=(NOW - timedelta(hours=5)).isoformat())
        raw = json.dumps(value)
    db.kv_set(conn, f"views_refresh:post:{pid}", raw)


def due(e):
    return pq().due_reads(e.conn, e.cfg, NOW)


def test_PQ1_of_54_shorts_with_10_gone_the_days_40_go_to_live_ones(env):
    posts = [add_post(env.conn, age_h=60 + i) for i in range(54)]  # newest first
    gone, live = posts[:10], posts[10:]  # the gone ones are the newest
    assert due(env) == posts[:40], "setup: without marks the newest 40 are due"
    for pid in gone:
        mark(env.conn, pid)
    assert due(env) == live[:40]

    asked = []
    pq().run(env.conn, env.cfg, NOW, reader=lambda a, url: asked.append(url) or reading(stayed=80, viewed=90))
    assert len(asked) == 40
    assert not any(rows(env.conn, pid) for pid in gone), "no try is spent on a gone post"
    assert all(rows(env.conn, pid) for pid in live[:40])


@pytest.mark.parametrize("age_h", [48, 100, 167, 168, 700, 1440])
def test_PQ1_a_gone_post_is_not_due_at_any_age_and_is_due_again_without_the_mark(env, age_h):
    pid = add_post(env.conn, age_h=age_h)
    mark(env.conn, pid)
    assert due(env) == []
    mark(env.conn, pid, offline=False)  # CR10: a later reading says it is there
    assert due(env) == [pid]


def test_PQ1_taking_the_mark_off_does_not_give_new_tries(env):
    pid = add_post(env.conn, age_h=100)
    for h in (20, 13, 7):
        pq().record_read(env.conn, pid, {"error": "no page"}, NOW - timedelta(hours=h))
    mark(env.conn, pid)
    assert due(env) == []
    mark(env.conn, pid, offline=False)
    assert due(env) == [], "three failed tries still end the window"


@pytest.mark.parametrize("raw", ["", "not json", "{", "null", "[]", "3", '"offline"', "{}",
                                 '{"offline": false}', '{"views": 12}'])
def test_PQ1_a_mark_that_is_missing_or_unreadable_means_not_gone(env, raw):
    pid = add_post(env.conn, age_h=60)
    mark(env.conn, pid, raw)
    assert due(env) == [pid]


def test_PQ1_the_earlier_reads_of_a_gone_post_stay_and_still_count(env):
    pid = add_post(env.conn, age_h=240, views=500)
    rec(env.conn, pid, stayed=63, viewed=80)
    before = (pq().quality(env.conn, pid, NOW), len(rows(env.conn, pid)))
    assert before[0] is not None
    mark(env.conn, pid)
    pq().run(env.conn, env.cfg, NOW, reader=lambda *a: reading(stayed=1, viewed=1))
    assert (pq().quality(env.conn, pid, NOW), len(rows(env.conn, pid))) == before


@seed(SEED)
@settings(max_examples=30, deadline=None, database=None, suppress_health_check=list(HealthCheck))
@given(posts=st.lists(st.tuples(st.integers(48, 1440), st.sampled_from(["none", "gone", "back", "junk"])),
                      max_size=55, unique_by=lambda p: p[0]))
def test_PQ1_property_due_is_the_newest_40_of_the_posts_that_are_not_gone(posts):
    with world() as w:
        K.campaign(w.conn)
        live = []
        for age_h, how in posts:
            pid = add_post(w.conn, age_h=age_h)
            if how == "gone":
                mark(w.conn, pid)
                continue
            if how == "back":
                mark(w.conn, pid, offline=False)
            elif how == "junk":
                mark(w.conn, pid, "}{")
            live.append((age_h, pid))
        assert pq().due_reads(w.conn, w.cfg, NOW) == [pid for _age, pid in sorted(live)][:40]
