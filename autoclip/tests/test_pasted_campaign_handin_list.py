"""PAC7 and AQ4: review-list lifecycle for posted pasted-campaign clips."""
from datetime import timedelta

from hypothesis import HealthCheck, example, given, seed, settings, strategies as st

from autoclip import approvals, janitor
from loopclock import FakeClock
from test_pasted_campaign_intake import URL, app, isolated, pasted_campaign_test_home
from test_pasted_campaign_provenance_liveness import NOW
from test_pasted_campaign_review_handin import (
    ACCOUNT,
    CID,
    POST_URL,
    approve,
    cards,
    fake_social_edges,
    join,
    paste,
    ready_clip,
    world,
)

USES_MEMBER_RULES = True
SCRIPTS_CAMPAIGN_STATUS = True

BEFORE_EXPIRY = timedelta(hours=12)
AFTER_EXPIRY = timedelta(days=4)

POST_STATES = (
    "published_unverified",
    "published_verified",
    "unknown",
    "unknown_with_verified_flag",
    "failed",
    "failed_with_verified_flag",
    "no_link_empty",
    "no_link_null",
    "handed_in",
)


def review_list(env) -> dict[str, dict]:
    out = app(env, "review-list")
    assert out["ok"] is True, out
    return {str(card["id"]): card for card in out["clips"]}


def _seed_post_state(env, cid: str, post_state: str) -> None:
    if post_state == "published_unverified":
        status, url, verified, clip_status = "published", POST_URL, 0, "posted"
    elif post_state in ("published_verified", "handed_in"):
        status, url, verified, clip_status = "published", POST_URL, 1, "posted"
    elif post_state == "unknown":
        status, url, verified, clip_status = "unknown", POST_URL, 0, "posted"
    elif post_state == "unknown_with_verified_flag":
        status, url, verified, clip_status = "unknown", POST_URL, 1, "posted"
    elif post_state == "failed":
        status, url, verified, clip_status = "failed", POST_URL, 0, "failed"
    elif post_state == "failed_with_verified_flag":
        status, url, verified, clip_status = "failed", POST_URL, 1, "failed"
    elif post_state == "no_link_empty":
        status, url, verified, clip_status = "published", "", 1, "posted"
    elif post_state == "no_link_null":
        status, url, verified, clip_status = "published", None, 1, "posted"
    else:
        raise AssertionError(f"unexpected post_state: {post_state}")

    env.conn.execute(
        "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,"
        "verified_public,posted_at) VALUES(?,'studio','instagram',?,?,?,?,?)",
        (cid, f"handin-list-{cid}", status, url, verified, NOW.isoformat()),
    )
    env.conn.execute("UPDATE clips SET status=? WHERE id=?", (clip_status, cid))
    env.conn.commit()

    if post_state == "handed_in":
        marked = app(env, "campaign-handed-in", "--id", cid)
        assert marked == {"ok": True, "id": cid, "state": "handed_in", "post_url": POST_URL}, marked


def test_PAC7_review_list_full_lifecycle_plain_example(world, monkeypatch):
    env, clock, _, _ = world
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])
    paste(env)
    join(env)
    cid, video = ready_clip(env, 1)
    card = cards(env)[cid]
    assert approve(env, cid, card) == {"ok": True, "state": "approved"}

    # Published, with link, not yet confirmed public.
    _seed_post_state(env, cid, "published_unverified")
    clock.advance(BEFORE_EXPIRY)
    before = review_list(env)[cid]
    assert before["state"] == "posted"
    assert before["hand_in_required"] is False
    assert before["handed_in"] is False
    assert before["campaign_url"] is None

    # Past review expiry, an unverified post drops out of review-list.
    clock.set(NOW + AFTER_EXPIRY)
    approvals.prepare(env.conn, env.cfg, clock.now())
    assert cid not in review_list(env)

    # Once confirmed public, it returns and stays even past expiry, campaign end, and janitor cleanup.
    env.conn.execute("UPDATE posts SET verified_public=1 WHERE clip_id=?", (cid,))
    env.conn.commit()
    confirmed = review_list(env)[cid]
    assert (confirmed["state"], confirmed["hand_in_required"], confirmed["handed_in"]) == ("posted", True, False)
    assert (confirmed["post_url"], confirmed["campaign_url"]) == (POST_URL, URL)

    assert app(env, "campaign-end", "--id", CID)["status"] == "ended"
    clock.set(NOW + timedelta(days=60))
    approvals.prepare(env.conn, env.cfg, clock.now())
    janitor.sweep(env.conn, env.cfg, now=clock.now())
    assert not video.exists()
    assert env.rows("SELECT status, post_url, verified_public FROM posts WHERE clip_id=?", (cid,)) == [
        ("published", POST_URL, 1),
    ]
    persisted = review_list(env)[cid]
    assert (persisted["state"], persisted["hand_in_required"], persisted["handed_in"]) == ("posted", True, False)
    assert (persisted["post_url"], persisted["campaign_url"]) == (POST_URL, URL)

    # After hand-in, the expired card leaves review-list while the post record stays in SQLite.
    assert app(env, "campaign-handed-in", "--id", cid) == {
        "ok": True,
        "id": cid,
        "state": "handed_in",
        "post_url": POST_URL,
    }
    assert cid not in review_list(env)
    assert env.rows("SELECT status, post_url, verified_public FROM posts WHERE clip_id=?", (cid,)) == [
        ("published", POST_URL, 1),
    ]


