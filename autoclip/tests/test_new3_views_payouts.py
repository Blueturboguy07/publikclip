"""Specification-derived tests for bot Views, Truthful Payouts, and Gentle Refresh (VW1-VW9).

Sources: autoclip/docs/INVARIANTS.md (Views, truthful payouts and gentle refresh, VW1-VW9).
Fixed Hypothesis seed: 20261228.
"""
from __future__ import annotations

import csv
import http.server
import json
import math
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hypothesis import HealthCheck, assume, given, seed, settings
from hypothesis import strategies as st

from autoclip import appbridge, appdata, config, db, payout, remote, report_earnings, track
from autoclip.types import Campaign, ClipRecord

# Capture real OS primitives at import time (before conftest.guards patches them)
# so local-only tests can talk strictly to 127.0.0.1 loopback servers or spawn
# local Python worker subprocesses while keeping all external network blocked.
_REAL_POPEN = subprocess.Popen
_REAL_CONNECT = socket.socket.connect
_REAL_CREATE_CONN = socket.create_connection
_REAL_GETADDRINFO = socket.getaddrinfo


@contextmanager
def _allow_loopback_only(monkeypatch):
    """Allow socket connections ONLY to 127.0.0.1 / localhost; keep all remote hosts blocked."""
    def _checked_connect(self, addr):
        host = addr[0] if isinstance(addr, tuple) and addr else ""
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise OSError(f"external network blocked in test: {addr!r}")
        return _REAL_CONNECT(self, addr)

    def _checked_create(addr, *a, **k):
        host = addr[0] if isinstance(addr, tuple) and addr else ""
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise OSError(f"external network blocked in test: {addr!r}")
        return _REAL_CREATE_CONN(addr, *a, **k)

    def _checked_getaddrinfo(host, port, *a, **k):
        if host not in ("127.0.0.1", "localhost", "::1", None):
            raise OSError(f"external DNS blocked in test: {host!r}")
        return _REAL_GETADDRINFO(host, port, *a, **k)

    monkeypatch.setattr(socket.socket, "connect", _checked_connect)
    monkeypatch.setattr(socket, "create_connection", _checked_create)
    monkeypatch.setattr(socket, "getaddrinfo", _checked_getaddrinfo)
    yield


def _utc(offset_s: float = 0.0) -> datetime:
    return datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc) + timedelta(seconds=offset_s)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_campaign(
    cid: str = "camp_1",
    *,
    rate: float = 2.0,
    min_views: int = 0,
    min_clip_views: int | None = None,
    min_payout_usd: float | None = None,
    min_payout_by_platform: dict[str, float] | None = None,
    max_payout_per_clip: float | None = None,
    fee_pct: float | None = None,
    platforms: list[str] | None = None,
    country_rates: dict[str, float] | None = None,
) -> Campaign:
    plats = platforms or ["youtube", "tiktok", "instagram"]
    inputs: dict = {}
    if min_clip_views is not None:
        inputs["min_clip_views"] = min_clip_views
    if min_payout_usd is not None:
        inputs["min_payout_usd"] = min_payout_usd
    if min_payout_by_platform is not None:
        inputs["min_payout_usd_by_platform"] = dict(min_payout_by_platform)
    if fee_pct is not None:
        inputs["platform_fee_pct"] = fee_pct
    if country_rates is not None:
        inputs["country_rate_by_platform"] = dict(country_rates)
    score_factors = {"inputs": inputs} if inputs else {}
    return Campaign(
        id=cid,
        source="contentrewards",
        url=f"https://example.invalid/c/{cid}",
        title=f"Campaign {cid}",
        kind="clipping",
        platforms=plats,
        cpm_by_platform={p: rate for p in plats},
        min_views=min_views,
        max_payout_per_clip=max_payout_per_clip,
        score_factors=score_factors,
    )


def _setup_home(tmp_path: Path, accounts: list[dict] | None = None) -> tuple[config.Config, Path]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    accts = accounts or [
        {
            "id": "yt1",
            "platform": "youtube",
            "handle": "ytcreator",
            "niche": "gaming",
            "active": True,
            "posting": True,
        },
        {
            "id": "tt1",
            "platform": "tiktok",
            "handle": "ttcreator",
            "niche": "sports",
            "active": True,
            "posting": True,
        },
    ]
    lines = ["accounts:"]
    for a in accts:
        lines.append(f"  - id: {a['id']}")
        lines.append(f"    platform: {a['platform']}")
        lines.append(f'    handle: "{a["handle"]}"')
        lines.append(f'    niche: "{a.get("niche", "")}"')
        lines.append(f"    active: {'true' if a.get('active', True) else 'false'}")
        lines.append(f"    posting: {'true' if a.get('posting', False) else 'false'}")
    (home / "accounts.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    cfg = config.load(home)
    return cfg, home


def _insert_post(
    conn,
    *,
    clip_id: str,
    account_id: str,
    platform: str,
    campaign_id: str | None,
    post_url: str,
    posted_at: str,
    title: str = "Clip Title",
    status: str = "posted",
    metrics: list[tuple[str, int, int | None]] | None = None,
    warmup: bool = False,
    submission: dict | None = None,
) -> int:
    clip = ClipRecord(
        id=clip_id,
        campaign_id=campaign_id or "",
        source_sha256="sha_" + clip_id,
        path=f"/tmp/{clip_id}.mp4",
        duration_s=20.0,
        score=0.9,
        best_platform=platform,
        originality="ok",
        caption_preset="clean",
        card_style="none",
        phash="0" * 16,
        title=title,
    )
    db.save_clip(conn, clip, status="posted")
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, verified_public, posted_at)"
        " VALUES(?,?,?,?,?,?,?,1,?)",
        (clip_id, account_id, platform, f"idem_{clip_id}", status, post_url, f"pid_{clip_id}", posted_at),
    )
    post_id = int(cur.lastrowid)
    if warmup:
        conn.execute(
            "INSERT INTO warmups(clip_id, account_id, item_key, person, source_url, moment_json, permission_url, permission_quote, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (clip_id, account_id, f"k_{clip_id}", "host", "https://example.invalid/s", "{}", "https://example.invalid/p", "ok", posted_at),
        )
    for ts, v, likes in metrics or []:
        conn.execute(
            "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES(?,?,?,?,0,'public')",
            (post_id, ts, v, likes),
        )
    if submission is not None:
        sub_id = submission.get("id", f"sub_{clip_id}")
        db.insert_submission(
            conn,
            post_id=post_id,
            campaign_id=campaign_id or "",
            status=submission.get("status", "submitted"),
            marketplace_ref=submission.get("marketplace_ref", f"ref_{clip_id}"),
            submitted_at=posted_at,
            cr_status=submission.get("cr_status"),
            cr_submission_id=submission.get("cr_submission_id"),
            submission_id=sub_id,
        )
        db.update_submission_sync(
            conn,
            sub_id,
            status=submission.get("status"),
            cr_status=submission.get("cr_status"),
            cr_views=submission.get("cr_views"),
            views_to_min=submission.get("views_to_min"),
            accrued_gross_usd=submission.get("accrued_gross_usd"),
            accrued_net_usd=submission.get("accrued_net_usd"),
            paid_usd=submission.get("paid_usd"),
            payout_status=submission.get("payout_status"),
            rejection_note=submission.get("rejection_note"),
            commit=False,
        )
    conn.commit()
    return post_id


