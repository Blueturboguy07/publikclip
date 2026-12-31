"""Behavioural tests for Fair rules and marketplace choice (FR1 to FR8 in docs/INVARIANTS.md).

Written from the specification and public signatures only. Uses real temporary databases and real
entry points without touching the network or ~/.autoclip.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from autoclip import appbridge, appdata, config, db, digest, fairrules, loop, memberrules, rulelinks, track
from autoclip.config import Config
from autoclip.scout import scoring, vyro as scout_vyro
from autoclip.scout.base import ScoutContext
from autoclip.submit import vyro as submit_vyro_mod
from autoclip.types import Source
from conftest import iso, make_campaign
from loopkit import (
    install_post_spy,
    loop_accounts,
    seed_ready_clip,
)

USES_MEMBER_RULES = True

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
NOW_ISO = iso(NOW)
FAR = "2028-06-30T00:00:00+00:00"
RULE_URL = "https://reachclipping.com/FairRulesTest"
CLEAN_BRIEF = (
    "Clip the best moments from the podcast stream, add clean captions, and keep clips under 60 seconds. "
    "No bots or purchased views. Payouts are processed weekly."
)
MEMBER_CLEAN = (
    "Member campaign instructions: post original edits from the approved footage folder, keep captions legible, "
    "and submit your link within 30 minutes of posting."
)
FIX_DIR = Path(__file__).resolve().parents[1] / "src" / "autoclip" / "scout" / "fixtures"


def _html_page(body: str) -> tuple[int, str]:
    pad = (
        "Clipping rules for this campaign. Post your clips on Instagram Reels or YouTube Shorts. "
        "Every clip must be under 90 seconds and carry your own captions. Payments are made every Friday "
        "for approved clips. Do not repost clips made by other clippers and keep edits clean. "
    )
    return 200, f"<html><body><main><p>{pad}{body}</p></main></body></html>"


def _seed_campaign(
    env,
    cid: str,
    *,
    source: str = "contentrewards",
    status: str = "open",
    title: str = "Daily Podcast Highlights",
    url: str | None = None,
    brief_text: str = CLEAN_BRIEF,
    score: float = 5.0,
    platforms: list[str] | None = None,
    min_engagement_pct: float | None = None,
    source_footage_urls: list[str] | None = None,
    ends_at: str | None = FAR,
    member_text: str | None = MEMBER_CLEAN,
    score_factors: dict[str, Any] | None = None,
):
    over: dict[str, Any] = dict(
        id=cid,
        source=source,
        title=title,
        brief_text=brief_text,
        status=status,
        score=score,
        platforms=platforms if platforms is not None else ["instagram", "youtube"],
        min_engagement_pct=min_engagement_pct,
        source_footage_urls=source_footage_urls if source_footage_urls is not None else [],
        ends_at=ends_at,
        score_factors=(
            score_factors
            if score_factors is not None
            else ({"clipster_brief": __import__("autoclip.clipsterbrief", fromlist=["snapshot"]).snapshot([], complete=True)}
                  if source == "clipster" else {})
        ),
    )
    if url is not None:
        over["url"] = url
    c = make_campaign(**over)
    db.save_campaign(env.conn, c, status=status)
    if status == "joined" and source == "contentrewards" and member_text is not None:
        memberrules.store(env.conn, cid, member_text, NOW)
    return db.get_campaign(env.conn, cid)


def _make_clip(env, cid: str, name: str, platform: str = "instagram") -> int:
    p = env.home / f"{name}.mp4"
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 64)
    return seed_ready_clip(env, campaign_id=cid, path=p, platform=platform)


def _seed_published_post(env, cid: str, name: str, account_id: str = "ig1", platform: str = "instagram",
                         post_url: str = "https://www.instagram.com/reel/FR3TEST001/",
                         posted_at: datetime | None = None) -> int:
    when = posted_at or (NOW - timedelta(minutes=5))
    vid = env.home / f"{name}.mp4"
    vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 64)
    return env.seed.post(
        account_id,
        when,
        platform=platform,
        status="published",
        campaign_id=cid,
        video_path=str(vid),
        post_url=post_url,
        verified_public=1,
    )


def _status_dict(env, now: datetime = NOW) -> dict[str, Any]:
    """Build the desktop app status dictionary using the real appdata.preview entry point."""
    db_path = env.home / "state.db"
    return appdata.preview(db_path, home=env.home, now=now)


@pytest.fixture
def env(make_env):
    return make_env(loop_accounts())


# ---------------------------------------------------------------------------
# FR1: What counts and what must NOT count
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "line,expected_code",
    [
        ("ALL CLIPS MUST REACH MINIMUM 0.75% Engagement to be Approved", "engagement_minimum"),
        ("Minimum engagement: 0.25% engagement or higher is always required for approval", "engagement_minimum"),
        ("Keep at least a 1% engagement rate.", "engagement_minimum"),
        ("Reach an engagement rate of 0.8% or higher.", "engagement_minimum"),
        ("Reasons for refusal:\n- Video has less than 0.8% engagement", "engagement_minimum"),
        ("DO NOT post to accounts with low engagement", "low_engagement_ban"),
        ("It's unrelated to the game, or it has low engagement.", "low_engagement_ban"),
        ("T1 audience required", "audience_demand"),
        ("Mandatory 50% US Audience", "audience_demand"),
        ("MUST get 30% US audience or more", "audience_demand"),
        ("40%+ audience from US, UK, Canada, Australia", "audience_demand"),
        ("Your audience must be at least 50% native to qualify for payout.", "audience_demand"),
        ("Tier 1 majority, Tier 2 accepted", "audience_demand"),
        ("Tier 1 majority", "audience_demand"),
        ("Minimum 1.0% engagement rate required.", "engagement_minimum"),
        ("10% minimum engagement rate.", "engagement_minimum"),
        ("0.75% minimum engagement rate.", "engagement_minimum"),
        ("engagement ... MUST get 30% US audience or more", "audience_demand"),
        ("Good engagement helps your clips perform; MUST get 30% US audience or more.", "audience_demand"),
        ("Engagement rate above 0.75% of views", "engagement_minimum"),
        ("engagement must be at least 1% of viewers", "engagement_minimum"),
    ],
)
def test_fr1_real_brand_unfair_rule_lines_are_caught(line: str, expected_code: str):
    c = make_campaign(brief_text=f"{CLEAN_BRIEF}\n{line}")
    got = fairrules.traps(c)
    assert expected_code in got, (line, got)


def test_fr1_zero_point_two_line_follows_fr9_default_and_zero_limit():
    line = "Minimum engagement: 0.20% engagement or higher is always required for approval"
    c = make_campaign(brief_text=f"{CLEAN_BRIEF}\n{line}")
    assert fairrules.traps(c) == []
    assert fairrules.traps(c, limit=0.0) == ["engagement_minimum"]


def test_fr1_engagement_near_us_audience_is_audience_demand_only_while_views_and_viewers_stay_engagement_minimum():
    aud_only = "engagement ... MUST get 30% US audience or more"
    got_aud = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BRIEF}\n{aud_only}"))
    assert got_aud == ["audience_demand"], got_aud
    assert "engagement_minimum" not in got_aud

    for eng_line in (
        "Engagement rate above 0.75% of views",
        "engagement must be at least 1% of viewers",
    ):
        got_eng = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BRIEF}\n{eng_line}"))
        assert got_eng == ["engagement_minimum"], (eng_line, got_eng)


@pytest.mark.parametrize(
    "line",
    [
        "Authentic engagement only: no bots, purchased views",
        "Fake views or engagement, or paid boosting",
        "Hook viewers within the first 1-3 seconds to maximize watch time and engagement",
        "Target audience: casual squad gamers",
        "Prioritize audiences in the USA, Canada, and UK",
        "No minimum engagement rate",
        "Purpose: mass distribution and audience growth",
        "Keep likes and engagement visible",
        "No minimum engagement required for approval.",
        "0% minimum engagement rate.",
        "No Tier 1 requirement.",
    ],
)
def test_fr1_benign_lines_and_negations_do_not_count(line: str):
    c = make_campaign(brief_text=f"{CLEAN_BRIEF}\n{line}")
    assert fairrules.traps(c) == [], (line, fairrules.traps(c))


def test_fr1_field_min_engagement_pct_positive_only():
    assert fairrules.traps(make_campaign(brief_text=CLEAN_BRIEF, min_engagement_pct=0.5)) == ["engagement_minimum"]
    assert fairrules.traps(make_campaign(brief_text=CLEAN_BRIEF, min_engagement_pct=0.0)) == []
    assert fairrules.traps(make_campaign(brief_text=CLEAN_BRIEF, min_engagement_pct=None)) == []


def test_fr1_codes_order_and_deduplication_across_title_brief_and_extra():
    c = make_campaign(
        title="Mandatory 50% US Audience Clipping",
        brief_text="DO NOT post to accounts with low engagement. T1 audience required.",
    )
    extra = "Keep at least a 1% engagement rate. Minimum engagement: 0.20% engagement or higher."
    got = fairrules.traps(c, extra_text=extra)
    assert got == ["engagement_minimum", "low_engagement_ban", "audience_demand"]


# ---------------------------------------------------------------------------
# FR2: Stopped at every stage, including already-joined and linked rule pages
# ---------------------------------------------------------------------------

def test_fr2_joined_campaign_with_unfair_rule_stops_at_every_stage_and_frees_joins_and_buffer(env, monkeypatch):
    bad = _seed_campaign(
        env,
        "cr-bad-joined",
        status="joined",
        score=10.0,
        brief_text=f"{CLEAN_BRIEF} ALL CLIPS MUST REACH MINIMUM 0.75% Engagement to be Approved.",
        source_footage_urls=["https://drive.google.com/file/d/bad-footage-1"],
    )
    # Add a downloaded unclipped source to verify it is NOT picked for clipping
    src_path = env.home / "bad.mp4"
    src_path.write_bytes(b"0" * 128)
    db.save_source(
        env.conn,
        Source(
            campaign_id="cr-bad-joined",
            path=str(src_path),
            sha256="deadbeef0123456789abcdef01234567",
        ),
    )
    # Add a ready clip for the unfair campaign
    _make_clip(env, "cr-bad-joined", "clip-bad-1", platform="instagram")

    # Add a clean open campaign with lower score to verify the joined unfair campaign does NOT hold back joins
    _seed_campaign(env, "cr-clean-open", status="open", score=2.0, brief_text=CLEAN_BRIEF)

    # 1. campaign_block is exact and permanent
    blk = loop.campaign_block(env.conn, bad, NOW)
    assert blk == "unfair rules: engagement_minimum"
    assert loop._permanently_refused(blk) is True

    # 2. Takes no rank in work_order
    order_ids = [c.id for _lane, _rank, c in loop.work_order(env.conn, env.cfg, now=NOW)]
    assert "cr-bad-joined" not in order_ids
    assert "cr-clean-open" in order_ids

    # 3. Does not hold back other joins (not in pending_joined; heavy picker picks join for clean campaign)
    assert "cr-bad-joined" not in loop.pending_joined(env.conn, NOW)
    heavy = loop.pick_heavy_job(env.conn, env.cfg, now=NOW)
    assert heavy is not None
    assert heavy[0] == "join" and heavy[1].id == "cr-clean-open"

    # 4. No fetch and no clip even when it is the ONLY campaign in the DB
    env.conn.execute("DELETE FROM campaigns WHERE id='cr-clean-open'")
    env.conn.commit()
    assert loop.pick_heavy_job(env.conn, env.cfg, now=NOW) is None

    # 5. Ready clip does NOT fill the clip buffer and is never offered or posted
    assert loop._ready_clip_count(env.conn, NOW) == 0
    assert loop.unpostable_ready_count(env.conn, NOW) >= 1
    acct = env.cfg.accounts[0]
    offered, _counters = loop.scan_clips(env.conn, acct, NOW, mark=False)
    assert offered == []
    assert loop.pick_clip(env.conn, acct, NOW, mark=False) is None

    posts_called = install_post_spy(monkeypatch)
    post_actions = loop.post_stage(env.conn, env.cfg, now=NOW)
    assert posts_called.calls == []
    assert not any(a.get("action") == "posted" for a in post_actions)


def test_fr2_open_campaign_is_never_joined(env):
    _seed_campaign(
        env,
        "cr-bad-open",
        status="open",
        score=9.0,
        brief_text=f"{CLEAN_BRIEF} Mandatory 50% US Audience. DO NOT post to accounts with low engagement.",
    )
    c = db.get_campaign(env.conn, "cr-bad-open")
    assert loop.campaign_block(env.conn, c, NOW) == "unfair rules: low_engagement_ban, audience_demand"
    res = loop.join_stage(env.conn, env.cfg, "cr-bad-open")
    assert res.get("status") != "joined"
    assert res.get("reason") == "unfair rules: low_engagement_ban, audience_demand"
    assert db.get_campaign(env.conn, "cr-bad-open").status == "open"


def test_fr2_rule_only_on_linked_rule_page_blocks_campaign(env):
    _seed_campaign(
        env,
        "cr-link-only",
        status="joined",
        score=8.0,
        brief_text=f"{CLEAN_BRIEF} Full rules: {RULE_URL}",
    )
    c = db.get_campaign(env.conn, "cr-link-only")
    page_body = "Keep at least a 1% engagement rate. T1 audience required."
    rulelinks.refresh(env.conn, c, NOW, get=lambda url: _html_page(page_body))
    assert rulelinks.unread(env.conn, c) == []
    blk = loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-link-only"), NOW)
    assert blk == "unfair rules: engagement_minimum, audience_demand"
    assert [x.id for _, _, x in loop.work_order(env.conn, env.cfg, now=NOW)] == []
    assert loop.pick_heavy_job(env.conn, env.cfg, now=NOW) is None


def test_fr2_rule_only_on_member_page_blocks_joined_campaign(env):
    _seed_campaign(
        env,
        "cr-mem-only",
        status="joined",
        score=8.0,
        brief_text=CLEAN_BRIEF,
        member_text=MEMBER_CLEAN + " MUST get 30% US audience or more to qualify.",
    )
    c = db.get_campaign(env.conn, "cr-mem-only")
    assert loop.campaign_block(env.conn, c, NOW) == "unfair rules: audience_demand"
    assert loop.pick_heavy_job(env.conn, env.cfg, now=NOW) is None


# ---------------------------------------------------------------------------
# FR3: Live posts are still handed in, tracked, paid out, and appealable
# ---------------------------------------------------------------------------

def test_fr3_live_post_of_unfair_campaign_is_still_submitted_tracked_paid_and_appealable(env, monkeypatch):
    _seed_campaign(
        env,
        "cr-fr3",
        status="joined",
        brief_text=f"{CLEAN_BRIEF} ALL CLIPS MUST REACH MINIMUM 0.75% Engagement to be Approved.",
    )
    post_url = "https://www.instagram.com/reel/FR3LIVE001/"
    post_id = _seed_published_post(env, "cr-fr3", "clip-fr3-1", post_url=post_url,
                                   posted_at=NOW - timedelta(minutes=4))

    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-fr3"), NOW) == "unfair rules: engagement_minimum"

    # 1. Submission via loop.submit_stage still runs
    submitted_calls: list[int] = []
    from autoclip import submit as submit_pkg

    def fake_submit(conn, cfg, pid, cid):
        submitted_calls.append(int(pid))
        return db.insert_submission(
            conn,
            post_id=int(pid),
            campaign_id=cid,
            status="submitted",
            marketplace_ref="cr:11111111-2222-3333-4444-555555555555",
            submitted_at=NOW_ISO,
            submission_id=f"sub-{pid}",
        )

    monkeypatch.setattr(submit_pkg, "submit", fake_submit)
    monkeypatch.setattr(loop, "_post_publicly_visible", lambda *a, **k: (True, ""), raising=False)
    monkeypatch.setattr(track, "fetch_public_metrics", lambda platform, url: {"views": 14300, "likes": 45, "comments": 3})

    actions = loop.submit_stage(env.conn, env.cfg, now=NOW)
    assert submitted_calls == [post_id], f"FR3 violation: live post was not submitted: {actions}"
    sub_row = env.conn.execute("SELECT status FROM submissions WHERE post_id=?", (post_id,)).fetchone()
    assert sub_row is not None and sub_row["status"] == "submitted"

    # 2. Tracking still records metrics for the live post
    track.run(env.conn, env.cfg, fetcher=lambda plat, url: {"views": 14300, "likes": 45, "comments": 3}, sleep=False)
    views_map = track.latest_views(env.conn)
    assert views_map[post_id][0] == 14300

    # 3. Payout reading still records payout and nothing is deleted or withdrawn
    assert track.record_payout(env.conn, f"sub-{post_id}", 28.60, status="paid") is True
    paid_row = env.conn.execute("SELECT status, paid_usd FROM submissions WHERE id=?", (f"sub-{post_id}",)).fetchone()
    assert paid_row["status"] == "paid" and paid_row["paid_usd"] == pytest.approx(28.60)
    post_row = env.conn.execute("SELECT status, post_url FROM posts WHERE id=?", (post_id,)).fetchone()
    assert post_row["status"] == "published" and post_row["post_url"] == post_url

    # 4. Appeals on a rejected submission of the same blocked campaign still work via appbridge
    post_id_2 = _seed_published_post(env, "cr-fr3", "clip-fr3-2",
                                     post_url="https://www.instagram.com/reel/FR3LIVE002/",
                                     posted_at=NOW - timedelta(hours=3))
    env.conn.execute(
        "INSERT INTO submissions(id, post_id, campaign_id, status, cr_views, paid_usd, rejection_note, submitted_at) "
        "VALUES ('sub-rej', ?, 'cr-fr3', 'rejected', 14300, 0.0, 'engagement below minimum', ?)",
        (post_id_2, NOW_ISO),
    )
    env.conn.commit()
    appeals_resp = appbridge.verb_appeals_list(env.cfg, now=NOW)
    assert appeals_resp["ok"] is True


# ---------------------------------------------------------------------------
# FR4: User decides (campaign-set work / skip) and other blocks survive
# ---------------------------------------------------------------------------

def test_fr4_user_work_lifts_only_that_campaign_and_skip_reblocks(env):
    _seed_campaign(env, "cr-u1", status="open", score=8.0,
                   brief_text=f"{CLEAN_BRIEF} Keep at least a 1% engagement rate.")
    _seed_campaign(env, "cr-u2", status="open", score=7.0,
                   brief_text=f"{CLEAN_BRIEF} T1 audience required.")
    _seed_campaign(env, "cr-clean", status="open", score=6.0, brief_text=CLEAN_BRIEF)

    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-u1"), NOW) == "unfair rules: engagement_minimum"
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-u2"), NOW) == "unfair rules: audience_demand"

    # Pressing work on cr-u1 stores rules_ok:cr-u1 and lifts FR2 for cr-u1 ONLY
    r_work = appbridge.dispatch(env.cfg, ["campaign-set", "--id", "cr-u1", "--action", "work"])
    assert r_work["ok"] is True
    assert db.kv_get(env.conn, "rules_ok:cr-u1") is not None
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-u1"), NOW) is None
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-u2"), NOW) == "unfair rules: audience_demand"
    order_ids = [c.id for _, _, c in loop.work_order(env.conn, env.cfg, now=NOW)]
    assert "cr-u1" in order_ids and "cr-u2" not in order_ids

    # Pressing work on a clean campaign (trap empty) must NOT store rules_ok
    r_clean = appbridge.dispatch(env.cfg, ["campaign-set", "--id", "cr-clean", "--action", "work"])
    assert r_clean["ok"] is True
    assert db.kv_get(env.conn, "rules_ok:cr-clean") is None

    # Pressing skip on cr-u1 removes rules_ok:cr-u1 and blocks it again
    r_skip = appbridge.dispatch(env.cfg, ["campaign-set", "--id", "cr-u1", "--action", "skip"])
    assert r_skip["ok"] is True
    assert db.kv_get(env.conn, "rules_ok:cr-u1") is None
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-u1"), NOW) is not None


def test_fr4_other_blocks_survive_user_work_choice(env):
    # 1. Requirements block (required sound in brief)
    _seed_campaign(
        env, "cr-req", status="open",
        brief_text=f"{CLEAN_BRIEF} T1 audience required. Official sound at 100% volume.",
    )
    appbridge.dispatch(env.cfg, ["campaign-set", "--id", "cr-req", "--action", "work"])
    blk_req = loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-req"), NOW)
    assert blk_req is not None and blk_req.startswith("requirements:"), blk_req

    # 2. Never-worked topic (politics)
    _seed_campaign(
        env, "cr-topic", status="open", title="Election Campaign Clips",
        brief_text=f"{CLEAN_BRIEF} T1 audience required.",
    )
    appbridge.dispatch(env.cfg, ["campaign-set", "--id", "cr-topic", "--action", "work"])
    blk_topic = loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-topic"), NOW)
    assert blk_topic is not None and "not allowed" in blk_topic, blk_topic

    # 3. Legal liability terms
    _seed_campaign(
        env, "cr-legal", status="open",
        brief_text=f"{CLEAN_BRIEF} T1 audience required. Clippers will be held liable and agree to indemnify the brand.",
    )
    appbridge.dispatch(env.cfg, ["campaign-set", "--id", "cr-legal", "--action", "work"])
    blk_legal = loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-legal"), NOW)
    assert blk_legal is not None, "legal terms block must survive rules_ok"

    # 4. Live required-sound flag in kv
    _seed_campaign(
        env, "cr-soundflag", status="open",
        brief_text=f"{CLEAN_BRIEF} T1 audience required.",
    )
    db.kv_set(env.conn, "requires_sound:cr-soundflag", iso(NOW - timedelta(hours=2)))
    appbridge.dispatch(env.cfg, ["campaign-set", "--id", "cr-soundflag", "--action", "work"])
    blk_sound = loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-soundflag"), NOW)
    assert blk_sound == "required sound"

    # 5. Unread linked rule page
    _seed_campaign(
        env, "cr-unread-link", status="open",
        brief_text=f"{CLEAN_BRIEF} T1 audience required. Rules: {RULE_URL}",
    )
    appbridge.dispatch(env.cfg, ["campaign-set", "--id", "cr-unread-link", "--action", "work"])
    blk_link = loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-unread-link"), NOW)
    assert blk_link == f"rules link not read: {RULE_URL}"

    # 6. Unread member page on a joined Content Rewards campaign
    _seed_campaign(
        env, "cr-unread-mem", status="joined",
        brief_text=f"{CLEAN_BRIEF} T1 audience required.",
        member_text=None,
    )
    appbridge.dispatch(env.cfg, ["campaign-set", "--id", "cr-unread-mem", "--action", "work"])
    blk_mem = loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-unread-mem"), NOW)
    assert blk_mem == "member rules not read"


# ---------------------------------------------------------------------------
# FR5: Marketplace off and on, rules_ok cannot lift it, FR3 stays in force
# ---------------------------------------------------------------------------

def test_fr5_marketplace_off_blocks_only_that_marketplace_and_rules_ok_does_not_lift(env, monkeypatch):
    _seed_campaign(env, "cr-m1", source="contentrewards", status="joined", score=9.0, brief_text=CLEAN_BRIEF,
                   source_footage_urls=["https://drive.google.com/file/d/m1"])
    _seed_campaign(env, "clipster-m2", source="clipster", status="open", score=5.0, brief_text=CLEAN_BRIEF)
    _make_clip(env, "cr-m1", "clip-m1", platform="instagram")
    post_id = _seed_published_post(env, "cr-m1", "clip-m1-live",
                                   post_url="https://www.instagram.com/reel/FR5LIVE001/",
                                   posted_at=NOW - timedelta(minutes=3))

    # Switch contentrewards OFF
    resp = appbridge.dispatch(env.cfg, ["marketplaces-set", "--name", "contentrewards", "--new-clips", "false"])
    assert resp["ok"] is True
    assert db.kv_get(env.conn, "new_clips:contentrewards") == "0"

    c_cr = db.get_campaign(env.conn, "cr-m1")
    c_cl = db.get_campaign(env.conn, "clipster-m2")
    assert loop.campaign_block(env.conn, c_cr, NOW) == "marketplace off: contentrewards"
    assert loop._permanently_refused("marketplace off: contentrewards") is True
    assert loop.campaign_block(env.conn, c_cl, NOW) is None

    # rules_ok does NOT lift marketplace off
    db.kv_set(env.conn, "rules_ok:cr-m1", "1")
    assert loop.campaign_block(env.conn, c_cr, NOW) == "marketplace off: contentrewards"

    # Excluded from work_order, pending_joined, ready buffer, scan_clips; clipster unaffected
    order_ids = [c.id for _, _, c in loop.work_order(env.conn, env.cfg, now=NOW)]
    assert "cr-m1" not in order_ids and "clipster-m2" in order_ids
    assert "cr-m1" not in loop.pending_joined(env.conn, NOW)
    assert loop._ready_clip_count(env.conn, NOW) == 0
    offered, _ = loop.scan_clips(env.conn, env.cfg.accounts[0], NOW, mark=False)
    assert offered == []

    # FR3 still in force for live post on the switched-off marketplace: submit + track still run
    from autoclip import submit as submit_pkg
    sub_ids: list[int] = []

    def fake_submit(conn, cfg, pid, cid):
        sub_ids.append(int(pid))
        return db.insert_submission(
            conn,
            post_id=int(pid),
            campaign_id=cid,
            status="submitted",
            marketplace_ref="cr:22222222-3333-4444-5555-666666666666",
            submitted_at=NOW_ISO,
            submission_id=f"sub-{pid}",
        )

    monkeypatch.setattr(submit_pkg, "submit", fake_submit)
    monkeypatch.setattr(loop, "_post_publicly_visible", lambda *a, **k: (True, ""), raising=False)
    loop.submit_stage(env.conn, env.cfg, now=NOW)
    assert sub_ids == [post_id]

    track.run(env.conn, env.cfg, fetcher=lambda p, u: {"views": 5000, "likes": 120, "comments": 4}, sleep=False)
    assert track.latest_views(env.conn)[post_id][0] == 5000

    # Switch contentrewards back ON: block clears
    resp_on = appbridge.dispatch(env.cfg, ["marketplaces-set", "--name", "contentrewards", "--new-clips", "true"])
    assert resp_on["ok"] is True
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-m1"), NOW) is None


# ---------------------------------------------------------------------------
# FR6: App verbs (marketplaces-get, marketplaces-set, bot-start)
# ---------------------------------------------------------------------------

def test_fr6_marketplaces_get_new_install_is_readonly_and_ordered(tmp_path: Path):
    home = tmp_path / "brand_new_home"
    cfg = Config(home=home, data_dir=tmp_path / "data")
    assert not home.exists()

    out = appbridge.dispatch(cfg, ["marketplaces-get"])
    assert out["ok"] is True
    assert [(m["name"], m["new_clips"]) for m in out["marketplaces"]] == [
        ("clipster", True),
        ("vyro", True),
        ("clipping", True),
        ("tryshoot", True),
        ("contentrewards", False),
    ]
    # Strictly read-only: did NOT create home or state.db
    assert not home.exists()


def test_fr6_marketplaces_set_single_change_idempotent_and_unknown_error(env):
    bad = appbridge.dispatch(env.cfg, ["marketplaces-set", "--name", "unknownmarket", "--new-clips", "false"])
    assert bad["ok"] is False
    assert bad["code"] == "no_such_marketplace"

    r1 = appbridge.dispatch(env.cfg, ["marketplaces-set", "--name", "vyro", "--new-clips", "false"])
    r2 = appbridge.dispatch(env.cfg, ["marketplaces-set", "--name", "vyro", "--new-clips", "false"])
    assert r1["ok"] is True and r2["ok"] is True
    got = appbridge.dispatch(env.cfg, ["marketplaces-get"])
    assert [(m["name"], m["new_clips"]) for m in got["marketplaces"]] == [
        ("clipster", True),
        ("vyro", False),
        ("clipping", True),
        ("tryshoot", True),
        ("contentrewards", False),
    ]

    r3 = appbridge.dispatch(env.cfg, ["marketplaces-set", "--name", "contentrewards", "--new-clips", "true"])
    assert r3["ok"] is True
    got2 = appbridge.dispatch(env.cfg, ["marketplaces-get"])
    assert [(m["name"], m["new_clips"]) for m in got2["marketplaces"]] == [
        ("clipster", True),
        ("vyro", False),
        ("clipping", True),
        ("tryshoot", True),
        ("contentrewards", True),
    ]


def test_fr6_bot_start_stores_contentrewards_off_before_starting_on_new_install(env):
    kv_seen_inside_spawner: dict[str, str | None] = {}

    def fake_spawner(cmd, spawn_env=None, **kwargs):
        check_conn = db.connect(env.cfg)
        try:
            kv_seen_inside_spawner["contentrewards"] = db.kv_get(check_conn, "new_clips:contentrewards")
            kv_seen_inside_spawner["clipster"] = db.kv_get(check_conn, "new_clips:clipster")
            kv_seen_inside_spawner["vyro"] = db.kv_get(check_conn, "new_clips:vyro")
        finally:
            check_conn.close()
        return SimpleNamespace(pid=424242)

    assert db.kv_get(env.conn, "new_clips:contentrewards") is None
    res = appbridge.verb_bot_start(env.cfg, procs=lambda: [], spawner=fake_spawner)
    assert res["ok"] is True
    assert kv_seen_inside_spawner["contentrewards"] == "0"
    assert fairrules.marketplace_on(env.conn, "contentrewards") is False
    assert fairrules.marketplace_on(env.conn, "clipster") is True
    assert fairrules.marketplace_on(env.conn, "vyro") is True


def test_fr6_install_with_posts_keeps_every_marketplace_on_through_get_and_bot_start(env):
    _seed_campaign(env, "cr-old", source="contentrewards", status="joined")
    _seed_published_post(env, "cr-old", "clip-old-1", post_url="https://www.instagram.com/reel/OLDPOST1/")

    got = appbridge.dispatch(env.cfg, ["marketplaces-get"])
    assert got["ok"] is True
    assert [(m["name"], m["new_clips"]) for m in got["marketplaces"]] == [
        ("clipster", True),
        ("vyro", True),
        ("clipping", True),
        ("tryshoot", True),
        ("contentrewards", True),
    ]

    kv_at_spawn: list[str | None] = []

    def fake_spawner(cmd, spawn_env=None, **kwargs):
        c2 = db.connect(env.cfg)
        try:
            kv_at_spawn.append(db.kv_get(c2, "new_clips:contentrewards"))
        finally:
            c2.close()
        return SimpleNamespace(pid=424243)

    res = appbridge.verb_bot_start(env.cfg, procs=lambda: [], spawner=fake_spawner)
    assert res["ok"] is True
    assert kv_at_spawn == [None]
    assert fairrules.marketplace_on(env.conn, "contentrewards") is True


# ---------------------------------------------------------------------------
# Plain words shown by the app
# ---------------------------------------------------------------------------

def test_plain_words_in_fairrules_describe_and_appdata_status(env):
    for code in fairrules.CODES:
        sentence = fairrules.describe([code])
        assert sentence and code not in sentence
        assert "\u2014" not in sentence

    _seed_campaign(
        env, "cr-plain-unfair", source="contentrewards", status="joined",
        brief_text=f"{CLEAN_BRIEF} ALL CLIPS MUST REACH MINIMUM 0.75% Engagement to be Approved.",
    )
    clip1 = _make_clip(env, "cr-plain-unfair", "clip-plain-1", platform="instagram")

    _seed_campaign(env, "clipster-plain-off", source="clipster", status="open", brief_text=CLEAN_BRIEF)
    clip2 = _make_clip(env, "clipster-plain-off", "clip-plain-2", platform="instagram")
    fairrules.set_marketplace(env.conn, "clipster", False)
    env.conn.commit()

    st = _status_dict(env, NOW)
    by_id = {str(row["clip_id"]): row for row in st["stored_clips"]}
    k1, k2 = str(clip1), str(clip2)
    assert by_id[k1]["state"] == "blocked"
    assert by_id[k1]["why_code"] == "campaign_blocked"
    why1 = by_id[k1]["why"]
    assert why1 and "engagement_minimum" not in why1
    assert "like" in why1.lower() or "engagement" in why1.lower() or "refuse" in why1.lower()

    assert by_id[k2]["state"] == "blocked"
    assert by_id[k2]["why_code"] == "campaign_blocked"
    why2 = by_id[k2]["why"]
    assert why2 and ("clipster" in why2.lower() or "marketplace" in why2.lower())
    assert "off" in why2.lower() or "new clips" in why2.lower() or "switched" in why2.lower()
    assert st["clips"]["ready"] == 0
    assert st["clips"]["unpostable"] == 2


# ---------------------------------------------------------------------------
# FR7: Vyro list (at most one public request) and Vyro submit (exact handle only)
# ---------------------------------------------------------------------------

def test_fr7_vyro_scout_makes_at_most_one_request_to_public_list_page(tmp_path: Path):
    cfg = Config(home=tmp_path / "h", data_dir=tmp_path / "d")
    cfg.ensure_dirs()
    conn = db.connect(cfg)
    fixture_html = (FIX_DIR / "vyro_campaigns.html").read_text(encoding="utf-8")

    class RecordingClient:
        tripped = None

        def __init__(self, body: str | None = None, fail: bool = False):
            self.body = body
            self.fail = fail
            self.calls: list[tuple[str, str]] = []

        def get_text(self, url: str, **_kw: Any) -> str:
            self.calls.append(("GET", url))
            if self.fail:
                raise RuntimeError("simulated network error")
            return self.body or ""

        def get(self, url: str, **_kw: Any):
            self.calls.append(("GET", url))
            if self.fail:
                raise RuntimeError("simulated network error")
            return SimpleNamespace(status_code=200, text=self.body or "")

        def get_json(self, url: str, **_kw: Any):
            self.calls.append(("JSON", url))
            raise AssertionError(f"FR7 violation: Vyro must not request JSON endpoint {url}")

    try:
        c_ok = RecordingClient(body=fixture_html)
        ctx_ok = ScoutContext(cfg=cfg, conn=conn, now=NOW, client=c_ok, priors=scoring.Priors())
        camps = scout_vyro.VyroAdapter().fetch(ctx_ok)
        assert len(c_ok.calls) == 1
        assert c_ok.calls[0] == ("GET", "https://vyro.com/campaigns")
        assert len(camps) >= 1 and all(c.source == "vyro" for c in camps)

        c_fail = RecordingClient(fail=True)
        ctx_fail = ScoutContext(cfg=cfg, conn=conn, now=NOW, client=c_fail, priors=scoring.Priors())
        assert scout_vyro.VyroAdapter().fetch(ctx_fail) == []
        assert len(c_fail.calls) <= 1
    finally:
        conn.close()


def _set_vyro_automatic(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from autoclip import approvals

    monkeypatch.setattr(approvals, "desktop_mark", lambda: True)
    res = appbridge.dispatch(cfg, ["review-mode-set", "--name", "vyro", "--mode", "automatic"])
    assert res["ok"] is True


def test_fr7_vyro_submit_default_mode_answers_needs_owner_with_zero_requests(env):
    vyro_id = "507f1f77bcf86cd799439099"
    camp = _seed_campaign(
        env,
        "vyro-default-ask",
        source="vyro",
        url="https://vyro.com/campaigns/default-ask",
        status="joined",
        score_factors={"vyro_id": vyro_id, "slug": "default-ask"},
    )
    post_id = _seed_published_post(
        env,
        camp.id,
        "clip-vyro-default",
        post_url="https://www.instagram.com/reel/VYRODEF1/",
        posted_at=NOW - timedelta(minutes=2),
    )
    post_row = env.conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()

    class ZeroRequestClient:
        def __init__(self):
            self.calls: list[tuple[str, str]] = []

        def get(self, url: str, **_kw: Any):
            self.calls.append(("GET", url))
            raise AssertionError(f"Default Vyro mode must make zero requests, saw GET {url}")

        def post(self, url: str, **_kw: Any):
            self.calls.append(("POST", url))
            raise AssertionError(f"Default Vyro mode must make zero requests, saw POST {url}")

    client = ZeroRequestClient()
    res_url = submit_vyro_mod.submit_vyro_url(
        env.conn,
        env.cfg,
        post_url="https://www.instagram.com/reel/VYRODEF1/",
        campaign=camp,
        client=client,
        handle="my_real_ig",
    )
    assert res_url.status == "needs_owner"
    assert client.calls == []

    res_row = submit_vyro_mod.submit_vyro(
        env.conn,
        env.cfg,
        post=post_row,
        campaign=camp,
        client=client,
        sleep_fn=lambda _s: None,
    )
    assert res_row.status == "needs_owner"
    assert client.calls == []


def test_fr7_vyro_submit_refuses_wrong_handle_and_uses_only_matching_linked_account(env, monkeypatch):
    from test_vyro_signed import ScriptedVyroPage

    _set_vyro_automatic(env.cfg, monkeypatch)
    vyro_id = "507f1f77bcf86cd799439011"
    camp = _seed_campaign(
        env,
        "vyro-test-slug",
        source="vyro",
        url="https://vyro.com/campaigns/test-slug",
        status="joined",
        score_factors={"vyro_id": vyro_id, "slug": "test-slug"},
    )

    class FakeResp:
        def __init__(self, status_code: int, data: Any):
            self.status_code = status_code
            self._data = data
            self.text = json.dumps(data)

        def json(self) -> Any:
            return self._data

    class FakeVyroClient:
        def __init__(self, oauth_accounts: list[dict[str, Any]]):
            self.oauth_accounts = oauth_accounts
            self.post_urls: list[str] = []

        def post(self, url: str, json: Any = None, **_kw: Any):
            self.post_urls.append(url)
            if url.endswith("/auth/refresh"):
                return FakeResp(200, {"accessToken": "jwt-token"})
            raise AssertionError(f"Unexpected Vyro POST: {url}")

        def get(self, url: str, **_kw: Any):
            if "/catalog/campaigns/slug/" in url:
                return FakeResp(200, {"_id": vyro_id, "isLocked": False, "remainingBudget": 40000.0})
            if url.endswith("/social-accounts/me"):
                return FakeResp(200, {"socialAccounts": self.oauth_accounts})
            if url.endswith("/enrollments"):
                return FakeResp(200, {"enrollments": [{"campaignId": vyro_id}]})
            if "/clips/throttle-status/" in url:
                return FakeResp(200, {"throttled": False, "canSubmit": True, "remaining": 3})
            return FakeResp(404, {})

    # Case 1: Only a DIFFERENT handle is linked on instagram -> MUST NOT use it, must return needs_oauth_link
    wrong_client = FakeVyroClient([
        {
            "_id": "oauth-wrong-999",
            "platform": "instagram",
            "username": "someone_else",
            "connectionType": "oauth",
            "status": {"id": "active"},
        }
    ])
    wrong_page = ScriptedVyroPage()
    sub_wrong = submit_vyro_mod.submit_vyro_url(
        env.conn,
        env.cfg,
        post_url="https://www.instagram.com/reel/FR7WRONG1/",
        campaign=camp,
        platform="instagram",
        handle="@my_real_handle",
        client=wrong_client,
        page_driver=wrong_page,
        sleep_fn=lambda _s: None,
    )
    assert sub_wrong.status == "needs_oauth_link"
    assert wrong_page.calls == []
    assert all(url.endswith("/auth/refresh") for url in wrong_client.post_urls)

    # Case 2: Both a wrong handle AND the exact poster handle are linked -> uses ONLY the matching handle's id
    right_client = FakeVyroClient([
        {
            "_id": "oauth-wrong-999",
            "platform": "instagram",
            "username": "someone_else",
            "connectionType": "oauth",
            "status": {"id": "active"},
        },
        {
            "_id": "oauth-exact-777",
            "platform": "instagram",
            "username": "my_real_handle",
            "connectionType": "oauth",
            "status": {"id": "active"},
        },
    ])
    right_page = ScriptedVyroPage()
    right_url = "https://www.instagram.com/reel/FR7RIGHT1/"
    sub_right = submit_vyro_mod.submit_vyro_url(
        env.conn,
        env.cfg,
        post_url=right_url,
        campaign=camp,
        platform="instagram",
        handle="@my_real_handle",
        client=right_client,
        page_driver=right_page,
        sleep_fn=lambda _s: None,
    )
    assert sub_right.status == "submitted"
    assert right_page.steps == ["prepare", "confirm"]
    assert right_page.calls[0][1] == {
        "slug": "test-slug",
        "vyro_id": vyro_id,
        "post_url": right_url,
        "platform": "instagram",
        "handle": "my_real_handle",
        "social_account_id": "oauth-exact-777",
    }
    assert all(url.endswith("/auth/refresh") for url in right_client.post_urls)

    # Case 3: submit_vyro with a posts row whose account has an explicit handle not matching any linked Vyro account
    env.cfg.accounts[0].handle = "@actual_poster"
    post_id = _seed_published_post(
        env, "vyro-test-slug", "vyro-post-row",
        account_id="ig1", platform="instagram",
        post_url="https://www.instagram.com/reel/FR7ROW001/",
        posted_at=NOW - timedelta(minutes=2),
    )
    post_row = dict(env.conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone())
    row_wrong_client = FakeVyroClient([
        {
            "_id": "oauth-wrong-999",
            "platform": "instagram",
            "username": "someone_else",
            "connectionType": "oauth",
            "status": {"id": "active"},
        }
    ])
    row_wrong_page = ScriptedVyroPage()
    sub_row_wrong = submit_vyro_mod.submit_vyro(
        env.conn, env.cfg, post=post_row, campaign=camp, client=row_wrong_client,
        page_driver=row_wrong_page, sleep_fn=lambda _s: None,
    )
    assert sub_row_wrong.status == "needs_oauth_link"
    assert row_wrong_page.calls == []
    assert all(url.endswith("/auth/refresh") for url in row_wrong_client.post_urls)

    # Case 4: Matching handle with status "unlinked" must be refused before any page call
    unlinked_client = FakeVyroClient([
        {
            "_id": "oauth-unlinked-555",
            "platform": "instagram",
            "username": "my_real_handle",
            "connectionType": "oauth",
            "status": {"id": "unlinked"},
        },
        {
            "_id": "oauth-other-active",
            "platform": "instagram",
            "username": "someone_else",
            "connectionType": "oauth",
            "status": {"id": "active"},
        },
    ])
    unlinked_page = ScriptedVyroPage()
    sub_unlinked = submit_vyro_mod.submit_vyro_url(
        env.conn,
        env.cfg,
        post_url="https://www.instagram.com/reel/FR7UNLINKED1/",
        campaign=camp,
        platform="instagram",
        handle="@my_real_handle",
        client=unlinked_client,
        page_driver=unlinked_page,
        sleep_fn=lambda _s: None,
    )
    assert sub_unlinked.status == "needs_oauth_link"
    assert unlinked_page.calls == []
    assert all(url.endswith("/auth/refresh") for url in unlinked_client.post_urls)

    # Case 5: If the page itself says the matched account is not selectable, stop before confirm_clip
    page_refuse = ScriptedVyroPage(
        prepare=submit_vyro_mod.VyroPageResult("needs_oauth_link", message="Account not selectable on page")
    )
    sub_page_refuse = submit_vyro_mod.submit_vyro_url(
        env.conn,
        env.cfg,
        post_url="https://www.instagram.com/reel/FR7PAGEREF1/",
        campaign=camp,
        post_id=post_id,
        platform="instagram",
        handle="@my_real_handle",
        client=right_client,
        page_driver=page_refuse,
        sleep_fn=lambda _s: None,
    )
    assert sub_page_refuse.status == "needs_oauth_link"
    assert page_refuse.steps == ["prepare"]
    assert env.conn.execute("SELECT status FROM submissions WHERE post_id=?", (post_id,)).fetchall() == []


def test_fr7_vyro_submit_refuses_when_poster_handle_is_missing(env, monkeypatch):
    from test_vyro_signed import ScriptedVyroPage

    _set_vyro_automatic(env.cfg, monkeypatch)
    """FR7: A post is handed in on Vyro only under the linked account whose handle equals the poster's;
    when the poster has no handle, it must not pick an arbitrary linked account."""
    vyro_id = "507f1f77bcf86cd799439012"
    camp = _seed_campaign(
        env,
        "vyro-nohandle-slug",
        source="vyro",
        url="https://vyro.com/campaigns/nohandle-slug",
        status="joined",
        score_factors={"vyro_id": vyro_id, "slug": "nohandle-slug"},
    )
    env.cfg.accounts[0].handle = ""
    post_id = _seed_published_post(
        env, "vyro-nohandle-slug", "vyro-nohandle-row",
        account_id="ig1", platform="instagram",
        post_url="https://www.instagram.com/reel/FR7NOH001/",
        posted_at=NOW - timedelta(minutes=2),
    )
    post_row = dict(env.conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone())

    class FakeResp:
        def __init__(self, status_code: int, data: Any):
            self.status_code = status_code
            self._data = data
            self.text = json.dumps(data)

        def json(self) -> Any:
            return self._data

    class FakeVyroClient:
        def __init__(self):
            self.post_urls: list[str] = []

        def post(self, url: str, json: Any = None, **_kw: Any):
            self.post_urls.append(url)
            if url.endswith("/auth/refresh"):
                return FakeResp(200, {"accessToken": "jwt-token"})
            raise AssertionError(f"Unexpected Vyro POST: {url}")

        def get(self, url: str, **_kw: Any):
            if "/catalog/campaigns/slug/" in url:
                return FakeResp(200, {"_id": vyro_id, "isLocked": False, "remainingBudget": 40000.0})
            if url.endswith("/social-accounts/me"):
                return FakeResp(200, {"socialAccounts": [{
                    "_id": "oauth-other-888",
                    "platform": "instagram",
                    "username": "someone_else",
                    "connectionType": "oauth",
                    "status": {"id": "active"},
                }]})
            if url.endswith("/enrollments"):
                return FakeResp(200, {"enrollments": [{"campaignId": vyro_id}]})
            if "/clips/throttle-status/" in url:
                return FakeResp(200, {"throttled": False, "canSubmit": True, "remaining": 3})
            return FakeResp(404, {})

    client = FakeVyroClient()
    row_page = ScriptedVyroPage()
    sub = submit_vyro_mod.submit_vyro(
        env.conn, env.cfg, post=post_row, campaign=camp, client=client,
        page_driver=row_page, sleep_fn=lambda _s: None,
    )
    assert sub.status == "needs_oauth_link"
    assert row_page.calls == []
    assert all(url.endswith("/auth/refresh") for url in client.post_urls)
    assert env.conn.execute("SELECT status FROM submissions WHERE post_id=?", (post_id,)).fetchall() == []

    for missing_handle in ("", None):
        url_page = ScriptedVyroPage()
        sub_url = submit_vyro_mod.submit_vyro_url(
            env.conn,
            env.cfg,
            post_url="https://www.instagram.com/reel/FR7NOHURL1/",
            campaign=camp,
            post_id=post_id,
            platform="instagram",
            handle=missing_handle,
            client=client,
            page_driver=url_page,
            sleep_fn=lambda _s: None,
        )
        assert sub_url.status == "needs_oauth_link"
        assert url_page.calls == []
        assert all(url.endswith("/auth/refresh") for url in client.post_urls)
        assert env.conn.execute("SELECT status FROM submissions WHERE post_id=?", (post_id,)).fetchall() == []



# ---------------------------------------------------------------------------
# FR8: Cash-out date (Config.deadline, scoring gate/factors, digest)
# ---------------------------------------------------------------------------

def test_fr8_default_deadline_unset_and_settings_deadline_loads(tmp_path: Path):
    home = tmp_path / "h1"
    home.mkdir()
    (home / "accounts.yaml").write_text("accounts: []\nsettings: {}\n", encoding="utf-8")
    cfg_default = config.load(home)
    assert cfg_default.deadline is None

    home2 = tmp_path / "h2"
    home2.mkdir()
    (home2 / "accounts.yaml").write_text("accounts: []\nsettings:\n  deadline: '2027-02-15'\n", encoding="utf-8")
    cfg_set = config.load(home2)
    assert cfg_set.deadline == date(2027, 2, 15)


def test_fr8_scoring_deadline_unset_passed_active_and_pool_unchanged(tmp_path: Path):
    c = make_campaign(
        id="cr-fr8",
        source="contentrewards",
        ends_at=FAR,
        payout_delay_days=13,
        cpm_by_platform={"instagram": 2.0},
    )

    cfg_none = Config(home=tmp_path / "n", data_dir=tmp_path / "nd")
    s_none = scoring.score(c, cfg_none, now=NOW)
    assert not any(g.startswith("cannot_cash_out_by_deadline:slack_") for g in s_none.score_factors["gate_reasons"])
    assert s_none.score_factors["days_to_deadline"] is None
    assert s_none.score_factors["cash_out_slack_days"] is None
    assert s_none.score_factors["Pc"] == 1.0

    cfg_past = Config(home=tmp_path / "p", data_dir=tmp_path / "pd", deadline=date(2026, 12, 27))
    s_past = scoring.score(c, cfg_past, now=datetime(2026, 12, 28, 0, 0, 1, tzinfo=timezone.utc))
    assert not any(g.startswith("cannot_cash_out_by_deadline:slack_") for g in s_past.score_factors["gate_reasons"])
    assert s_past.score_factors["days_to_deadline"] is None
    assert s_past.score_factors["cash_out_slack_days"] is None
    assert s_past.score_factors["Pc"] == 1.0

    cfg_today = Config(home=tmp_path / "t", data_dir=tmp_path / "td", deadline=date(2026, 12, 28))
    s_today = scoring.score(c, cfg_today, now=datetime(2026, 12, 28, 23, 59, 0, tzinfo=timezone.utc))
    assert any(g.startswith("cannot_cash_out_by_deadline:slack_") for g in s_today.score_factors["gate_reasons"])
    assert s_today.score_factors["days_to_deadline"] is not None
    assert s_today.score_factors["cash_out_slack_days"] is not None

    c_pool = make_campaign(
        id="cr-pool",
        source="contentrewards",
        ends_at=FAR,
        cpm_by_platform={"instagram": 2.0},
        score_factors={"inputs": {"payout_type": "pool"}},
    )
    s_pool = scoring.score(c_pool, cfg_none, now=NOW)
    assert s_pool.score == 0.0
    assert any("pool" in g for g in s_pool.score_factors["gate_reasons"])


def test_fr8_digest_shows_target_and_pace_only_when_deadline_set(env):
    assert env.cfg.deadline is None
    txt_no_deadline = digest.build(env.conn, env.cfg)
    assert "pace" not in txt_no_deadline.lower()
    assert "target" not in txt_no_deadline.lower()

    env.cfg.deadline = date(2027, 3, 15)
    txt_with_deadline = digest.build(env.conn, env.cfg)
    assert "2027-03-15" in txt_with_deadline
    assert "pace" in txt_with_deadline.lower()


# ---------------------------------------------------------------------------
# Real-brief demands in requirements.unmet and edit-forbidding gate (98a56cd)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "line,expected_code",
    [
        ("ADD PROVIDED LOGO FROM THE SAME FOLDER!", "required_logo"),
        ("ADD LOGO BELOW THE CLIP", "required_logo"),
        ("ADD TWITCH WATERMARK", "required_overlay"),
        ("POST FROM A FULLY BRANDED PSP1G PAGE", "dedicated_account"),
        ("Post only from a NEW TikTok account made for this project", "dedicated_account"),
        ("COMMENT SONG NAME + LIKE OWN COMMENT", "pinned_comment"),
        ("No need to use hashtags, but like your own comment.", "pinned_comment"),
        ("Don't have to use hashtags. Like your own comment.", "pinned_comment"),
    ],
)
def test_98a56cd_real_brief_demands_reported_by_requirements_unmet(env, line: str, expected_code: str):
    from autoclip import requirements

    c = _seed_campaign(env, f"cr-req-{expected_code}", status="open", brief_text=f"{CLEAN_BRIEF}\n{line}")
    assert expected_code in requirements.unmet(c), (line, requirements.unmet(c))
    assert expected_code in requirements.blocking(c)
    blk = loop.campaign_block(env.conn, c, NOW)
    assert blk is not None and blk.startswith("requirements:") and expected_code in blk


@pytest.mark.parametrize(
    "line",
    [
        "Logo is optional.",
        "No logo required.",
        "Watermark is optional.",
        "Do not add a watermark.",
        "Optional: add provided logo from the same folder.",
        "Branded page is optional.",
        "No need for a dedicated account.",
        "You do not need a new TikTok account made for this project.",
        "Optional: comment song name + like own comment.",
        "No need to comment the song name or like your own comment.",
    ],
)
def test_98a56cd_optional_or_negated_brief_demands_stay_clean(line: str):
    from autoclip import requirements

    c = make_campaign(brief_text=f"{CLEAN_BRIEF}\n{line}")
    assert requirements.unmet(c) == [], (line, requirements.unmet(c))


def test_98a56cd_reuploads_without_edits_ban_is_allowed_while_post_without_edits_is_refused(tmp_path: Path):
    cfg = Config(home=tmp_path / "h", data_dir=tmp_path / "d")

    for allowed_line in (
        "REUPLOADS WITHOUT EDITS",
        "No REUPLOADS WITHOUT EDITS.",
        "Do not submit reuploads without edits; add captions and cuts.",
    ):
        c_ok = make_campaign(
            id="cr-reupload-ban",
            ends_at=FAR,
            brief_text=f"{CLEAN_BRIEF}\n{allowed_line}",
            cpm_by_platform={"instagram": 2.0},
        )
        s_ok = scoring.score(c_ok, cfg, now=NOW)
        assert not any(g.startswith("brief_forbids_required_edits") for g in s_ok.score_factors["gate_reasons"]), (
            allowed_line,
            s_ok.score_factors["gate_reasons"],
        )
        assert s_ok.score > 0.0

    for refused_line in (
        "post without edits",
        "Please post without edits.",
        "Post clips without edits.",
    ):
        c_bad = make_campaign(
            id="cr-no-edits",
            ends_at=FAR,
            brief_text=f"{CLEAN_BRIEF}\n{refused_line}",
            cpm_by_platform={"instagram": 2.0},
        )
        s_bad = scoring.score(c_bad, cfg, now=NOW)
        assert any(g.startswith("brief_forbids_required_edits") for g in s_bad.score_factors["gate_reasons"]), (
            refused_line,
            s_bad.score_factors["gate_reasons"],
        )
        assert s_bad.score == 0.0


# ---------------------------------------------------------------------------
# FR1: Multiple mentions of the same rule (absent/zero + real, either order)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text,expected_code",
    [
        # engagement_minimum: sentences (absent/zero first, then real first)
        ("No minimum engagement on YouTube. On Instagram the minimum engagement rate is 1%.", "engagement_minimum"),
        ("On Instagram the minimum engagement rate is 1%. No minimum engagement on YouTube.", "engagement_minimum"),
        ("YouTube has 0% minimum engagement rate. Instagram requires 1.5% minimum engagement rate.", "engagement_minimum"),
        ("Instagram requires 1.5% minimum engagement rate. YouTube has 0% minimum engagement rate.", "engagement_minimum"),
        # engagement_minimum: bullets (either order)
        ("- YouTube: 0% minimum engagement rate.\n- Instagram: 1.5% minimum engagement rate required.", "engagement_minimum"),
        ("- Instagram: 1.5% minimum engagement rate required.\n- YouTube: 0% minimum engagement rate.", "engagement_minimum"),
        # low_engagement_ban: sentences (either order)
        ("We do not penalise low engagement on Shorts. On Reels, low engagement clips are not eligible for payout.", "low_engagement_ban"),
        ("On Reels, low engagement clips are not eligible for payout. We do not penalise low engagement on Shorts.", "low_engagement_ban"),
        # low_engagement_ban: bullets (either order)
        ("- Shorts: low engagement is fine.\n- Reels: low engagement clips will be rejected.", "low_engagement_ban"),
        ("- Reels: low engagement clips will be rejected.\n- Shorts: low engagement is fine.", "low_engagement_ban"),
        # audience_demand: sentences (either order)
        ("No US audience requirement on YouTube. On Instagram, 50% US audience required.", "audience_demand"),
        ("On Instagram, 50% US audience required. No US audience requirement on YouTube.", "audience_demand"),
        # audience_demand: bullets (either order)
        ("- YouTube: No Tier 1 requirement.\n- Instagram: Tier 1 majority, Tier 2 accepted.", "audience_demand"),
        ("- Instagram: Tier 1 majority, Tier 2 accepted.\n- YouTube: No Tier 1 requirement.", "audience_demand"),
    ],
)
def test_fr1_absent_or_zero_mention_never_hides_real_mention_in_same_brief(text: str, expected_code: str):
    got = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BRIEF}\n{text}"))
    assert got == [expected_code], (text, got)


@pytest.mark.parametrize(
    "only_absent_text",
    [
        "No minimum engagement on YouTube. YouTube has 0% minimum engagement rate.",
        "- Shorts: low engagement is fine.\n- Reels: we do not penalise low engagement.",
        "No US audience requirement on YouTube. No Tier 1 requirement.",
    ],
)
def test_fr1_multiple_absent_or_zero_mentions_alone_stay_clean(only_absent_text: str):
    got = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BRIEF}\n{only_absent_text}"))
    assert got == [], (only_absent_text, got)


# ---------------------------------------------------------------------------
# FR2: Public tick join/take check when unfair rule stands only in linked doc
# or full rules (non-Vyro marketplaces, with fair linked document control)
# ---------------------------------------------------------------------------

def _stub_tick_noise(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep loop.tick focused on rule-link refresh and taking/joining campaigns (no network or ffmpeg)."""
    from autoclip import scout, track

    monkeypatch.setattr(scout, "run", lambda *a, **k: [])
    monkeypatch.setattr(track, "run", lambda *a, **k: None)
    monkeypatch.setattr(loop, "post_stage", lambda *a, **k: None)
    monkeypatch.setattr(loop, "submit_stage", lambda *a, **k: None)
    monkeypatch.setattr(loop, "_research_wanted", lambda *a, **k: False)
    monkeypatch.setattr(loop, "research_job", lambda *a, **k: "skipped")


