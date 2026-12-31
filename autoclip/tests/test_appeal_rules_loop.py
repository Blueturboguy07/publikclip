"""Independent rule tests for end-to-end appeal loop, fault isolation, status, and AP10/AP12 feedback.

Drives real loop.tick, real SQLite tables, real remote.tick/format_status, and real headless
Chromium against LocalAppealSite (replacing ONLY browser pages for the end-to-end flow).
"""
from __future__ import annotations

import json
import sqlite3
from concurrent.futures import Future
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from autoclip import appeal, compliance, db, loop, remote
from autoclip.config import Account, Config
from autoclip.types import Campaign, ClipRecord
from appeal_site_kit import LocalAppealSite, StudioVideoPage, SupportCase, patch_appeal_browser


@pytest.fixture(autouse=True)
def guards():
    """Override conftest's guard: real headless Chromium needs subprocess and loopback sockets."""
    yield


NOW = datetime(2026, 12, 27, 17, 0, 0, tzinfo=timezone.utc)


def _cfg(
    tmp_path: Path,
    *,
    appeal_settings: dict | None = None,
    yt_created_at: date | None = None,
) -> Config:
    home = tmp_path / "home"
    yt1_prof = home / "profiles" / "yt_loop1"
    yt2_prof = home / "profiles" / "yt_loop2"
    cr_prof = home / "profiles" / "marketplace_contentrewards"
    for d in (yt1_prof, yt2_prof, cr_prof):
        d.mkdir(parents=True, exist_ok=True)
    cfg = Config(
        home=home,
        data_dir=tmp_path / "data",
        accounts=[
            Account(
                id="yt_loop1",
                platform="youtube",
                handle="@ytloop1",
                channel_id="UCexpected1234567890",
                profile_dir=yt1_prof,
                niche="",
                active=True,
                created_at=yt_created_at,
            ),
            Account(
                id="yt_loop2",
                platform="youtube",
                handle="@ytloop2",
                channel_id="UCsecondchan987654321",
                profile_dir=yt2_prof,
                niche="",
                active=True,
                created_at=yt_created_at,
            ),
        ],
        settings={
            "default_accounts": ["yt_loop1", "yt_loop2"],
            "appeals": dict(appeal_settings or {"mode": "auto", "record_video": False}),
        },
    )
    cfg.ensure_dirs()
    cr_prof = home / "profiles" / "contentrewards"
    cr_prof.mkdir(parents=True, exist_ok=True)
    cfg.settings["marketplace_profile_dir"] = str(cr_prof)
    return cfg


def _quiet_unrelated_stages(conn: sqlite3.Connection, st: loop.State, now: datetime) -> None:
    """Mark non-appeal periodic stages as recently run in DB so loop.tick executes only post + appeal cleanly."""
    for name, hrs in (
        ("scout", 6.0),
        ("track", 6.0),
        ("warmup_check", 1.0),
        ("rule_links", 6.0),
        ("member_rules", 6.0),
        ("research", 24.0),
    ):
        loop.mark_ran(conn, name, True, hrs, now)
    db.kv_set(conn, "last:digest_date", now.astimezone().date().isoformat())
    db.kv_set(conn, "rsi:last_run", now.isoformat())
    db.kv_set(conn, "research:last_run", now.isoformat())
    st.keepalive_checked_at = now
    # Prevent loop.tick from spawning a background heavy_job thread during the unit test
    done_fut: Future = Future()
    done_fut.set_result({})
    st.future = done_fut


def _seed_prior_sent(conn: sqlite3.Connection, *, sent_at: datetime) -> None:
    ts = sent_at.isoformat()
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, campaign_id, account_id, platform, category, state, verdict, "
        "organic_proven, sent_at, send_attempted_at, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("sub_prior_e2e", "camp_prior", "yt_loop1", "youtube", "engagement", "sent", "strong", 1, ts, ts, ts, ts),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 1. End-to-end: rejection flows through discover -> read -> decide -> draft -> send -> outcome