# ---------------------------------------------------------------------------
# VW1: effective minimum `need`
# ---------------------------------------------------------------------------


def test_VW1_effective_need_boundaries_and_precedence(tmp_path):
    """VW1: effective_need handles None campaign, max(min_views, min_clip_views,
    ceil(1000 * least_usd / rate)), platform override vs fallback, and marketplace said count."""
    assert payout.effective_need(None, None, "youtube", said=10000) is None

    c_exact = _make_campaign(rate=2.0, min_views=1000, min_clip_views=5000, min_payout_usd=50.0)
    assert payout.effective_need(None, c_exact, "youtube") == 25000

    c_ceil = _make_campaign(rate=3.0, min_views=1000, min_payout_usd=10.0)
    assert payout.effective_need(None, c_ceil, "youtube") == 3334

    # said count applies when platform has NO entry in min_payout_usd_by_platform
    assert payout.effective_need(None, c_exact, "youtube", said=24999) == 25000
    assert payout.effective_need(None, c_exact, "youtube", said=25000) == 25000
    assert payout.effective_need(None, c_exact, "youtube", said=25001) == 25001

    # When platform HAS an entry in min_payout_usd_by_platform, said does NOT override base
    c_plat = _make_campaign(
        rate=2.0,
        min_views=1000,
        min_payout_usd=50.0,
        min_payout_by_platform={"tiktok": 20.0},
    )
    assert payout.effective_need(None, c_plat, "tiktok", said=99000) == 10000
    assert payout.effective_need(None, c_plat, "youtube", said=30000) == 30000


@seed(20261228)
@settings(max_examples=60, deadline=None)
@given(
    rate=st.floats(min_value=0.1, max_value=25.0, allow_nan=False, allow_infinity=False),
    min_views=st.integers(min_value=0, max_value=50000),
    min_clip_views=st.integers(min_value=0, max_value=50000),
    min_payout_usd=st.floats(min_value=0.5, max_value=200.0, allow_nan=False, allow_infinity=False),
    said=st.one_of(st.none(), st.integers(min_value=1, max_value=100000)),
    has_plat_override=st.booleans(),
    plat_usd=st.floats(min_value=0.5, max_value=200.0, allow_nan=False, allow_infinity=False),
)
def test_VW1_property_effective_need_bounds(
    rate, min_views, min_clip_views, min_payout_usd, said, has_plat_override, plat_usd
):
    """VW1 property: effective_need matches exact max and ceil rules across parameter combos."""
    by_plat = {"youtube": plat_usd} if has_plat_override else None
    c = _make_campaign(
        rate=rate,
        min_views=min_views,
        min_clip_views=min_clip_views,
        min_payout_usd=min_payout_usd,
        min_payout_by_platform=by_plat,
    )
    got = payout.effective_need(None, c, "youtube", said=said)
    least_usd = plat_usd if has_plat_override else min_payout_usd
    base = max(min_views, min_clip_views, math.ceil(1000.0 * least_usd / rate))
    if said is not None and not has_plat_override:
        expected = max(said, base)
    else:
        expected = base
    assert got == expected


# ---------------------------------------------------------------------------
# VW2: single payable estimate everywhere
# ---------------------------------------------------------------------------


def test_VW2_post_just_below_minimum_pays_zero_across_every_surface(tmp_path):
    """VW2: A post at need - 1 views contributes $0.00 across payout.payable_usd,
    views-list, appdata.posts, remote status, report_earnings, and earnings CSV;
    a post at exactly need views contributes round2(v/1000 * rate * (1 - fee))."""
    cfg, home = _setup_home(tmp_path)
    conn = db.connect(cfg)
    camp = _make_campaign("c_paid", rate=2.0, min_views=25000, max_payout_per_clip=100.0)
    db.save_campaign(conn, camp)
    fee = payout.campaign_fee(camp)
    expected_at_min = round(25000 / 1000.0 * 2.0 * (1.0 - fee), 2)
    expected_at_cap = 100.0
    expected_total = round(expected_at_min + expected_at_cap, 2)

    t0 = _iso(_utc(-3600))
    # Post A: 24,999 views (1 below minimum 25,000) -> MUST be $0.00 everywhere
    _insert_post(
        conn,
        clip_id="clip_below",
        account_id="yt1",
        platform="youtube",
        campaign_id="c_paid",
        post_url="https://youtube.com/shorts/below25k",
        posted_at=t0,
        title="Just below min",
        metrics=[(t0, 24999, 120)],
        submission={"status": "submitted", "cr_status": "pending"},
    )
    # Post B: 25,000 views (exact minimum)
    _insert_post(
        conn,
        clip_id="clip_at",
        account_id="yt1",
        platform="youtube",
        campaign_id="c_paid",
        post_url="https://youtube.com/shorts/at25k",
        posted_at=_iso(_utc(-1800)),
        title="Exact min",
        metrics=[(_iso(_utc(-1800)), 25000, 300)],
        submission={"status": "submitted", "cr_status": "pending"},
    )
    # Post C: 100,000 views -> capped at max_payout_per_clip=$100
    _insert_post(
        conn,
        clip_id="clip_cap",
        account_id="yt1",
        platform="youtube",
        campaign_id="c_paid",
        post_url="https://youtube.com/shorts/cap100k",
        posted_at=_iso(_utc(-900)),
        title="At cap",
        metrics=[(_iso(_utc(-900)), 100000, 900)],
        submission={"status": "submitted", "cr_status": "pending"},
    )

    # 1) Direct payout.payable_usd boundaries
    assert payout.payable_usd(camp, "youtube", 24999, need=25000) == 0.0
    assert payout.payable_usd(camp, "youtube", 25000, need=25000) == expected_at_min
    assert payout.payable_usd(camp, "youtube", 25001, need=25000) == round(25001 / 1000.0 * 2.0 * (1.0 - fee), 2)
    assert payout.payable_usd(camp, "youtube", 100000, need=25000) == expected_at_cap
    assert payout.payable_usd(camp, "youtube", -1, need=25000) is None
    assert payout.payable_usd(None, "youtube", 50000, require_known_need=True) is None
    assert payout.payable_usd(None, "youtube", 50000, require_known_need=False) == 0.0

    # 2) views-list
    vl = appbridge.verb_views_list(cfg, limit=50, procs=lambda: [])
    assert vl["ok"] is True
    by_url = {r["url"]: r for r in vl["posts"]}
    assert by_url["https://youtube.com/shorts/below25k"]["est_usd"] == 0.0
    assert by_url["https://youtube.com/shorts/below25k"]["est_payable_usd"] == 0.0
    assert by_url["https://youtube.com/shorts/below25k"]["earned_usd"] == 0.0
    assert by_url["https://youtube.com/shorts/at25k"]["est_usd"] == expected_at_min
    assert by_url["https://youtube.com/shorts/cap100k"]["est_usd"] == expected_at_cap
    assert vl["totals"]["earnings_usd"] == expected_total

    # 3) appdata.add -> status["posts"]
    st_doc = {}
    appdata.add(st_doc, conn, cfg, _utc(), [])
    ad_by_url = {r["url"]: r for r in st_doc["posts"]}
    assert ad_by_url["https://youtube.com/shorts/below25k"]["est_usd"] == 0.0
    assert ad_by_url["https://youtube.com/shorts/below25k"]["est_payable_usd"] == 0.0
    assert ad_by_url["https://youtube.com/shorts/at25k"]["est_usd"] == expected_at_min
    assert ad_by_url["https://youtube.com/shorts/cap100k"]["est_usd"] == expected_at_cap

    # 4) report_earnings.summarize_earnings
    summary = report_earnings.summarize_earnings(conn)
    assert summary["est_usd"] == expected_total

    # 5) track.write_earnings_csv
    track.write_earnings_csv(conn, cfg)
    csv_path = cfg.home / "logs" / "earnings.csv"
    assert csv_path.exists()
    with csv_path.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    csv_by_url = {r["post_url"]: float(r["est_usd"]) for r in rows if r.get("post_url")}
    assert csv_by_url["https://youtube.com/shorts/below25k"] == 0.0
    assert csv_by_url["https://youtube.com/shorts/at25k"] == expected_at_min
    assert csv_by_url["https://youtube.com/shorts/cap100k"] == expected_at_cap

    # 6) remote.tick status
    published = {}
    remote.tick(
        conn,
        cfg,
        now=_utc(),
        git=lambda *a, **k: (0, "", ""),
        runner=lambda c: {"ok": True},
        loop_alive=lambda: True,
        start_loop=lambda: None,
        publish=lambda st_doc: published.update(st_doc),
        stop_loop=lambda: None,
        sleep=lambda s: None,
    )
    assert published["earnings"]["est_usd"] == expected_total
    rp_by_url = {r["url"]: r for r in published.get("recent_posts", []) if r.get("url")}
    assert rp_by_url["https://youtube.com/shorts/below25k"]["est_usd"] == 0.0
    conn.close()


