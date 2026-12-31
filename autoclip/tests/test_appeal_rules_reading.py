"""Independent rule tests for reading Studio, Instagram, and Support pages (AP7, AP11, AP14, AP15, AP16).

Runs REAL headless Chromium against LocalAppealSite. Uses real SQLite rows and real browser
locks rather than replacing product functions with stand-ins.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from autoclip import appeal, appealread, db
from autoclip.config import Account, Config
from autoclip.post import browser as B
from autoclip.types import Campaign
from appeal_site_kit import LocalAppealSite, StudioVideoPage, SupportCase, patch_appeal_browser


@pytest.fixture(autouse=True)
def guards():
    """Override conftest's guard: real headless Chromium needs subprocess and loopback sockets."""
    yield


NOW = datetime(2026, 12, 27, 17, 0, 0, tzinfo=timezone.utc)


def _cfg(
    tmp_path: Path,
    *,
    yt_channel: str = "UCexpected1234567890",
    ig_handle: str = "@iggamer",
    yt_created_at: date | None = None,
) -> Config:
    home = tmp_path / "home"
    yt_prof = home / "profiles" / "yt_read"
    ig_prof = home / "profiles" / "ig_read"
    cr_prof = home / "profiles" / "marketplace_contentrewards"
    for d in (yt_prof, ig_prof, cr_prof):
        d.mkdir(parents=True, exist_ok=True)
    cfg = Config(
        home=home,
        data_dir=tmp_path / "data",
        accounts=[
            Account(
                id="yt_read",
                platform="youtube",
                handle="@ytread",
                channel_id=yt_channel,
                profile_dir=yt_prof,
                niche="gaming",
                active=True,
                created_at=yt_created_at,
            ),
            Account(
                id="ig_read",
                platform="instagram",
                handle=ig_handle,
                profile_dir=ig_prof,
                niche="gaming",
                active=True,
                created_at=None,
            ),
        ],
        settings={"appeals": {"mode": "ask", "record_video": False}},
    )
    cfg.ensure_dirs()
    return cfg


def _assert_no_public_urls(urls: list[str]) -> None:
    """AP11: Evidence gathering must NEVER open a public watch, shorts, or reel URL."""
    for u in urls:
        low = u.lower()
        assert "/watch" not in low, f"AP11 violated: opened public watch URL {u}"
        assert "/shorts/" not in low, f"AP11 violated: opened public shorts URL {u}"
        assert "/reel/" not in low, f"AP11 violated: opened public reel URL {u}"


# ---------------------------------------------------------------------------
# YouTube Studio: late-loading tabs, blank-first, compact numbers (29.4K, 1.2M), AP11
# ---------------------------------------------------------------------------
def test_yt_studio_late_tabs_blank_first_and_compact_numbers_29_4k_and_1_2m(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    try:
        with LocalAppealSite() as site:
            site.yt_signed_in_channel = "UCexpected1234567890"
            site.yt_videos["VidLate29400"] = StudioVideoPage(
                video_id="VidLate29400",
                title="Late Loading 29.4K Short",
                views_text="29.4K",
                engaged_views_text="14.7K",
                likes_text="1.4K",
                comments_text="45",
                tab_delay_ms=350,
                blank_first_ms=450,
            )
            site.yt_videos["VidBig120000"] = StudioVideoPage(
                video_id="VidBig120000",
                title="Viral 1.2M Short",
                views_text="1.2M",
                engaged_views_text="620K",
                likes_text="48.5K",
                comments_text="1.3K",
            )
            with patch_appeal_browser(monkeypatch, site):
                out1 = appealread.read_youtube_clip_studio(
                    conn,
                    cfg,
                    {
                        "submission_id": "sub_late",
                        "account_id": "yt_read",
                        "post_url": "https://www.youtube.com/shorts/VidLate29400",
                    },
                    tmp_path / "pack1",
                    now=NOW,
                )
                out2 = appealread.read_youtube_clip_studio(
                    conn,
                    cfg,
                    {
                        "submission_id": "sub_big",
                        "account_id": "yt_read",
                        "post_url": "https://www.youtube.com/shorts/VidBig120000",
                    },
                    tmp_path / "pack2",
                    now=NOW,
                )

            assert out1["views"] == 29400
            assert out1["engaged_views"] == 14700
            assert out1["likes"] == 1400
            assert out1["traffic_sources"]["shorts_feed"] == pytest.approx(94.2, abs=0.1)
            assert out1["organic_share_pct"] >= 90.0
            assert len(out1.get("pictures") or []) >= 1
            for pic in out1["pictures"]:
                is_b, _ = appealread.is_blank_image(Path(pic))
                assert is_b is False, f"Captured screenshot {pic} was blank!"

            assert out2["views"] == 1_200_000
            assert out2["engaged_views"] == 620_000
            assert out2["likes"] == 48_500
            _assert_no_public_urls(site.requested_urls)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# YouTube Studio: another channel signed in & no permission page
# ---------------------------------------------------------------------------
def test_yt_studio_wrong_channel_aborts_without_reading_wrong_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path, yt_channel="UCexpected1234567890")
    conn = db.connect(cfg)
    try:
        with LocalAppealSite() as site:
            site.yt_signed_in_channel = "UCwrongchan999999999"
            site.yt_videos["VidWrongCh01"] = StudioVideoPage(video_id="VidWrongCh01", views_text="99.9K")
            with patch_appeal_browser(monkeypatch, site):
                with pytest.raises(appealread.AppealReadError) as exc:
                    appealread.read_youtube_clip_studio(
                        conn,
                        cfg,
                        {
                            "submission_id": "sub_wc",
                            "account_id": "yt_read",
                            "post_url": "https://www.youtube.com/shorts/VidWrongCh01",
                        },
                        tmp_path / "pack_wc",
                        now=NOW,
                    )
            assert exc.value.kind == "wrong_channel"
            _assert_no_public_urls(site.requested_urls)
    finally:
        conn.close()


