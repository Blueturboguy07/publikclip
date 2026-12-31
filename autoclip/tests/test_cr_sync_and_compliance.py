"""Comprehensive tests for ContentRewards live sync, real USD earnings, authenticated rule extraction, and compliance gating."""

from __future__ import annotations

import csv
import json
import shutil
import sqlite3
import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from autoclip import cli, clip, compliance, db, loop, memberrules, niche, report_earnings, requirements, track
from autoclip.config import Account, Config, iso
from autoclip.post.lines import is_third_person_summary, rewrite_third_person_summary
from autoclip.submit import sync_cr
from autoclip.types import Campaign, ClipRecord, Source

NOW = datetime(2026, 12, 18, 15, 0, 0, tzinfo=timezone.utc)


def _make_cfg(tmp_path: Path, accounts: list[Account] | None = None, settings: dict | None = None) -> Config:
    home = tmp_path / "home"
    cfg = Config(
        home=home,
        accounts=accounts
        or [
            Account(id="yt_gaming", platform="youtube", handle="@ytgamer", profile_dir="profiles/yt_gaming", niche="gaming and esports"),
            Account(id="ig_gaming", platform="instagram", handle="@iggamer", profile_dir="profiles/ig_gaming", niche="gaming and esports"),
            Account(id="ig_music", platform="instagram", handle="@igmusic", profile_dir="profiles/ig_music", niche="music and podcasts"),
            Account(id="yt_music", platform="youtube", handle="@ytmusic", profile_dir="profiles/yt_music", niche="music and podcasts"),
        ],
        settings=settings or {},
    )
    cfg.ensure_dirs()
    return cfg


def _fake_mp4_with_tkhd(path: Path, width: int, height: int) -> Path:
    """Construct a minimal valid MP4 header containing `ftyp` and a version-0 `tkhd` atom with (width, height)."""
    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"isom", 512, b"isom")
    tkhd_payload = bytearray(84)
    tkhd_payload[0] = 0  # version 0 -> width/height at offset 4 + 80 in tkhd atom
    struct.pack_into(">II", tkhd_payload, 76, width << 16, height << 16)
    tkhd_atom = struct.pack(">I4s", 8 + len(tkhd_payload), b"tkhd") + bytes(tkhd_payload)
    moov = struct.pack(">I4s", 8 + len(tkhd_atom), b"moov") + tkhd_atom
    path.write_bytes(ftyp + moov)
    return path


# ---------------------------------------------------------------------------
# 1. URL Normalization & Read-Only Profile Cloning
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "cr_platform, cr_url, local_platform, local_url, expected",
    [
        (
            "youtube",
            "https://www.youtube.com/watch?v=AbCdEf12345",
            "youtube",
            "https://www.youtube.com/shorts/AbCdEf12345",
            ("youtube", "AbCdEf12345"),
        ),
        (
            "YOUTUBE",
            "https://youtu.be/XyZ_98-76Qw?si=share123",
            "youtube",
            "https://www.youtube.com/shorts/XyZ_98-76Qw?feature=share",
            ("youtube", "XyZ_98-76Qw"),
        ),
        (
            "instagram",
            "https://www.instagram.com/reel/DDx9_AbC12/",
            "instagram",
            "https://www.instagram.com/reels/DDx9_AbC12?igsh=xyz",
            ("instagram", "DDx9_AbC12"),
        ),
        (
            "instagram",
            "https://www.instagram.com/p/C9ShortCode/",
            "instagram",
            "https://www.instagram.com/reel/C9ShortCode",
            ("instagram", "C9ShortCode"),
        ),
        (
            "tiktok",
            "https://www.tiktok.com/@clipper/video/7449988776655443322",
            "tiktok",
            "https://www.tiktok.com/@clipper/video/7449988776655443322?is_from_webapp=1",
            ("tiktok", "7449988776655443322"),
        ),
    ],
)
def test_url_normalization_joins_cr_and_state_db_urls(cr_platform, cr_url, local_platform, local_url, expected):
    k_cr = sync_cr.normalize_post_key(cr_platform, cr_url)
    k_local = sync_cr.normalize_post_key(local_platform, local_url)
    assert k_cr == expected
    assert k_local == expected


