"""Rulings of 2026-12-30: which faults are a try (PQ1), and the exact share behind the layout wish (PQ13)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import given, strategies as st

import pqkit as K
from conftest import make_campaign
from pqkit import NOW, add_post, pq, reading, rec, rows, world
from test_pq_layout import VALUES, frac, job, options, prop, shown_as, wished


@pytest.fixture
def env(make_env):
    e = make_env(K.ACCOUNTS)
    K.campaign(e.conn)
    return e


# ---- PQ1 which faults are a try ------------------------------------------------------------------------------
def deferral(name):
    from autoclip import appealread
    from autoclip.post import browser

    return {"LockBusy": lambda: browser.LockBusy("held by another process"),
            "ProfileBusy": lambda: browser.ProfileBusy("profile in use"),
            "AppealReadDeferred": lambda: appealread.AppealReadDeferred("post_due", "a post is planned")}[name]()


def fault(name):
    from autoclip import appealread
    from autoclip.post import browser

    return {"runtime": RuntimeError("page crashed"), "os": OSError("disk"), "timeout": TimeoutError("45 s"),
            "value": ValueError("odd page"), "key": KeyError("rows"),
            "studio": appealread.AppealReadError("wrong_channel", "permission denied"),
            "blocked": browser.BlockedError("captcha", "challenge"), "step": browser.StepError("no tab")}[name]


DEFERRALS = ["LockBusy", "ProfileBusy", "AppealReadDeferred"]
FAULTS = ["runtime", "os", "timeout", "value", "key", "studio", "blocked", "step"]


def raising(error):
    def read(account_id, post_url):
        raise error

    return read


@pytest.mark.parametrize("name", DEFERRALS)
def test_PQ1_a_read_that_could_not_start_is_not_a_try(env, name):
    pid = add_post(env.conn, age_h=60)
    for i in range(5):
        pq().run(env.conn, env.cfg, NOW + timedelta(minutes=i), reader=raising(deferral(name)))
    assert rows(env.conn, pid) == []
    assert pq().due_reads(env.conn, env.cfg, NOW + timedelta(minutes=6)) == [pid], "no six hour wait either"
    pq().run(env.conn, env.cfg, NOW + timedelta(minutes=7), reader=lambda *a: reading(stayed=80, viewed=90))
    assert [r["error"] for r in rows(env.conn, pid)] == [None]


@pytest.mark.parametrize("name", FAULTS)
def test_PQ1_every_other_fault_is_a_failed_try_and_is_recorded(env, name):
    pid = add_post(env.conn, age_h=60)
    for i in range(3):
        at = NOW + timedelta(hours=7 * i)
        assert pq().due_reads(env.conn, env.cfg, at) == [pid]
        pq().run(env.conn, env.cfg, at, reader=raising(fault(name)))
        got = rows(env.conn, pid)
        assert len(got) == i + 1 and got[-1]["error"]
    assert pq().due_reads(env.conn, env.cfg, NOW + timedelta(hours=21)) == []


def test_PQ1_one_busy_post_does_not_stop_the_next_one_being_read(env):
    older = add_post(env.conn, age_h=80)
    newer = add_post(env.conn, age_h=60)
    calls = []

    def read(account_id, post_url):
        calls.append(post_url)
        if len(calls) == 1:  # newest first
            raise deferral("ProfileBusy")
        return reading(stayed=80, viewed=90)

    pq().run(env.conn, env.cfg, NOW, reader=read)
    assert rows(env.conn, newer) == [] and [r["error"] for r in rows(env.conn, older)] == [None]


@prop(40)
@given(events=st.lists(st.sampled_from(DEFERRALS + FAULTS), max_size=8))
def test_PQ1_property_only_the_faults_use_the_three_tries(events):
    with world() as w:
        K.campaign(w.conn)
        pid = add_post(w.conn, age_h=50)
        failed = 0
        for i, name in enumerate(events):
            at = NOW + timedelta(hours=7 * i)
            assert bool(pq().due_reads(w.conn, w.cfg, at)) is (failed < 3)
            error = deferral(name) if name in DEFERRALS else fault(name)
            pq().run(w.conn, w.cfg, at, reader=raising(error))
            failed = min(3, failed + (name in FAULTS))
            assert len(rows(w.conn, pid)) == failed


# ---- PQ13 the exact share ------------------------------------------------------------------------------------
def shares_of_youtube(conn):
    """s as the ruling gives it: `shares` over the layout groups of this platform."""
    now = datetime.now(timezone.utc)
    groups = {"blurred_background": [], "full_frame": []}
    for r in conn.execute("SELECT p.id, c.json FROM posts p JOIN clips c ON c.id=p.clip_id WHERE p.platform='youtube'"):
        layout = json.loads(r[1]).get("layout")
        q = pq().quality(conn, r[0], now)
        if layout in groups and q is not None:
            groups[layout].append(q)
    got = pq().shares(groups, ("blurred_background", "full_frame"))
    return None if got is None else got["blurred_background"]


def check_both_sides_of_s(e, conn):
    """Make jobs up to the count just under and just over s, and ask for the next job's options at each."""
    s = shares_of_youtube(conn)
    assert s is not None
    below = max((n for n in range(600) if frac(n) < s), key=frac)
    above = min((n for n in range(600) if frac(n) >= s), key=frac)
    assert frac(above) - frac(below) < 0.005
    made = 0
    for n in sorted((below, above)):
        while made < n:
            job(conn, f"job-{made}")
            made += 1
        assert wished(options(e, conn)) is (n == below), (s, n, frac(n))


@pytest.mark.parametrize("blurred, full", [((8, 70), (20, 40)), ((19, 35), (9, 63)), ((11, 55), (11, 49))])
def test_PQ13_the_wish_turns_exactly_at_the_share_of_blurred(env, blurred, full):
    shown_as(env.conn, "blurred_background", *blurred)
    shown_as(env.conn, "full_frame", *full)
    shown_as(env.conn, "split_screen", 12, 5)  # not part of the groups
    check_both_sides_of_s(env, env.conn)


def test_PQ13_the_share_is_of_that_platform_only(make_env):
    e = make_env(K.ACCOUNTS + [{"id": "ig1", "platform": "instagram", "niche": "podcasts",
                                "created_at": "2026-06-01T00:00:00+00:00", "active_hours": [14, 16]}])
    K.campaign(e.conn)
    shown_as(e.conn, "blurred_background", 10, 63)
    shown_as(e.conn, "full_frame", 10, 42)
    shown_as(e.conn, "blurred_background", 20, 5, account="ig1", platform="instagram")
    shown_as(e.conn, "full_frame", 20, 70, account="ig1", platform="instagram")
    check_both_sides_of_s(e, e.conn)


@prop(6)
@given(blurred=st.tuples(st.integers(8, 14), st.integers(5, 70)), full=st.tuples(st.integers(8, 14), st.integers(5, 70)))
def test_PQ13_property_the_wish_turns_exactly_at_the_share_of_blurred(blurred, full):
    with world() as w:
        K.campaign(w.conn)
        shown_as(w.conn, "blurred_background", *blurred)
        shown_as(w.conn, "full_frame", *full)
        check_both_sides_of_s(w, w.conn)
