"""CL2: more than 24 hours after posting Clipster is not asked again, whatever the earlier tries met."""
from __future__ import annotations

from datetime import timedelta

import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st

from test_clipster_links import MIN, SETTINGS, clipster_post, run_submit, start

DAY = timedelta(hours=24)


def noted(api, mode):
    """Every call to Clipster is noted; `mode()` says what Clipster does right now: reconnect, down or http500."""
    calls: list = []
    real_get, real_post = api.get, api.post

    def get(url, **k):
        calls.append(api.w.now)
        if mode() == "down":
            raise OSError("connection reset by peer")
        if mode() == "http500":
            return 500, {"message": "server error"}
        return real_get(url, **k)

    def post(url, json=None, **k):
        calls.append(api.w.now)
        if mode() == "down":
            raise OSError("connection reset by peer")
        if mode() == "http500":
            return 500, {"message": "server error"}
        return real_post(url, json=json, **k)

    api.get, api.post = get, post
    return calls


def late(calls, posted):
    return [str(c - posted) for c in calls if c - posted > DAY]


@pytest.mark.parametrize("first,then", [("reconnect", "down"), ("reconnect", "http500"), ("down", "down"),
                                        ("http500", "http500"), ("down", "reconnect"), ("reconnect", "private"),
                                        ("private", "private")])
def test_cl2_whatever_the_tries_met_nothing_is_asked_after_24_hours(make_env, monkeypatch, tmp_path, first, then):
    w, api = start(make_env, monkeypatch, tmp_path, linked={"ig1.clips": ("instagram", False)})
    posted = w.now

    def mode():
        return first if w.now - posted < timedelta(hours=2) else then

    calls = noted(api, mode)

    def each():
        w.site.public = mode() != "private"

    each()
    clipster_post(w, "A1", "ig1")
    run_submit(w, 30 * 60, 7, each=each)
    assert not late(calls, posted), late(calls, posted)[:5]
    if (first, then) == ("private", "private"):
        assert calls == []
    else:
        assert calls, "Clipster was never asked, so this run shows nothing"


def test_cl2_not_public_until_after_a_day_means_clipster_is_not_asked_then(make_env, monkeypatch, tmp_path):
    """Tries happened (the public check), none reached Clipster; after 24 hours none may."""
    w, api = start(make_env, monkeypatch, tmp_path, linked={"ig1.clips": ("instagram", True)})
    posted = w.now
    calls = noted(api, lambda: "ok")
    w.site.public = False
    clipster_post(w, "A1", "ig1")

    def each():
        w.site.public = w.now - posted > timedelta(hours=24, minutes=10)

    run_submit(w, 30 * 60, 7, each=each)
    assert calls == [] and api.taken == []


def test_cl2_the_immediate_call_for_one_post_obeys_the_day_too(make_env, monkeypatch, tmp_path):
    from autoclip import loop

    w, api = start(make_env, monkeypatch, tmp_path, linked={"ig1.clips": ("instagram", False)})
    calls = noted(api, lambda: "reconnect")
    pid = clipster_post(w, "A1", "ig1")
    loop.submit_stage(w.conn, w.cfg, w.now)
    n = len(calls)
    assert n
    w.clock.advance(DAY + MIN)
    loop.submit_stage(w.conn, w.cfg, w.now, post_id=pid)
    assert len(calls) == n


def test_cl2_up_to_the_end_of_the_day_it_is_still_asked(make_env, monkeypatch, tmp_path):
    w, api = start(make_env, monkeypatch, tmp_path, linked={"ig1.clips": ("instagram", False)})
    posted = w.now
    calls = noted(api, lambda: "reconnect")
    clipster_post(w, "A1", "ig1")
    run_submit(w, 26 * 60, 1)
    last = max(calls) - posted
    assert timedelta(hours=23, minutes=25) <= last <= DAY, last


@seed(20261222)
@settings(max_examples=20, **{**SETTINGS, "derandomize": False})
@given(plan=st.lists(st.tuples(st.integers(0, 26 * 60), st.sampled_from(["reconnect", "down", "http500", "private"])),
                     min_size=1, max_size=6),
       step=st.sampled_from([5, 13, 29]))
def test_cl2_property_no_history_leads_to_a_call_after_24_hours(make_env, monkeypatch, tmp_path_factory, plan, step):
    d = tmp_path_factory.mktemp("cl2h")
    w, api = start(make_env, monkeypatch, d, name=f"h-{d.name}", linked={"ig1.clips": ("instagram", False)})
    posted = w.now
    plan = sorted(plan)

    def mode():
        gone = (w.now - posted) / MIN
        return next((m for t, m in reversed(plan) if t <= gone), plan[0][1])

    calls = noted(api, mode)

    def each():
        w.site.public = mode() != "private"

    each()
    clipster_post(w, "A1", "ig1")
    run_submit(w, 30 * 60, step, each=each)
    assert not late(calls, posted), (plan, late(calls, posted)[:3])
    w.conn.close()