def test_clone_profile_readonly_skips_chrome_locks_and_caches(tmp_path):
    prof = tmp_path / "cr_profile"
    (prof / "Default" / "Network").mkdir(parents=True)
    (prof / "Default" / "Network" / "Cookies").write_bytes(b"sqlite-cookies")
    (prof / "Local State").write_text('{"os_crypt": {}}', encoding="utf-8")
    (prof / "SingletonLock").write_text("locked-by-submit", encoding="utf-8")
    (prof / "SingletonCookie").write_text("cookie-lock", encoding="utf-8")
    (prof / "SingletonSocket").write_text("sock-lock", encoding="utf-8")
    (prof / "Lockfile").write_text("win-lock", encoding="utf-8")
    (prof / "Default" / "Cache").mkdir(parents=True)
    (prof / "Default" / "Cache" / "big.bin").write_bytes(b"x" * 2048)

    clone_root = sync_cr.clone_profile_readonly(prof)
    try:
        cloned = clone_root / "profile"
        assert (cloned / "Default" / "Network" / "Cookies").read_bytes() == b"sqlite-cookies"
        assert (cloned / "Local State").is_file()
        assert not (cloned / "SingletonLock").exists()
        assert not (cloned / "SingletonCookie").exists()
        assert not (cloned / "SingletonSocket").exists()
        assert not (cloned / "Lockfile").exists()
        assert not (cloned / "Default" / "Cache").exists()
        # Original lock file untouched
        assert (prof / "SingletonLock").read_text(encoding="utf-8") == "locked-by-submit"
    finally:
        shutil.rmtree(clone_root, ignore_errors=True)


def test_idempotent_submissions_column_migration_on_legacy_schema(tmp_path):
    legacy_db = tmp_path / "home" / "state.db"
    legacy_db.parent.mkdir(parents=True)
    raw = sqlite3.connect(str(legacy_db))
    raw.execute(
        "CREATE TABLE submissions("
        "id TEXT PRIMARY KEY, post_id INTEGER UNIQUE, campaign_id TEXT, status TEXT, "
        "marketplace_ref TEXT, submitted_at TEXT, paid_usd REAL DEFAULT 0)"
    )
    raw.execute(
        "INSERT INTO submissions(id, post_id, campaign_id, status, marketplace_ref, submitted_at, paid_usd) "
        "VALUES ('s1', 1, 'c1', 'submitted', 'ref1', '2026-12-18T00:00:00+00:00', 0)"
    )
    raw.commit()
    raw.close()

    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)
    conn2 = db.connect(cfg)  # second connect verifies idempotence
    cols = {str(r["name"]) for r in conn2.execute("PRAGMA table_info(submissions)").fetchall()}
    for expected_col in (
        "cr_status",
        "cr_submission_id",
        "cr_views",
        "views_to_min",
        "accrued_gross_usd",
        "accrued_net_usd",
        "payout_status",
        "payout_complete_at",
        "rejection_note",
    ):
        assert expected_col in cols
    conn.close()
    conn2.close()