#    in loop.tick with ONLY the browser pages replaced by LocalAppealSite.
# ---------------------------------------------------------------------------
def test_loop_end_to_end_rejection_goes_through_all_steps_by_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # yt_created_at=None avoids triggering a scheduled post due within 15m during this E2E appeal test
    cfg = _cfg(tmp_path, yt_created_at=None)
    conn = db.connect(cfg)
    st = loop.State()
    try:
        _seed_prior_sent(conn, sent_at=NOW - timedelta(days=2))
        camp = Campaign(
            id="camp_e2e",
            source="contentrewards",
            url="https://contentrewards.com/c/camp_e2e",
            title="Foltyn Clipping",
            brief_text="Post gaming highlights from stream.",
            score_factors={"inputs": {"org_verified": False}},
            status="joined",
            platforms=["youtube"],
        )
        db.upsert_campaign(conn, camp)
        conn.execute(
            "INSERT INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
            ("clip_e2e", "camp_e2e", "clip_e2e.mp4", json.dumps({"caption": "Wild clutch #ad", "title": "Wild clutch"}), "posted"),
        )
        cur = conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("clip_e2e", "yt_loop1", "youtube", "idem-e2e", "https://www.youtube.com/shorts/E2eShort001", "published", (NOW - timedelta(days=4)).isoformat()),
        )
        pid = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, "
            "cr_reviewed_at, cr_views, cr_likes, cr_comments) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "sub_e2e",
                "e2e12345-aaaa-bbbb-cccc-dddddddddddd",
                pid,
                "camp_e2e",
                "submitted",
                "rejected",
                "Low engagement / suspected botted views",
                (NOW - timedelta(days=1)).isoformat(),
                29400,
                82,
                5,
            ),
        )
        conn.commit()

        with LocalAppealSite() as site:
            site.yt_signed_in_channel = "UCexpected1234567890"
            site.yt_videos["E2eShort001"] = StudioVideoPage(
                video_id="E2eShort001",
                title="Wild clutch",
                views_text="29.4K",
                engaged_views_text="14.7K",
            )
            site.support_cases = [
                SupportCase(
                    case_id="e2e12345",
                    campaign_title="Foltyn Clipping",
                    clip_title="Wild clutch",
                    appealed="Not yet",
                    tab="Inbox",
                )
            ]

            # Tick 1: loop discovers rejection, reads YouTube Studio, builds PDF, decides strong,
            # drafts appeal, and sends it to Content Rewards Support automatically!
            _quiet_unrelated_stages(conn, st, NOW)
            # Keep heavy_job from running on tick 1
            monkeypatch.setattr(loop, "heavy_job", lambda *_a, **_k: {})
            monkeypatch.setattr(loop, "recheck_stage", lambda *_a, **_k: {})
            monkeypatch.setattr(loop, "submit_stage", lambda *_a, **_k: {})

            with patch_appeal_browser(monkeypatch, site):
                out1 = loop.tick(conn, cfg, st, now=NOW, check_updates=False)

            assert out1.get("appeal", {}).get("discovered") == 1
            assert out1.get("appeal", {}).get("sent") == 1
            assert len(site.submissions) == 1
            sub_srv = site.submissions[0]
            assert sub_srv["case_id"] == "e2e12345"
            assert any(f["name"].endswith(".pdf") for f in sub_srv["files"])

            row1 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_e2e'").fetchone())
            assert row1["state"] == "sent"
            assert row1["verdict"] == "strong"
            assert row1["organic_proven"] == 1
            assert row1["sent_at"] is not None

            # Tick 2 (2 hours later): Support page flips our case to WON in Done tab -> loop marks won!
            site.support_cases[0].tab = "Done"
            site.support_cases[0].phase = "Approved"
            site.support_cases[0].decision_text = "Your appeal approved and rejection overturned."
            t2 = NOW + timedelta(hours=2)
            _quiet_unrelated_stages(conn, st, t2)
            with patch_appeal_browser(monkeypatch, site):
                loop.tick(conn, cfg, st, now=t2, check_updates=False)

            row2 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_e2e'").fetchone())
            assert row2["state"] == "won"
            assert row2["outcome"] == "won"
            assert "overturned" in (row2["outcome_reason"] or "").lower()
    finally:
        st.pool.shutdown(wait=False)
        conn.close()