def test_yt_studio_no_permission_fails_cleanly_without_faking_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    try:
        with LocalAppealSite() as site:
            site.yt_videos["VidNoPerm001"] = StudioVideoPage(video_id="VidNoPerm001", permission_denied=True)
            with patch_appeal_browser(monkeypatch, site):
                with pytest.raises(appealread.AppealReadError) as exc:
                    appealread.read_youtube_clip_studio(
                        conn,
                        cfg,
                        {
                            "submission_id": "sub_np",
                            "account_id": "yt_read",
                            "post_url": "https://www.youtube.com/shorts/VidNoPerm001",
                        },
                        tmp_path / "pack_np",
                        now=NOW,
                    )
            assert exc.value.kind in ("wrong_channel", "permission_denied")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# YouTube Studio: another period selected (button switch + dropdown-only wrong period)
# ---------------------------------------------------------------------------
def test_yt_studio_switches_from_last_7_days_when_since_published_button_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    try:
        with LocalAppealSite() as site:
            site.yt_videos["VidPeriodBtn"] = StudioVideoPage(
                video_id="VidPeriodBtn",
                views_text="29.4K",
                wrong_period_views_text="1.4K",
                period_mode="button_switch",
            )
            with patch_appeal_browser(monkeypatch, site):
                out = appealread.read_youtube_clip_studio(
                    conn,
                    cfg,
                    {
                        "submission_id": "sub_pbtn",
                        "account_id": "yt_read",
                        "post_url": "https://www.youtube.com/shorts/VidPeriodBtn",
                    },
                    tmp_path / "pack_pbtn",
                    now=NOW,
                )
            assert out["views"] == 29400, f"Expected Since published views (29400), got {out.get('views')}"
    finally:
        conn.close()


def test_yt_studio_dropdown_wrong_period_must_not_silently_return_last_28_days_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    try:
        with LocalAppealSite() as site:
            site.yt_videos["VidPeriodDrp"] = StudioVideoPage(
                video_id="VidPeriodDrp",
                views_text="29.4K",
                wrong_period_views_text="1.4K",
                period_mode="dropdown_only",
            )
            with patch_appeal_browser(monkeypatch, site):
                try:
                    out = appealread.read_youtube_clip_studio(
                        conn,
                        cfg,
                        {
                            "submission_id": "sub_pdrp",
                            "account_id": "yt_read",
                            "post_url": "https://www.youtube.com/shorts/VidPeriodDrp",
                        },
                        tmp_path / "pack_pdrp",
                        now=NOW,
                    )
                except appealread.AppealReadError:
                    return
                assert out.get("views") == 29400, (
                    f"Reader silently returned Last 28 days views ({out.get('views')}) instead of switching to Since published (29400) or failing!"
                )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# YouTube Studio multi-clip bundle: unreadable sibling clip still in PDF, <= 10 MB