@pytest.mark.parametrize(
    "code,unfair_doc_line",
    [
        ("engagement_minimum", "On Instagram the minimum engagement rate is 1%."),
        ("low_engagement_ban", "Low engagement clips are not eligible for payout."),
        ("audience_demand", "50% US audience required."),
    ],
)
def test_fr2_tick_skips_contentrewards_join_when_unfair_rule_only_in_linked_doc_and_joins_fair_control(
    env, monkeypatch, code: str, unfair_doc_line: str
):
    import autoclip.submit.contentrewards as cr

    _stub_tick_noise(monkeypatch)
    fairrules.set_marketplace(env.conn, "contentrewards", True)

    unfair_url = f"https://emiru.tv/rules-unfair-{code}"
    fair_url = f"https://emiru.tv/rules-fair-{code}"

    _seed_campaign(
        env,
        f"cr-unfair-{code}",
        source="contentrewards",
        status="open",
        title="Clean Podcast Title",
        url=f"https://contentrewards.com/c/campaigns/cr-unfair-{code}",
        brief_text=f"{CLEAN_BRIEF} Full rules: {unfair_url}",
        score=95.0,
    )
    _seed_campaign(
        env,
        f"cr-fair-{code}",
        source="contentrewards",
        status="open",
        title="Clean Podcast Control",
        url=f"https://contentrewards.com/c/campaigns/cr-fair-{code}",
        brief_text=f"{CLEAN_BRIEF} Full rules: {fair_url}",
        score=50.0,
    )

    pages = {
        unfair_url: f"{CLEAN_BRIEF} {unfair_doc_line}",
        fair_url: f"{CLEAN_BRIEF} Original edits with captions earn on approved views.",
    }
    monkeypatch.setattr(rulelinks, "fetch_text", lambda url, get=None: pages.get(url))

    joined_urls: list[str] = []

    def fake_join(*args, **kwargs):
        url = next(x for x in [*args, *kwargs.values()] if isinstance(x, str) and x.startswith("http"))
        joined_urls.append(url)
        return SimpleNamespace(status="joined", footage_urls=[], detail="stub", member_text=MEMBER_CLEAN)

    monkeypatch.setattr(cr, "join_campaign", fake_join)

    st = loop.State()
    try:
        loop.tick(env.conn, env.cfg, st, wait_heavy=True, now=NOW, check_updates=False)
    finally:
        st.pool.shutdown(wait=True)
        st.research_pool.shutdown(wait=True)

    unfair_c = db.get_campaign(env.conn, f"cr-unfair-{code}")
    fair_c = db.get_campaign(env.conn, f"cr-fair-{code}")

    assert rulelinks.stored(env.conn, unfair_c.id)[unfair_url]["status"] == "ok"
    assert rulelinks.stored(env.conn, fair_c.id)[fair_url]["status"] == "ok"

    # Unfair campaign must be skipped with the exact unfair-rules reason and NEVER picked or joined
    assert loop.campaign_block(env.conn, unfair_c, NOW) == f"unfair rules: {code}"
    assert unfair_c.status not in ("picked", "joined"), unfair_c.status
    assert not any(unfair_c.id in u for u in joined_urls), joined_urls

    # Fair linked document control must go on and get joined through the same tick
    assert loop.campaign_block(env.conn, fair_c, NOW) is None
    assert fair_c.status == "joined", fair_c.status
    assert any(fair_c.id in u for u in joined_urls), joined_urls


