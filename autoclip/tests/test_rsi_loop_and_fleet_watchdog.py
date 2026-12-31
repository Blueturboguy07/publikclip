"""Tests for Step 3: Live RSI loop evolution (`rsi_loop.py`) and Autonomous Fleet Watchdog (`fleet.py`)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

import pytest

from autoclip import cli, clip, db, fleet, rsi_loop
from autoclip.config import Account, Config
from autoclip.types import Campaign, ClipRecord, Source

NOW = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)


def _make_cfg(tmp_path: Path, accounts: list[Account], *, publikclip_repo: Path | None = None) -> Config:
    home = tmp_path / "home"
    data = tmp_path / "data"
    cfg = Config(
        home=home,
        data_dir=data,
        publikclip_repo=publikclip_repo or (tmp_path / "fake_publikclip"),
        accounts=accounts,
        clip_buffer=6,
        settings={"timezone": "UTC"},
    )
    cfg.ensure_dirs()
    return cfg


def _acct(aid: str, platform: str, niche: str, *, age_days: int, active: bool = True) -> Account:
    return Account(
        id=aid,
        platform=platform,
        handle=f"@{aid}",
        niche=niche,
        profile_dir=Path(f"/tmp/{aid}"),
        active=active,
        created_at=NOW.date() - timedelta(days=age_days),
    )


def _seed_post_with_metrics(
    conn,
    tmp_path: Path,
    *,
    clip_id: str,
    campaign_id: str,
    account_id: str,
    platform: str,
    posted_at: datetime,
    views: int,
    caption_preset: str,
    hook_archetype: str,
    duration_s: float,
    title: str,
    subtitle_qc_passed: bool = True,
) -> int:
    mp4 = tmp_path / f"{clip_id}.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    meta = {
        "id": clip_id,
        "campaign_id": campaign_id,
        "source_sha256": f"sha_{clip_id}",
        "path": str(mp4),
        "duration_s": duration_s,
        "score": 0.85,
        "caption": title,
        "title": title,
        "caption_preset": caption_preset,
        "hook_archetype": hook_archetype,
        "subtitle_qc_passed": subtitle_qc_passed,
        "hashtags": ["#gaming"],
        "status": "posted",
    }
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (clip_id, campaign_id, f"sha_{clip_id}", str(mp4), json.dumps(meta), 0.85, "posted", posted_at.isoformat()),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (
            clip_id,
            account_id,
            platform,
            f"idem_{clip_id}_{account_id}",
            "published",
            f"https://youtube.com/shorts/{clip_id}",
            posted_at.isoformat(),
        ),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES(?,?,?,?,?,?)",
        (post_id, posted_at.isoformat(), views, max(1, views // 20), max(0, views // 100), "yt-dlp"),
    )
    conn.commit()
    return post_id


# ---------------------------------------------------------------------------------------------------------
# Step 3A: Live RSI loop evolution, Keep/Discard, clip.py merge, & defect ticket emission
# ---------------------------------------------------------------------------------------------------------


def _camp(
    cid: str,
    title: str,
    *,
    platforms: list[str],
    brief: str,
    kind: str = "clipping",
    score: float = 90.0,
    status: str = "joined",
) -> Campaign:
    return Campaign(
        id=cid,
        source="contentrewards",
        title=title,
        url=f"https://contentrewards.cc/c/{cid}",
        cpm_by_platform={p: 2.0 for p in platforms},
        min_views=100,
        max_payout_per_clip=100.0,
        budget_total=5000.0,
        budget_spent=500.0,
        platforms=platforms,
        brief_text=brief,
        source_footage_urls=[f"https://youtu.be/{cid}"],
        kind=kind,
        score=score,
        status=status,
    )


def test_rsi_loop_evolves_winning_recipe_discards_regressions_and_merges_into_clip_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tests both fallback self-contained RSI evolution and strict Keep/Discard regression rejection, plus
    automatic merge into clip.build_options() and defect ticket emission."""
    # Force fallback mode deterministically in isolated unit test
    monkeypatch.setattr(rsi_loop, "_load_pipeline_rsi", lambda cfg=None: None)

    accounts = [
        _acct("yt_gaming", "youtube", "gaming", age_days=15),
    ]
    cfg = _make_cfg(tmp_path, accounts)
    conn = db.connect(cfg)
    try:
        camp = _camp(
            "camp_g1",
            "Minecraft Modded Boss Fight",
            platforms=["youtube"],
            brief="Roblox and Minecraft gaming clips",
            score=90.0,
            status="joined",
        )
        db.upsert_campaign(conn, camp)

        # Seed real posts with $0 settled USD: "beast" + "15-25" + "bold_claim" dramatically outperforms "hormozi"
        for i in range(4):
            _seed_post_with_metrics(
                conn,
                tmp_path,
                clip_id=f"win_{i}",
                campaign_id=camp.id,
                account_id="yt_gaming",
                platform="youtube",
                posted_at=NOW - timedelta(hours=3 + i),
                views=8500 + i * 500,
                caption_preset="beast",
                hook_archetype="bold_claim",
                duration_s=20.0,
                title="Hidden modded chess move destroys the lobby",
                subtitle_qc_passed=True,
            )
        # Seed 2 low-view posts with recurring defects (robotic third-person titles + failed subtitle QC)
        for i in range(2):
            _seed_post_with_metrics(
                conn,
                tmp_path,
                clip_id=f"bad_{i}",
                campaign_id=camp.id,
                account_id="yt_gaming",
                platform="youtube",
                posted_at=NOW - timedelta(hours=12 + i),
                views=40,
                caption_preset="hormozi",
                hook_archetype="relatable_pain",
                duration_s=58.0,
                title="The streamer blurts out an edgy dad insult and immediately regrets",
                subtitle_qc_passed=False,
            )

        # 1. Run RSI step: should evolve from default "hormozi" -> winning "beast" & store in kv
        res = rsi_loop.run_rsi_step(conn, cfg, now=NOW)
        assert res["pairs_evaluated"] == 1
        assert res["kept"] == 1
        assert res["discarded"] == 0
        assert res["tickets_emitted"] >= 2  # robotic_third_person_title + subtitle_qc_failed (+ truncated)

        stored_raw = db.kv_get(conn, "rsi:recipe:gaming:youtube")
        assert stored_raw is not None
        stored = json.loads(stored_raw)
        assert stored["caption_preset"] == "beast"
        assert stored["bucket_weights"]["15-25"] > stored["bucket_weights"]["45-75"]
        assert stored["hook_archetypes"][0] == "bold_claim"

        # Defect tickets persisted both to ~/.autoclip/rsi_tickets.jsonl AND kv
        tickets_file = cfg.home / "rsi_tickets.jsonl"
        assert tickets_file.is_file()
        ticket_lines = [json.loads(line) for line in tickets_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        ticket_codes = {t["code"] for t in ticket_lines}
        assert "robotic_third_person_title" in ticket_codes
        assert "subtitle_qc_failed" in ticket_codes

        # 2. clip.build_options automatically merges evolved winning recipe overrides
        src = Source(camp.id, str(tmp_path / "src.mp4"), "sha_src1")
        opts = clip.build_options(conn, cfg, camp, src, target_accounts=[accounts[0]])
        assert opts["caption_preset"] == "beast"
        assert opts["bucket_weights"] == stored["bucket_weights"]
        assert opts["hook_archetypes"] == stored["hook_archetypes"]
        assert opts["output_fps_cap"] == stored["output_fps_cap"]
        assert opts["x264_crf"] == stored["x264_crf"]
        assert opts["story_max_gap_s"] == stored["story_max_gap_s"]

        # 3. Strict autoresearch Keep/Discard: propose a regressing recipe -> MUST be discarded, incumbent preserved!
        def regressing_proposer(incumbent: dict[str, Any], _traces: list[dict[str, Any]]) -> dict[str, Any]:
            return {
                **incumbent,
                "caption_preset": "hormozi",
                "bucket_weights": {"15-25": 0.05, "25-45": 0.05, "45-75": 0.90},
                "hook_archetype_weights": {"relatable_pain": 0.95, "bold_claim": 0.05},
                "x264_crf": 26,
            }

        res2 = rsi_loop.run_rsi_step(conn, cfg, now=NOW + timedelta(hours=7), proposer=regressing_proposer)
        assert res2["kept"] == 0
        assert res2["discarded"] == 1
        assert res2["results"][0]["decision"] == "discard"

        # Incumbent winning recipe in kv is untouched!
        after = json.loads(db.kv_get(conn, "rsi:recipe:gaming:youtube"))
        assert after["caption_preset"] == "beast"
        assert after["x264_crf"] == stored["x264_crf"]

        # 4. rsi_status reports recipes and tickets cleanly
        status = rsi_loop.rsi_status(conn, cfg)
        assert status["recipes_count"] == 1
        assert "gaming:youtube" in status["recipes"]
        assert status["tickets_count"] >= 2
    finally:
        conn.close()


# ---------------------------------------------------------------------------------------------------------
# Step 3B: Autonomous Fleet Health Report & Daily Watchdog across 6+ YT/IG accounts
# ---------------------------------------------------------------------------------------------------------


def test_fleet_report_and_watchdog_flags_starved_stalled_blocked_vs_warmup_and_healthy(tmp_path: Path) -> None:
    """Audits 6 active YT & IG accounts: healthy, warmup, starved, stalled, blocked + pending_joined deadlock."""
    accounts = [
        _acct("yt_gaming", "youtube", "gaming", age_days=20),      # healthy (posted 4h ago, 2 ready clips)
        _acct("ig_gaming", "instagram", "gaming", age_days=20),    # healthy (posted 6h ago, 2 ready clips)
        _acct("ig_sports_new", "instagram", "sports", age_days=1), # warmup (day 1 < NO_POST_DAYS=3, 0 posts, 0 clips -> OK!)
        _acct("yt_music", "youtube", "music", age_days=15),        # starved (0 ready clips, due now!)
        _acct("ig_music", "instagram", "music", age_days=15),      # stalled (>30h since last post despite ready clips!)
        _acct("yt_sports", "youtube", "sports", age_days=15),      # blocked (login_required event!)
    ]
    cfg = _make_cfg(tmp_path, accounts)
    conn = db.connect(cfg)
    try:
        # Campaigns: gaming (active), music (active, IG-only clip so yt_music has 0 ready while ig_music has 1 ready)
        g_camp = _camp("camp_g", "Roblox Arena", platforms=["youtube", "instagram"], brief="Roblox gaming clips", score=90.0)
        m_ig_camp = _camp("camp_m_ig", "Podcast Reels Only", platforms=["instagram"], brief="Music and podcast highlights", kind="clipping", score=80.0)
        # Pending joined campaign in music lane to verify deadlock detection
        m_pending = _camp("camp_m_pending", "Music Pending Deadlock", platforms=["youtube"], brief="Podcast and music clips", kind="clipping", score=75.0)
        for c in (g_camp, m_ig_camp, m_pending):
            db.upsert_campaign(conn, c)

        # Ready clips for gaming (YT + IG) and IG-only music
        for cid, clip_id in (("camp_g", "ready_g1"), ("camp_g", "ready_g2"), ("camp_m_ig", "ready_mig1")):
            mp4 = tmp_path / f"{clip_id}.mp4"
            mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            db.save_clip(
                conn,
                ClipRecord(
                    id=clip_id,
                    campaign_id=cid,
                    source_sha256=f"sha_{clip_id}",
                    path=str(mp4),
                    duration_s=25.0,
                    score=0.9,
                    originality=["captions", "crop"],
                    caption_text=f"Fresh ready clip {clip_id}",
                    title=f"Fresh ready clip {clip_id}",
                    hashtags=["#clips"],
                ),
                status="ready",
            )

        # Healthy recent posts for yt_gaming & ig_gaming
        _seed_post_with_metrics(
            conn,
            tmp_path,
            clip_id="p_ytg",
            campaign_id="camp_g",
            account_id="yt_gaming",
            platform="youtube",
            posted_at=NOW - timedelta(hours=4),
            views=500,
            caption_preset="hormozi",
            hook_archetype="curiosity_gap",
            duration_s=22.0,
            title="Crazy clutch win",
        )
        _seed_post_with_metrics(
            conn,
            tmp_path,
            clip_id="p_igg",
            campaign_id="camp_g",
            account_id="ig_gaming",
            platform="instagram",
            posted_at=NOW - timedelta(hours=6),
            views=400,
            caption_preset="hormozi",
            hook_archetype="curiosity_gap",
            duration_s=22.0,
            title="Insane boss comeback",
        )
        # Stalled post for ig_music (36h ago -> > 24h without a post!)
        _seed_post_with_metrics(
            conn,
            tmp_path,
            clip_id="p_igm_old",
            campaign_id="camp_m_ig",
            account_id="ig_music",
            platform="instagram",
            posted_at=NOW - timedelta(hours=36),
            views=200,
            caption_preset="clean",
            hook_archetype="direct_quote",
            duration_s=30.0,
            title="Podcast truth bomb",
        )
        # Blocked event for yt_sports
        db.record_event(conn, "yt_sports", "login_required", "Studio session expired", ts=NOW - timedelta(hours=2))

        report = fleet.write_fleet_health(conn, cfg, now=NOW)
        assert report["ok"] is False
        assert report["active_accounts"] == 6
        by_id = {row["account_id"]: row for row in report["accounts"]}

        assert by_id["yt_gaming"]["status"] == "healthy"
        assert by_id["yt_gaming"]["posts_24h"] == 1
        assert by_id["ig_gaming"]["status"] == "healthy"
        assert by_id["ig_sports_new"]["status"] == "warmup"
        assert by_id["ig_sports_new"]["in_warmup"] is True
        assert by_id["yt_music"]["status"] == "starved"
        assert by_id["yt_music"]["ready_clips"] == 0
        assert by_id["ig_music"]["status"] == "stalled"
        assert by_id["ig_music"]["posts_24h"] == 0
        assert by_id["ig_music"]["posts_72h"] == 1
        assert by_id["yt_sports"]["status"] == "blocked"
        assert by_id["yt_sports"]["blocked"] is True

        # Warmup account must NOT appear in alerts
        alert_blob = "\n".join(report["alerts"])
        assert "ig_sports_new" not in alert_blob
        assert "STARVED yt_music" in alert_blob
        assert "STALLED ig_music" in alert_blob
        assert "BLOCKED yt_sports" in alert_blob
        assert "music" in report["deadlocked_lanes"]
        assert "DEADLOCK lane=music" in alert_blob

        # Atomic JSON written to ~/.autoclip/fleet_health.json
        health_file = cfg.home / "fleet_health.json"
        assert health_file.is_file()
        disk = json.loads(health_file.read_text(encoding="utf-8"))
        assert disk["active_accounts"] == 6
        assert disk["ok"] is False

        # CLI fleet-watchdog returns non-zero (1) on alerts
        rc = cli.cmd_fleet_watchdog(cfg, type("A", (), {"json": False})())
        assert rc == 1
    finally:
        conn.close()


def test_fleet_watchdog_returns_zero_when_only_healthy_and_warmup_accounts_exist(tmp_path: Path) -> None:
    """Watchdog exits 0 when every non-warmup active account is healthy and warmup accounts are still in NO_POST_DAYS."""
    accounts = [
        _acct("yt_gaming", "youtube", "gaming", age_days=20),
        _acct("ig_warmup", "instagram", "music", age_days=1),  # in warmup: 0 posts, 0 clips is expected
    ]
    cfg = _make_cfg(tmp_path, accounts)
    conn = db.connect(cfg)
    try:
        g_camp = _camp("camp_g", "Roblox Arena", platforms=["youtube"], brief="Roblox gaming clips", score=90.0)
        db.upsert_campaign(conn, g_camp)
        mp4 = tmp_path / "ready_ok.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        db.save_clip(
            conn,
            ClipRecord(
                id="ready_ok",
                campaign_id="camp_g",
                source_sha256="sha_ok",
                path=str(mp4),
                duration_s=24.0,
                score=0.9,
                originality=["captions", "crop"],
                caption_text="Clean highlight clip",
                title="Clean highlight clip",
                hashtags=["#gaming"],
            ),
            status="ready",
        )
        _seed_post_with_metrics(
            conn,
            tmp_path,
            clip_id="p_ok",
            campaign_id="camp_g",
            account_id="yt_gaming",
            platform="youtube",
            posted_at=NOW - timedelta(hours=2),
            views=1200,
            caption_preset="hormozi",
            hook_archetype="bold_claim",
            duration_s=24.0,
            title="Unstoppable arena clutch",
        )

        # Evaluate via fleet_report directly at NOW and verify watchdog exit code 0 when NOW is current
        rep = fleet.fleet_report(conn, cfg, now=NOW)
        assert rep["ok"] is True
        assert rep["alerts"] == []
        assert rep["counts"]["healthy"] == 1
        assert rep["counts"]["warmup"] == 1

        # Verify cmd_fleet_watchdog exits 0 when report is healthy
        monkey_now = datetime.now(timezone.utc)
        accounts[0].created_at = monkey_now.date() - timedelta(days=20)
        accounts[1].created_at = monkey_now.date() - timedelta(days=1)
        _seed_post_with_metrics(
            conn,
            tmp_path,
            clip_id="p_live",
            campaign_id="camp_g",
            account_id="yt_gaming",
            platform="youtube",
            posted_at=monkey_now - timedelta(hours=1),
            views=900,
            caption_preset="hormozi",
            hook_archetype="bold_claim",
            duration_s=24.0,
            title="Fresh highlight posted",
        )
        assert cli.cmd_fleet_watchdog(cfg, type("A", (), {"json": False})()) == 0
        assert cli.cmd_fleet_status(cfg, type("A", (), {"json": True})()) == 0
        assert cli.cmd_rsi_step(cfg, type("A", (), {"json": True, "niche": None, "platform": None})()) == 0
        assert cli.cmd_rsi_status(cfg, type("A", (), {"json": True})()) == 0
    finally:
        conn.close()