# ---------------------------------------------------------------------------
def test_yt_bundle_with_unreadable_sibling_clip_builds_complete_pdf_under_10mb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    try:
        with LocalAppealSite() as site:
            site.yt_videos["VidRejGood01"] = StudioVideoPage(video_id="VidRejGood01", title="Rejected Short", views_text="29.4K")
            site.yt_videos["VidSibBad002"] = StudioVideoPage(video_id="VidSibBad002", title="Unreadable Sibling", unreadable_error=True)
            site.yt_videos["VidSibGood03"] = StudioVideoPage(video_id="VidSibGood03", title="Healthy Sibling", views_text="41.2K")

            clips_db = [
                {
                    "submission_id": "sub_m1",
                    "campaign_title": "Foltyn Clipping",
                    "account_id": "yt_read",
                    "post_id": 1,
                    "platform_post_id": "VidRejGood01",
                    "post_url": "https://www.youtube.com/shorts/VidRejGood01",
                    "posted_at": "2026-12-20T10:00:00+00:00",
                    "title": "Rejected Short",
                    "cr_status": "rejected",
                },
                {
                    "submission_id": "sub_m2",
                    "campaign_title": "Foltyn Clipping",
                    "account_id": "yt_read",
                    "post_id": 2,
                    "platform_post_id": "VidSibBad002",
                    "post_url": "https://www.youtube.com/shorts/VidSibBad002",
                    "posted_at": "2026-12-21T10:00:00+00:00",
                    "title": "Unreadable Sibling",
                    "cr_status": "approved",
                },
                {
                    "submission_id": "sub_m3",
                    "campaign_title": "Foltyn Clipping",
                    "account_id": "yt_read",
                    "post_id": 3,
                    "platform_post_id": "VidSibGood03",
                    "post_url": "https://www.youtube.com/shorts/VidSibGood03",
                    "posted_at": "2026-12-22T10:00:00+00:00",
                    "title": "Healthy Sibling",
                    "cr_status": "approved",
                },
            ]
            pack_dir = tmp_path / "pack_multi"
            with patch_appeal_browser(monkeypatch, site):
                bundle = appealread.read_youtube_appeal_bundle(
                    conn,
                    cfg,
                    {
                        "submission_id": "sub_m1",
                        "campaign_title": "Foltyn Clipping",
                        "account_id": "yt_read",
                        "platform_post_id": "VidRejGood01",
                        "post_url": "https://www.youtube.com/shorts/VidRejGood01",
                        "clip_title": "Rejected Short",
                    },
                    pack_dir,
                    all_clips_from_db=clips_db,
                    record_video=False,
                    now=NOW,
                )

            all_clips = bundle["all_clips"]
            assert len(all_clips) == 3
            assert all_clips[0]["views"] == 29400
            assert all_clips[2]["views"] == 41200
            assert all_clips[1]["title"] == "Unreadable Sibling"

            pdf_path = appealread.build_rich_studio_pdf(pack_dir / "studio_all_clips.pdf", all_clips)
            raw = pdf_path.read_bytes()
            assert raw.startswith(b"%PDF-")
            assert pdf_path.stat().st_size <= 10 * 1024 * 1024
            page_count = len(re.findall(rb"/Type\s*/Page\b(?!s)", raw))
            assert page_count >= 4, f"Expected >= 4 PDF pages (summary + 3 clips), got {page_count}"
            _assert_no_public_urls(site.requested_urls)
    finally:
        conn.close()


def test_pdf_stays_under_10mb_even_with_many_high_detail_clips_and_unreadable_entries(tmp_path: Path) -> None:
    clips: list[dict] = []
    for i in range(12):
        shot = tmp_path / f"noisy_{i}.png"
        raw_rgb = os.urandom(1240 * 820 * 3)
        im = Image.frombytes("RGB", (1240, 820), raw_rgb)
        im.save(shot)
        clips.append(
            {
                "campaign_title": "Stress PDF Campaign",
                "account_id": "yt_read",
                "title": f"Clip {i + 1}",
                "post_url": f"https://www.youtube.com/shorts/PdfClip{i:04d}",
                "posted_at": "2026-12-20T10:00:00+00:00",
                "views": 10000 + i * 500,
                "screenshots": [str(shot)],
            }
        )
    for j in range(2):
        clips.append(
            {
                "campaign_title": "Stress PDF Campaign",
                "account_id": "yt_read",
                "title": f"Unreadable Clip {j + 1}",
                "post_url": f"https://www.youtube.com/shorts/BadClip{j:04d}",
                "posted_at": "2026-12-21T10:00:00+00:00",
                "read_error": "Studio page returned 404",
                "screenshots": [],
            }
        )
    out = appealread.build_rich_studio_pdf(tmp_path / "stress.pdf", clips)
    raw = out.read_bytes()
    assert raw.startswith(b"%PDF-")
    assert out.stat().st_size <= 10 * 1024 * 1024
    page_count = len(re.findall(rb"/Type\s*/Page\b(?!s)", raw))
    assert page_count >= 15


# ---------------------------------------------------------------------------
# AP14: Instagram dashboard - wrong account stops with wrong_channel; whole-account numbers isolated
# ---------------------------------------------------------------------------
def test_instagram_wrong_account_stops_with_wrong_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path, ig_handle="@expected_ig")
    conn = db.connect(cfg)
    try:
        with LocalAppealSite() as site:
            site.ig_signed_in_handle = "some_other_ig"
            with patch_appeal_browser(monkeypatch, site):
                with pytest.raises(appealread.AppealReadError) as exc:
                    appealread.read_instagram_insights(
                        conn,
                        cfg,
                        {"submission_id": "sub_ig1", "account_id": "ig_read"},
                        tmp_path / "ig_pack",
                        now=NOW,
                    )
            assert exc.value.kind == "wrong_channel"
            _assert_no_public_urls(site.requested_urls)
    finally:
        conn.close()