# ---------------------------------------------------------------------------
# 2. Fault isolation: a crash in the appeal stage NEVER stops posting
# ---------------------------------------------------------------------------
def test_loop_appeal_stage_fault_never_stops_posting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path, yt_created_at=date(2026, 1, 1))
    conn = db.connect(cfg)
    st = loop.State()
    try:
        camp = Campaign(
            id="camp_post_ok",
            source="contentrewards",
            url="https://contentrewards.com/c/camp_post_ok",
            title="Posting Campaign",
            cpm_by_platform={"youtube": 3.0},
            brief_text="Gaming clips.",
            status="joined",
            platforms=["youtube"],
        )
        db.upsert_campaign(conn, camp)
        clip_path = tmp_path / "data" / "clips" / "ready_clip_1.mp4"
        clip_path.parent.mkdir(parents=True, exist_ok=True)
        clip_path.write_bytes(b"fake-mp4-bytes")
        db.save_clip(
            conn,
            ClipRecord(
                id="clip_ready_ok",
                campaign_id="camp_post_ok",
                source_sha256="abc123",
                path=str(clip_path),
                duration_s=22.0,
                originality=["captions"],
                title="Ready Highlight",
                caption_text="Ready Highlight",
                hashtags=["#gaming"],
            ),
            status="ready",
        )

        posted_calls: list[dict] = []

        def fake_post_stage(c, cf, nw):
            cands, _stats = loop.scan_clips(c, cf.accounts[0], nw)
            if cands:
                _fit, clip, _camp = cands[0]
                posted_calls.append({"clip_id": clip.id})
            return {"posted": len(posted_calls)}

        def crashing_appeal_stage(*_a, **_k):
            raise RuntimeError("boom: appeal stage crashed unexpectedly")

        monkeypatch.setattr(loop, "heavy_job", lambda *_a, **_k: {})
        monkeypatch.setattr(loop, "recheck_stage", lambda *_a, **_k: {})
        monkeypatch.setattr(loop, "submit_stage", lambda *_a, **_k: {})
        monkeypatch.setattr(loop, "post_stage", fake_post_stage)
        monkeypatch.setattr(appeal, "run_stage", crashing_appeal_stage)

        # Tick 1: appeal stage crashes, posting STILL ran and tick did NOT raise
        _quiet_unrelated_stages(conn, st, NOW)
        out1 = loop.tick(conn, cfg, st, now=NOW, check_updates=False)
        assert out1["post"] == {"posted": 1}
        assert len(posted_calls) == 1

        # Tick 2 (after appeal crash): posting STILL runs cleanly on the next tick too!
        t2 = NOW + timedelta(minutes=10)
        _quiet_unrelated_stages(conn, st, t2)
        out2 = loop.tick(conn, cfg, st, now=t2, check_updates=False)
        assert out2["post"] == {"posted": 2}
        assert len(posted_calls) == 2
    finally:
        st.pool.shutdown(wait=False)
        conn.close()


# ---------------------------------------------------------------------------
# 3 & 4. Feedback of rejections changes next clips (AP10 & AP12) and shows in real remote status
# ---------------------------------------------------------------------------
def _make_ready_clip(conn: sqlite3.Connection, tmp_path: Path, clip_id: str, camp_id: str) -> None:
    clip_path = tmp_path / "data" / "clips" / f"{clip_id}.mp4"
    clip_path.parent.mkdir(parents=True, exist_ok=True)
    clip_path.write_bytes(b"mp4")
    db.save_clip(
        conn,
        ClipRecord(
            id=clip_id,
            campaign_id=camp_id,
            source_sha256=f"sha_{clip_id}",
            path=str(clip_path),
            duration_s=24.0,
            originality=["captions"],
            title=f"Title {clip_id}",
            caption_text=f"Caption {clip_id}",
            hashtags=["#gaming"],
        ),
        status="ready",
    )