# ---------------------------------------------------------------------------
# 2. sync_contentrewards + earnings.csv + report_earnings
# ---------------------------------------------------------------------------
def test_sync_contentrewards_approvals_payouts_missing_followers_and_earnings_report(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)

    camp_active = Campaign(
        id="camp-trollheim",
        source="contentrewards",
        url="https://contentrewards.com/c/camp-trollheim",
        title="TROLLHEIM Clipping",
        kind="clipping",
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 2.0, "youtube": 2.0},
        min_views=1000,
        status="joined",
    )
    db.upsert_campaign(conn, camp_active)

    # Seed 5 posts + submissions:
    # p1: YouTube Short (/shorts/ID) matched to CR approved watch?v=ID with queued payout ($1.28 gross / $1.16 net)
    # p2: Instagram Reel matched to CR approved + completed payout ($4.50 net paid)
    # p3: YouTube Short matched to CR pending (views=420, viewsToMinimum=580), YouTube pays for US views only ($1.50)
    # p4: Instagram Reel matched to CR rejected (with rejectionNote)
    # p5: Old (>3h) submitted row absent from CR -> marked missing_on_cr
    # p6: Fresh (20m ago) submitted row absent from CR -> stays pending/unmarked (within 2h grace)
    posts_seed = [
        (1, "ig_gaming", "instagram", "https://www.instagram.com/reel/IGAppr01/", "sub-1", -6),
        (2, "ig_gaming", "instagram", "https://www.instagram.com/reel/IGPaid02/", "sub-2", -8),
        (3, "yt_gaming", "youtube", "https://www.youtube.com/shorts/YTPend00003", "sub-3", -5),
        (4, "ig_gaming", "instagram", "https://www.instagram.com/reel/IGRej004/", "sub-4", -7),
        (5, "yt_gaming", "youtube", "https://www.youtube.com/shorts/YTMiss00005", "sub-5", -4),
        (6, "ig_gaming", "instagram", "https://www.instagram.com/reel/IGFresh6/", "sub-6", -0.3),
    ]
    for pid, acct_id, plat, url, sid, hours_delta in posts_seed:
        ts = iso(NOW + timedelta(hours=hours_delta))
        conn.execute(
            "INSERT INTO posts(id, clip_id, account_id, platform, post_url, status, posted_at) VALUES (?,?,?,?,?,?,?)",
            (pid, f"clip-{pid}", acct_id, plat, url, "published", ts),
        )
        conn.execute(
            "INSERT INTO submissions(id, post_id, campaign_id, status, marketplace_ref, submitted_at, paid_usd) "
            "VALUES (?,?,?,?,?,?,0)",
            (sid, pid, camp_active.id, "submitted", f"ref-{sid}", ts),
        )
        conn.execute(
            "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES (?,?,?,?,?,?)",
            (pid, iso(NOW - timedelta(minutes=10)), 5000, 100, 5, "public"),
        )
    conn.commit()

    fake_cr_payload = {
        "authenticated": True,
        "allStatusesOk": True,
        "userId": "user-cr-99",
        "counts": {"success": True, "data": {"all": 4, "approved": 2, "pending": 1, "rejected": 1, "deleted": 0}},
        "submissionsByStatus": {
            "approved": [
                {
                    "id": "cr-sub-appr-1",
                    "userId": "user-cr-99",
                    "campaignId": "camp-trollheim",
                    "status": "approved",
                    "socialMediaPost": {
                        "postUrl": "https://www.instagram.com/reel/IGAppr01",
                        "platform": "instagram",
                        "views": 6400,
                    },
                    "cpmTerms": {"rateCents": 200, "viewsToMinimum": 0},
                },
                {
                    "id": "cr-sub-paid-2",
                    "userId": "user-cr-99",
                    "campaignId": "camp-trollheim",
                    "status": "approved",
                    "socialMediaPost": {
                        "postUrl": "https://www.instagram.com/reel/IGPaid02/",
                        "platform": "instagram",
                        "views": 12000,
                    },
                    "cpmTerms": {"rateCents": 200, "viewsToMinimum": 0},
                },
            ],
            "pending": [
                {
                    "id": "cr-sub-pend-3",
                    "userId": "user-cr-99",
                    "campaignId": "camp-trollheim",
                    "status": "pending",
                    "socialMediaPost": {
                        "postUrl": "https://www.youtube.com/watch?v=YTPend00003",
                        "platform": "youtube",
                        "views": 420,
                    },
                    "cpmTerms": {"rateCents": 0, "viewsToMinimum": 580},
                }
            ],
            "rejected": [
                {
                    "id": "cr-sub-rej-4",
                    "userId": "user-cr-99",
                    "campaignId": "camp-trollheim",
                    "status": "rejected",
                    "brandRejected": True,
                    "rejectionNote": "Missing required @trollheimgame mention in caption",
                    "socialMediaPost": {
                        "postUrl": "https://www.instagram.com/reel/IGRej004/",
                        "platform": "instagram",
                        "views": 3100,
                    },
                    "cpmTerms": {"rateCents": 200, "viewsToMinimum": 0},
                }
            ],
            "deleted": [],
        },
        "payouts": [
            {
                "id": "pay-1",
                "submissionId": "cr-sub-appr-1",
                "campaignId": "camp-trollheim",
                "status": "pending",
                "amount": None,
                "netAmount": None,
                "accruedAmount": "128",
                "accruedNetAmount": "116",
            },
            {
                "id": "pay-2",
                "submissionId": "cr-sub-paid-2",
                "campaignId": "camp-trollheim",
                "status": "completed",
                "amount": 500,
                "netAmount": 450,
                "accruedAmount": "500",
                "accruedNetAmount": "450",
                "completeAt": "2026-12-18T12:00:00Z",
            },
        ],
        "paymentTotals": {"data": {"totalPaidCents": 450, "paymentCount": 1, "pendingPayoutsCount": 1}},
        "socialAccounts": {
            "data": [
                {"platform": "instagram", "username": "@iggamer", "followerCount": 3200, "status": "active"},
                {"platform": "youtube", "username": "ytgamer", "subscriberCount": 410, "status": "active"},
            ]
        },
        "campaigns": {
            "camp-trollheim": {
                "detail": {
                    "data": {
                        "id": "camp-trollheim",
                        "status": "active",
                        "description": "<p style='color:#ff00aa'>Clip <b>Trollheim</b>&#39;s best co-op moments! Tag @trollheimgame and use #Trollheim #CoopGaming. Clips must be 30–60s.</p>",
                        "configuration": {
                            "requirement": {"minLengthSec": 30, "maxLengthSec": 60, "preApproval": False},
                            "sound": {"mustUseProvided": False},
                        },
                        "access": {"canSubmit": True},
                    }
                },
                "payoutTerms": {
                    "data": [
                        {"platform": "youtube", "rateCents": 0, "geoRates": [{"country": "US", "rateCents": 150}]},
                        {"platform": "instagram", "rateCents": 200, "minPayoutCents": 200, "maxPayoutCents": 50000},
                    ]
                },
            }
        },
        "intakeByCampaign": {
            "camp-trollheim": {"campaignId": "camp-trollheim", "intake": "open", "creatorMaxReached": False, "held": False}
        },
    }

    res = sync_cr.sync_contentrewards(conn, cfg, fetcher=lambda _p, _ids: fake_cr_payload, now=NOW)
    assert res["ok"] is True
    assert res["submissions_updated"] == 4
    assert res["missing_on_cr_marked"] == 1
    assert res["followers_synced"] == 2
    assert res["campaigns_enriched"] == 1

    # Verify throttle when called again 1 minute later without force
    throttled = sync_cr.sync_contentrewards(conn, cfg, now=NOW + timedelta(minutes=1))
    assert throttled == {"ok": True, "skipped": "throttled"}

    # Verify DB submission rows
    srows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM submissions").fetchall()}
    assert srows["sub-1"]["cr_status"] == "approved"
    assert srows["sub-1"]["accrued_gross_usd"] == pytest.approx(1.28)
    assert srows["sub-1"]["accrued_net_usd"] == pytest.approx(1.16)
    assert srows["sub-1"]["paid_usd"] == pytest.approx(0.0)

    assert srows["sub-2"]["cr_status"] == "approved"
    assert srows["sub-2"]["status"] == "paid"
    assert srows["sub-2"]["paid_usd"] == pytest.approx(4.50)
    assert srows["sub-2"]["payout_complete_at"] == "2026-12-18T12:00:00Z"

    assert srows["sub-3"]["cr_status"] == "pending"
    assert srows["sub-3"]["cr_views"] == 420
    assert srows["sub-3"]["views_to_min"] == 580

    assert srows["sub-4"]["cr_status"] == "rejected"
    assert srows["sub-4"]["status"] == "rejected"
    assert "Missing required @trollheimgame" in srows["sub-4"]["rejection_note"]

    assert srows["sub-5"]["cr_status"] == "missing_on_cr"
    assert srows["sub-6"]["cr_status"] is None  # <2h old stays untouched

    # Verify synced follower counts
    assert compliance.get_account_followers(conn, cfg.accounts[1]) == 3200  # ig_gaming
    assert compliance.get_account_followers(conn, cfg.accounts[0]) == 410   # yt_gaming

    # Verify earnings.csv columns, the country-paid rate, and rejected / missing_on_cr zeroing of est_usd
    written = track.write_earnings_csv(conn, cfg)
    assert written == 6
    with open(cfg.logs_dir / "earnings.csv", encoding="utf-8") as fh:
        csv_rows = list(csv.DictReader(fh))
    by_url = {r["post_url"]: r for r in csv_rows}

    assert by_url["https://www.instagram.com/reel/IGAppr01/"]["cr_status"] == "approved"
    assert by_url["https://www.instagram.com/reel/IGAppr01/"]["accrued_gross_usd"] == "1.28"
    assert by_url["https://www.instagram.com/reel/IGAppr01/"]["accrued_net_usd"] == "1.16"
    assert float(by_url["https://www.instagram.com/reel/IGAppr01/"]["est_usd"]) > 0.0

    # p3 is on YouTube, where TROLLHEIM pays 150 cents per 1,000 views from the US and nothing elsewhere. It counts at
    # that paid rate, with the cautious share of paying views of test_geo_tier_rates.py (30 percent), not at 0:
    #   metrics row: 5,000 views; 5,000 / 1,000 x $1.50 x 0.30 = $2.25 gross
    #   fee: payout pay-2 turns 500 cents gross into 450 net, so 10 percent; $2.25 x 0.90 = $2.025
    # The half cent may be rounded either way.
    assert by_url["https://www.youtube.com/shorts/YTPend00003"]["cr_status"] == "pending"
    assert by_url["https://www.youtube.com/shorts/YTPend00003"]["views_to_min"] == "580"
    assert by_url["https://www.youtube.com/shorts/YTPend00003"]["est_usd"] in ("2.02", "2.03")

    # p4 (rejected) and p5 (missing_on_cr) MUST have est_usd == 0.00!
    assert by_url["https://www.instagram.com/reel/IGRej004/"]["est_usd"] == "0.00"
    assert "Missing required @trollheimgame" in by_url["https://www.instagram.com/reel/IGRej004/"]["rejection_note"]
    assert by_url["https://www.youtube.com/shorts/YTMiss00005"]["cr_status"] == "missing_on_cr"
    assert by_url["https://www.youtube.com/shorts/YTMiss00005"]["est_usd"] == "0.00"

    # Verify report_earnings summary and formatted text
    summary = report_earnings.summarize_earnings(conn)
    assert summary["approved_count"] == 2
    assert summary["approved_accrued_gross_usd"] == pytest.approx(6.28)
    assert summary["approved_accrued_net_usd"] == pytest.approx(5.66)
    assert summary["paid_out_usd"] == pytest.approx(4.50)
    assert summary["pending_count"] == 2  # sub-3 (pending on CR) + sub-6 (fresh unreviewed)
    assert summary["missing_on_cr_count"] == 1
    assert summary["rejected_count"] == 1

    text_out = report_earnings.format_report(summary)
    assert "Approved Accrued USD (Gross / Net): $6.28 gross / $5.66 net (2 approved)" in text_out
    assert "Paid Out USD: $4.50" in text_out
    assert "Pending Count (vs views_to_min): 2 pending" in text_out
    assert "Rejected Count: 1" in text_out
    assert "Missing required @trollheimgame mention in caption" in text_out
    conn.close()