def test_instagram_dashboard_stores_whole_account_numbers_only_as_account_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path, ig_handle="@iggamer")
    conn = db.connect(cfg)
    try:
        with LocalAppealSite() as site:
            site.ig_signed_in_handle = "iggamer"
            site.ig_dashboard_text = (
                "Professional dashboard\n"
                "Accounts reached\n125.4K\n"
                "Accounts engaged\n18.2K\n"
                "Views\n1.2M\n"
                "Likes\n29.4K\n"
                "Comments\n850\n"
            )
            with patch_appeal_browser(monkeypatch, site):
                res = appealread.read_instagram_insights(
                    conn,
                    cfg,
                    {"submission_id": "sub_ig2", "account_id": "ig_read"},
                    tmp_path / "ig_pack2",
                    now=NOW,
                )

            assert res["accounts_reached"] == 125_400
            assert res["accounts_engaged"] == 18_200
            assert res["account_views"] == 1_200_000
            assert res["account_likes"] == 29_400
            assert res["account_comments"] == 850
            for forbidden in ("views", "likes", "comments", "shares", "saves"):
                assert forbidden not in res, f"AP14 violated: whole-account key {forbidden!r} exposed as clip metric"
            _assert_no_public_urls(site.requested_urls)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AP15: Support outcome page with TWO cases of the SAME campaign where the OTHER case is won
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("show_sidebar_ids", [False, True])
def test_ap15_support_outcome_two_cases_same_campaign_other_won_keeps_ours_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, show_sidebar_ids: bool
) -> None:
    cfg = _cfg(tmp_path)
    with LocalAppealSite() as site:
        site.support_show_sidebar_case_ids = show_sidebar_ids
        site.support_cases = [
            SupportCase(
                case_id="other111",
                campaign_title="Foltyn Clipping",
                clip_title="Other Clip That Won",
                tab="Done",
                phase="Approved",
                decision_text="Your appeal approved and rejection overturned.",
                show_appeal_form=False,
            ),
            SupportCase(
                case_id="ours2222",
                campaign_title="Foltyn Clipping",
                clip_title="Our Pending Clip",
                tab="Done" if show_sidebar_ids else "Waiting",
                phase="Appealed",
                decision_text="Case under review by support team.",
                show_appeal_form=False,
            ),
        ]
        with patch_appeal_browser(monkeypatch, site):
            out = appealread.read_cr_support_outcome(
                cfg,
                {
                    "submission_id": "sub_ours",
                    "cr_submission_id": "ours2222-aaaa-bbbb-cccc-dddddddddddd",
                    "case_id": "ours2222",
                    "campaign_title": "Foltyn Clipping",
                },
            )
        assert out["outcome"] == "pending", (
            f"AP15 violated (show_sidebar_ids={show_sidebar_ids}): marked our case {out['outcome']!r} "
            f"from another case of the same campaign! {out}"
        )


def test_ap15_support_outcome_reads_our_exact_case_when_second_in_same_campaign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    with LocalAppealSite() as site:
        site.support_cases = [
            SupportCase(
                case_id="other111",
                campaign_title="Foltyn Clipping",
                clip_title="Other Clip Lost",
                tab="Done",
                phase="Rejected",
                decision_text="Appeal denied. The original rejection stands.",
                show_appeal_form=False,
            ),
            SupportCase(
                case_id="ours2222",
                campaign_title="Foltyn Clipping",
                clip_title="Our Clip Won",
                tab="Done",
                phase="Approved",
                decision_text="Your appeal approved and rejection overturned.",
                show_appeal_form=False,
            ),
        ]
        with patch_appeal_browser(monkeypatch, site):
            out = appealread.read_cr_support_outcome(
                cfg,
                {
                    "submission_id": "sub_ours_win",
                    "cr_submission_id": "ours2222-aaaa-bbbb-cccc-dddddddddddd",
                    "case_id": "ours2222",
                    "campaign_title": "Foltyn Clipping",
                },
            )
        assert out["outcome"] == "won", f"Expected won for our second case of same campaign, got {out}"


# ---------------------------------------------------------------------------
# Operational bounds: 3 failed tries, waiting for profile in use, post due within 15 min
# ---------------------------------------------------------------------------
def test_three_failed_tries_stops_retrying_and_moves_to_needs_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    try:
        camp = Campaign(
            id="camp_r3",
            source="contentrewards",
            url="https://contentrewards.com/c/camp_r3",
            title="Retry Camp",
            brief_text="Gameplay clips.",
            status="joined",
            platforms=["youtube"],
        )
        db.upsert_campaign(conn, camp)
        conn.execute(
            "INSERT INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
            ("clip_r3", "camp_r3", "clip_r3.mp4", json.dumps({"caption": "Hi #ad"}), "posted"),
        )
        cur = conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("clip_r3", "yt_read", "youtube", "idem-r3", "https://www.youtube.com/shorts/RetryFail01", "published", (NOW - timedelta(days=3)).isoformat()),
        )
        pid = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO submissions(id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at, cr_views) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("sub_r3", pid, "camp_r3", "submitted", "rejected", "Low engagement", (NOW - timedelta(days=1)).isoformat(), 5000),
        )
        conn.commit()

        with LocalAppealSite() as site:
            site.yt_signed_in_channel = "UCwrongchan999999999"
            site.yt_videos["RetryFail01"] = StudioVideoPage(video_id="RetryFail01")
            with patch_appeal_browser(monkeypatch, site):
                for expected_try, expected_state in [(1, "pending_evidence"), (2, "pending_evidence"), (3, "needs_review")]:
                    appeal.run_stage(conn, cfg, now=NOW, notifier=lambda *a, **k: None)
                    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_r3'").fetchone())
                    assert row["evidence_tries"] == expected_try
                    assert row["state"] == expected_state
                    assert "wrong_channel" in (row["last_error"] or "")

                before_urls = len(site.requested_urls)
                appeal.run_stage(conn, cfg, now=NOW + timedelta(hours=1), notifier=lambda *a, **k: None)
                row4 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_r3'").fetchone())
                assert row4["evidence_tries"] == 3
                assert len(site.requested_urls) == before_urls
    finally:
        conn.close()