@pytest.mark.parametrize(
    "code,unfair_member_line",
    [
        ("engagement_minimum", "On Instagram the minimum engagement rate is 1%."),
        ("low_engagement_ban", "Low engagement clips are not eligible for payout."),
        ("audience_demand", "50% US audience required."),
    ],
)
def test_fr2_tick_skips_contentrewards_join_when_unfair_rule_only_in_full_member_rules_and_joins_fair_control(
    env, monkeypatch, code: str, unfair_member_line: str
):
    import autoclip.submit.contentrewards as cr

    _stub_tick_noise(monkeypatch)
    fairrules.set_marketplace(env.conn, "contentrewards", True)

    _seed_campaign(
        env,
        f"cr-mem-unfair-{code}",
        source="contentrewards",
        status="open",
        title="Clean Member Rules Show",
        url=f"https://contentrewards.com/c/campaigns/cr-mem-unfair-{code}",
        brief_text=CLEAN_BRIEF,
        score=95.0,
    )
    memberrules.store(env.conn, f"cr-mem-unfair-{code}", f"{MEMBER_CLEAN} {unfair_member_line}", NOW)

    _seed_campaign(
        env,
        f"cr-mem-fair-{code}",
        source="contentrewards",
        status="open",
        title="Clean Member Rules Control",
        url=f"https://contentrewards.com/c/campaigns/cr-mem-fair-{code}",
        brief_text=CLEAN_BRIEF,
        score=50.0,
    )
    memberrules.store(env.conn, f"cr-mem-fair-{code}", MEMBER_CLEAN, NOW)

    joined_urls: list[str] = []

    def fake_join(*args, **kwargs):
        url = next(x for x in [*args, *kwargs.values()] if isinstance(x, str) and x.startswith("http"))
        joined_urls.append(url)
        return SimpleNamespace(status="joined", footage_urls=[], detail="stub", member_text=MEMBER_CLEAN)

    monkeypatch.setattr(cr, "join_campaign", fake_join)

    st = loop.State()
    try:
        loop.tick(env.conn, env.cfg, st, wait_heavy=True, now=NOW, check_updates=False)
    finally:
        st.pool.shutdown(wait=True)
        st.research_pool.shutdown(wait=True)

    unfair_c = db.get_campaign(env.conn, f"cr-mem-unfair-{code}")
    fair_c = db.get_campaign(env.conn, f"cr-mem-fair-{code}")

    assert loop.campaign_block(env.conn, unfair_c, NOW) == f"unfair rules: {code}"
    assert unfair_c.status not in ("picked", "joined"), unfair_c.status
    assert not any(unfair_c.id in u for u in joined_urls), joined_urls

    assert loop.campaign_block(env.conn, fair_c, NOW) is None
    assert fair_c.status == "joined", fair_c.status
    assert any(fair_c.id in u for u in joined_urls), joined_urls


