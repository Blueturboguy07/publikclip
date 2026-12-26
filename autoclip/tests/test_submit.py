"""submit(): only published, publicly visible posts; never one post twice.

Refusal may be an exception or a returned Submission with a non-success status
(ASSUMPTIONS.md A9), so every check goes through the database and the browser
tripwire rather than through the return shape. The happy path needs a seam for
the marketplace browser session that the contract does not name; it is listed as
a gap in ASSUMPTIONS.md (G1) instead of being guessed.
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


def attempt(env, post_id, campaign_id):
    import autoclip.submit as submod

    try:
        return submod.submit(env.conn, env.cfg, post_id, campaign_id), None
    except Exception as exc:  # noqa: BLE001
        return None, exc


def sub_rows(env, post_id):
    return env.rows(
        "SELECT post_id, campaign_id, status, marketplace_ref FROM submissions WHERE post_id=?",
        (post_id,),
    )


def assert_nothing_submitted(env, post_id, result, browser):
    assert not any(str(r[2]).lower() in SUCCESS_LIKE for r in sub_rows(env, post_id)), \
        "a refused submit must not leave a successful submission row"
    if result is not None:
        assert str(result.status).lower() not in SUCCESS_LIKE
    assert not browser.touched, "the marketplace browser session must not be opened"


def published(env, **kw):
    return env.seed.post("ig1", at(5, 9), key="k-sub", post_url=POST_URL, post_id="ABC123xyz",
                         verified_public=kw.pop("verified_public", 1), **kw)


# ---------------------------------------------------------------- refusals
@pytest.mark.parametrize("status", ["failed_safe", "unknown"])
def test_refuses_a_post_that_is_not_published(env, public, browser, status):
    pid = env.seed.post("ig1", at(5, 9), key="k-np", status=status, post_url=None, post_id=None,
                        verified_public=0, short_confirmed=0, error="did not finish")
    public.result = True
    result, exc = attempt(env, pid, "cr-1")
    assert_nothing_submitted(env, pid, result, browser)


@pytest.mark.parametrize("stored_flag", [1, 0])
def test_refuses_when_the_logged_out_check_says_not_public(env, public, browser, stored_flag):
    pid = published(env, verified_public=stored_flag)
    public.result = False
    result, exc = attempt(env, pid, "cr-1")
    assert_nothing_submitted(env, pid, result, browser)


def test_refuses_a_post_that_does_not_exist(env, public, browser):
    result, exc = attempt(env, 98765, "cr-1")
    assert env.rows("SELECT COUNT(*) FROM submissions")[0][0] == 0
    assert not browser.touched


def test_refuses_an_unknown_campaign(env, public, browser):
    pid = published(env)
    result, exc = attempt(env, pid, "does-not-exist")
    assert_nothing_submitted(env, pid, result, browser)


def test_pause_file_stops_submitting(env, public, browser, guards):
    pid = published(env)
    public.result = True
    env.touch_pause()
    result, exc = attempt(env, pid, "cr-1")
    assert_nothing_submitted(env, pid, result, browser)
    assert guards.net == [] and guards.proc == []


# ---------------------------------------------------------------- never twice
def test_a_post_already_submitted_is_not_submitted_again(env, public, browser):
    pid = published(env)
    env.seed.submission(pid, "cr-1", status="submitted", ref="mk-ref-777")
    public.result = True
    result, exc = attempt(env, pid, "cr-1")

    rows = sub_rows(env, pid)
    assert len(rows) == 1
    assert rows[0][3] == "mk-ref-777"
    assert not browser.touched, "no second marketplace submission may be attempted"
    if result is not None:
        assert str(result.marketplace_ref) == "mk-ref-777"


def test_one_post_is_never_submitted_to_two_campaigns(env, public, browser):
    pid = published(env)
    env.seed.submission(pid, "cr-1", status="submitted", ref="mk-ref-888")
    public.result = True
    result, exc = attempt(env, pid, "cr-2")

    rows = sub_rows(env, pid)
    assert len(rows) == 1 and rows[0][1] == "cr-1"
    assert not browser.touched
    if result is not None:
        assert str(result.campaign_id) != "cr-2" or str(result.status).lower() not in SUCCESS_LIKE


def test_repeated_attempts_after_a_refusal_never_create_rows(env, public, browser):
    pid = published(env)
    public.result = False
    for _ in range(3):
        attempt(env, pid, "cr-1")
    assert not any(str(r[2]).lower() in SUCCESS_LIKE for r in sub_rows(env, pid))
    assert not browser.touched