def test_ap10_feedback_changes_next_clips_and_appears_in_remote_status(
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path, appeal_settings={"mode": "ask", "record_video": False}, yt_created_at=date(2026, 1, 1))
    conn = db.connect(cfg)
    try:
        # Create 3 campaigns: follower-rejected campaign, disclosure-rejected campaign, and unaffected campaign
        for cid, title, brief in (
            ("camp_foll", "Follower Camp", "Minimum 10,000 followers required."),
            ("camp_disc", "Disclosure Camp", "Post highlights from stream."),
            ("camp_other", "Open Camp", "Post highlights from stream."),
        ):
            db.upsert_campaign(
                conn,
                Campaign(
                    id=cid,
                    source="contentrewards",
                    url=f"https://contentrewards.com/c/{cid}",
                    title=title,
                    cpm_by_platform={"youtube": 2.5},
                    brief_text=brief,
                    status="joined",
                    platforms=["youtube"],
                ),
            )

        # Seed rejected submissions on yt_loop1 for camp_foll and camp_disc
        db.kv_set(conn, "account_followers:yt_loop1", "450")
        for idx, (cid, sub_id, note, cap) in enumerate(
            [
                ("camp_foll", "sub_fb_foll", "Account does not meet minimum 10,000 followers requirement", "Clip #ad"),
                ("camp_disc", "sub_fb_disc", "Missing paid promotion disclosure (#ad required)", "Clip without tag"),
            ],
            start=1,
        ):
            conn.execute(
                "INSERT INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
                (f"clip_rej_{idx}", cid, f"clip_rej_{idx}.mp4", json.dumps({"caption": cap}), "posted"),
            )
            cur = conn.execute(
                "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (f"clip_rej_{idx}", "yt_loop1", "youtube", f"idem-fb-{idx}", f"https://www.youtube.com/shorts/FbShort00{idx}", "published", (NOW - timedelta(days=3)).isoformat()),
            )
            pid = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO submissions(id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at, cr_views) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (sub_id, pid, cid, "submitted", "rejected", note, (NOW - timedelta(days=1)).isoformat(), 4000),
            )
        conn.commit()

        # Run appeal stage to evaluate rejections and apply AP10 feedback
        appeal.run_stage(
            conn,
            cfg,
            now=NOW,
            studio_reader=lambda *_a, **_k: {},
            notifier=lambda *_a, **_k: None,
        )

        # Seed ready clips for all 3 campaigns
        _make_ready_clip(conn, tmp_path, "clip_next_foll", "camp_foll")
        _make_ready_clip(conn, tmp_path, "clip_next_other", "camp_other")

        # AP10 check 1: yt_loop1 is now BLOCKED from picking clips for camp_foll,
        # while yt_loop1 CAN still pick clips for camp_other!
        cands_acct1, _st1 = loop.scan_clips(conn, cfg.accounts[0], NOW)
        picked_camps_1 = {clip.campaign_id for _fit, clip, _camp in cands_acct1}
        assert "camp_foll" not in picked_camps_1, "AP10 violated: yt_loop1 was not stopped from camp_foll after follower rejection"
        assert "camp_other" in picked_camps_1

        # AP10 check 2: yt_loop2 (with enough followers) is NOT blocked on camp_foll!
        db.kv_set(conn, "account_followers:yt_loop2", "25000")
        camp_foll_obj = db.get_campaign(conn, "camp_foll")
        assert camp_foll_obj is not None
        assert not any(
            "follower" in r.lower()
            for r in compliance.check_campaign_for_account(camp_foll_obj, cfg.accounts[1], follower_count=25000, conn=conn)
        )

        # AP10 check 3: disclosure feedback recorded in DB and visible via helper
        assert appeal.campaign_requires_disclosure_feedback(conn, "camp_disc") is True
        fb_rows = conn.execute("SELECT category, action, detail FROM rejection_feedback WHERE active=1").fetchall()
        fb_cats = {r["category"] for r in fb_rows}
        assert "follower_req" in fb_cats
        assert "disclosure" in fb_cats

        # Real remote.tick builds full status JSON on disk (with no-op local git)
        remote.tick(conn, cfg, now=NOW, git=lambda *_a, **_k: (0, "", ""))
        status_json = json.loads(remote.status_path(cfg).read_text(encoding="utf-8"))
        assert status_json["appeals"]["total"] == 2
        changes = status_json["appeals"]["changes"]
        assert len(changes) >= 2
        change_cats = {c["category"] for c in changes}
        assert "follower_req" in change_cats
        assert "disclosure" in change_cats

        rendered = remote.format_status(status_json, now=NOW)
        assert "appeals (" in rendered
        assert "change [" in rendered
    finally:
        conn.close()