# ---------------------------------------------------------------------------
# 3. Authenticated HTML Rule Extraction & $0 Geo-Rate Platform Gating
# ---------------------------------------------------------------------------
def test_authenticated_html_rule_extraction_strips_css_hex_and_entities():
    base = Campaign(
        id="cr-html-1",
        source="contentrewards",
        url="https://contentrewards.com/c/cr-html-1",
        title="Founder AI Podcast",
        kind="clipping",
        platforms=["instagram", "youtube", "tiktok"],
    )
    detail = {
        "data": {
            "status": "active",
            "description": """
                <style>.badge { color: #123456; background-color: #abcdef; }</style>
                <div style="color: #ff00aa; border: 1px solid #222">
                  <p>Don&#39;t miss our founder&#39;s keynote! Rule #1 and tip #123: clips must be 30–60s.</p>
                  <p>Accounts need at least 2.5k followers (2,500 followers minimum).</p>
                  <p>Tag @founderpod and @aicreator, and include #FounderPod #AIStartup in every caption!</p>
                  <p>No TikTok watermarks allowed.</p>
                </div>
            """,
            "configuration": {
                "content": {"guidelines": "<p>Keep energy high &amp;#39;always&amp;#39; and tag #TechClips.</p>"},
                "requirement": {"preApproval": True},
                "sound": {"mustUseProvided": False},
            },
            "access": {"canSubmit": False},
        }
    }
    terms = {
        "data": {
            "platforms": {
                "youtube": {"rateCents": 0},
                "instagram": {"rateCents": 250},
                "tiktok": {"rateCents": 180},
            }
        }
    }
    intake = {"intake": "open", "creatorMaxReached": False, "held": False}

    enriched = compliance.enrich_campaign_from_cr_api(base, detail, terms, intake)
    assert enriched.required_tags == ["#FounderPod", "#AIStartup", "#TechClips"]
    assert "#123456" not in enriched.required_tags
    assert "#ff00aa" not in enriched.required_tags
    assert "#39" not in enriched.required_tags
    assert "#123" not in enriched.required_tags
    assert enriched.required_mentions == ["@founderpod", "@aicreator"]
    assert enriched.min_length_s == 30.0
    assert enriched.max_length_s == 60.0
    assert enriched.min_followers == 2500
    assert enriched.requires_pre_approval is True
    # "No TikTok watermarks allowed" MUST NOT trigger positive brand watermark requirement!
    assert enriched.requires_watermark is False
    assert enriched.platform_rates_usd == {"youtube": 0.0, "instagram": 2.5, "tiktok": 1.8}

    # Once creator is approved (`canSubmit: True`), `requires_pre_approval` clears
    detail["data"]["access"]["canSubmit"] = True
    approved_camp = compliance.enrich_campaign_from_cr_api(base, detail, terms, intake)
    assert approved_camp.requires_pre_approval is False