# ---------------------------------------------------------------------------
# Gap 1: FR1 repeated mentions in the SAME wording (2 and 3 mentions, any place)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text,expected_code",
    [
        # engagement_minimum: same wording ("minimum engagement" without %)
        ("No minimum engagement on YouTube. Minimum engagement applies on Instagram.", "engagement_minimum"),
        ("Minimum engagement applies on Instagram. No minimum engagement on YouTube.", "engagement_minimum"),
        # engagement_minimum: same wording ("minimum engagement rate" with 0% vs 1%)
        ("0% minimum engagement rate on YouTube. 1% minimum engagement rate on Instagram.", "engagement_minimum"),
        ("1% minimum engagement rate on Instagram. 0% minimum engagement rate on YouTube.", "engagement_minimum"),
        # engagement_minimum: same wording ("engagement rate above X% of views")
        ("No engagement rate above 1% of views on YouTube. Engagement rate above 1% of views on Instagram.", "engagement_minimum"),
        ("Engagement rate above 1% of views on Instagram. No engagement rate above 1% of views on YouTube.", "engagement_minimum"),
        # engagement_minimum: same wording ("less than X% engagement")
        ("Not rejected for less than 0% engagement on YouTube. Rejected for less than 1% engagement on Instagram.", "engagement_minimum"),
        ("Rejected for less than 1% engagement on Instagram. Not rejected for less than 0% engagement on YouTube.", "engagement_minimum"),
        # low_engagement_ban: same wording ("low engagement clips ... rejected")
        ("Low engagement clips are not rejected on Shorts. Low engagement clips are rejected on Reels.", "low_engagement_ban"),
        ("Low engagement clips are rejected on Reels. Low engagement clips are not rejected on Shorts.", "low_engagement_ban"),
        # low_engagement_ban: same wording ("low engagement ... not eligible for payout")
        ("Low engagement clips are eligible for payout on Shorts. Low engagement clips are not eligible for payout on Reels.", "low_engagement_ban"),
        ("Low engagement clips are not eligible for payout on Reels. Low engagement clips are eligible for payout on Shorts.", "low_engagement_ban"),
        # audience_demand: same wording ("% US audience")
        ("No 50% US audience required on YouTube. 50% US audience required on Instagram.", "audience_demand"),
        ("50% US audience required on Instagram. No 50% US audience required on YouTube.", "audience_demand"),
        # audience_demand: same wording ("Tier 1")
        ("No Tier 1 audience required on YouTube. Tier 1 audience required on Instagram.", "audience_demand"),
        ("Tier 1 audience required on Instagram. No Tier 1 audience required on YouTube.", "audience_demand"),
        ("No Tier 1 majority on YouTube. Tier 1 majority, Tier 2 accepted on Instagram.", "audience_demand"),
        ("Tier 1 majority, Tier 2 accepted on Instagram. No Tier 1 majority on YouTube.", "audience_demand"),
    ],
)
def test_fr1_same_wording_absent_and_real_pair_finds_real_in_either_order(text: str, expected_code: str):
    got = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BRIEF}\n{text}"))
    assert got == [expected_code], (text, got)