def test_rsi_loop_bridges_live_publikclip_pipeline_rsi_when_present(tmp_path: Path) -> None:
    """When publikclip_pipeline.rsi exists under publikclip_repo/pipeline, run_rsi_step uses it directly."""
    live_repo = Path(r"C:\Users\alex\publikclip-addon")
    if not (live_repo / "pipeline" / "publikclip_pipeline" / "rsi" / "__init__.py").is_file():
        pytest.skip("publikclip_pipeline.rsi not installed on this machine")

    accounts = [_acct("yt_gaming", "youtube", "gaming", age_days=15)]
    cfg = _make_cfg(tmp_path, accounts, publikclip_repo=live_repo)
    conn = db.connect(cfg)
    try:
        camp = _camp("camp_g1", "Roblox Boss Rush", platforms=["youtube"], brief="Roblox gaming clips")
        db.upsert_campaign(conn, camp)
        for i in range(3):
            _seed_post_with_metrics(
                conn,
                tmp_path,
                clip_id=f"live_win_{i}",
                campaign_id=camp.id,
                account_id="yt_gaming",
                platform="youtube",
                posted_at=NOW - timedelta(hours=2 + i),
                views=6000 + i * 1000,
                caption_preset="beast",
                hook_archetype="bold_claim",
                duration_s=21.0,
                title="Secret modded boss glitch wins instantly",
            )
        res = rsi_loop.run_rsi_step(conn, cfg, now=NOW)
        assert res["backend"] == "publikclip_pipeline.rsi"
        assert res["pairs_evaluated"] == 1
        assert db.kv_get(conn, "rsi:recipe:gaming:youtube") is not None
    finally:
        conn.close()