@seed(20261228)
@settings(max_examples=75, deadline=None)
@given(
    views=st.integers(min_value=0, max_value=500000),
    need=st.integers(min_value=1, max_value=100000),
    rate=st.floats(min_value=0.1, max_value=20.0, allow_nan=False, allow_infinity=False),
    cap=st.floats(min_value=10.0, max_value=500.0, allow_nan=False, allow_infinity=False),
)
def test_VW2_property_payable_threshold_monotonic_and_capped(views, need, rate, cap):
    """VW2 property: For any valid campaign, views < need ALWAYS yields 0.0;
    views >= need yields positive <= cap; monotonic in views."""
    camp = _make_campaign(rate=rate, min_views=need, max_payout_per_clip=cap)
    got = payout.payable_usd(camp, "youtube", views, need=need)
    assert got is not None
    if views < need:
        assert got == 0.0
    else:
        assert 0.0 <= got <= round(cap, 2)
        higher = payout.payable_usd(camp, "youtube", views + 5000, need=need)
        assert higher is not None and higher >= got


# ---------------------------------------------------------------------------
# VW3: per-post earnings `earned_usd`
# ---------------------------------------------------------------------------


def test_VW3_post_earned_usd_priority_and_exclusions_end_to_end(tmp_path):
    """VW3: Verify exact priority order of earned_usd across warm-up, rejected, paid,
    settled net_usd, est_payable_usd, est_usd with need, and unknown need (None)."""
    assert payout.post_earned_usd(
        paid_usd=40.0, net_usd=30.0, est_payable_usd=20.0, est_usd=10.0, need=1000, settled=True, excluded=True
    ) == 0.0
    assert payout.post_earned_usd(
        paid_usd=42.555, net_usd=30.0, est_payable_usd=20.0, est_usd=10.0, need=1000, settled=True, excluded=False
    ) == round(42.555, 2)
    assert payout.post_earned_usd(
        paid_usd=0.0, net_usd=18.25, est_payable_usd=99.0, est_usd=99.0, need=1000, settled=True, excluded=False
    ) == 18.25
    assert payout.post_earned_usd(
        paid_usd=0.0, net_usd=0.0, est_payable_usd=12.34, est_usd=99.0, need=1000, settled=False, excluded=False
    ) == 12.34
    assert payout.post_earned_usd(
        paid_usd=0.0, net_usd=None, est_payable_usd=None, est_usd=15.0, need=1000, settled=False, excluded=False
    ) == 15.0
    assert payout.post_earned_usd(
        paid_usd=0.0, net_usd=None, est_payable_usd=None, est_usd=15.0, need=None, settled=False, excluded=False
    ) is None

    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    camp = _make_campaign("c_vw3", rate=2.0, min_views=10000)
    db.save_campaign(conn, camp)
    t0 = _iso(_utc(-600))

    _insert_post(
        conn, clip_id="w1", account_id="yt1", platform="youtube", campaign_id=None,
        post_url="https://youtube.com/shorts/warmup1", posted_at=t0, warmup=True,
        metrics=[(t0, 50000, 500)],
    )
    _insert_post(
        conn, clip_id="rej1", account_id="yt1", platform="youtube", campaign_id="c_vw3",
        post_url="https://youtube.com/shorts/rej1", posted_at=t0,
        metrics=[(t0, 50000, 500)],
        submission={"status": "rejected", "cr_status": "rejected", "rejection_note": "off topic"},
    )
    _insert_post(
        conn, clip_id="paid1", account_id="yt1", platform="youtube", campaign_id="c_vw3",
        post_url="https://youtube.com/shorts/paid1", posted_at=t0,
        metrics=[(t0, 50000, 500)],
        submission={"status": "approved", "cr_status": "approved", "paid_usd": 77.5, "accrued_net_usd": 60.0, "payout_status": "paid"},
    )
    _insert_post(
        conn, clip_id="appr1", account_id="yt1", platform="youtube", campaign_id="c_vw3",
        post_url="https://youtube.com/shorts/appr1", posted_at=t0,
        metrics=[(t0, 50000, 500)],
        submission={"status": "approved", "cr_status": "approved", "paid_usd": 0.0, "accrued_net_usd": 45.25},
    )
    conn.close()

    res = appbridge.verb_views_list(cfg, limit=50, procs=lambda: [])
    by_url = {r["url"]: r for r in res["posts"]}
    assert by_url["https://youtube.com/shorts/warmup1"]["earned_usd"] == 0.0
    assert by_url["https://youtube.com/shorts/rej1"]["earned_usd"] == 0.0
    assert by_url["https://youtube.com/shorts/paid1"]["earned_usd"] == 77.5
    assert by_url["https://youtube.com/shorts/appr1"]["earned_usd"] == 45.25


