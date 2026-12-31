from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from autoclip import compliance, db, loop, remote
from autoclip.config import Account, Config
from autoclip.types import Campaign, ClipRecord


def _cfg(tmp_path: Path) -> Config:
    return Config(
        home=tmp_path / "home",
        data_dir=tmp_path / "data",
        accounts=[
            Account(
                id="yt_gaming",
                platform="youtube",
                handle="@yt_gaming",
                profile_dir=tmp_path / "home" / "profiles" / "yt_gaming",
                niche="gaming",
            )
        ],
        settings={"default_accounts": ["yt_gaming"]},
    )


def _camp(cid: str, **kw) -> Campaign:
    defaults = dict(
        id=cid,
        source="contentrewards",
        title=cid,
        url=f"https://contentrewards.cc/c/{cid}",
        status="joined",
        platforms=["youtube"],
    )
    defaults.update(kw)
    return Campaign(**defaults)


def _seed_post(
    conn,
    *,
    post_idx: int,
    account_id: str = "yt_gaming",
    views: int | None = 1500,
    likes: int | None = 15,
    comments: int | None = 0,
    via_cr: bool = False,
) -> int:
    cid = f"camp_hist_{post_idx}"
    if db.get_campaign(conn, cid) is None:
        db.upsert_campaign(conn, _camp(cid))
    clip_id = f"clip_hist_{post_idx}"
    db.save_clip(
        conn,
        ClipRecord(
            id=clip_id,
            campaign_id=cid,
            source_sha256="sha",
            path=f"C:/tmp/{clip_id}.mp4",
            duration_s=20.0,
        ),
        status="posted",
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, status, post_url, posted_at) "
        "VALUES (?, ?, 'youtube', 'published', ?, '2026-04-01T12:00:00Z')",
        (clip_id, account_id, f"https://www.youtube.com/shorts/vid{post_idx}"),
    )
    post_id = int(cur.lastrowid)
    conn.commit()
    if via_cr:
        conn.execute(
            "INSERT INTO submissions(id, post_id, campaign_id, status, cr_views, cr_likes, cr_comments) "
            "VALUES (?, ?, ?, 'pending', ?, ?, ?)",
            (f"sub_hist_{post_idx}", post_id, cid, views, likes, comments),
        )
        conn.commit()
    else:
        conn.execute(
            "INSERT INTO metrics(post_id, ts, views, likes, comments) VALUES (?, '2026-04-02T12:00:00Z', ?, ?, ?)",
            (post_id, views, likes, comments),
        )
        conn.commit()
    return post_id


def test_extract_min_engagement_pct_phrases_and_negations() -> None:
    assert compliance.extract_min_engagement_pct("Clips must have at least 3% engagement rate.") == 3.0
    assert compliance.extract_min_engagement_pct("Minimum 5% engagement required for payout.") == 5.0
    assert compliance.extract_min_engagement_pct("Engagement rate must be >= 2.5% to qualify.") == 2.5
    assert compliance.extract_min_engagement_pct("<p>Videos under 4% engagement will be rejected.</p>") == 4.0
    assert compliance.extract_min_engagement_pct("No minimum 5% engagement rate required.") is None
    assert compliance.extract_min_engagement_pct("No engagement minimum on this campaign.") is None
    assert compliance.extract_min_engagement_pct("", {"requirement": {"minEngagementRate": "3.5%"}}) == 3.5


def test_enrich_and_roundtrip_min_engagement_pct() -> None:
    base = _camp("c1", title="Test")
    enriched = compliance.enrich_campaign_from_cr_api(
        base,
        detail_payload={
            "description": "<p>Must maintain at least 3.5% engagement rate on all clips.</p>",
            "configuration": {"rules": ["Engagement rate must be >= 2%"]},
        },
    )
    assert enriched.min_engagement_pct == 3.5
    restored = Campaign.from_dict(enriched.to_dict())
    assert restored.min_engagement_pct == 3.5