@pytest.mark.parametrize(
    "code,absent1,absent2,real",
    [
        (
            "engagement_minimum",
            "No minimum engagement on YouTube.",
            "No minimum engagement on TikTok.",
            "Minimum engagement applies on Instagram.",
        ),
        (
            "engagement_minimum",
            "0% minimum engagement rate on YouTube.",
            "0% minimum engagement rate on TikTok.",
            "1% minimum engagement rate on Instagram.",
        ),
        (
            "low_engagement_ban",
            "Low engagement clips are eligible for payout on Shorts.",
            "Low engagement clips are eligible for payout on TikTok.",
            "Low engagement clips are not eligible for payout on Reels.",
        ),
        (
            "low_engagement_ban",
            "Low engagement clips are not rejected on Shorts.",
            "Low engagement clips are not rejected on TikTok.",
            "Low engagement clips are rejected on Reels.",
        ),
        (
            "audience_demand",
            "No 50% US audience required on YouTube.",
            "No 50% US audience required on TikTok.",
            "50% US audience required on Instagram.",
        ),
        (
            "audience_demand",
            "No Tier 1 audience required on YouTube.",
            "No Tier 1 audience required on TikTok.",
            "Tier 1 audience required on Instagram.",
        ),
    ],
)
@pytest.mark.parametrize("real_pos", [0, 1, 2])
def test_fr1_three_same_wording_mentions_find_real_at_any_position(
    code: str, absent1: str, absent2: str, real: str, real_pos: int
):
    items = [absent1, absent2]
    items.insert(real_pos, real)
    for joined in (" ".join(items), "\n".join(f"- {x}" for x in items)):
        got = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BRIEF}\n{joined}"))
        assert got == [code], (real_pos, joined, got)
    # Control: only the two absent mentions stay clean
    assert fairrules.traps(make_campaign(brief_text=f"{CLEAN_BRIEF}\n{absent1} {absent2}")) == []