def test_VW3_pending_net_usd_is_null_while_approved_and_paid_settle(tmp_path):
    """VW3 (AD5): For a pending post, stored accrued_net_usd is the site's guess and never
    settled money: row['net_usd'] is None and earned_usd falls back to the unsettled estimate
    (or None if no campaign estimate exists). Approved posts expose net_usd and settle at
    round2(net_usd); paid posts settle at round2(paid_usd) ahead of net_usd and estimates."""
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    camp = _make_campaign("c_vw3", rate=2.0, min_views=10000)
    db.save_campaign(conn, camp)
    fee = payout.campaign_fee(camp)
    exp_20k = round(20000 / 1000.0 * 2.0 * (1.0 - fee), 2)
    t0 = _iso(_utc(-600))

    # Pending post with no campaign estimate -> net_usd is None, earned_usd is None (never 12.5)
    _insert_post(
        conn, clip_id="pend_nocamp", account_id="yt1", platform="youtube", campaign_id="missing_camp",
        post_url="https://youtube.com/shorts/pend_nocamp", posted_at=t0,
        submission={"status": "submitted", "cr_status": "pending", "accrued_net_usd": 12.5, "paid_usd": 0.0},
    )
    # Pending post with views below min_views -> net_usd is None, earned_usd is 0.0 (not 18.0)
    _insert_post(
        conn, clip_id="pend_low", account_id="yt1", platform="youtube", campaign_id="c_vw3",
        post_url="https://youtube.com/shorts/pend_low", posted_at=t0,
        metrics=[(t0, 5000, 100)],
        submission={"status": "submitted", "cr_status": "pending", "accrued_net_usd": 18.0, "paid_usd": 0.0},
    )
    # Pending post with views >= min_views -> net_usd is None, earned_usd uses est_payable_usd (not 18.0)
    _insert_post(
        conn, clip_id="pend_ok", account_id="yt1", platform="youtube", campaign_id="c_vw3",
        post_url="https://youtube.com/shorts/pend_ok", posted_at=t0,
        metrics=[(t0, 20000, 400)],
        submission={"status": "submitted", "cr_status": "pending", "accrued_net_usd": 18.0, "paid_usd": 0.0},
    )
    # Approved post (even with views below min_views) -> net_usd exposed and settled
    _insert_post(
        conn, clip_id="appr_settled", account_id="yt1", platform="youtube", campaign_id="c_vw3",
        post_url="https://youtube.com/shorts/appr_settled", posted_at=t0,
        metrics=[(t0, 500, 1)],
        submission={"status": "approved", "cr_status": "approved", "accrued_net_usd": 45.25, "paid_usd": 0.0},
    )
    # Paid post (even with views below min_views) -> paid_usd wins over net_usd and estimate
    _insert_post(
        conn, clip_id="paid_settled", account_id="yt1", platform="youtube", campaign_id="c_vw3",
        post_url="https://youtube.com/shorts/paid_settled", posted_at=t0,
        metrics=[(t0, 500, 1)],
        submission={"status": "approved", "cr_status": "approved", "payout_status": "paid", "accrued_net_usd": 45.25, "paid_usd": 77.5},
    )
    conn.close()

    res = appbridge.verb_views_list(cfg, limit=50, procs=lambda: [])
    by_url = {r["url"]: r for r in res["posts"]}

    r_nocamp = by_url["https://youtube.com/shorts/pend_nocamp"]
    assert r_nocamp["net_usd"] is None
    assert r_nocamp["earned_usd"] is None

    r_low = by_url["https://youtube.com/shorts/pend_low"]
    assert r_low["net_usd"] is None
    assert r_low["earned_usd"] == 0.0

    r_ok = by_url["https://youtube.com/shorts/pend_ok"]
    assert r_ok["net_usd"] is None
    assert r_ok["earned_usd"] == exp_20k

    r_appr = by_url["https://youtube.com/shorts/appr_settled"]
    assert r_appr["net_usd"] == 45.25
    assert r_appr["earned_usd"] == 45.25

    r_paid = by_url["https://youtube.com/shorts/paid_settled"]
    assert r_paid["paid_usd"] == 77.5
    assert r_paid["earned_usd"] == 77.5


@seed(20261228)
@settings(max_examples=80, deadline=None)
@given(
    excluded=st.booleans(),
    settled=st.booleans(),
    paid_usd=st.one_of(st.none(), st.floats(min_value=0.0, max_value=500.0, allow_nan=False, allow_infinity=False)),
    net_usd=st.one_of(st.none(), st.floats(min_value=0.0, max_value=500.0, allow_nan=False, allow_infinity=False)),
    est_payable_usd=st.one_of(st.none(), st.floats(min_value=0.0, max_value=500.0, allow_nan=False, allow_infinity=False)),
    est_usd=st.one_of(st.none(), st.floats(min_value=0.0, max_value=500.0, allow_nan=False, allow_infinity=False)),
    need=st.one_of(st.none(), st.integers(min_value=1, max_value=50000)),
)
def test_VW3_property_earned_usd_precedence(excluded, settled, paid_usd, net_usd, est_payable_usd, est_usd, need):
    """VW3 property: post_earned_usd obeys the exact 6-branch precedence spec."""
    # When settled is explicitly consistent with net_usd > 0 (and also tested directly in dispute test above):
    effective_settled = settled or (net_usd is not None and net_usd > 0)
    got = payout.post_earned_usd(
        paid_usd=paid_usd,
        net_usd=net_usd,
        est_payable_usd=est_payable_usd,
        est_usd=est_usd,
        need=need,
        settled=effective_settled,
        excluded=excluded,
    )
    if excluded:
        assert got == 0.0
    elif paid_usd is not None and paid_usd > 0:
        assert got == round(paid_usd, 2)
    elif effective_settled and net_usd is not None:
        assert got == round(net_usd, 2)
    elif est_payable_usd is not None:
        assert got == round(est_payable_usd, 2)
    elif need is not None and est_usd is not None:
        assert got == round(est_usd, 2)
    else:
        assert got is None


# ---------------------------------------------------------------------------
# VW4: refresh deduplication across two concurrent OS processes
# ---------------------------------------------------------------------------