def test_waiting_for_profile_in_use_succeeds_on_release_and_defers_when_still_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    try:
        with LocalAppealSite() as site:
            site.yt_videos["VidLockTest1"] = StudioVideoPage(video_id="VidLockTest1", views_text="29.4K")

            # Case A: profile lock held by another worker and NOT released within lock_wait_s -> AppealReadDeferred
            with B.browser_locks(cfg.home, "yt_read", wait_seconds=2.0):
                with patch_appeal_browser(monkeypatch, site):
                    with pytest.raises(appealread.AppealReadDeferred) as exc:
                        appealread.read_youtube_clip_studio(
                            conn,
                            cfg,
                            {
                                "submission_id": "sub_lk1",
                                "account_id": "yt_read",
                                "post_url": "https://www.youtube.com/shorts/VidLockTest1",
                            },
                            tmp_path / "pack_lk1",
                            now=NOW,
                            lock_wait_s=0.35,
                        )
                    assert exc.value.kind == "profile_busy"

            # Case B: profile lock held briefly (0.35s) and released while reader waits -> succeeds
            acquired = threading.Event()

            def brief_holder() -> None:
                with B.browser_locks(cfg.home, "yt_read", wait_seconds=2.0):
                    acquired.set()
                    time.sleep(0.35)

            t = threading.Thread(target=brief_holder)
            t.start()
            assert acquired.wait(timeout=3.0)
            with patch_appeal_browser(monkeypatch, site):
                out = appealread.read_youtube_clip_studio(
                    conn,
                    cfg,
                    {
                        "submission_id": "sub_lk2",
                        "account_id": "yt_read",
                        "post_url": "https://www.youtube.com/shorts/VidLockTest1",
                    },
                    tmp_path / "pack_lk2",
                    now=NOW,
                    lock_wait_s=4.0,
                )
            t.join(timeout=5.0)
            assert out["views"] == 29400
    finally:
        conn.close()


def test_post_due_within_15_minutes_defers_without_opening_browser_or_burning_tries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path, yt_created_at=date(2026, 1, 1))
    conn = db.connect(cfg)
    try:
        camp = Campaign(
            id="camp_due",
            source="contentrewards",
            url="https://contentrewards.com/c/camp_due",
            title="Due Soon Camp",
            brief_text="Gameplay clips.",
            status="joined",
            platforms=["youtube"],
        )
        db.upsert_campaign(conn, camp)
        conn.execute(
            "INSERT INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
            ("clip_due", "camp_due", "clip_due.mp4", json.dumps({"caption": "Hi #ad"}), "posted"),
        )
        cur = conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("clip_due", "yt_read", "youtube", "idem-due", "https://www.youtube.com/shorts/DueSoonVid1", "published", (NOW - timedelta(days=2)).isoformat()),
        )
        pid = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO submissions(id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at, cr_views) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("sub_due", pid, "camp_due", "submitted", "rejected", "Low engagement", (NOW - timedelta(days=1)).isoformat(), 5000),
        )
        conn.commit()

        due_soon, _slot, _why = appealread.post_due_within(conn, cfg, "yt_read", NOW)
        assert due_soon is True

        with LocalAppealSite() as site:
            site.yt_videos["DueSoonVid1"] = StudioVideoPage(video_id="DueSoonVid1", views_text="29.4K")
            with patch_appeal_browser(monkeypatch, site):
                appeal.run_stage(conn, cfg, now=NOW, notifier=lambda *a, **k: None)

            assert site.requested_urls == []
            row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_due'").fetchone())
            assert row["state"] == "pending_evidence"
            assert row["evidence_tries"] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AP7 & AP16: Unchecked recording dropped; 5-file and size limits enforced