# ---------------------------------------------------------------------------
# Gap 2: FR2 at the join step itself (loop.join_stage AND autoclip join <id>)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("via", ["join_stage", "cli"])
@pytest.mark.parametrize("where", ["linked_doc", "member_rules"])
@pytest.mark.parametrize(
    "code,unfair_line",
    [
        ("engagement_minimum", "On Instagram the minimum engagement rate is 1%."),
        ("low_engagement_ban", "Low engagement clips are not eligible for payout."),
        ("audience_demand", "50% US audience required."),
    ],
)
def test_fr2_direct_join_step_and_cli_skip_unfair_linked_or_member_rules_and_join_fair_control(
    env, monkeypatch, capsys, via: str, where: str, code: str, unfair_line: str
):
    import autoclip.submit.contentrewards as cr
    from autoclip import cli

    fairrules.set_marketplace(env.conn, "contentrewards", True)
    monkeypatch.setenv("AUTOCLIP_HOME", str(env.home))
    monkeypatch.setenv("AUTOCLIP_DATA", str(env.cfg.data_dir))

    unfair_id = f"cr-dj-unfair-{via}-{where}-{code}"
    fair_id = f"cr-dj-fair-{via}-{where}-{code}"
    unfair_url = f"https://emiru.tv/rules-dj-unfair-{code}"
    fair_url = f"https://emiru.tv/rules-dj-fair-{code}"

    if where == "linked_doc":
        c_bad = _seed_campaign(
            env, unfair_id, source="contentrewards", status="open",
            title="Clean Direct Join Show",
            url=f"https://contentrewards.com/c/campaigns/{unfair_id}",
            brief_text=f"{CLEAN_BRIEF} Full rules: {unfair_url}",
        )
        c_ok = _seed_campaign(
            env, fair_id, source="contentrewards", status="open",
            title="Clean Direct Join Control",
            url=f"https://contentrewards.com/c/campaigns/{fair_id}",
            brief_text=f"{CLEAN_BRIEF} Full rules: {fair_url}",
        )
        pages = {
            unfair_url: f"{CLEAN_BRIEF} {unfair_line}",
            fair_url: f"{CLEAN_BRIEF} Original edits with captions earn on approved views.",
        }
        monkeypatch.setattr(rulelinks, "fetch_text", lambda url, get=None: pages.get(url))
        rulelinks.refresh(env.conn, c_bad, NOW)
        rulelinks.refresh(env.conn, c_ok, NOW)
    else:
        _seed_campaign(
            env, unfair_id, source="contentrewards", status="open",
            title="Clean Direct Join Member Show",
            url=f"https://contentrewards.com/c/campaigns/{unfair_id}",
            brief_text=CLEAN_BRIEF,
        )
        _seed_campaign(
            env, fair_id, source="contentrewards", status="open",
            title="Clean Direct Join Member Control",
            url=f"https://contentrewards.com/c/campaigns/{fair_id}",
            brief_text=CLEAN_BRIEF,
        )
        memberrules.store(env.conn, unfair_id, f"{MEMBER_CLEAN} {unfair_line}", NOW)
        memberrules.store(env.conn, fair_id, MEMBER_CLEAN, NOW)

    joined_calls: list[str] = []

    def fake_join(*args, **kwargs):
        url = next(x for x in [*args, *kwargs.values()] if isinstance(x, str) and x.startswith("http"))
        joined_calls.append(url)
        return SimpleNamespace(status="joined", footage_urls=[], detail="stub", member_text=MEMBER_CLEAN)

    monkeypatch.setattr(cr, "join_campaign", fake_join)

    # 1. Unfair campaign: skipped with the exact unfair-rules reason, status stays open, nobody calls marketplace
    if via == "join_stage":
        res_bad = loop.join_stage(env.conn, env.cfg, unfair_id)
        assert res_bad.get("action") == "skip", res_bad
        reason_text = str(res_bad.get("reason") or res_bad.get("detail") or "")
        assert f"unfair rules: {code}" in reason_text, res_bad
    else:
        rc_bad = cli.main(["join", unfair_id])
        out_bad = capsys.readouterr()
        combined_bad = f"{out_bad.out}\n{out_bad.err}"
        assert f"unfair rules: {code}" in combined_bad or "skipped" in combined_bad.lower(), (rc_bad, combined_bad)

    assert db.get_campaign(env.conn, unfair_id).status == "open"
    assert joined_calls == [], f"Marketplace join must not be called for unfair campaign: {joined_calls}"

    # 2. Fair control: IS joined and marketplace join IS called
    if via == "join_stage":
        res_ok = loop.join_stage(env.conn, env.cfg, fair_id)
        assert (res_ok.get("action") == "joined" or res_ok.get("status") == "joined"), res_ok
    else:
        rc_ok = cli.main(["join", fair_id])
        assert rc_ok == 0
    assert db.get_campaign(env.conn, fair_id).status == "joined"
    assert any(fair_id in u for u in joined_calls), joined_calls