def test_missing_likes_and_comments_never_treated_as_zero_engagement(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    try:
        # 8 posts with 20,000 total views, but likes and comments are NULL (not measured)
        for i in range(8):
            _seed_post(conn, post_idx=i, views=2500, likes=None, comments=None)
        stats = compliance.account_engagement_stats(conn, "yt_gaming")
        assert stats["clips"] == 0
        assert stats["views"] == 0
        assert stats["engagement_pct"] is None

        camp = _camp(
            "camp_3pct",
            title="High Eng",
            brief_text="Minimum 3% engagement required.",
            min_engagement_pct=3.0,
        )
        violations = compliance.check_campaign_for_account(camp, cfg.accounts[0], conn=conn)
        assert not any(v.startswith("min_engagement_unmet:") for v in violations)
    finally:
        conn.close()


def test_min_engagement_sample_gates_and_block(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    try:
        camp = _camp(
            "camp_3pct",
            title="High Eng",
            brief_text="Minimum 3% engagement required.",
        )

        # Case 1: 4 clips (< 5), 8,000 views, 1.0% engagement -> NOT blocked (too few clips)
        for i in range(4):
            _seed_post(conn, post_idx=i, views=2000, likes=18, comments=2)
        v1 = compliance.check_campaign_for_account(camp, cfg.accounts[0], conn=conn)
        assert not any(v.startswith("min_engagement_unmet:") for v in v1)

        # Case 2: add 5th clip -> 5 clips, 10,000 views, 1.0% engagement (< 3.0%) -> BLOCKED
        _seed_post(conn, post_idx=4, views=2000, likes=18, comments=2, via_cr=True)
        stats = compliance.account_engagement_stats(conn, "yt_gaming")
        assert stats["clips"] == 5
        assert stats["views"] == 10000
        assert stats["engagement_pct"] == 1.0

        v2 = compliance.check_campaign_for_account(camp, cfg.accounts[0], conn=conn)
        assert any(v.startswith("min_engagement_unmet:1.00%<3.00%") for v in v2)

        # Case 3: rule only in linked rules_text also blocks
        camp_no_brief = _camp(
            "camp_doc",
            title="Doc Eng",
            brief_text="Standard gaming clip campaign.",
        )
        v3 = compliance.check_campaign_for_account(
            camp_no_brief,
            cfg.accounts[0],
            rules_text="Creators must hit at least 2.5% engagement rate.",
            conn=conn,
        )
        assert any(v.startswith("min_engagement_unmet:1.00%<2.50%") for v in v3)

        # Case 4: campaign with no min_engagement_pct is unaffected
        v4 = compliance.check_campaign_for_account(camp_no_brief, cfg.accounts[0], conn=conn)
        assert not any(v.startswith("min_engagement_unmet:") for v in v4)
    finally:
        conn.close()


def test_min_engagement_not_blocked_when_views_under_5000_or_rate_meets_threshold(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    try:
        camp = _camp(
            "camp_3pct",
            title="High Eng",
            min_engagement_pct=3.0,
        )
        # 6 clips, 4,800 views (< 5,000), 1% engagement -> NOT blocked
        for i in range(6):
            _seed_post(conn, post_idx=i, views=800, likes=8, comments=0)
        v_low_views = compliance.check_campaign_for_account(camp, cfg.accounts[0], conn=conn)
        assert not any(v.startswith("min_engagement_unmet:") for v in v_low_views)

        # Add a high-engagement viral clip pushing total views >= 5,000 and overall rate >= 3.0%
        _seed_post(conn, post_idx=6, views=5200, likes=280, comments=20)
        stats = compliance.account_engagement_stats(conn, "yt_gaming")
        assert stats["views"] == 10000
        assert stats["engagement_pct"] == 3.48
        v_ok = compliance.check_campaign_for_account(camp, cfg.accounts[0], conn=conn)
        assert not any(v.startswith("min_engagement_unmet:") for v in v_ok)
    finally:
        conn.close()


def test_loop_pick_and_remote_status_surface_min_engagement(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    try:
        for i in range(5):
            _seed_post(conn, post_idx=i, views=1200, likes=12, comments=0)  # 1.0% across 6,000 views

        camp = _camp(
            "camp_gated",
            title="Strict Eng Campaign",
            cpm_by_platform={"youtube": 2.0},
            brief_text="Gaming clips. Minimum 4% engagement rate required.",
            min_engagement_pct=4.0,
        )
        db.upsert_campaign(conn, camp)
        clip_path = tmp_path / "data" / "clips" / "c_ready.mp4"
        clip_path.parent.mkdir(parents=True, exist_ok=True)
        clip_path.write_bytes(b"mp4")
        db.save_clip(
            conn,
            ClipRecord(
                id="clip_ready_1",
                campaign_id=camp.id,
                source_sha256="sha_r",
                path=str(clip_path),
                duration_s=20.0,
            ),
            status="ready",
        )

        now = datetime(2026, 4, 10, 12, 0, tzinfo=timezone.utc)
        # FR1/FR2: blocked by unfair rules before per-account engagement check
        assert loop.campaign_block(conn, camp, now) == "unfair rules: engagement_minimum"
        cands_blocked, _stats_blocked = loop.scan_clips(conn, cfg.accounts[0], now)
        assert cands_blocked == []
        # FR4: once the user accepts the rules, per-account min_engagement_unmet still applies
        db.kv_set(conn, f"rules_ok:{camp.id}", "1")
        cands, stats = loop.scan_clips(conn, cfg.accounts[0], now)
        assert cands == []
        assert stats.get("min_engagement_unmet") == 1
        assert "account engagement below campaign minimum" in loop.no_clip_reason(cfg.accounts[0], stats)

        camps = remote._campaigns(conn, now)
        gated_row = next(c for c in camps if c["id"] == camp.id)
        assert gated_row["min_engagement_pct"] == 4.0
        rendered = remote.format_status({"time": "2026-04-10T12:00:00Z", "campaigns": camps}, now=now)
        assert "min_eng 4.0%" in rendered
    finally:
        conn.close()