def test_watermark_sound_analytics_and_account_gating_rules():
    wm_camp = Campaign(
        id="cr-wm",
        source="contentrewards",
        url="https://contentrewards.com/c/cr-wm",
        title="Brand Logo Campaign",
        brief_text="You must include our watermark visible throughout the entire clip. Add 'Neon Night' sound and mute original audio. Upload a screen recording of your IG analytics and put our link in your bio.",
        min_followers=2500,
        platform_rates_usd={"youtube": 0.0, "instagram": 2.0},
        platforms=["youtube", "instagram"],
    )
    yt_acct = Account(id="yt1", platform="youtube", handle="@yt1", profile_dir="profiles/yt1", niche="gaming")
    ig_small = Account(id="ig1", platform="instagram", handle="@ig1", profile_dir="profiles/ig1", niche="gaming")

    v_yt = compliance.check_campaign_for_account(wm_camp, yt_acct, follower_count=5000)
    assert "platform_rate_zero:youtube" in v_yt
    assert "must_use_provided_sound" in v_yt
    assert "requires_watermark" in v_yt
    assert "requires_manual_analytics_or_bio" in v_yt

    v_ig_small = compliance.check_campaign_for_account(wm_camp, ig_small, follower_count=1200)
    assert "min_followers_unmet:1200<2500" in v_ig_small
    assert "platform_rate_zero:instagram" not in v_ig_small

    # Intake closed / creatorMaxReached / paused
    closed_camp = Campaign(
        id="cr-closed",
        source="contentrewards",
        url="https://contentrewards.com/c/cr-closed",
        title="Closed Campaign",
        platforms=["instagram"],
        platform_rates_usd={"instagram": 2.0},
        intake_open=False,
        creator_max_reached=True,
    )
    v_closed = compliance.check_campaign_for_account(closed_camp, ig_small, follower_count=5000)
    assert "intake_closed" in v_closed
    assert "creator_max_reached" in v_closed