# ---------------------------------------------------------------------------
# Gap 3: FR4 campaign-set work and skip when unfair rule is ONLY in linked doc
# or ONLY in member rules
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("where", ["linked_doc", "member_rules"])
@pytest.mark.parametrize(
    "code,unfair_line",
    [
        ("engagement_minimum", "On Instagram the minimum engagement rate is 1%."),
        ("low_engagement_ban", "Low engagement clips are not eligible for payout."),
        ("audience_demand", "50% US audience required."),
    ],
)
def test_fr4_campaign_set_work_and_skip_with_unfair_rule_only_in_linked_doc_or_member_rules(
    env, monkeypatch, where: str, code: str, unfair_line: str
):
    import autoclip.submit.contentrewards as cr

    fairrules.set_marketplace(env.conn, "contentrewards", True)
    cid = f"cr-fr4-{where}-{code}"
    doc_url = f"https://emiru.tv/rules-fr4-{code}"

    if where == "linked_doc":
        c = _seed_campaign(
            env, cid, source="contentrewards", status="open",
            title="Clean FR4 Linked Doc Show",
            url=f"https://contentrewards.com/c/campaigns/{cid}",
            brief_text=f"{CLEAN_BRIEF} Full rules: {doc_url}",
        )
        monkeypatch.setattr(rulelinks, "fetch_text", lambda url, get=None: f"{CLEAN_BRIEF} {unfair_line}")
        rulelinks.refresh(env.conn, c, NOW)
    else:
        _seed_campaign(
            env, cid, source="contentrewards", status="open",
            title="Clean FR4 Member Rules Show",
            url=f"https://contentrewards.com/c/campaigns/{cid}",
            brief_text=CLEAN_BRIEF,
        )
        memberrules.store(env.conn, cid, f"{MEMBER_CLEAN} {unfair_line}", NOW)

    # Initially blocked by FR2 and excluded from work_order and pick_heavy_job
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, cid), NOW) == f"unfair rules: {code}"
    assert cid not in [x.id for _, _, x in loop.work_order(env.conn, env.cfg, now=NOW)]

    # Owner picks work -> rules_ok set, campaign becomes workable and join_stage can join it
    r_work = appbridge.dispatch(env.cfg, ["campaign-set", "--id", cid, "--action", "work"])
    assert r_work["ok"] is True, r_work
    assert db.kv_get(env.conn, f"rules_ok:{cid}") is not None
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, cid), NOW) is None
    assert cid in [x.id for _, _, x in loop.work_order(env.conn, env.cfg, now=NOW)]

    joined_calls: list[str] = []
    monkeypatch.setattr(
        cr,
        "join_campaign",
        lambda *a, **k: (
            joined_calls.append(cid),
            SimpleNamespace(status="joined", footage_urls=[], detail="stub", member_text=MEMBER_CLEAN),
        )[1],
    )
    res_join = loop.join_stage(env.conn, env.cfg, cid)
    assert (res_join.get("action") == "joined" or res_join.get("status") == "joined"), res_join
    assert joined_calls == [cid]

    # Owner clicks skip -> rules_ok removed, campaign is no longer workable
    r_skip = appbridge.dispatch(env.cfg, ["campaign-set", "--id", cid, "--action", "skip"])
    assert r_skip["ok"] is True, r_skip
    assert db.kv_get(env.conn, f"rules_ok:{cid}") is None
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, cid), NOW) is not None
    assert cid not in [x.id for _, _, x in loop.work_order(env.conn, env.cfg, now=NOW)]


