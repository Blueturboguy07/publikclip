"""submit(): only published, publicly visible posts; never one post twice.

Every refusal returns a real Submission with a non-success status rather than
swallowing exceptions, so a crash inside submit() fails the test instead of
masquerading as a refusal.
"""
from __future__ import annotations

import pytest

from conftest import at, make_campaign

POST_URL = "https://www.instagram.com/reel/ABC123xyz/"
SUCCESS_LIKE = {"submitted", "pending", "approved", "accepted", "paid", "in_review", "ok", "success"}


@pytest.fixture
def env(make_env):
    e = make_env()
    e.seed.campaign(make_campaign(id="cr-1"))
    e.seed.campaign(make_campaign(id="cr-2", title="Another campaign"))
    return e


def call_submit(env, post_id, campaign_id):
    import autoclip.submit as submod

    return submod.submit(env.conn, env.cfg, post_id, campaign_id)


def attempt(env, post_id, campaign_id):
    """The same call, but an exception is handed back as a value: (result, exception)."""
    try:
        return call_submit(env, post_id, campaign_id), None
    except Exception as exc:  # noqa: BLE001
        return None, exc


def sub_rows(env, post_id):
    return env.rows(
        "SELECT post_id, campaign_id, status, marketplace_ref FROM submissions WHERE post_id=?",
        (post_id,),
    )


def assert_nothing_submitted(env, post_id, result, browser, *, expected_status: str):
    assert result is not None
    assert str(result.status).lower() == expected_status
    assert str(result.status).lower() not in SUCCESS_LIKE
    assert not any(str(r[2]).lower() in SUCCESS_LIKE for r in sub_rows(env, post_id)), (
        "a refused submit must not leave a successful submission row"
    )
    assert not browser.touched, "the marketplace browser session must not be opened"


def published(env, **kw):
    return env.seed.post(
        "ig1",
        at(5, 9),
        key="k-sub",
        post_url=POST_URL,
        post_id="ABC123xyz",
        verified_public=kw.pop("verified_public", 1),
        **kw,
    )


# ---------------------------------------------------------------- refusals
@pytest.mark.parametrize("status", ["failed_safe", "unknown"])
def test_refuses_a_post_that_is_not_published(env, public, browser, status):
    pid = env.seed.post(
        "ig1",
        at(5, 9),
        key="k-np",
        status=status,
        post_url=None,
        post_id=None,
        verified_public=0,
        short_confirmed=0,
        error="did not finish",
    )
    public.result = True
    result = call_submit(env, pid, "cr-1")
    assert_nothing_submitted(env, pid, result, browser, expected_status="not_ready")


@pytest.mark.parametrize("stored_flag", [1, 0])
def test_refuses_when_the_logged_out_check_says_not_public(env, public, browser, stored_flag):
    pid = published(env, verified_public=stored_flag)
    public.result = False
    result = call_submit(env, pid, "cr-1")
    assert_nothing_submitted(env, pid, result, browser, expected_status="not_ready")


def test_refuses_a_post_that_does_not_exist(env, public, browser):
    result = call_submit(env, 98765, "cr-1")
    assert result.status == "not_ready"
    assert env.rows("SELECT COUNT(*) FROM submissions")[0][0] == 0
    assert not browser.touched


def test_refuses_an_unknown_campaign(env, public, browser):
    pid = published(env)
    result = call_submit(env, pid, "does-not-exist")
    assert_nothing_submitted(env, pid, result, browser, expected_status="not_ready")


def test_pause_file_stops_submitting(env, public, browser, guards):
    pid = published(env)
    public.result = True
    env.touch_pause()
    result = call_submit(env, pid, "cr-1")
    assert_nothing_submitted(env, pid, result, browser, expected_status="paused")
    assert guards.net == [] and guards.proc == []


# ---------------------------------------------------------------- never twice
def test_a_post_already_submitted_is_not_submitted_again(env, public, browser):
    pid = published(env)
    env.seed.submission(pid, "cr-1", status="submitted", ref="mk-ref-777")
    public.result = True
    result = call_submit(env, pid, "cr-1")

    rows = sub_rows(env, pid)
    assert len(rows) == 1
    assert rows[0][3] == "mk-ref-777"
    assert not browser.touched, "no second marketplace submission may be attempted"
    assert result.status == "submitted"
    assert str(result.marketplace_ref) == "mk-ref-777"


def test_one_post_is_never_submitted_to_two_campaigns(env, public, browser):
    pid = published(env)
    env.seed.submission(pid, "cr-1", status="submitted", ref="mk-ref-888")
    public.result = True
    result = call_submit(env, pid, "cr-2")

    rows = sub_rows(env, pid)
    assert len(rows) == 1 and rows[0][1] == "cr-1"
    assert not browser.touched
    assert result.status == "duplicate"


def test_repeated_attempts_after_a_refusal_never_create_rows(env, public, browser):
    pid = published(env)
    public.result = False
    for _ in range(3):
        result = call_submit(env, pid, "cr-1")
        assert result.status == "not_ready"
    assert not any(str(r[2]).lower() in SUCCESS_LIKE for r in sub_rows(env, pid))
    assert not browser.touched