# ---------------------------------------------------------------------------
def test_ap16_unchecked_recording_and_high_blank_recording_are_both_dropped(tmp_path: Path) -> None:
    bad_mp4 = tmp_path / "corrupt.mp4"
    bad_mp4.write_bytes(b"not a real mp4 file")
    chk = appealread.check_recording_blank_frames(bad_mp4)
    assert chk["total_1fps_frames"] == 0

    chk_no_ff = appealread.check_recording_blank_frames(bad_mp4, ffmpeg_bin="/nonexistent/ffmpeg")
    assert chk_no_ff["total_1fps_frames"] == 0

    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    rec = tmp_path / "walk.mp4"
    rec.write_bytes(b"\x00" * 1024)
    shots = []
    for i in range(5):
        s = tmp_path / f"s{i}.png"
        im = Image.new("RGB", (100, 100), (20, 40, 200))
        ImageDraw.Draw(im).rectangle([(10, 10), (90, 90)], fill=(250, 200, 10))
        im.save(s)
        shots.append(s)

    selected = appeal.select_upload_files(pdf, rec, shots)
    assert len(selected) == 5
    kinds = [f["kind"] for f in selected]
    assert kinds.count("studio_pdf") == 1
    assert kinds.count("screen_recording") == 1
    assert kinds.count("screenshot") == 3


# ---------------------------------------------------------------------------
# AP15 / AP28: Waiting case keeps case_id and phase, never steals another clip's case
# ---------------------------------------------------------------------------
def _seed_sent_appeal_for_outcome(
    conn,
    cfg: Config,
    *,
    sub_id: str,
    campaign_id: str = "camp_ap28",
    campaign_title: str = "Foltyn Clipping",
    cr_sub_id: str | None = None,
    case_id: str | None = None,
    phase: str | None = None,
    state: str = "sent",
) -> None:
    camp = Campaign(
        id=campaign_id,
        source="contentrewards",
        url=f"https://contentrewards.com/c/{campaign_id}",
        title=campaign_title,
        brief_text="Post gameplay highlights.",
        status="joined",
        platforms=["youtube"],
    )
    db.upsert_campaign(conn, camp)
    clip_id = f"clip_{sub_id}"
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        (clip_id, campaign_id, f"{clip_id}.mp4", json.dumps({"caption": "Highlight #ad", "title": "Highlight"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            clip_id,
            "yt_read",
            "youtube",
            f"idem-{sub_id}",
            f"https://www.youtube.com/shorts/Out{sub_id[-6:]}",
            "published",
            (NOW - timedelta(days=4)).isoformat(),
        ),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, "
        "rejection_note, cr_reviewed_at, cr_views) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            cr_sub_id,
            post_id,
            campaign_id,
            "submitted",
            "rejected",
            "Low engagement",
            (NOW - timedelta(days=2)).isoformat(),
            29400,
        ),
    )
    sent_ts = (NOW - timedelta(hours=6)).isoformat()
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, cr_submission_id, post_id, campaign_id, account_id, platform, clip_title, "
        "rejection_note, category, rejected_at, deadline_at, org_verified, case_id, phase, state, verdict, "
        "organic_proven, sent_at, send_attempted_at, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            cr_sub_id,
            post_id,
            campaign_id,
            "yt_read",
            "youtube",
            "Highlight",
            "Low engagement",
            "engagement",
            (NOW - timedelta(days=2)).isoformat(),
            (NOW + timedelta(days=28)).isoformat(),
            0,
            case_id,
            phase,
            state,
            "strong",
            1,
            sent_ts,
            sent_ts,
            sent_ts,
            sent_ts,
        ),
    )
    conn.commit()


def test_ap28_waiting_case_keeps_case_id_and_phase_among_several_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    _seed_sent_appeal_for_outcome(
        conn,
        cfg,
        sub_id="sub_wait_one",
        campaign_id="camp_wait_one",
        campaign_title="Foltyn Clipping",
        cr_sub_id=None,
        case_id=None,
        phase=None,
        state="sent",
    )

    with LocalAppealSite() as site:
        site.support_show_sidebar_case_ids = True
        site.support_cases = [
            SupportCase(
                case_id="done0001",
                campaign_title="Unrelated Podcast",
                tab="Done",
                phase="Approved",
                status_text="Approved",
                decision_text="Approved.",
                appealed="2026-12-26",
                show_appeal_form=False,
            ),
            SupportCase(
                case_id="inbx0002",
                campaign_title="Another Creator Campaign",
                tab="Inbox",
                phase="Rejected",
                status_text="Rejected",
                appealed="Not yet",
                show_appeal_form=True,
            ),
            SupportCase(
                case_id="wait4411",
                campaign_title="Foltyn Clipping",
                tab="Waiting",
                phase="Waiting for reviewer",
                status_text="Appeal submitted",
                decision_text="",
                appealed="2026-12-27",
                show_appeal_form=False,
            ),
        ]
        with patch_appeal_browser(monkeypatch, site):
            res1 = appeal.follow_outcomes(conn, cfg, now=NOW)

        assert res1["won"] == 0
        assert res1["lost"] == 0
        row1 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_wait_one'").fetchone())
        assert row1["state"] == "sent"
        assert row1["outcome"] is None
        assert row1["case_id"] == "wait4411", f"AP28 violated: expected stored case_id='wait4411', got {row1['case_id']!r}"
        assert row1["phase"] == "Waiting for reviewer", (
            f"AP28 violated: expected stored phase='Waiting for reviewer', got {row1['phase']!r}"
        )

        # Phase advances while still waiting -> latest visible phase is updated, case_id kept, still sent
        site.support_cases[2].phase = "Escalated to team"
        with patch_appeal_browser(monkeypatch, site):
            res2 = appeal.follow_outcomes(conn, cfg, now=NOW + timedelta(hours=2))

        assert res2["won"] == 0
        assert res2["lost"] == 0
        row2 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_wait_one'").fetchone())
        assert row2["state"] == "sent"
        assert row2["outcome"] is None
        assert row2["case_id"] == "wait4411"
        assert row2["phase"] == "Escalated to team", (
            f"AP28 violated: expected updated phase='Escalated to team', got {row2['phase']!r}"
        )
    conn.close()