def test_ap12_min_engagement_blocks_low_engagement_account_in_loop_and_status(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, yt_created_at=date(2026, 1, 1))
    conn = db.connect(cfg)
    try:
        # Seed 5 measured clips on yt_loop1 totaling 5,500 views and 1.0% engagement (55 likes / 5500 views)
        for i in range(5):
            cid = f"camp_hist_{i}"
            db.upsert_campaign(
                conn,
                Campaign(
                    id=cid,
                    source="contentrewards",
                    url=f"https://contentrewards.com/c/{cid}",
                    title=cid,
                    status="joined",
                    platforms=["youtube"],
                ),
            )
            clip_id = f"clip_h_{i}"
            db.save_clip(
                conn,
                ClipRecord(id=clip_id, campaign_id=cid, source_sha256="sha", path=f"{clip_id}.mp4", duration_s=20.0),
                status="posted",
            )
            cur = conn.execute(
                "INSERT INTO posts(clip_id, account_id, platform, status, post_url, posted_at) "
                "VALUES (?, 'yt_loop1', 'youtube', 'published', ?, '2026-12-01T12:00:00Z')",
                (clip_id, f"https://www.youtube.com/shorts/HistVid{i:04d}"),
            )
            pid = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO metrics(post_id, ts, views, likes, comments) VALUES (?, '2026-12-02T12:00:00Z', 1100, 11, 0)",
                (pid,),
            )

        # Campaign A requires 3.0% min engagement -> MUST block yt_loop1
        db.upsert_campaign(
            conn,
            Campaign(
                id="camp_strict",
                source="contentrewards",
                url="https://contentrewards.com/c/camp_strict",
                title="Strict 3% Camp",
                cpm_by_platform={"youtube": 4.0},
                brief_text="Minimum 3% engagement rate required.",
                min_engagement_pct=3.0,
                status="joined",
                platforms=["youtube"],
            ),
        )
        # Campaign B has NO min engagement -> MUST remain eligible
        db.upsert_campaign(
            conn,
            Campaign(
                id="camp_free",
                source="contentrewards",
                url="https://contentrewards.com/c/camp_free",
                title="Open Eng Camp",
                cpm_by_platform={"youtube": 2.0},
                brief_text="Standard gaming highlights.",
                status="joined",
                platforms=["youtube"],
            ),
        )
        conn.commit()

        _make_ready_clip(conn, tmp_path, "clip_for_strict", "camp_strict")
        _make_ready_clip(conn, tmp_path, "clip_for_free", "camp_free")

        # FR1/FR2: camp_strict is blocked by unfair rules before per-account engagement check
        assert loop.campaign_block(conn, db.get_campaign(conn, "camp_strict"), NOW) == "unfair rules: engagement_minimum"
        cands_blocked, _ = loop.scan_clips(conn, cfg.accounts[0], NOW)
        assert [clip.campaign_id for _fit, clip, _camp in cands_blocked] == ["camp_free"]

        # FR4: once the user accepts the rules, per-account min_engagement_unmet still filters it
        db.kv_set(conn, "rules_ok:camp_strict", "1")
        cands, stats = loop.scan_clips(conn, cfg.accounts[0], NOW)
        assert stats["min_engagement_unmet"] == 1
        assert [clip.campaign_id for _fit, clip, _camp in cands] == ["camp_free"]
        assert "account engagement below campaign minimum" in loop.no_clip_reason(cfg.accounts[0], stats)

        # Real remote.tick surfaces min_engagement_pct in status.json and formatted status
        remote.tick(conn, cfg, now=NOW, git=lambda *_a, **_k: (0, "", ""))
        status_json = json.loads(remote.status_path(cfg).read_text(encoding="utf-8"))
        strict_row = next(c for c in status_json["campaigns"] if c["id"] == "camp_strict")
        assert strict_row["min_engagement_pct"] == 3.0
        rendered = remote.format_status(status_json, now=NOW)
        assert "min_eng 3.0%" in rendered
    finally:
        conn.close()