def test_trollheim_zero_dollar_youtube_blocked_while_two_dollar_instagram_posts(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)
    trollheim = Campaign(
        id="cr-trollheim",
        source="contentrewards",
        url="https://contentrewards.com/c/cr-trollheim",
        title="TROLLHEIM Gaming Clips",
        kind="clipping",
        brief_text="Post funny gaming moments with #Trollheim.",
        required_tags=["#Trollheim"],
        platforms=["youtube", "instagram"],
        cpm_by_platform={"youtube": 0.0, "instagram": 2.0},
        platform_rates_usd={"youtube": 0.0, "instagram": 2.0},
        status="joined",
    )
    db.upsert_campaign(conn, trollheim)
    memberrules.store(conn, trollheim.id, trollheim.brief_text, NOW)

    mp4 = tmp_path / "trollheim_clip.mp4"
    _fake_mp4_with_tkhd(mp4, 1080, 1920)
    conn.execute(
        "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
        ("sha-troll", trollheim.id, str(mp4) + ".src", iso(NOW)),
    )
    rec = ClipRecord.from_dict({
        "id": "clip-troll-1",
        "campaign_id": trollheim.id,
        "source_sha256": "sha-troll",
        "path": str(mp4),
        "duration_s": 34.0,
        "caption_text": "Nobody expected that co-op betrayal\n\n#Trollheim #gaming",
        "hashtags": ["#Trollheim", "#gaming"],
        "title": "Nobody expected that co-op betrayal",
        "best_platform": "youtube",
        "originality": ["context_card"],
        "score": 0.92,
    })
    clip_dict = rec.to_dict()
    clip_dict["layers"] = ["context_card"]
    ev_path = mp4.with_suffix(".evidence.json")
    ev_path.write_text(json.dumps({"layers": [{"role": "context_card", "text": "Co-op betrayal", "adds_info": True}], "added_value_ratio": 0.5}), encoding="utf-8")
    conn.execute(
        "INSERT INTO clips(id, campaign_id, source_sha256, path, score, status, json, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (rec.id, trollheim.id, rec.source_sha256, rec.path, rec.score, "ready", json.dumps(clip_dict), iso(NOW)),
    )
    conn.commit()

    yt_acct = cfg.accounts[0]  # yt_gaming
    ig_acct = cfg.accounts[1]  # ig_gaming

    yt_offered, yt_stats = loop.scan_clips(conn, yt_acct, NOW)
    assert yt_offered == []
    assert yt_stats["wrong_platform"] == 1

    ig_offered, ig_stats = loop.scan_clips(conn, ig_acct, NOW)
    assert len(ig_offered) == 1
    assert ig_offered[0][1].id == "clip-troll-1"
    conn.close()


# ---------------------------------------------------------------------------
# 4. Cross-Niche #music Prevention, Third-Person Summary Rewrite & Music-Mode Ban
# ---------------------------------------------------------------------------
def test_cross_niche_podcast_founder_ai_campaigns_never_get_music_hashtags():
    camp = Campaign(
        id="cr-pod-ai",
        source="contentrewards",
        url="https://contentrewards.com/c/cr-pod-ai",
        title="Silicon Valley Founder Interview",
        kind="clipping",
        brief_text="Clip the sharpest AI and startup insights from the speaker interview.",
        platforms=["instagram", "youtube"],
        required_tags=["#FounderTalk"],
    )
    entry = {
        "layers": [{"role": "context_card", "text": "Why speed beats perfection"}],
        "hook_overlay": {"text": "SPEED BEATS PERFECTION EVERY TIME"},
    }
    score = {"summary": "One speaker asks whether AI will replace junior engineers"}

    for plat in ("instagram", "youtube"):
        out = clip.caption_for_entry(entry, score, camp, plat, niche="music and podcasts")
        tags_lower = {t.lower() for t in out["hashtags"]}
        assert "#foundertalk" in tags_lower
        assert tags_lower & {"#music", "#livemusic", "#newmusic", "#musicclips"} == set()
        if plat == "instagram":
            assert len(tags_lower) <= 5 and "#ad" in tags_lower and out["caption"].startswith("#ad ")
            assert tags_lower & {"#ai", "#startups", "#vc"}
        else:
            assert tags_lower & {"#podcast", "#podcastclips", "#interview"}
        # Hook line and title must use the clean overlay / rewritten hook, never "One speaker asks..."
        assert "one speaker asks" not in out["caption"].lower()
        assert "one speaker asks" not in out["title"].lower()
        assert out["title"] == "Speed beats perfection every time"


def test_third_person_summary_rewrites_without_overlay():
    assert is_third_person_summary("One speaker asks whether AI will replace junior engineers")
    assert rewrite_third_person_summary("One speaker asks whether AI will replace junior engineers") == (
        "Will AI replace junior engineers?"
    )
    assert rewrite_third_person_summary("The speaker explains that 90% of startups die from slow execution") == (
        "90% of startups die from slow execution"
    )
    assert rewrite_third_person_summary("A host lays out why distribution beats product every single time") == (
        "Why distribution beats product every single time"
    )