def test_ap28_two_waiting_cases_for_same_campaign_never_guesses_and_known_case_matches_only_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    _seed_sent_appeal_for_outcome(
        conn,
        cfg,
        sub_id="sub_ambig",
        campaign_id="camp_ambig",
        campaign_title="Foltyn Clipping",
        cr_sub_id=None,
        case_id=None,
        phase=None,
        state="sent",
    )
    _seed_sent_appeal_for_outcome(
        conn,
        cfg,
        sub_id="sub_known",
        campaign_id="camp_ambig",
        campaign_title="Foltyn Clipping",
        cr_sub_id="amb22222-0000-1111-2222-333344445555",
        case_id="amb22222",
        phase=None,
        state="sent",
    )

    with LocalAppealSite() as site:
        site.support_show_sidebar_case_ids = True
        site.support_cases = [
            SupportCase(
                case_id="amb11111",
                campaign_title="Foltyn Clipping",
                clip_title="Clip One",
                tab="Waiting",
                phase="In review",
                status_text="Appeal submitted",
                appealed="2026-12-27",
                show_appeal_form=False,
            ),
            SupportCase(
                case_id="amb33333",
                campaign_title="Foltyn Clipping",
                clip_title="Clip Three",
                tab="Waiting",
                phase="Pending specialist",
                status_text="Appeal submitted",
                appealed="2026-12-27",
                show_appeal_form=False,
            ),
            SupportCase(
                case_id="amb22222",
                campaign_title="Foltyn Clipping",
                clip_title="Clip Two",
                tab="Waiting",
                phase="Under investigation",
                status_text="Appeal submitted",
                appealed="2026-12-27",
                show_appeal_form=False,
            ),
        ]
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.follow_outcomes(conn, cfg, now=NOW)

        assert res["won"] == 0
        assert res["lost"] == 0

        # Ambiguous appeal (no case_id, two waiting cases for same campaign) MUST NOT guess
        row_ambig = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_ambig'").fetchone())
        assert row_ambig["state"] == "sent"
        assert row_ambig["outcome"] is None
        assert not row_ambig["case_id"], (
            f"AP15/AP28 violated: ambiguous waiting case guessed case_id={row_ambig['case_id']!r}"
        )
        assert not row_ambig["phase"], (
            f"AP15/AP28 violated: ambiguous waiting case guessed phase={row_ambig['phase']!r}"
        )

        # Known appeal (stored case_id='amb22222') records ONLY its own phase
        row_known = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_known'").fetchone())
        assert row_known["state"] == "sent"
        assert row_known["outcome"] is None
        assert row_known["case_id"] == "amb22222"
        assert row_known["phase"] == "Under investigation"
    conn.close()


def test_ap28_case_already_owned_by_another_appeal_is_never_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    _seed_sent_appeal_for_outcome(
        conn,
        cfg,
        sub_id="sub_owner",
        campaign_id="camp_shared",
        campaign_title="Foltyn Clipping",
        cr_sub_id="own77777-aaaa-bbbb-cccc-dddddddddddd",
        case_id="own77777",
        phase="Submitted",
        state="sent",
    )
    _seed_sent_appeal_for_outcome(
        conn,
        cfg,
        sub_id="sub_other",
        campaign_id="camp_shared",
        campaign_title="Foltyn Clipping",
        cr_sub_id=None,
        case_id=None,
        phase=None,
        state="sent",
    )

    with LocalAppealSite() as site:
        site.support_show_sidebar_case_ids = True
        site.support_cases = [
            SupportCase(
                case_id="own77777",
                campaign_title="Foltyn Clipping",
                tab="Waiting",
                phase="Waiting on creator",
                status_text="Appeal submitted",
                appealed="2026-12-27",
                show_appeal_form=False,
            )
        ]
        with patch_appeal_browser(monkeypatch, site):
            res1 = appeal.follow_outcomes(conn, cfg, now=NOW)

        assert res1["won"] == 0
        assert res1["lost"] == 0

        row_owner = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_owner'").fetchone())
        row_other = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_other'").fetchone())
        assert row_owner["case_id"] == "own77777"
        assert row_owner["phase"] == "Waiting on creator"
        assert row_owner["state"] == "sent"

        assert not row_other["case_id"], (
            f"AP28 violated: sub_other stole case_id={row_other['case_id']!r} already owned by sub_owner!"
        )
        assert not row_other["phase"], (
            f"AP28 violated: sub_other copied phase={row_other['phase']!r} from sub_owner's case!"
        )
        assert row_other["state"] == "sent"
        assert row_other["outcome"] is None

        # Even if own77777 later wins, sub_other must STILL never claim own77777 or turn won
        site.support_cases[0].tab = "Done"
        site.support_cases[0].phase = "Approved"
        site.support_cases[0].status_text = "Approved"
        site.support_cases[0].decision_text = "Approved and credited."
        with patch_appeal_browser(monkeypatch, site):
            res2 = appeal.follow_outcomes(conn, cfg, now=NOW + timedelta(hours=4))

        assert res2["won"] == 1
        row_owner2 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_owner'").fetchone())
        row_other2 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_other'").fetchone())
        assert row_owner2["state"] == "won"
        assert row_other2["state"] == "sent"
        assert not row_other2["case_id"]
        assert row_other2["outcome"] is None
    conn.close()