@seed(12108)
@settings(
    max_examples=36,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    post_state=st.sampled_from(POST_STATES),
    past_expiry=st.booleans(),
    campaign_ended=st.booleans(),
    janitor_ran=st.booleans(),
)
@example(post_state="published_verified", past_expiry=False, campaign_ended=False, janitor_ran=False)
@example(post_state="published_verified", past_expiry=True, campaign_ended=True, janitor_ran=True)
@example(post_state="published_unverified", past_expiry=False, campaign_ended=False, janitor_ran=True)
@example(post_state="published_unverified", past_expiry=True, campaign_ended=True, janitor_ran=True)
@example(post_state="unknown", past_expiry=False, campaign_ended=False, janitor_ran=False)
@example(post_state="unknown_with_verified_flag", past_expiry=False, campaign_ended=False, janitor_ran=False)
@example(post_state="unknown_with_verified_flag", past_expiry=True, campaign_ended=True, janitor_ran=True)
@example(post_state="failed", past_expiry=False, campaign_ended=False, janitor_ran=True)
@example(post_state="failed_with_verified_flag", past_expiry=True, campaign_ended=True, janitor_ran=True)
@example(post_state="no_link_empty", past_expiry=False, campaign_ended=False, janitor_ran=True)
@example(post_state="no_link_empty", past_expiry=True, campaign_ended=True, janitor_ran=True)
@example(post_state="no_link_null", past_expiry=True, campaign_ended=False, janitor_ran=True)
@example(post_state="handed_in", past_expiry=False, campaign_ended=False, janitor_ran=True)
@example(post_state="handed_in", past_expiry=True, campaign_ended=True, janitor_ran=True)
def test_property_PAC7_review_list_hand_in_lifecycle(
    make_env,
    tmp_path,
    monkeypatch,
    post_state,
    past_expiry,
    campaign_ended,
    janitor_ran,
):
    clock = FakeClock(NOW).install(monkeypatch)
    with isolated(make_env, tmp_path, [ACCOUNT]) as env:
        fake_social_edges(monkeypatch)
        monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])

        paste(env)
        join(env)
        cid, video = ready_clip(env, 1)
        initial = cards(env)[cid]
        assert approve(env, cid, initial) == {"ok": True, "state": "approved"}

        _seed_post_state(env, cid, post_state)
        if campaign_ended:
            assert app(env, "campaign-end", "--id", CID)["status"] == "ended"

        clock.set(NOW + (AFTER_EXPIRY if past_expiry else BEFORE_EXPIRY))
        approvals.prepare(env.conn, env.cfg, clock.now())
        if janitor_ran:
            janitor.sweep(env.conn, env.cfg, now=clock.now())
            if post_state not in ("unknown", "unknown_with_verified_flag"):
                assert not video.exists()

        listed = review_list(env)
        needs_hand_in = post_state == "published_verified"

        if needs_hand_in:
            assert cid in listed, (post_state, past_expiry, campaign_ended, janitor_ran, listed)
            card = listed[cid]
            assert card["state"] == "posted"
            assert card["hand_in_required"] is True
            assert card["handed_in"] is False
            assert card["post_url"] == POST_URL
            assert card["campaign_url"] == URL
            assert env.rows("SELECT status, post_url, verified_public FROM posts WHERE clip_id=?", (cid,)) == [
                ("published", POST_URL, 1),
            ]
        elif past_expiry:
            assert cid not in listed, (post_state, past_expiry, campaign_ended, janitor_ran, listed)
        else:
            assert cid in listed, (post_state, past_expiry, campaign_ended, janitor_ran, listed)
            card = listed[cid]
            assert card["hand_in_required"] is False
            assert card["handed_in"] is (post_state == "handed_in")
            assert card["campaign_url"] is None
            if post_state in ("published_unverified", "no_link_empty", "no_link_null", "handed_in"):
                assert card["state"] == "posted"
            elif post_state in ("unknown", "unknown_with_verified_flag"):
                assert card["state"] == "unknown"
            elif post_state in ("failed", "failed_with_verified_flag"):
                assert card["state"] == "expired"