def test_music_mode_only_allowed_for_kind_music_and_build_options_sets_action_fallback(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)

    gaming_camp = Campaign(
        id="cr-game",
        source="contentrewards",
        url="https://contentrewards.com/c/cr-game",
        title="Esports Gaming Stream Highlights",
        kind="clipping",
        brief_text="Clip gaming clutch plays. 30-60 seconds.",
    )
    music_camp = Campaign(
        id="cr-song",
        source="contentrewards",
        url="https://contentrewards.com/c/cr-song",
        title="Official Song Promo",
        kind="music",
        brief_text="Use official song.",
    )

    assert clip.music_ok(gaming_camp) is False
    assert clip.music_ok(music_camp) is True

    gaming_opts = clip.build_options(conn, cfg, gaming_camp)
    assert gaming_opts["no_speech_fallback"] == "action"
    assert gaming_opts["min_length_s"] == 30.0
    assert gaming_opts["max_length_s"] == 60.0

    music_opts = clip.build_options(conn, cfg, music_camp)
    assert music_opts["no_speech_fallback"] == "music"
    assert music_opts["no_speech_fallback"] != "action"
    assert music_opts["music_video"] is True
    assert not music_opts.get("action_text_from_frames")

    # Old binary producing a music-mode entry on a gaming campaign gets dropped by split_entries
    entries = [
        {"clip": 0, "hook_overlay": {"text": "WAIT UNTIL THE BASS HITS"}},
        {"clip": 1, "hook_overlay": {"text": "INSANE 1V4 CLUTCH"}},
    ]
    scores = [
        {"mode": "music", "summary": "Music moment: bass drop"},
        {"mode": "speech", "summary": "He clutches a 1v4 round with one bullet left"},
    ]
    kept, dropped = clip.split_entries(entries, gaming_camp, scores)
    assert len(kept) == 1 and kept[0]["clip"] == 1
    assert len(dropped) == 1 and dropped[0]["clip"] == 0
    conn.close()


# ---------------------------------------------------------------------------
# 5. Clip & Caption Compliance + quarantine_noncompliant_ready_clips + CLI
# ---------------------------------------------------------------------------
def test_check_clip_and_caption_compliance_catches_music_phrases_meta_leaks_duration_square_and_missing_tags(tmp_path):
    camp = Campaign(
        id="cr-strict",
        source="contentrewards",
        url="https://contentrewards.com/c/cr-strict",
        title="Founder Keynote Clipping",
        kind="clipping",
        brief_text="Clips must be 30–60s. Tag @keynotehost and #KeynoteClips.",
        min_length_s=30.0,
        max_length_s=60.0,
        required_tags=["#KeynoteClips"],
        required_mentions=["@keynotehost"],
        platforms=["instagram"],
    )

    square_mp4 = _fake_mp4_with_tkhd(tmp_path / "square.mp4", 720, 720)
    bad_meta = {
        "path": str(square_mp4),
        "duration_s": 19.5,
        "mode": "music",
        "hook_overlay": {"text": "WAIT UNTIL THE BASS HITS"},
        "context_card": {"text": "From the source show for this campaign according to the video title"},
    }
    bad_bundle = {"caption": "One speaker asks whether this works #podcast", "hashtags": ["#podcast"], "title": "Clip"}

    v = compliance.check_clip_and_caption_compliance(camp, bad_meta, bad_bundle, "instagram")
    assert "music_mode_on_non_music_campaign" in v
    assert "music_phrase_on_non_music_campaign:wait until the bass hits" in v
    assert "meta_prompt_leak:source show for this campaign" in v
    assert "meta_prompt_leak:according to the video title" in v
    assert "meta_prompt_leak:one speaker asks" in v
    assert any(r.startswith("duration_below_min:") for r in v)
    assert "non_vertical_aspect_ratio:720x720" in v
    assert "missing_required_tag:#KeynoteClips" in v
    assert "missing_required_mention:@keynotehost" in v


