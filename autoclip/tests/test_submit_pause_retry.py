"""Round 3 submit gaps: PAUSE on a fresh post, refusal of non-published rows that have a url, and
retries through a marketplace that is down for a while (SPEC sections 5, 7, Addendum B).

* PAUSE: the older pause test seeds a post from days ago, which the 30 minute window refuses on its
  own, so a dropped PAUSE check was invisible. Here the post is live 5 minutes ago and public.
* A row that is not `published` but already has a post_url (unknown, lost) must never be submitted,
  even when the logged-out check says the page is public.
* Retries: the loop is driven once a minute on a movable clock (loopclock.py); the marketplace fake
  has no submit button until a chosen minute (conftest.set_submit_button).
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from conftest import at, make_campaign, set_submit_button
from loopclock import FakeClock
from loopkit import neutralize_stages, run_loop_once, utcnow
from test_submit import SUCCESS_LIKE, assert_nothing_submitted, attempt, sub_rows

POST_URL = "https://www.instagram.com/reel/FRESH777/"


@pytest.fixture
def env(make_env):
    e = make_env()
    e.seed.campaign(make_campaign(id="cr-1"))
    e.seed.campaign(make_campaign(id="cr-2", title="Another campaign"))
    return e


def live_post(env, minutes_ago, *, status="published", key="k-r3"):
    return env.seed.post(
        "ig1", utcnow() - timedelta(minutes=minutes_ago), key=key, status=status, post_url=POST_URL,
        post_id="FRESH777", verified_public=1, short_confirmed=1,
        error=None if status == "published" else "no confirmation seen",
    )


# ---------------------------------------------------------------- PAUSE on a fresh, public post
def test_pause_file_blocks_a_fresh_public_post_and_removing_it_lets_it_through(
    env, public, browser, marketplace_page, guards
):
    marketplace_page("Submitted")
    public.result = True
    pid = live_post(env, 5)

    pause = env.touch_pause()
    result, exc = attempt(env, pid, "cr-1")
    assert sub_rows(env, pid) == [], "PAUSE must stop a submission even for a post that is fresh and public"
    assert_nothing_submitted(env, pid, result, browser, expected_status="paused")
    assert guards.net == [] and guards.proc == []

    pause.unlink()
    result, exc = attempt(env, pid, "cr-1")
    assert exc is None, f"without PAUSE the same post must go through: {exc!r}"
    rows = sub_rows(env, pid)
    assert len(rows) == 1 and str(rows[0][2]).lower() in SUCCESS_LIKE, f"rows after PAUSE removed: {rows}"
    assert browser.touched


def test_pause_created_between_two_attempts_stops_the_second_one(env, public, browser, marketplace_page):
    marketplace_page("Submitted")
    public.result = True
    first = live_post(env, 5, key="k-first")
    attempt(env, first, "cr-1")
    assert len(sub_rows(env, first)) == 1

    second = env.seed.post("ig2", utcnow() - timedelta(minutes=4), key="k-second", post_url=POST_URL + "b/",
                           post_id="FRESH778", verified_public=1)
    env.touch_pause()
    browser.reset()
    result, exc = attempt(env, second, "cr-2")
    assert_nothing_submitted(env, second, result, browser, expected_status="paused")


# ---------------------------------------------------------------- not published, but has a url
@pytest.mark.parametrize("status", ["unknown", "lost"])
def test_a_non_published_row_with_a_post_url_is_refused_even_when_the_page_is_public(
    env, public, browser, marketplace_page, status
):
    marketplace_page("Submitted")  # a page that would happily confirm if the browser were driven
    public.result = True
    pid = live_post(env, 10, status=status, key=f"k-{status}")
    result, exc = attempt(env, pid, "cr-1")
    assert sub_rows(env, pid) == [], f"a {status} post must leave no submission row"
    assert_nothing_submitted(env, pid, result, browser, expected_status="not_ready")


@pytest.mark.parametrize("status", ["unknown", "lost"])
def test_repeated_attempts_on_a_non_published_row_with_a_url_never_touch_the_marketplace(
    env, public, browser, marketplace_page, status
):
    marketplace_page("Submitted")
    public.result = True
    pid = live_post(env, 10, status=status, key=f"k2-{status}")
    for _ in range(3):
        attempt(env, pid, "cr-1")
    assert sub_rows(env, pid) == []
    assert not browser.touched


# ---------------------------------------------------------------- retries through a marketplace outage
START = at(12, 9)  # 09:00 UTC on a day the accounts are old enough for anything


@pytest.fixture
def driven(env, public, monkeypatch, marketplace_page):
    neutralize_stages(monkeypatch)
    marketplace_page("Submitted")  # after neutralize_stages so the virtual page clock wins
    public.result = True
    clock = FakeClock(START).install(monkeypatch)
    pid = env.seed.post("ig1", START, key="k-outage", post_url=POST_URL, post_id="FRESH777",
                        verified_public=1, short_confirmed=1)
    return env, clock, pid


def drive(env, clock, pid, *, button_from_minute, last_minute):
    """One loop pass per minute from 09:00. Returns {minute: [(status, ref, when), ...]}."""
    seen: dict[int, list[tuple]] = {}
    for minute in range(0, last_minute + 1):
        clock.set(START + timedelta(minutes=minute))
        set_submit_button(minute >= button_from_minute)
        run_loop_once(env)
        seen[minute] = env.rows(
            "SELECT status, marketplace_ref, submitted_at FROM submissions WHERE post_id=?", (pid,))
    return seen


def test_a_marketplace_that_recovers_at_0920_ends_with_one_submitted_row_around_0920(driven):
    env, clock, pid = driven
    seen = drive(env, clock, pid, button_from_minute=20, last_minute=29)

    for minute in range(0, 20):
        assert not any(str(r[0]).lower() in SUCCESS_LIKE for r in seen[minute]), \
            f"minute {minute}: submitted while the marketplace had no submit button"
    final = seen[29]
    assert len(final) == 1, f"exactly one submission row expected, got {final}"
    assert str(final[0][0]).lower() in SUCCESS_LIKE, f"final status {final[0][0]!r}"
    first_ok = min(m for m in seen if any(str(r[0]).lower() in SUCCESS_LIKE for r in seen[m]))
    assert 20 <= first_ok <= 29, f"submitted at 09:{first_ok:02d}, expected right after 09:20"
    try:
        when = datetime.fromisoformat(str(final[0][2]))
    except ValueError:
        return  # the stamp is not an ISO string; the minute check above already holds
    assert START + timedelta(minutes=20) <= when <= START + timedelta(minutes=30)


def test_after_it_is_submitted_more_passes_do_not_submit_again(driven):
    env, clock, pid = driven
    drive(env, clock, pid, button_from_minute=20, last_minute=29)
    before = sub_rows(env, pid)
    for minute in range(30, 40):
        clock.set(START + timedelta(minutes=minute))
        set_submit_button(True)
        run_loop_once(env)
    assert sub_rows(env, pid) == before


def test_a_marketplace_that_is_down_for_the_whole_window_leaves_one_expired_row_after_0930(driven):
    from autoclip import digest

    env, clock, pid = driven
    baseline = digest.build(env.conn, env.cfg).lower().count("expired")
    seen = drive(env, clock, pid, button_from_minute=10_000, last_minute=40)

    for minute in range(0, 30):
        assert not any(str(r[0]).lower() == "expired" for r in seen[minute]), \
            f"expired at 09:{minute:02d}, before the 30 minute window closed"
        assert not any(str(r[0]).lower() in SUCCESS_LIKE for r in seen[minute])
    final = seen[40]
    assert len(final) == 1, f"exactly one row expected, got {final}"
    assert str(final[0][0]).lower() == "expired", f"final status {final[0][0]!r}"
    assert len(env.rows("SELECT id FROM submissions WHERE post_id=?", (pid,))) == 1

    text = digest.build(env.conn, env.cfg)
    assert chr(0x2014) not in text
    assert text.lower().count("expired") > baseline, "the owner must see the expired submission in the digest"


def test_an_expired_post_is_not_submitted_when_the_marketplace_comes_back_late(driven):
    env, clock, pid = driven
    drive(env, clock, pid, button_from_minute=10_000, last_minute=35)
    assert [str(r[2]).lower() for r in sub_rows(env, pid)] == ["expired"]
    for minute in range(36, 45):
        clock.set(START + timedelta(minutes=minute))
        set_submit_button(True)
        run_loop_once(env)
    assert not any(str(r[2]).lower() in SUCCESS_LIKE for r in sub_rows(env, pid)), \
        "a post whose 30 minute window is over must stay expired, not be submitted late"