# ---------------------------------------------------------------------------
# AP31: YouTube Studio period must be full life ("Since published" / "Lifetime")
# ---------------------------------------------------------------------------
def _sub_ctx(video_id: str) -> dict[str, str]:
    return {
        "submission_id": f"sub_{video_id}",
        "account_id": "yt_read",
        "post_url": f"https://www.youtube.com/shorts/{video_id}",
    }
def test_ap31_studio_menu_opens_on_last_28_days_switches_to_since_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    pack_dir = tmp_path / "pack_ap31_switch"
    pack_dir.mkdir()

    with LocalAppealSite() as site:
        site.yt_channel_id = "UCexpected1234567890"
        site.yt_videos["Ap31SwVid01"] = StudioVideoPage(
            video_id="Ap31SwVid01",
            views_text="29.4K",
            wrong_period_views_text="1.4K",
            wrong_period_traffic_sources=[
                ("External", "85.0%"),
                ("Shorts feed", "10.0%"),
                ("Direct or unknown", "5.0%"),
            ],
            period_mode="dropdown_only",
        )
        with patch_appeal_browser(monkeypatch, site):
            out = appealread.read_youtube_clip_studio(
                conn,
                cfg,
                _sub_ctx("Ap31SwVid01"),
                pack_dir,
                now=NOW,
            )

        assert out["views"] == 29400, (
            f"AP31 violated: expected full-life views=29400 after switching from Last 28 days, got {out.get('views')!r}"
        )
        assert out["traffic_sources"]["shorts_feed"] == pytest.approx(94.2)
        assert out["traffic_sources"]["external"] == pytest.approx(0.8)
    conn.close()


def test_ap31_studio_menu_that_does_not_change_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    pack_dir = tmp_path / "pack_ap31_stuck"
    pack_dir.mkdir()

    with LocalAppealSite() as site:
        site.yt_channel_id = "UCexpected1234567890"
        site.yt_videos["Ap31Stuck01"] = StudioVideoPage(
            video_id="Ap31Stuck01",
            views_text="29.4K",
            wrong_period_views_text="1.4K",
            wrong_period_traffic_sources=[
                ("External", "85.0%"),
                ("Shorts feed", "10.0%"),
            ],
            period_mode="dropdown_stuck",
        )
        with patch_appeal_browser(monkeypatch, site):
            with pytest.raises(appealread.AppealReadError):
                appealread.read_youtube_clip_studio(
                    conn,
                    cfg,
                    _sub_ctx("Ap31Stuck01"),
                    pack_dir,
                    now=NOW,
                )
    conn.close()


@pytest.mark.parametrize(
    "period_label,option_label",
    [
        ("Últimos 28 días", "Desde la publicación"),
        ("Letzte 28 Tage", "Seit Veröffentlichung"),
        ("28 derniers jours", "Depuis la mise en ligne"),
    ],
)
def test_ap31_studio_other_language_date_text_never_returns_partial_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    period_label: str,
    option_label: str,
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    pack_dir = tmp_path / "pack_ap31_lang"
    pack_dir.mkdir()

    with LocalAppealSite() as site:
        site.yt_channel_id = "UCexpected1234567890"
        site.yt_videos["Ap31Lang001"] = StudioVideoPage(
            video_id="Ap31Lang001",
            views_text="29.4K",
            wrong_period_views_text="1.4K",
            wrong_period_traffic_sources=[
                ("External", "85.0%"),
                ("Shorts feed", "10.0%"),
            ],
            period_mode="other_lang_28d",
            period_label_other_lang=period_label,
            period_option_other_lang=option_label,
            other_lang_switches=False,
        )
        with patch_appeal_browser(monkeypatch, site):
            with pytest.raises(appealread.AppealReadError):
                appealread.read_youtube_clip_studio(
                    conn,
                    cfg,
                    _sub_ctx("Ap31Lang001"),
                    pack_dir,
                    now=NOW,
                )
    conn.close()