def test_quarantine_noncompliant_ready_clips_and_audit_ready_cli(tmp_path, capsys):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)

    camp = Campaign(
        id="cr-audit",
        source="contentrewards",
        url="https://contentrewards.com/c/cr-audit",
        title="Startup Podcast Clips",
        kind="clipping",
        brief_text="30-60s vertical clips only. Must use #StartupPod and @startuphost.",
        min_length_s=30.0,
        max_length_s=60.0,
        required_tags=["#StartupPod"],
        required_mentions=["@startuphost"],
        platforms=["instagram"],
        status="joined",
    )
    db.upsert_campaign(conn, camp)
    conn.execute(
        "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
        ("sha-audit", camp.id, str(tmp_path / "src.mp4"), iso(NOW)),
    )

    good_mp4 = _fake_mp4_with_tkhd(tmp_path / "good_vert.mp4", 1080, 1920)
    bad_mp4 = _fake_mp4_with_tkhd(tmp_path / "bad_square.mp4", 720, 720)

    good_json = {
        "id": "clip-good",
        "campaign_id": camp.id,
        "source_sha256": "sha-audit",
        "path": str(good_mp4),
        "duration_s": 42.0,
        "caption_text": "Why most MVPs launch two months too late @startuphost\n\n#StartupPod #podcast",
        "hashtags": ["#StartupPod", "#podcast"],
        "title": "Why most MVPs launch two months too late",
        "layers": ["context_card"],
    }
    bad_music_json = {
        "id": "clip-bad-bass",
        "campaign_id": camp.id,
        "source_sha256": "sha-audit",
        "path": str(good_mp4),
        "duration_s": 22.0,
        "mode": "music",
        "hook_overlay": {"text": "WAIT UNTIL THE BASS HITS"},
        "caption_text": "WAIT UNTIL THE BASS HITS\n\n#music #livemusic",
        "hashtags": ["#music", "#livemusic"],
        "title": "WAIT UNTIL THE BASS HITS",
        "layers": ["context_card"],
    }
    bad_leak_json = {
        "id": "clip-bad-leak",
        "campaign_id": camp.id,
        "source_sha256": "sha-audit",
        "path": str(bad_mp4),
        "duration_s": 38.0,
        "context_card": {"text": "Intended for a podcast campaign from the source show for this campaign"},
        "caption_text": "The host lays out the roadmap @startuphost\n\n#StartupPod",
        "hashtags": ["#StartupPod"],
        "title": "The host lays out the roadmap",
        "layers": ["context_card"],
    }

    for cid, payload in (("clip-good", good_json), ("clip-bad-bass", bad_music_json), ("clip-bad-leak", bad_leak_json)):
        conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, score, status, json, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (cid, camp.id, "sha-audit", payload["path"], 0.85, "ready", json.dumps(payload), iso(NOW)),
        )
    conn.commit()
    conn.close()

    # Dry-run CLI (`autoclip audit-ready` without --apply) previews without mutating
    rc_preview = cli.main(["--home", str(cfg.home), "audit-ready", "--json"])
    assert rc_preview == 0
    preview_data = json.loads(capsys.readouterr().out)
    assert preview_data["checked"] == 3
    assert preview_data["quarantined"] == 2
    assert preview_data["kept"] == 1
    assert preview_data["applied"] is False

    # Apply CLI (`autoclip audit-ready --apply`) marks defective clips as `excluded` with `exclude_reason` in clips.json
    rc_apply = cli.main(["--home", str(cfg.home), "audit-ready", "--apply", "--json"])
    assert rc_apply == 0
    apply_data = json.loads(capsys.readouterr().out)
    assert apply_data["quarantined"] == 2
    assert apply_data["applied"] is True

    conn = db.connect(cfg)
    statuses = {
        r["id"]: (r["status"], json.loads(r["json"]).get("exclude_reason", ""))
        for r in conn.execute("SELECT id, status, json FROM clips").fetchall()
    }
    conn.close()

    assert statuses["clip-good"][0] == "ready"
    assert statuses["clip-good"][1] == ""

    assert statuses["clip-bad-bass"][0] == "excluded"
    assert "music_mode_on_non_music_campaign" in statuses["clip-bad-bass"][1]
    assert "duration_below_min" in statuses["clip-bad-bass"][1]

    assert statuses["clip-bad-leak"][0] == "excluded"
    assert "meta_prompt_leak" in statuses["clip-bad-leak"][1]
    assert "non_vertical_aspect_ratio:720x720" in statuses["clip-bad-leak"][1]

    # Also verify `autoclip report-earnings --json` CLI works cleanly
    rc_rep = cli.main(["--home", str(cfg.home), "report-earnings", "--json"])
    assert rc_rep == 0
    rep_json = json.loads(capsys.readouterr().out)
    assert rep_json["total_submissions"] == 0


def test_pre_clip_pick_heavy_job_skips_campaign_when_all_lane_accounts_fail_compliance(tmp_path):
    # Only YouTube account configured, and campaign pays $0 on YouTube -> pre-clip heavy job skips it!
    yt_only_cfg = _make_cfg(
        tmp_path,
        accounts=[Account(id="yt_gaming", platform="youtube", handle="@ytgamer", profile_dir="profiles/yt_gaming", niche="gaming")],
    )
    conn = db.connect(yt_only_cfg)
    zero_yt_camp = Campaign(
        id="cr-zero-yt",
        source="contentrewards",
        url="https://contentrewards.com/c/cr-zero-yt",
        title="Esports Gaming Clips",
        kind="clipping",
        brief_text="Clip gaming highlights.",
        platforms=["youtube", "instagram"],
        cpm_by_platform={"youtube": 0.0, "instagram": 2.0},
        platform_rates_usd={"youtube": 0.0, "instagram": 2.0},
        score=0.95,
        status="open",
    )
    db.upsert_campaign(conn, zero_yt_camp)
    job = loop.pick_heavy_job(conn, yt_only_cfg, NOW)
    assert job is None
    conn.close()


def test_track_run_invokes_sync_contentrewards_safely_without_profile(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)
    stats = track.run(conn, cfg)
    assert stats["rows_csv"] == 0
    assert (cfg.logs_dir / "earnings.csv").is_file()
    conn.close()