# ---------------------------------------------------------------------------
# Gap 4: FR5 marketplace spelling normalization (marketplaces-set & campaign)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "set_spelling,campaign_spelling",
    [
        ("Content Rewards", "contentrewards"),
        ("content-rewards", "Content Rewards"),
        ("CONTENT-REWARDS", "content-rewards"),
        ("contentrewards", "CONTENT REWARDS"),
        ("Content-Rewards", "ContentRewards"),
        ("  Content Rewards  ", "content-rewards"),
    ],
)
def test_fr5_marketplace_switch_holds_for_every_spelling_in_app_command_and_campaign(
    env, set_spelling: str, campaign_spelling: str
):
    cid = "cr-spell-test"
    _seed_campaign(env, cid, source=campaign_spelling, status="open", brief_text=CLEAN_BRIEF)

    # Switch OFF via varied spelling in marketplaces-set
    r_off = appbridge.dispatch(env.cfg, ["marketplaces-set", "--name", set_spelling, "--new-clips", "false"])
    assert r_off["ok"] is True, (set_spelling, r_off)
    assert db.kv_get(env.conn, "new_clips:contentrewards") == "0"

    c = db.get_campaign(env.conn, cid)
    blk = loop.campaign_block(env.conn, c, NOW)
    assert blk == "marketplace off: contentrewards", (set_spelling, campaign_spelling, blk)
    assert loop._permanently_refused(blk) is True

    # rules_ok never lifts marketplace off
    db.kv_set(env.conn, f"rules_ok:{cid}", "1")
    assert loop.campaign_block(env.conn, c, NOW) == "marketplace off: contentrewards"

    # Switch back ON via varied spelling in marketplaces-set -> unblocked
    r_on = appbridge.dispatch(env.cfg, ["marketplaces-set", "--name", set_spelling, "--new-clips", "true"])
    assert r_on["ok"] is True, (set_spelling, r_on)
    assert db.kv_get(env.conn, "new_clips:contentrewards") == "1"
    assert loop.campaign_block(env.conn, c, NOW) is None


@pytest.mark.parametrize(
    "campaign_spelling",
    ["contentrewards", "ContentRewards", "CONTENTREWARDS", "Content Rewards", "content-rewards", "CONTENT-REWARDS"],
)
def test_fr5_campaign_source_spellings_honour_marketplace_switch(env, campaign_spelling: str):
    cid = "cr-camp-spell"
    _seed_campaign(env, cid, source=campaign_spelling, status="open", brief_text=CLEAN_BRIEF)
    fairrules.set_marketplace(env.conn, "contentrewards", False)
    c = db.get_campaign(env.conn, cid)
    blk = loop.campaign_block(env.conn, c, NOW)
    assert blk == "marketplace off: contentrewards", (campaign_spelling, blk)
    fairrules.set_marketplace(env.conn, "contentrewards", True)
    assert loop.campaign_block(env.conn, c, NOW) is None


# ---------------------------------------------------------------------------
# Strength tests: cover every caller of fairrules (notices, Vyro fits,
# campaign-set on off marketplace, and brand-new install single-market toggle)
# ---------------------------------------------------------------------------

def test_fr2_blocked_joined_campaign_owner_notice_uses_plain_words(env):
    fairrules.set_marketplace(env.conn, "contentrewards", True)
    cid = "cr-notice-plain"
    _seed_campaign(
        env, cid, source="contentrewards", status="joined",
        title="Plain Words Notice Show",
        brief_text=f"{CLEAN_BRIEF} 50% US audience required.",
    )
    assert cid not in [c.id for _, _, c in loop.work_order(env.conn, env.cfg, now=NOW)]
    loop.pick_heavy_job(env.conn, env.cfg, now=NOW)

    loop_log = env.cfg.logs_dir / "loop.jsonl"
    assert loop_log.exists(), f"Expected {loop_log}"
    events = [
        json.loads(ln)
        for ln in loop_log.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    owner_notes = [e for e in events if e.get("notify_owner") and e.get("campaign_id") == cid]
    assert owner_notes, f"Expected an owner notice for blocked joined campaign, got {events}"
    msg = owner_notes[0]["msg"]
    assert fairrules.describe(["audience_demand"]) in msg, msg
    assert "audience_demand" not in msg, msg
    assert "unfair rules:" not in msg, msg


def test_fr5_vyro_unlinked_fits_returns_empty_when_vyro_is_switched_off(make_env):
    env = make_env([{"id": "ig1", "platform": "instagram", "handle": "same_creator", "enabled": True, "active": True}])
    cid = "vyro-fit-off-test"
    c = make_campaign(
        id=cid,
        source="vyro",
        status="open",
        title="Vyro Fit Show",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 2.5},
        brief_text=CLEAN_BRIEF,
        source_footage_urls=["https://example.com/footage.mp4"],
        ends_at=FAR,
    )
    db.save_campaign(env.conn, c, status="open")
    loop.vyromod.note_linked(env.conn, [])

    fairrules.set_marketplace(env.conn, "vyro", True)
    fits_on = loop.vyro_unlinked_fits(env.conn, env.cfg, now=NOW)
    assert any(camp.id == cid for _, camp in fits_on), fits_on

    fairrules.set_marketplace(env.conn, "vyro", False)
    fits_off = loop.vyro_unlinked_fits(env.conn, env.cfg, now=NOW)
    assert fits_off == [], fits_off


def test_fr5_campaign_set_work_refuses_when_marketplace_is_off(env):
    cid = "cr-work-off-refuse"
    _seed_campaign(
        env, cid, source="contentrewards", status="open",
        title="Off Marketplace Work Show",
        brief_text=f"{CLEAN_BRIEF} 50% US audience required.",
    )
    fairrules.set_marketplace(env.conn, "contentrewards", False)

    r_refuse = appbridge.dispatch(env.cfg, ["campaign-set", "--id", cid, "--action", "work"])
    assert r_refuse["ok"] is False, r_refuse
    assert r_refuse.get("code") == "marketplace_off", r_refuse
    assert db.kv_get(env.conn, f"rules_ok:{cid}") is None
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, cid), NOW) == "marketplace off: contentrewards"

    # Once marketplace is switched ON, campaign-set work succeeds
    fairrules.set_marketplace(env.conn, "contentrewards", True)
    r_ok = appbridge.dispatch(env.cfg, ["campaign-set", "--id", cid, "--action", "work"])
    assert r_ok["ok"] is True, r_ok
    assert db.kv_get(env.conn, f"rules_ok:{cid}") is not None


def test_fr6_new_install_changing_another_marketplace_keeps_contentrewards_off(env):
    # Fresh install: zero new_clips:* keys in kv
    assert db.kv_get(env.conn, "new_clips:contentrewards") is None
    assert db.kv_get(env.conn, "new_clips:clipster") is None

    before = appbridge.dispatch(env.cfg, ["marketplaces-get"])
    by_name_before = {m["name"]: m["new_clips"] for m in before["marketplaces"]}
    assert by_name_before["contentrewards"] is False
    assert by_name_before["clipster"] is True

    # Owner switches ONLY clipster off; untouched default-off contentrewards must stay OFF
    r = appbridge.dispatch(env.cfg, ["marketplaces-set", "--name", "clipster", "--new-clips", "false"])
    assert r["ok"] is True, r
    by_name_after = {m["name"]: m["new_clips"] for m in r["marketplaces"]}
    assert by_name_after["clipster"] is False
    assert by_name_after["contentrewards"] is False
    assert fairrules.marketplace_on(env.conn, "contentrewards") is False
    assert db.kv_get(env.conn, "new_clips:contentrewards") == "0"


@pytest.mark.parametrize(
    "zero_text,real_text,expected_code",
    [
        (
            "Engagement rate above 0% of views on YouTube.",
            "Engagement rate above 1% of views on Instagram.",
            "engagement_minimum",
        ),
        (
            "At least 0% engagement rate on YouTube.",
            "At least 1% engagement rate on Instagram.",
            "engagement_minimum",
        ),
        (
            "Minimum engagement rate is 0% on YouTube.",
            "Minimum engagement rate is 1% on Instagram.",
            "engagement_minimum",
        ),
        (
            "Minimum engagement rate is 0.0% on YouTube.",
            "Minimum engagement rate is 0.5% on Instagram.",
            "engagement_minimum",
        ),
        (
            "At least 0% US audience required on YouTube.",
            "At least 50% US audience required on Instagram.",
            "audience_demand",
        ),
    ],
)
def test_fr1_zero_percent_inside_rule_phrase_is_clean_and_paired_with_positive_finds_trap(
    zero_text: str, real_text: str, expected_code: str
):
    assert fairrules.traps(make_campaign(brief_text=f"{CLEAN_BRIEF}\n{zero_text}")) == []
    assert fairrules.traps(make_campaign(brief_text=f"{CLEAN_BRIEF}\n{zero_text} {real_text}")) == [expected_code]
    assert fairrules.traps(make_campaign(brief_text=f"{CLEAN_BRIEF}\n{real_text} {zero_text}")) == [expected_code]
