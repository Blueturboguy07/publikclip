"""submit() against a FRESH post (live 10 minutes ago), inside the 30 minute window.

The older refusal tests in test_submit.py use posts from days ago, which the 30 minute window
(SPEC Addendum B) refuses anyway, so they cannot tell whether the published-status check or the
logged-out public check is doing the work. Here the window is satisfied, so only those two
checks can decide. Refusal is judged on the submissions table and the marketplace browser fake.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import make_campaign
from loopkit import utcnow
from test_submit import SUCCESS_LIKE, assert_nothing_submitted, attempt, sub_rows

POST_URL = "https://www.instagram.com/reel/FRESH123/"


@pytest.fixture
def env(make_env):
    e = make_env()
    e.seed.campaign(make_campaign(id="cr-1"))
    e.seed.campaign(make_campaign(id="cr-2", title="Another campaign"))
    return e


def fresh_post(env, minutes_ago=10, *, status="published", verified_public=1, key="k-fresh"):
    published = status == "published"
    return env.seed.post(
        "ig1", utcnow() - timedelta(minutes=minutes_ago), key=key, status=status,
        post_url=POST_URL if published else None, post_id="FRESH123" if published else None,
        verified_public=verified_public, short_confirmed=1 if published else 0,
        error=None if published else "did not finish",
    )


# ---------------------------------------------------------------- refusals inside the window
@pytest.mark.parametrize("stored_flag", [1, 0])
def test_fresh_post_is_refused_when_the_logged_out_check_says_not_public(env, public, browser, stored_flag):
    pid = fresh_post(env, verified_public=stored_flag)
    public.result = False
    result, exc = attempt(env, pid, "cr-1")
    assert_nothing_submitted(env, pid, result, browser, expected_status="not_ready")
    # The refusal must come from the contract's logged-out check (autoclip.post.public_check),
    # not from an unrelated failure such as the blocked network of the test suite.
    assert public.calls == [POST_URL], "submit() must call public_check(post_url) for a published post"


@pytest.mark.parametrize("status", ["unknown", "failed_safe"])
@pytest.mark.parametrize("minutes_ago", [2, 10, 25])
def test_fresh_post_that_is_not_published_is_refused_even_if_the_page_looks_public(
    env, public, browser, status, minutes_ago
):
    # The stored flags and the fake logged-out check both say "public": only the status can refuse.
    pid = fresh_post(env, minutes_ago, status=status, verified_public=1)
    public.result = True
    result, exc = attempt(env, pid, "cr-1")
    assert_nothing_submitted(env, pid, result, browser, expected_status="not_ready")


def test_repeated_attempts_on_a_fresh_unpublished_post_never_create_a_row(env, public, browser):
    pid = fresh_post(env, 10, status="unknown")
    public.result = True
    for _ in range(3):
        attempt(env, pid, "cr-1")
    assert not any(str(r[2]).lower() in SUCCESS_LIKE for r in sub_rows(env, pid))
    assert not browser.touched


# ---------------------------------------------------------------- the 30 minute window itself
@pytest.mark.parametrize("minutes_ago", [31, 45, 180])
def test_published_and_public_but_past_the_30_minute_window_is_refused(env, public, browser, minutes_ago):
    pid = fresh_post(env, minutes_ago)
    public.result = True
    result, exc = attempt(env, pid, "cr-1")
    assert_nothing_submitted(env, pid, result, browser, expected_status="expired")


# ---------------------------------------------------------------- accepted
@pytest.mark.parametrize("minutes_ago", [1, 10, 25])
def test_fresh_published_public_post_is_submitted(env, public, browser, marketplace_page, minutes_ago):
    marketplace_page("Submitted")  # the marketplace shows a visible status region reading "Submitted"
    pid = fresh_post(env, minutes_ago)
    public.result = True
    result, exc = attempt(env, pid, "cr-1")

    assert exc is None, f"a published, public, in-window post must not raise: {exc!r}"
    rows = sub_rows(env, pid)
    assert len(rows) == 1, f"no submission row; returned {result!r}"
    assert str(rows[0][2]).lower() in SUCCESS_LIKE, f"submission status was {rows[0][2]!r}"
    assert rows[0][1] == "cr-1"
    assert public.calls, "the logged-out check must have been run on the post url"
    assert public.calls[0] == POST_URL
    assert browser.touched, "the marketplace session (fake browser) is what files the submission"
    if result is not None:
        assert str(result.status).lower() in SUCCESS_LIKE
        assert str(result.campaign_id) == "cr-1"


def test_accepted_fresh_post_is_not_submitted_a_second_time(env, public, browser, marketplace_page):
    marketplace_page("Submitted")
    pid = fresh_post(env, 10)
    public.result = True
    attempt(env, pid, "cr-1")
    rows_before = sub_rows(env, pid)
    browser.reset()
    attempt(env, pid, "cr-1")
    attempt(env, pid, "cr-2")
    assert sub_rows(env, pid) == rows_before
    assert not browser.touched


# ---------------------------------------------------------------- a click is not a submission
@pytest.mark.parametrize("page_text", ["", "Something went wrong, please try again", "Join this campaign to start earning"])
def test_a_click_with_no_confirmation_is_not_recorded_as_submitted(env, public, browser, marketplace_page, page_text):
    """Everything else is fine (fresh, published, public) and the browser is driven, but the
    marketplace page never shows a confirmation: the post must not count as submitted."""
    marketplace_page(page_text)  # a page that shows nothing, or text that is not a confirmation
    pid = fresh_post(env, 10)
    public.result = True
    result, exc = attempt(env, pid, "cr-1")

    assert not any(str(r[2]).lower() in SUCCESS_LIKE for r in sub_rows(env, pid)), \
        f"a submission was recorded without a visible confirmation: {sub_rows(env, pid)}"
    if result is not None:
        assert str(result.status).lower() not in SUCCESS_LIKE, f"returned {result!r}"
