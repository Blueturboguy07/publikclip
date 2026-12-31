"""Live campaign intake checks during posting (rules LI1 and LI2).

Uses the real loop.post_stage, real post.post, real campaignstatus.read_public,
and a real local HTTP server serving Content Rewards campaign pages. Only the
social uploader (Instagram/YouTube/TikTok) is replaced by a stand-in that
invokes mark_unknown() and records the exact publish-click timestamp.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from autoclip import campaignstatus as cs
from autoclip import db, loop
from conftest import iso
from live_intake_kit import (
    CID_A,
    CID_B,
    CID_OTHER_PAGE,
    IG_HANDLE,
    NOW,
    PODCASTS,
    TT_HANDLE,
    YT_CHANNEL,
    CampaignPageServer,
    LiveIntakeWorld,
    RecordingPoliteClient,
    install_loopback_only_guards,
)
from loopclock import FakeClock

SCRIPTS_CAMPAIGN_STATUS = True


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    """Allow local 127.0.0.1 HTTP server only; block all external network and subprocesses."""
    return install_loopback_only_guards(monkeypatch)


@pytest.fixture
def world(make_env, monkeypatch, marketplace_page, tmp_path):
    marketplace_page("Submitted")
    created = iso(NOW - timedelta(days=15))
    env = make_env([
        {"id": "ig1", "platform": "instagram", "niche": PODCASTS, "created_at": created, "handle": IG_HANDLE},
        {"id": "ig2", "platform": "instagram", "niche": PODCASTS, "created_at": created, "handle": "ig_live_2"},
        {"id": "yt1", "platform": "youtube", "niche": PODCASTS, "created_at": created, "channel_id": YT_CHANNEL},
        {"id": "tt1", "platform": "tiktok", "niche": PODCASTS, "created_at": created, "handle": TT_HANDLE},
    ])
    clock = FakeClock(NOW).install(monkeypatch)
    server = CampaignPageServer(clock).start()
    client = RecordingPoliteClient(server.port)
    try:
        yield LiveIntakeWorld(env, tmp_path, server, clock, client, monkeypatch)
    finally:
        client.close()
        server.stop()


# ============================================================================
# LI1: Selection live read and closed before pass
# ============================================================================
@pytest.mark.parametrize("cached_age_s", [1, 10, 600, 3540])
def test_LI1_fresh_cached_reading_is_never_trusted_without_a_live_read(world: LiveIntakeWorld, cached_age_s: int):
    world.campaign(CID_A, "Alpha", 90.0)
    clip_a = world.clip(CID_A, "ep1", score=95.0)
    world.store_reading(CID_A, True, cached_age_s)
    world.server.set_closed(CID_A, data_status="paused", status_line="Not accepting submissions")

    before_fail = world.failure_snapshot()
    out = world.post_stage("ig1")

    assert out["action"] == "skip", out
    assert len(world.server.hits_for(CID_A)) == 1, "selection must read live page even with fresh cached reading"
    assert world.publish_clicks == []
    assert world.all_post_rows() == []
    assert world.clip_status(clip_a) == "ready"
    latest = cs.latest(world.env.conn, CID_A)
    assert latest is not None and latest.accepting is False
    assert world.failure_snapshot() == before_fail


def test_LI1_closed_before_pass_lets_another_campaign_take_the_slot(world: LiveIntakeWorld):
    world.campaign(CID_A, "Alpha Closed", 95.0)
    world.campaign(CID_B, "Beta Open", 60.0)
    clip_a = world.clip(CID_A, "a1", score=95.0)
    clip_b = world.clip(CID_B, "b1", score=70.0)
    world.server.set_closed(CID_A, data_status="active", status_line="Currently not accepting clips")
    world.server.set_open(CID_B)

    out = world.post_stage("ig1")

    assert out["action"] == "post", out
    assert world.posted_campaigns() == [CID_B]
    assert len(world.publish_clicks) == 1
    assert CID_B in world.publish_clicks[0].video
    assert world.clip_status(clip_a) == "ready"
    assert world.clip_status(clip_b) == "posted"
    assert len(world.server.hits_for(CID_A)) == 1
    assert len(world.server.hits_for(CID_B)) >= 1
    latest_a = cs.latest(world.env.conn, CID_A)
    assert latest_a is not None and latest_a.accepting is False


# ============================================================================
# LI1: Exact 15-second freshness boundary at the publish click (14s, 15s, 16s, -1s)
# ============================================================================
@pytest.mark.parametrize("upload_s, expect_reread", [(14, False), (15, False), (16, True)])
def test_LI1_publish_click_reading_age_boundaries_14s_15s_16s(
    world: LiveIntakeWorld, upload_s: int, expect_reread: bool
):
    world.campaign(CID_A, "Alpha", 90.0)
    world.clip(CID_A, "ep1", score=95.0)
    world.server.set_open(CID_A)
    world.upload_duration_s = float(upload_s)

    out = world.post_stage("ig1")

    assert out["action"] == "post", out
    assert len(world.publish_clicks) == 1
    click = world.publish_clicks[0]
    hits = world.server.hits_for(CID_A)
    assert len(hits) >= (2 if expect_reread else 1), (
        f"upload_s={upload_s} expect_reread={expect_reread} hits={[h.clock_ts for h in hits]}"
    )
    age_s = (click.ts - hits[-1].clock_ts).total_seconds()
    assert 0.0 <= age_s <= 15.0, f"reading age at publish click was {age_s}s (> 15s or negative)"
    if expect_reread:
        assert age_s == 0.0, f"expected fresh final check read at publish click, got age={age_s}s"


def test_LI1_future_observation_cannot_be_reused_at_publish_click(world: LiveIntakeWorld):
    world.campaign(CID_A, "Alpha", 90.0)
    world.clip(CID_A, "ep1", score=95.0)
    world.server.set_open(CID_A)

    def move_clock_back():
        world.clock.set(world.clock.now() - timedelta(seconds=2))

    world.before_publish_hook = move_clock_back
    out = world.post_stage("ig1")

    assert out["action"] == "post", out
    assert len(world.publish_clicks) == 1
    click = world.publish_clicks[0]
    hits = world.server.hits_for(CID_A)
    assert len(hits) >= 2, "clock moving back makes selection reading future, so final check must re-read"
    age_s = (click.ts - hits[-1].clock_ts).total_seconds()
    assert 0.0 <= age_s <= 15.0, f"observation at publish click must not be from future: age={age_s}s"


# ============================================================================
# LI1: Closed between selection and publish click across IG, YT, TikTok
# ============================================================================
@pytest.mark.parametrize(
    "account, platform",
    [
        ("ig1", "instagram"),
        ("yt1", "youtube"),
        ("tt1", "tiktok"),
    ],
)
def test_LI1_closed_between_selection_and_publish_click_aborts_cleanly_and_falls_through(
    world: LiveIntakeWorld, account: str, platform: str
):
    world.campaign(CID_A, "Alpha Closing", 95.0, platforms=[platform])
    world.campaign(CID_B, "Beta Open", 60.0, platforms=[platform])
    clip_a = world.clip(CID_A, "a1", score=95.0, platform=platform)
    clip_b = world.clip(CID_B, "b1", score=70.0, platform=platform)
    world.server.set_open(CID_A)
    world.server.set_open(CID_B)
    world.upload_duration_s = 16.0

    def close_a_mid_upload():
        world.server.set_closed(CID_A, data_status="paused", status_line="No longer accepting submissions")
        # Reset duration for fallthrough campaign B
        world.upload_duration_s = 2.0

    world.before_publish_hook = close_a_mid_upload
    before_fail = world.failure_snapshot()

    out = world.post_stage(account)

    assert out["action"] == "post", f"expected fallthrough post for {platform}, got {out}"
    assert world.posted_campaigns() == [CID_B]
    assert len(world.publish_clicks) == 1, f"closed campaign {CID_A} must never receive a publish click"
    assert CID_B in world.publish_clicks[0].video
    assert world.clip_status(clip_a) == "ready", "aborted clip must remain ready"
    assert world.clip_status(clip_b) == "posted"

    # No post row with publish timestamp or failure for clip A
    rows_a = world.env.rows("SELECT status, post_url, posted_at FROM posts WHERE clip_id=?", (clip_a,))
    assert all(r[0] not in ("published", "unknown", "lost") and r[2] is None for r in rows_a), rows_a

    # No account failure or attempt charged against clip A or the account
    after_fail = world.failure_snapshot()
    assert after_fail["fix_signatures"] == before_fail["fix_signatures"], after_fail
    bad_kv = [
        (k, v)
        for k, v in after_fail["kv"]
        if (k.startswith("consec_fail:") and int(v) > 0)
        or k.startswith("cooldown:")
        or (k.startswith(f"post_attempts:{clip_a}:") and int(v) > 0)
    ]
    assert bad_kv == [], f"no failure or attempt counter may be charged on intake hold: {after_fail['kv']}" 

    latest_a = cs.latest(world.env.conn, CID_A)
    assert latest_a is not None and latest_a.accepting is False
    # Publish click for B also honored the 15s freshness rule
    click_b = world.publish_clicks[0]
    hits_b = world.server.hits_for(CID_B)
    assert 0.0 <= (click_b.ts - hits_b[-1].clock_ts).total_seconds() <= 15.0


def test_LI1_closed_between_selection_and_click_with_no_other_campaign_leaves_zero_rows_and_no_slot_used(
    world: LiveIntakeWorld,
):
    world.campaign(CID_A, "Alpha Only", 95.0)
    clip_a = world.clip(CID_A, "a1", score=95.0)
    world.server.set_open(CID_A)
    world.upload_duration_s = 18.0
    world.before_publish_hook = lambda: world.server.set_closed(
        CID_A, data_status="ended", status_line="Submissions closed"
    )
    before_fail = world.failure_snapshot()

    out = world.post_stage("ig1")

    assert out["action"] == "skip", out
    assert world.publish_clicks == []
    assert world.posted_campaigns() == []
    assert world.clip_status(clip_a) == "ready"
    rows = world.all_post_rows()
    assert all(r[4] not in ("published", "unknown", "lost") and r[6] is None for r in rows), rows
    after_fail = world.failure_snapshot()
    assert after_fail["fix_signatures"] == before_fail["fix_signatures"]
    assert after_fail["account_events"] == before_fail["account_events"]
    nonzero = [(k, v) for k, v in after_fail["kv"] if str(v) not in ("0", "")]
    assert nonzero == [], f"no failure or attempt counter may be charged: {after_fail['kv']}"


# ============================================================================
# LI1: At most one request attempt with a 10-second timeout
# ============================================================================
@pytest.mark.parametrize("failure_mode", ["http_503", "drop"])
def test_LI1_posting_check_makes_at_most_one_request_attempt_with_10s_timeout(
    world: LiveIntakeWorld, failure_mode: str
):
    world.campaign(CID_A, "Alpha Failing", 90.0)
    world.clip(CID_A, "a1", score=90.0)
    if failure_mode == "http_503":
        world.server.set_http_error(CID_A, 503)
    else:
        world.server.set_drop(CID_A)

    out = world.post_stage("ig1")

    assert out["action"] == "skip", out
    assert len(world.server.hits_for(CID_A)) == 1, "posting check must make at most 1 HTTP request attempt"
    assert len(world.client.requests) == 1
    req = world.client.requests[0]
    assert req["timeout"] is not None and float(req["timeout"]) <= 10.0, f"timeout must be <= 10s: {req}"
    assert req["retries"] is not None and int(req["retries"]) <= 1, f"attempts must be <= 1: {req}"


# ============================================================================
# LI1: Existing holds, dry runs, other marketplaces, and open brief text
# ============================================================================
def test_LI1_existing_holds_apply_before_selection_with_zero_http_reads(world: LiveIntakeWorld):
    world.campaign(CID_A, "Alpha Already Paused", 95.0)
    world.campaign(CID_B, "Beta Join Flagged", 85.0)
    world.clip(CID_A, "a1", score=95.0)
    world.clip(CID_B, "b1", score=85.0)
    world.store_reading(CID_A, False, 120)
    db.set_paused_flag(world.env.conn, CID_B, "Paused by the brand", NOW - timedelta(minutes=5))
    world.server.set_open(CID_A)
    world.server.set_open(CID_B)

    out = world.post_stage("ig1")

    assert out["action"] == "skip", out
    assert world.server.hits == [], "already held campaigns must not trigger live HTTP reads"
    assert world.publish_clicks == []


def test_LI1_dry_run_and_plan_posts_perform_no_http_reads(world: LiveIntakeWorld):
    world.campaign(CID_A, "Alpha", 95.0)
    world.clip(CID_A, "a1", score=95.0)
    world.server.set_open(CID_A)

    plan = loop.plan_posts(world.env.conn, world.env.cfg, world.clock.now())
    out = world.post_stage("ig1", dry_run=True)

    assert plan
    assert out["action"] in ("would_post", "dry_run", "skip"), out
    assert world.server.hits == [], "dry runs must perform no Content Rewards posting read"
    assert world.publish_clicks == []


def test_LI1_other_marketplaces_perform_no_content_rewards_posting_read(world: LiveIntakeWorld, monkeypatch):
    from autoclip import submit as submod

    orig = submod.can_submit
    monkeypatch.setattr(submod, "can_submit", lambda s: True if s in ("clipster", "vyro") else orig(s))
    import hashlib
    import json
    from pathlib import Path
    from autoclip import clipsterbrief
    from autoclip.scout import clipster as scout_clipster

    c_cl = world.campaign(
        "clipster-1",
        "Clipster Open",
        90.0,
        source="clipster",
        url=world.server.url("clipster-1"),
        score_factors={"clipster_brief": clipsterbrief.snapshot([], complete=True)},
    )
    monkeypatch.setattr(scout_clipster, "reread", lambda c, _now_iso: c)
    clip_id = world.clip("clipster-1", "c1", score=90.0)
    mp4 = Path(world.env.rows("SELECT path FROM clips WHERE id=?", (clip_id,))[0][0])
    ev = {
        "clipster_brief_revision": clipsterbrief.revision(c_cl),
        "clip_sha256": hashlib.sha256(mp4.read_bytes()).hexdigest(),
    }
    mp4.with_suffix(".evidence.json").write_text(json.dumps(ev), encoding="utf-8")

    out = world.post_stage("ig1")

    assert out["action"] == "post", out
    assert world.server.hits == [], "non-Content Rewards marketplaces must perform no CR posting read"


def test_LI1_open_campaign_whose_brief_mentions_pauses_budgets_and_refunds_stays_open(world: LiveIntakeWorld):
    world.campaign(CID_A, "Noisy Brief Open", 95.0)
    world.clip(CID_A, "a1", score=95.0)
    world.server.set_open(
        CID_A,
        brief_html=(
            "<p>Budget note: This campaign may pause when out of budget. "
            "Unused budget is refunded to the sponsor. "
            "Not accepting submissions after the end date. Submissions closed after cap is hit.</p>"
        ),
    )

    out = world.post_stage("ig1")

    assert out["action"] == "post", out
    assert world.posted_campaigns() == [CID_A]
    assert len(world.publish_clicks) == 1


# ============================================================================
# LI2: Unknown intake modes, 15-minute backoff (14m59s / 15m00s / 15m01s),
#      once-per-outage notice, recovery, and confirmed pause persistence
# ============================================================================
@pytest.mark.parametrize(
    "bad_kind",
    [
        "http_503",
        "drop",
        "signin_200",
        "signin_redirect",
        "wrong_campaign",
        "unknown_status_active_line",
        "unknown_status_missing_line",
        "unknown_status_unrecognized_data",
    ],
)
def test_LI2_unknown_intake_holds_without_posting_blindly_or_overwriting_last_reading(
    world: LiveIntakeWorld, bad_kind: str
):
    world.campaign(CID_A, "Alpha Unreadable", 95.0)
    world.campaign(CID_B, "Beta Open", 60.0)
    clip_a = world.clip(CID_A, "a1", score=95.0)
    world.clip(CID_B, "b1", score=70.0)
    # Seed a very recent accepting reading; LI2 must NOT post blindly on it
    world.store_reading(CID_A, True, 30, reason="Accepting submissions")
    prior = cs.latest(world.env.conn, CID_A)
    assert prior is not None and prior.accepting is True

    if bad_kind == "http_503":
        world.server.set_http_error(CID_A, 503)
    elif bad_kind == "drop":
        world.server.set_drop(CID_A)
    elif bad_kind == "signin_200":
        world.server.set_signin(CID_A, redirect=False)
    elif bad_kind == "signin_redirect":
        world.server.set_signin(CID_A, redirect=True)
    elif bad_kind == "wrong_campaign":
        world.server.set_wrong_campaign(CID_A, other_cid=CID_OTHER_PAGE)
    elif bad_kind == "unknown_status_active_line":
        world.server.set_unknown_status(CID_A, data_status="active", status_line="Awaiting carrier pigeon")
    elif bad_kind == "unknown_status_missing_line":
        world.server.set_unknown_status(CID_A, data_status="active", status_line=None)
    elif bad_kind == "unknown_status_unrecognized_data":
        world.server.set_unknown_status(CID_A, data_status="mysterious_state", status_line="Awaiting carrier pigeon")
    world.server.set_open(CID_B)

    out = world.post_stage("ig1")

    assert out["action"] == "post", f"another campaign must take the slot when {bad_kind} holds A: {out}"
    assert world.posted_campaigns() == [CID_B]
    assert world.clip_status(clip_a) == "ready"
    assert cs.latest(world.env.conn, CID_A) == prior, f"{bad_kind} must not overwrite last campaign reading"
    assert len(world.notices()) == 1, f"{bad_kind} outage must issue one owner notice: {world.notices()}"


def test_LI2_backoff_boundaries_14m59s_15m00s_15m01s_one_notice_per_outage_and_recovery(
    world: LiveIntakeWorld,
):
    world.campaign(CID_A, "Alpha Flaky", 95.0)
    clip_a1 = world.clip(CID_A, "a1", score=95.0)
    clip_a2 = world.clip(CID_A, "a2", score=80.0)
    world.server.set_http_error(CID_A, 503)

    # t = 0: first failed read -> 1 HTTP hit, 1 notice
    out0 = world.post_stage("ig1")
    assert out0["action"] == "skip"
    assert len(world.server.hits_for(CID_A)) == 1
    assert len(world.notices()) == 1

    # t = 14m59s (just before 15 minutes): held WITHOUT another HTTP request, still 1 notice
    world.clock.set(NOW + timedelta(minutes=14, seconds=59))
    out1 = world.post_stage("ig1")
    assert out1["action"] == "skip"
    assert len(world.server.hits_for(CID_A)) == 1, "must not re-read before f + 15m"
    assert len(world.notices()) == 1

    # t = 15m00s (exact boundary): reads again, still failing -> 2 HTTP hits, STILL only 1 notice
    world.clock.set(NOW + timedelta(minutes=15, seconds=0))
    out2 = world.post_stage("ig1")
    assert out2["action"] == "skip"
    assert len(world.server.hits_for(CID_A)) == 2, "must allow re-read at f + 15m00s"
    assert len(world.notices()) == 1, "one continuous outage must emit only one owner notice"

    # t = 29m59s (14m59s after second failure): still backed off
    world.clock.set(NOW + timedelta(minutes=29, seconds=59))
    out3 = world.post_stage("ig1")
    assert out3["action"] == "skip"
    assert len(world.server.hits_for(CID_A)) == 2

    # t = 30m01s (15m01s after second failure): page recovers -> reads, posts clip_a1, clears backoff and notice marker
    world.server.set_open(CID_A)
    world.clock.set(NOW + timedelta(minutes=30, seconds=1))
    out4 = world.post_stage("ig1")
    assert out4["action"] == "post", out4
    assert world.posted_campaigns() == [CID_A]
    assert world.clip_status(clip_a1) == "posted"
    assert not cs.unreachable_recently(world.env.conn, CID_A, world.clock.now())

    # Second distinct outage later -> emits a SECOND notice (proving notice marker was cleared on recovery)
    world.server.set_signin(CID_A)
    world.clock.set(NOW + timedelta(hours=3))
    out5 = world.post_stage("ig2")
    assert out5["action"] == "skip", out5
    assert world.clip_status(clip_a2) == "ready"
    assert len(world.notices()) == 2, f"a new outage after recovery must issue a new notice: {world.notices()}"


def test_LI2_unknown_intake_at_final_check_before_publish_aborts_and_falls_through(world: LiveIntakeWorld):
    world.campaign(CID_A, "Alpha Drops Mid Upload", 95.0)
    world.campaign(CID_B, "Beta Open", 60.0)
    clip_a = world.clip(CID_A, "a1", score=95.0)
    world.clip(CID_B, "b1", score=70.0)
    world.server.set_open(CID_A)
    world.server.set_open(CID_B)
    world.upload_duration_s = 16.0

    def break_a_mid_upload():
        world.server.set_wrong_campaign(CID_A, other_cid=CID_OTHER_PAGE)
        world.upload_duration_s = 2.0

    world.before_publish_hook = break_a_mid_upload
    out = world.post_stage("ig1")

    assert out["action"] == "post", out
    assert world.posted_campaigns() == [CID_B]
    assert len(world.publish_clicks) == 1
    assert CID_B in world.publish_clicks[0].video
    assert world.clip_status(clip_a) == "ready"
    latest_a = cs.latest(world.env.conn, CID_A)
    assert latest_a is not None and latest_a.accepting is True, "unknown final check must not overwrite prior reading"
    assert cs.unreachable_recently(world.env.conn, CID_A, world.clock.now())


def test_LI2_confirmed_pause_holds_past_15_minutes_until_refresh_records_acceptance(world: LiveIntakeWorld):
    world.campaign(CID_A, "Alpha Confirmed Pause", 95.0)
    clip_a = world.clip(CID_A, "a1", score=95.0)
    world.server.set_closed(CID_A, data_status="paused", status_line="Not accepting submissions")

    # Pass 1 records confirmed pause
    out1 = world.post_stage("ig1")
    assert out1["action"] == "skip"
    assert len(world.server.hits_for(CID_A)) == 1
    assert cs.latest(world.env.conn, CID_A).accepting is False

    # Server reopens, 20 minutes pass: posting pass STILL holds without reading until normal refresh runs
    world.server.set_open(CID_A)
    world.clock.set(NOW + timedelta(minutes=20))
    out2 = world.post_stage("ig1")
    assert out2["action"] == "skip"
    assert len(world.server.hits_for(CID_A)) == 1, "confirmed pause stays held until normal campaign refresh"
    assert world.clip_status(clip_a) == "ready"

    # Normal campaign refresh reads open page and records acceptance
    with cs.use_client(world.client):
        cs.refresh_joined(world.env.conn, world.env.cfg, now=world.clock.now(), client=world.client)
    assert cs.latest(world.env.conn, CID_A).accepting is True

    # Next posting pass now posts the clip
    out3 = world.post_stage("ig1")
    assert out3["action"] == "post", out3
    assert world.posted_campaigns() == [CID_A]