def test_VW4_concurrent_two_process_views_refresh_deduplicates_and_recovers_stale_lock(tmp_path):
    """VW4: Two separate OS processes pressing views-refresh at the exact same instant
    spawn at most ONE worker; the second returns started=False, already_running=True, running=True.
    A stale lock with a dead PID is cleanly replaced."""
    cfg, home = _setup_home(tmp_path)
    db.connect(cfg).close()

    barrier_file = tmp_path / "go"
    worker_script = f"""
import json, subprocess, sys, time
from pathlib import Path
from autoclip import appbridge, config

home = Path({str(home)!r})
barrier = Path({str(barrier_file)!r})
cfg = config.load(home)

def fake_spawner(argv, **kwargs):
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(4)", "_views_refresh_worker"])

while not barrier.exists():
    time.sleep(0.005)

res = appbridge.verb_views_refresh(cfg, spawner=fake_spawner)
print(json.dumps(res))
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(sys.path)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    p1 = _REAL_POPEN([sys.executable, "-c", worker_script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    p2 = _REAL_POPEN([sys.executable, "-c", worker_script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    time.sleep(0.3)
    barrier_file.write_text("go", encoding="utf-8")

    out1, err1 = p1.communicate(timeout=15)
    out2, err2 = p2.communicate(timeout=15)
    assert p1.returncode == 0, f"p1 failed: {err1}"
    assert p2.returncode == 0, f"p2 failed: {err2}"

    r1 = json.loads(out1.strip().splitlines()[-1])
    r2 = json.loads(out2.strip().splitlines()[-1])
    assert r1["ok"] is True and r2["ok"] is True

    started_flags = sorted([bool(r1.get("started")), bool(r2.get("started"))])
    assert started_flags == [False, True], f"VW4 violation: expected 1 starter, got r1={r1}, r2={r2}"

    loser = r1 if not r1.get("started") else r2
    winner = r1 if r1.get("started") else r2
    assert loser.get("already_running") is True
    assert loser.get("running") is True
    assert winner.get("pid") is not None
    assert loser.get("run_id") == winner.get("run_id")

    try:
        os.kill(int(winner["pid"]), 9)
    except OSError:
        pass
    time.sleep(0.15)

    # Stale lock with dead PID must be replaced on next call
    spawned = []
    class _DummyProc:
        pid = 999999
    r_after = appbridge.verb_views_refresh(
        cfg,
        procs=lambda: [],
        spawner=lambda argv, **kw: (spawned.append(argv), _DummyProc())[1],
    )
    assert r_after["ok"] is True
    assert r_after["started"] is True
    assert len(spawned) == 1


@seed(20261228)
@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(n_calls=st.integers(min_value=2, max_value=8))
def test_VW4_property_at_most_one_spawn_while_running(tmp_path_factory, n_calls):
    """VW4 property: Any sequence of N >= 2 views-refresh calls while worker PID is live
    spawns strictly 1 worker and returns already_running=True for the remaining N-1 calls."""
    home_root = tmp_path_factory.mktemp("vw4_prop")
    cfg, _ = _setup_home(home_root)
    db.connect(cfg).close()

    live_procs: list[tuple[int, str]] = []
    spawned = []

    class _Proc:
        def __init__(self, pid: int):
            self.pid = pid

    def _spawn(argv, **kw):
        pid = 50000 + len(spawned)
        spawned.append(pid)
        live_procs.append((pid, f"python -m autoclip _views_refresh_worker --home {cfg.home}"))
        return _Proc(pid)

    results = [
        appbridge.verb_views_refresh(cfg, procs=lambda: list(live_procs), spawner=_spawn)
        for _ in range(n_calls)
    ]
    assert len(spawned) == 1
    assert results[0]["started"] is True
    for r in results[1:]:
        assert r["ok"] is True
        assert r["started"] is False
        assert r["already_running"] is True
        assert r["running"] is True


# ---------------------------------------------------------------------------
# VW5: five-minute per-post cooldown and pauses
# ---------------------------------------------------------------------------


def test_VW5_exact_cooldown_boundaries_299_300_301_and_inter_fetch_pauses(tmp_path):
    """VW5: Exact boundary: 299s -> skipped_fresh (0 fetches); 300s & 301s -> fetched.
    Both latest metric ts and views_refresh:post:<p>.read_at count toward T_last(p).
    Consecutive fetches pause in [1.0, 3.0] seconds."""
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    now_dt = _utc(0)

    _insert_post(
        conn, clip_id="c299", account_id="yt1", platform="youtube", campaign_id=None,
        post_url="https://youtube.com/shorts/p299", posted_at=_iso(_utc(-3600)),
        metrics=[(_iso(now_dt - timedelta(seconds=299)), 100, 5)],
    )
    _insert_post(
        conn, clip_id="c300", account_id="yt1", platform="youtube", campaign_id=None,
        post_url="https://youtube.com/shorts/p300", posted_at=_iso(_utc(-3500)),
        metrics=[(_iso(now_dt - timedelta(seconds=300)), 200, 10)],
    )
    _insert_post(
        conn, clip_id="c301", account_id="yt1", platform="youtube", campaign_id=None,
        post_url="https://youtube.com/shorts/p301", posted_at=_iso(_utc(-3400)),
        metrics=[(_iso(now_dt - timedelta(seconds=301)), 300, 15)],
    )
    p_meta = _insert_post(
        conn, clip_id="cmeta", account_id="yt1", platform="youtube", campaign_id=None,
        post_url="https://youtube.com/shorts/pmeta", posted_at=_iso(_utc(-3300)),
        metrics=[(_iso(now_dt - timedelta(seconds=1000)), 400, 20)],
    )
    track.save_post_refresh_meta(
        conn, p_meta, offline=False, error=None, read_at=_iso(now_dt - timedelta(seconds=299))
    )

    fetched_urls: list[str] = []
    sleeps: list[float] = []

    res = track.refresh_views(
        conn,
        cfg,
        now=lambda: now_dt,
        fetcher=lambda p, u: (fetched_urls.append(u), {"status": "ok", "views": 999, "likes": 42, "offline": False, "error": None})[1],
        sleep_fn=lambda s: sleeps.append(s),
    )
    conn.close()

    assert set(fetched_urls) == {
        "https://youtube.com/shorts/p300",
        "https://youtube.com/shorts/p301",
    }
    assert res["skipped_fresh"] == 2
    assert res["updated"] == 2
    assert len(sleeps) == 1
    assert 1.0 <= sleeps[0] <= 3.0


@seed(20261228)
@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(ages_s=st.lists(st.integers(min_value=0, max_value=600), min_size=1, max_size=6))
def test_VW5_property_cooldown_and_pause_bounds(tmp_path_factory, ages_s):
    """VW5 property: Posts with age < 300s make 0 fetches, age >= 300s are fetched,
    and every pause between consecutive fetches is in [1.0, 3.0]."""
    root = tmp_path_factory.mktemp("vw5_prop")
    cfg, _ = _setup_home(root)
    conn = db.connect(cfg)
    now_dt = _utc(0)

    expected_fetch = set()
    for i, age in enumerate(ages_s):
        url = f"https://youtube.com/shorts/v{i}"
        _insert_post(
            conn, clip_id=f"c{i}", account_id="yt1", platform="youtube", campaign_id=None,
            post_url=url, posted_at=_iso(_utc(-7200 + i)),
            metrics=[(_iso(now_dt - timedelta(seconds=age)), 10 + i, 1)],
        )
        if age >= 300:
            expected_fetch.add(url)

    fetched = []
    sleeps = []
    res = track.refresh_views(
        conn,
        cfg,
        now=lambda: now_dt,
        fetcher=lambda p, u: (fetched.append(u), {"status": "ok", "views": 500, "likes": 10, "offline": False, "error": None})[1],
        sleep_fn=lambda s: sleeps.append(s),
    )
    conn.close()

    assert set(fetched) == expected_fetch
    assert res["skipped_fresh"] == len(ages_s) - len(expected_fetch)
    assert len(sleeps) == max(0, len(expected_fetch) - 1)
    assert all(1.0 <= s <= 3.0 for s in sleeps)


# ---------------------------------------------------------------------------
# VW6: stop at first sign of a block (real local HTTP server)
# ---------------------------------------------------------------------------


def _start_local_server(routes: dict[str, tuple[int, str, dict[str, str]]]):
    hits: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            status, body, headers = routes.get(self.path, (404, "Not Found", {}))
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, format, *args):
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port, hits


def test_VW6_block_answer_halfway_stops_immediately_zero_further_requests(tmp_path, monkeypatch):
    """VW6: Using a real local HTTP server on 127.0.0.1, post 1 succeeds, post 2 returns HTTP 429;
    refresh records blocked reason on post 2, sets stopped_reason='blocked', and makes
    0 HTTP requests for posts 3, 4, and 5."""
    ok_html = '<html><head><meta itemprop="interactionCount" content="1234"></head><body>"viewCount":"1234"</body></html>'
    routes = {
        "/p1": (200, ok_html, {}),
        "/p2": (429, "Too Many Requests - rate limit exceeded", {}),
        "/p3": (200, ok_html, {}),
        "/p4": (200, ok_html, {}),
        "/p5": (200, ok_html, {}),
    }
    with _allow_loopback_only(monkeypatch):
        srv, port, hits = _start_local_server(routes)
        try:
            cfg, _ = _setup_home(tmp_path)
            conn = db.connect(cfg)
            base_dt = _utc(-1000)
            for idx, path in enumerate(["/p5", "/p4", "/p3", "/p2", "/p1"]):
                _insert_post(
                    conn,
                    clip_id=f"blk_{idx}",
                    account_id="yt1",
                    platform="youtube",
                    campaign_id=None,
                    post_url=f"http://127.0.0.1:{port}{path}",
                    posted_at=_iso(base_dt + timedelta(seconds=idx * 10)),
                )

            res = track.refresh_views(
                conn,
                cfg,
                now=lambda: _utc(0),
                fetcher=track.fetch_public_metrics_detailed,
                sleep_fn=lambda s: None,
            )
            conn.close()

            assert res["stopped_reason"] == "blocked"
            assert res.get("message") and len(res["message"].strip()) > 0
            assert hits == ["/p1", "/p2"], f"VW6 violation: further requests made after 429 block: {hits}"
        finally:
            srv.shutdown()
            srv.server_close()


def test_VW6_dispute_captcha_redirect_and_html_block_signal():
    """VW6 dispute check: Rule VW6 explicitly lists captcha/challenge/sorry redirect and
    rate-limit/bot-check response as block signals. An HTTP 200 redirect to /captcha or
    captcha HTML page must be classified as 'blocked'."""
    kind_url, reason_url = track.detect_offline_or_block(
        "youtube", 200, "<html>Please complete captcha</html>", "https://www.youtube.com/captcha"
    )
    assert kind_url == "blocked" and reason_url


@seed(20261228)
@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    block_at=st.integers(min_value=0, max_value=4),
    total=st.integers(min_value=2, max_value=6),
    signal=st.sampled_from([
        (429, "Too many requests", ""),
        (200, "Redirected", "https://www.google.com/sorry/index"),
        (403, "Bot check challenge required", ""),
    ]),
)
def test_VW6_property_block_stops_at_exact_index(tmp_path_factory, block_at, total, signal):
    """VW6 property: Regardless of which post index hits a block signal, 0 posts after
    block_at are fetched and stopped_reason == 'blocked'."""
    assume(block_at < total)
    status_code, html, final_url = signal
    kind, reason = track.detect_offline_or_block("youtube", status_code, html, final_url)
    assert kind == "blocked" and reason

    root = tmp_path_factory.mktemp("vw6_prop")
    cfg, _ = _setup_home(root)
    conn = db.connect(cfg)
    for i in range(total):
        _insert_post(
            conn,
            clip_id=f"c{i}",
            account_id="yt1",
            platform="youtube",
            campaign_id=None,
            post_url=f"https://youtube.com/shorts/b{i}",
            posted_at=_iso(_utc(-3600 + i * 10)),
        )

    calls = []

    def _fetcher(platform, url):
        idx = len(calls)
        calls.append(url)
        if idx == block_at:
            return {"status": "blocked", "views": None, "likes": None, "offline": False, "error": reason}
        return {"status": "ok", "views": 100 + idx, "likes": 1, "offline": False, "error": None}

    res = track.refresh_views(conn, cfg, now=lambda: _utc(0), fetcher=_fetcher, sleep_fn=lambda s: None)
    conn.close()

    assert len(calls) == block_at + 1
    assert res["stopped_reason"] == "blocked"
    assert res.get("message")


# ---------------------------------------------------------------------------
# VW7: offline post and read error reporting (real local HTTP server)
# ---------------------------------------------------------------------------


def test_VW7_offline_preserves_prior_views_bad_read_does_not_fabricate_and_recovery_clears(tmp_path, monkeypatch):
    """VW7: 404/410 marks offline=True and keeps prior known views; broken non-block HTML
    marks offline=False with read_error and no fabricated views/likes; a later 200 clears both."""
    ok_html = '<html><body>"viewCount":"8765"</body></html>'
    routes = {
        "/gone": (404, "This video isn't available anymore", {}),
        "/broken": (200, "<html><body>Empty placeholder page without metrics</body></html>", {}),
    }
    with _allow_loopback_only(monkeypatch):
        srv, port, _ = _start_local_server(routes)
        try:
            cfg, _ = _setup_home(tmp_path)
            conn = db.connect(cfg)
            t_old = _iso(_utc(-3600))
            p_gone = _insert_post(
                conn, clip_id="gone1", account_id="yt1", platform="youtube", campaign_id=None,
                post_url=f"http://127.0.0.1:{port}/gone", posted_at=t_old,
                metrics=[(t_old, 4321, 55)],
            )
            p_broken = _insert_post(
                conn, clip_id="brk1", account_id="yt1", platform="youtube", campaign_id=None,
                post_url=f"http://127.0.0.1:{port}/broken", posted_at=t_old,
                metrics=[],
            )

            track.refresh_views(
                conn, cfg, now=lambda: _utc(0), fetcher=track.fetch_public_metrics_detailed, sleep_fn=lambda s: None
            )

            vl1 = appbridge.verb_views_list(cfg, limit=50, procs=lambda: [])
            by_id = {r["id"]: r for r in vl1["posts"]}

            assert by_id[p_gone]["offline"] is True
            assert by_id[p_gone]["views"] == 4321
            assert by_id[p_gone]["read_error"]

            assert by_id[p_broken]["offline"] is False
            assert by_id[p_broken]["views"] is None
            assert by_id[p_broken]["likes"] is None
            assert by_id[p_broken]["read_error"]
            assert by_id[p_broken]["read_at"] is not None

            routes["/gone"] = (200, ok_html, {})
            routes["/broken"] = (200, ok_html, {})
            track.refresh_views(
                conn, cfg, now=lambda: _utc(400), fetcher=track.fetch_public_metrics_detailed, sleep_fn=lambda s: None
            )
            conn.close()

            vl2 = appbridge.verb_views_list(cfg, limit=50, procs=lambda: [])
            by_id2 = {r["id"]: r for r in vl2["posts"]}
            assert by_id2[p_gone]["offline"] is False
            assert by_id2[p_gone]["read_error"] is None
            assert by_id2[p_gone]["views"] == 8765
            assert by_id2[p_broken]["offline"] is False
            assert by_id2[p_broken]["read_error"] is None
            assert by_id2[p_broken]["views"] == 8765
        finally:
            srv.shutdown()
            srv.server_close()


@seed(20261228)
@settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    prior_views=st.integers(min_value=1, max_value=1000000),
    http_status=st.sampled_from([404, 410]),
)
def test_VW7_property_offline_never_overwrites_prior_views(tmp_path_factory, prior_views, http_status):
    """VW7 property: Any 404/410 offline detection preserves prior_views intact and sets offline=True."""
    kind, reason = track.detect_offline_or_block("youtube", http_status, "gone", "")
    assert kind == "offline" and reason

    root = tmp_path_factory.mktemp("vw7_prop")
    cfg, _ = _setup_home(root)
    conn = db.connect(cfg)
    t_old = _iso(_utc(-3600))
    pid = _insert_post(
        conn, clip_id="off1", account_id="yt1", platform="youtube", campaign_id=None,
        post_url="https://youtube.com/shorts/off1", posted_at=t_old,
        metrics=[(t_old, prior_views, 12)],
    )
    track.refresh_views(
        conn,
        cfg,
        now=lambda: _utc(0),
        fetcher=lambda p, u: {"status": "offline", "views": None, "likes": None, "offline": True, "error": reason},
        sleep_fn=lambda s: None,
    )
    conn.close()

    vl = appbridge.verb_views_list(cfg, limit=50, procs=lambda: [])
    row = next(r for r in vl["posts"] if r["id"] == pid)
    assert row["offline"] is True
    assert row["views"] == prior_views
    assert row["read_error"]


# ---------------------------------------------------------------------------
# VW8: totals equal sum of rows & views_delta exactness
# ---------------------------------------------------------------------------


def test_VW8_totals_invariant_under_paging_and_views_delta_exact(tmp_path):
    """VW8: totals and per-account summaries always equal exact sums over all matching rows
    regardless of offset/limit; views_delta is views - prev_views iff >= 2 metric readings."""
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    camp = _make_campaign("c_vw8", rate=4.0, min_views=1000)
    db.save_campaign(conn, camp)

    p0 = _insert_post(
        conn, clip_id="m0", account_id="yt1", platform="youtube", campaign_id="c_vw8",
        post_url="https://youtube.com/shorts/m0", posted_at=_iso(_utc(-500)),
        metrics=[],
    )
    p1 = _insert_post(
        conn, clip_id="m1", account_id="yt1", platform="youtube", campaign_id="c_vw8",
        post_url="https://youtube.com/shorts/m1", posted_at=_iso(_utc(-400)),
        metrics=[(_iso(_utc(-350)), 2000, 10)],
    )
    p3 = _insert_post(
        conn, clip_id="m3", account_id="yt1", platform="youtube", campaign_id="c_vw8",
        post_url="https://youtube.com/shorts/m3", posted_at=_iso(_utc(-300)),
        metrics=[
            (_iso(_utc(-290)), 1000, 5),
            (_iso(_utc(-200)), 2500, 8),
            (_iso(_utc(-100)), 4000, 20),
        ],
    )
    p4 = _insert_post(
        conn, clip_id="m4", account_id="tt1", platform="tiktok", campaign_id="c_vw8",
        post_url="https://www.tiktok.com/@ttcreator/video/40001", posted_at=_iso(_utc(-200)),
        metrics=[
            (_iso(_utc(-190)), 5000, 50),
            (_iso(_utc(-50)), 4800, 49),
        ],
    )
    _insert_post(
        conn, clip_id="nourl", account_id="yt1", platform="youtube", campaign_id="c_vw8",
        post_url="", posted_at=_iso(_utc(-100)),
        metrics=[(_iso(_utc(-50)), 99999, 99)],
    )
    conn.close()

    full = appbridge.verb_views_list(cfg, offset=0, limit=100, procs=lambda: [])
    page1 = appbridge.verb_views_list(cfg, offset=0, limit=1, procs=lambda: [])
    page2 = appbridge.verb_views_list(cfg, offset=2, limit=1, procs=lambda: [])

    assert page1["totals"] == full["totals"]
    assert page2["totals"] == full["totals"]
    assert full["totals"]["posts"] == 4
    assert full["totals"]["views_read"] == 3
    assert full["totals"]["views"] == 2000 + 4000 + 4800

    by_id = {r["id"]: r for r in full["posts"]}
    assert by_id[p0]["views"] is None and by_id[p0]["views_delta"] is None
    assert by_id[p1]["views"] == 2000 and by_id[p1]["views_delta"] is None
    assert by_id[p3]["views"] == 4000 and by_id[p3]["views_delta"] == 1500
    assert by_id[p4]["views"] == 4800 and by_id[p4]["views_delta"] == -200

    yt_only = appbridge.verb_views_list(cfg, account="yt1", offset=0, limit=1, procs=lambda: [])
    yt_summary = next(a for a in full["accounts"] if a["account"] == "yt1")
    assert yt_only["totals"]["posts"] == yt_summary["posts"] == 3
    assert yt_only["totals"]["views_read"] == yt_summary["views_read"] == 2
    assert yt_only["totals"]["views"] == yt_summary["views"] == 6000
    assert yt_only["totals"]["earnings_usd"] == yt_summary["earnings_usd"]


@seed(20261228)
@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    rows_spec=st.lists(
        st.tuples(
            st.sampled_from(["yt1", "tt1"]),
            st.lists(st.integers(min_value=0, max_value=80000), min_size=0, max_size=3),
        ),
        min_size=1,
        max_size=12,
    ),
    limit=st.integers(min_value=1, max_value=5),
)
def test_VW8_property_totals_always_equal_sum_of_rows(tmp_path_factory, rows_spec, limit):
    """VW8 property: Totals and per-account summaries equal exact sums over all matching
    rows regardless of page slice."""
    root = tmp_path_factory.mktemp("vw8_prop")
    cfg, _ = _setup_home(root)
    conn = db.connect(cfg)
    camp = _make_campaign("c_p8", rate=2.5, min_views=5000)
    db.save_campaign(conn, camp)

    for idx, (acct, readings) in enumerate(rows_spec):
        plat = "youtube" if acct == "yt1" else "tiktok"
        url = f"https://youtube.com/shorts/p{idx}" if plat == "youtube" else f"https://www.tiktok.com/@ttcreator/video/{1000+idx}"
        metrics = [(_iso(_utc(-3000 + idx * 10 + j)), v, None) for j, v in enumerate(readings)]
        _insert_post(
            conn, clip_id=f"c{idx}", account_id=acct, platform=plat, campaign_id="c_p8",
            post_url=url, posted_at=_iso(_utc(-4000 + idx * 10)), metrics=metrics,
        )
    conn.close()

    all_res = appbridge.verb_views_list(cfg, offset=0, limit=500, procs=lambda: [])
    paged_res = appbridge.verb_views_list(cfg, offset=0, limit=limit, procs=lambda: [])
    all_rows = all_res["posts"]

    assert paged_res["totals"] == all_res["totals"]
    assert all_res["totals"]["posts"] == len(all_rows)
    assert all_res["totals"]["views_read"] == sum(1 for r in all_rows if r["views"] is not None)
    assert all_res["totals"]["views"] == sum(r["views"] for r in all_rows if r["views"] is not None)
    assert all_res["totals"]["earnings_usd"] == round(
        sum(r["earned_usd"] for r in all_rows if r["earned_usd"] is not None), 2
    )

    for acct_sum in all_res["accounts"]:
        arows = [r for r in all_rows if r["account"] == acct_sum["account"]]
        assert acct_sum["posts"] == len(arows)
        assert acct_sum["views_read"] == sum(1 for r in arows if r["views"] is not None)
        assert acct_sum["views"] == sum(r["views"] for r in arows if r["views"] is not None)
        assert acct_sum["earnings_usd"] == round(
            sum(r["earned_usd"] for r in arows if r["earned_usd"] is not None), 2
        )


# ---------------------------------------------------------------------------
# VW9: complete paged reading of 500+ posts & deterministic sorting
# ---------------------------------------------------------------------------


def test_VW9_520_posts_paged_sorted_by_earnings_complete_no_truncation(tmp_path):
    """VW9: 520 posts paged via offset/limit while sorted by earnings visits every row
    exactly once with no truncation or duplication and exact limit/offset bounds."""
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    camp = _make_campaign("c_520", rate=2.0, min_views=1000)
    db.save_campaign(conn, camp)

    total_posts = 520
    t_base = _utc(-100000)
    for i in range(total_posts):
        acct = "yt1" if i % 2 == 0 else "tt1"
        plat = "youtube" if acct == "yt1" else "tiktok"
        views = ((i // 10) % 25) * 1000
        posted_at = _iso(t_base + timedelta(seconds=(i // 4) * 60))
        url = f"https://youtube.com/shorts/s{i}" if plat == "youtube" else f"https://www.tiktok.com/@ttcreator/video/{50000+i}"
        _insert_post(
            conn, clip_id=f"c_{i}", account_id=acct, platform=plat, campaign_id="c_520",
            post_url=url, posted_at=posted_at, metrics=[(posted_at, views, None)],
        )
    conn.close()

    r_one = appbridge.verb_views_list(cfg, offset=0, limit=1, sort="earnings", procs=lambda: [])
    assert r_one["ok"] is True
    assert len(r_one["posts"]) == 1
    assert r_one["total"] == 520
    assert r_one["has_more"] is True

    r_500 = appbridge.verb_views_list(cfg, offset=0, limit=500, sort="earnings", procs=lambda: [])
    assert r_500["ok"] is True
    assert len(r_500["posts"]) == 500
    assert r_500["has_more"] is True

    r_tail = appbridge.verb_views_list(cfg, offset=500, limit=500, sort="earnings", procs=lambda: [])
    assert r_tail["ok"] is True
    assert len(r_tail["posts"]) == 20
    assert r_tail["has_more"] is False

    seen_ids: list[int] = []
    collected: list[dict] = []
    offset = 0
    page_size = 120
    while True:
        page = appbridge.verb_views_list(cfg, offset=offset, limit=page_size, sort="earnings", procs=lambda: [])
        assert page["ok"] is True
        assert page["total"] == total_posts
        rows = page["posts"]
        collected.extend(rows)
        seen_ids.extend(r["id"] for r in rows)
        assert page["has_more"] is ((offset + len(rows)) < total_posts)
        if not page["has_more"]:
            break
        offset += page_size

    assert len(seen_ids) == total_posts
    assert len(set(seen_ids)) == total_posts
    for prev, cur in zip(collected, collected[1:]):
        pe = prev["earned_usd"] if prev["earned_usd"] is not None else -1.0
        ce = cur["earned_usd"] if cur["earned_usd"] is not None else -1.0
        assert pe >= ce


def test_VW9_dispute_earnings_tie_breaking_uses_posted_at_desc_id_desc(tmp_path):
    """VW9 dispute check: Rule VW9 specifies tie-breaking (posted_at desc, id desc)
    for all sort modes including earnings. Two posts tied at earned_usd=0.0 must order
    the newer post first even if the older post has more views."""
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    camp = _make_campaign("c_tie", rate=2.0, min_views=1000)
    db.save_campaign(conn, camp)
    p_older = _insert_post(
        conn, clip_id="tie_old", account_id="yt1", platform="youtube", campaign_id="c_tie",
        post_url="https://youtube.com/shorts/tie_old", posted_at="2026-12-27T09:00:00Z",
        metrics=[("2026-12-27T09:00:00Z", 500, None)],
    )
    p_newer = _insert_post(
        conn, clip_id="tie_new", account_id="yt1", platform="youtube", campaign_id="c_tie",
        post_url="https://youtube.com/shorts/tie_new", posted_at="2026-12-27T10:00:00Z",
        metrics=[("2026-12-27T10:00:00Z", 100, None)],
    )
    conn.close()

    res = appbridge.verb_views_list(cfg, sort="earnings", procs=lambda: [])
    ids = [r["id"] for r in res["posts"]]
    assert ids == [p_newer, p_older], f"VW9 tie-break dispute: expected {[p_newer, p_older]}, got {ids}"


@seed(20261228)
@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    n_posts=st.integers(min_value=0, max_value=25),
    page_size=st.integers(min_value=1, max_value=10),
    sort=st.sampled_from(["newest", "views", "earnings", "account"]),
)
def test_VW9_property_paged_iteration_exact_partition(tmp_path_factory, n_posts, page_size, sort):
    """VW9 property: For any sort mode and page size in [1..10], iterating offset=0, limit, ...
    until has_more=False visits every matching row exactly once and matches a single full fetch."""
    root = tmp_path_factory.mktemp("vw9_prop")
    cfg, _ = _setup_home(root)
    conn = db.connect(cfg)
    camp = _make_campaign("c_p9", rate=3.0, min_views=1000)
    db.save_campaign(conn, camp)
    for i in range(n_posts):
        acct = "yt1" if i % 2 == 0 else "tt1"
        plat = "youtube" if acct == "yt1" else "tiktok"
        ts = _iso(_utc(-5000 + (i % 5) * 60))
        url = f"https://youtube.com/shorts/q{i}" if plat == "youtube" else f"https://www.tiktok.com/@ttcreator/video/{7000+i}"
        _insert_post(
            conn, clip_id=f"q{i}", account_id=acct, platform=plat, campaign_id="c_p9",
            post_url=url, posted_at=ts, metrics=[(ts, (i % 4) * 1500, None)],
        )
    conn.close()

    single = appbridge.verb_views_list(cfg, offset=0, limit=500, sort=sort, procs=lambda: [])
    assert single["ok"] is True
    assert single["total"] == n_posts
    assert single["has_more"] is False

    paged_ids = []
    offset = 0
    while True:
        page = appbridge.verb_views_list(cfg, offset=offset, limit=page_size, sort=sort, procs=lambda: [])
        assert page["ok"] is True
        assert page["total"] == n_posts
        paged_ids.extend(r["id"] for r in page["posts"])
        assert page["has_more"] is ((offset + len(page["posts"])) < n_posts)
        if not page["has_more"]:
            break
        offset += page_size

    assert paged_ids == [r["id"] for r in single["posts"]]
    assert len(set(paged_ids)) == n_posts
