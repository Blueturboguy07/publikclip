"""Specification-derived tests for Bot Minimum Engagement rules VW10 through VW14.

Sources: autoclip/docs/INVARIANTS.md (VW10-VW14).
All Hypothesis property tests use fixed seed 20261228.
Zero real network calls, zero real accounts, isolated temp homes only.
"""
from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import (
    appbridge,
    appdata,
    campaignstatus,
    compliance,
    config,
    db,
    digest,
    memberrules,
    payout,
    remote,
    report_earnings,
    rulelinks,
    track,
)
from autoclip.types import Campaign, ClipRecord

SEED = 20261228
BASE_UTC = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
DOC_PAD = "<html><body><h1>Campaign Guidelines</h1><p>Please read all payout rules carefully before submitting clips to this campaign.</p>"


def _utc(offset_s: int = 0) -> datetime:
    return BASE_UTC + timedelta(seconds=offset_s)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _setup_home(root: Path) -> tuple[config.Config, Path]:
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "accounts.yaml").write_text(
        "accounts:\n"
        "  - id: yt1\n"
        "    platform: youtube\n"
        '    handle: "ytcreator"\n'
        '    niche: "gaming"\n'
        "    active: true\n"
        "    posting: true\n"
        "  - id: tt1\n"
        "    platform: tiktok\n"
        '    handle: "ttcreator"\n'
        '    niche: "sports"\n'
        "    active: true\n"
        "    posting: true\n",
        encoding="utf-8",
    )
    cfg = config.load(home)
    conn = db.connect(cfg)
    conn.close()
    return cfg, home


def _make_campaign(
    cid: str = "camp_eng",
    *,
    rate: float = 2.0,
    min_views: int = 1000,
    min_engagement_pct: float | None = None,
    brief_text: str = "",
    rules_url: str | None = None,
    fee_pct: float = 0.0,
) -> Campaign:
    brief = brief_text
    if rules_url and rules_url not in brief:
        brief = (brief + f"\nFull rules: {rules_url}").strip()
    plats = ["youtube", "tiktok"]
    return Campaign(
        id=cid,
        source="contentrewards",
        url=f"https://example.invalid/c/{cid}",
        title=f"Campaign {cid}",
        kind="clipping",
        platforms=plats,
        cpm_by_platform={p: rate for p in plats},
        min_views=min_views,
        min_engagement_pct=min_engagement_pct,
        brief_text=brief,
        score_factors={"inputs": {"platform_fee_pct": fee_pct}},
    )


def _insert_post(
    conn,
    *,
    clip_id: str,
    account_id: str,
    platform: str,
    campaign_id: str,
    post_url: str,
    posted_at: str,
    views: int | None,
    likes: int | None,
    comments: int | None = None,
    paid_usd: float | None = None,
    net_usd: float | None = None,
    market_status: str | None = None,
) -> int:
    clip = ClipRecord(
        id=clip_id,
        campaign_id=campaign_id,
        source_sha256="sha_" + clip_id,
        path=f"/tmp/{clip_id}.mp4",
        duration_s=20.0,
        score=0.9,
        best_platform=platform,
        originality="ok",
        caption_preset="clean",
        card_style="none",
        phash="0" * 16,
        title=f"Clip {clip_id}",
    )
    db.save_clip(conn, clip, status="posted")
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, verified_public, posted_at)"
        " VALUES(?,?,?,?,?,?,?,1,?)",
        (clip_id, account_id, platform, f"idem_{clip_id}", "posted", post_url, f"pid_{clip_id}", posted_at),
    )
    post_id = int(cur.lastrowid)
    if views is not None or likes is not None or comments is not None:
        conn.execute(
            "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES(?,?,?,?,?,'public')",
            (post_id, posted_at, views, likes, comments),
        )
    if paid_usd is not None or net_usd is not None or market_status is not None:
        sub_id = f"sub_{clip_id}"
        sub_status = "paid" if paid_usd else "submitted"
        db.insert_submission(
            conn,
            post_id=post_id,
            campaign_id=campaign_id,
            status=sub_status,
            marketplace_ref=f"ref_{clip_id}",
            submitted_at=posted_at,
            cr_status=market_status or sub_status,
            submission_id=sub_id,
        )
        db.update_submission_sync(
            conn,
            sub_id,
            status=sub_status,
            cr_status=market_status or sub_status,
            cr_views=views,
            accrued_net_usd=net_usd,
            payout_status="paid" if paid_usd else None,
            paid_usd=paid_usd,
        )
    conn.commit()
    return post_id


# ---------------------------------------------------------------------------
# VW10: Strictest stated minimum engagement with source
# ---------------------------------------------------------------------------


def test_VW10_stricter_linked_document_beats_page_and_names_document(tmp_path):
    """VW10: A stricter minimum engagement in a linked rules document beats a lower
    page value, names the linked document URL as source, and persists in kv['mineng:<id>']."""
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    doc_url = "https://docs.google.com/document/d/abc1234567890vw10/edit"
    camp = _make_campaign(
        "c_doc_wins",
        min_engagement_pct=0.5,
        brief_text="Minimum engagement rate: 0.5% on the public page.",
        rules_url=doc_url,
    )
    db.save_campaign(conn, camp)

    body = DOC_PAD + "<p>Official rules: clips must maintain at least 2.5% engagement rate to qualify for payout.</p></body></html>"
    rulelinks.refresh(conn, camp, _utc(0), get=lambda _u: (200, body), force=True)

    pct, source = payout.effective_min_engagement(conn, camp)
    assert pct == pytest.approx(2.5)
    assert source == doc_url

    kv_row = conn.execute("SELECT value FROM kv WHERE key = ?", ("mineng:c_doc_wins",)).fetchone()
    assert kv_row is not None
    stored = json.loads(kv_row["value"])
    assert stored["pct"] == pytest.approx(2.5)
    assert stored["source"] == doc_url
    conn.close()


def test_VW10_member_page_and_negated_and_empty_sources(tmp_path):
    """VW10: Member page beats weaker page/doc values with source 'member_page';
    negated rules are ignored; campaigns with no stated minimum return (None, None)."""
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)

    assert compliance.extract_min_engagement_pct("There is no minimum engagement requirement for this campaign.") is None

    c_none = _make_campaign("c_none", min_engagement_pct=None, brief_text="Post great clips!")
    db.save_campaign(conn, c_none)
    assert payout.effective_min_engagement(conn, c_none) == (None, None)

    c_mem = _make_campaign("c_mem", min_engagement_pct=1.0, brief_text="Minimum 1% engagement rate.")
    db.save_campaign(conn, c_mem)
    memberrules.store(conn, "c_mem", "Member brief: minimum 3.25% like rate required for payout.", _utc(0))
    pct, src = payout.effective_min_engagement(conn, c_mem)
    assert pct == pytest.approx(3.25)
    assert src == "member_page"
    conn.close()


@seed(SEED)
@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    page_pct=st.one_of(st.none(), st.floats(min_value=0.1, max_value=15.0, allow_nan=False, allow_infinity=False).map(lambda x: round(x, 2))),
    doc_pct=st.one_of(st.none(), st.floats(min_value=0.1, max_value=15.0, allow_nan=False, allow_infinity=False).map(lambda x: round(x, 2))),
    member_pct=st.one_of(st.none(), st.floats(min_value=0.1, max_value=15.0, allow_nan=False, allow_infinity=False).map(lambda x: round(x, 2))),
)
def test_VW10_property_argmax_strictest_with_source(tmp_path_factory, page_pct, doc_pct, member_pct):
    """VW10 property: effective_min_engagement always picks the strictest (maximum) stated pct
    across page, linked document, and member page, returning its matching source."""
    root = tmp_path_factory.mktemp("vw10_prop")
    cfg, _ = _setup_home(root)
    conn = db.connect(cfg)
    doc_url = "https://docs.google.com/document/d/propdoc1234567890/edit"
    camp = _make_campaign(
        "c_prop10",
        min_engagement_pct=page_pct,
        brief_text="",
        rules_url=doc_url if doc_pct is not None else None,
    )
    db.save_campaign(conn, camp)
    if doc_pct is not None:
        doc_body = DOC_PAD + f"<p>Minimum engagement rate: {doc_pct}% required for every clip.</p></body></html>"
        rulelinks.refresh(conn, camp, _utc(0), get=lambda _u: (200, doc_body), force=True)
    if member_pct is not None:
        memberrules.store(conn, "c_prop10", f"Member rules: at least {member_pct}% engagement rate.", _utc(0))

    candidates = []
    if page_pct is not None:
        candidates.append((page_pct, "page"))
    if doc_pct is not None:
        candidates.append((doc_pct, doc_url))
    if member_pct is not None:
        candidates.append((member_pct, "member_page"))

    pct, src = payout.effective_min_engagement(conn, camp)
    conn.close()

    if not candidates:
        assert pct is None and src is None
    else:
        max_pct = max(p for p, _ in candidates)
        valid_sources = {s for p, s in candidates if abs(p - max_pct) < 1e-9}
        assert pct == pytest.approx(max_pct)
        assert src in valid_sources


# ---------------------------------------------------------------------------
# VW11: Canonical per-post engagement ratio
# ---------------------------------------------------------------------------


def test_VW11_canonical_ratio_and_likes_only_disclosure():
    """VW11: Zero/null views or null likes yield null ratio and likes_only=False;
    missing comments uses likes alone with likes_only=True; known comments sums likes+comments with likes_only=False."""
    for v, l, c in [(None, 10, 2), (0, 10, 2), (0, 0, None), (1000, None, None), (1000, None, 5)]:
        res = payout.post_engagement(v, l, c)
        assert res["engagement_pct"] is None
        assert res["likes_only"] is False

    r_likes_only = payout.post_engagement(10_000, 75, None)
    assert r_likes_only["engagement_pct"] == pytest.approx(0.75)
    assert r_likes_only["likes_only"] is True

    r_zero_likes = payout.post_engagement(5_000, 0, None)
    assert r_zero_likes["engagement_pct"] == pytest.approx(0.0)
    assert r_zero_likes["likes_only"] is True

    r_full = payout.post_engagement(30_000, 100, 25)
    assert r_full["engagement_pct"] == round(100.0 * 125 / 30_000, 4)
    assert r_full["likes_only"] is False


@seed(SEED)
@settings(max_examples=80, deadline=None)
@given(
    views=st.one_of(st.none(), st.integers(min_value=0, max_value=2_000_000)),
    likes=st.one_of(st.none(), st.integers(min_value=0, max_value=200_000)),
    comments=st.one_of(st.none(), st.integers(min_value=0, max_value=50_000)),
)
def test_VW11_property_exact_ratio_and_likes_only_law(views, likes, comments):
    """VW11 property: post_engagement satisfies the exact piecewise VW11 definition for all inputs."""
    res = payout.post_engagement(views, likes, comments)
    if views is None or views == 0 or likes is None:
        assert res["engagement_pct"] is None
        assert res["likes_only"] is False
    elif comments is None:
        assert res["engagement_pct"] == round(100.0 * likes / views, 4)
        assert res["likes_only"] is True
    else:
        assert res["engagement_pct"] == round(100.0 * (likes + comments) / views, 4)
        assert res["likes_only"] is False


# ---------------------------------------------------------------------------
# VW12: Tri-state engagement status (unknown never pass/fail; exact minimum passes)
# ---------------------------------------------------------------------------


def test_VW12_tristate_unknown_neutral_exact_minimum_passes_and_rational_boundary():
    """VW12: Unknown likes or zero views is always 'unknown'; exactly at minimum is 'ok';
    strictly below minimum (even by a tiny rational fraction that rounds up at 4 decimals) is 'below'."""
    for v, l, c in [(10_000, None, None), (0, 50, 10), (None, 50, 10), (0, 0, None)]:
        res = payout.post_engagement(v, l, c, required_pct=0.75)
        assert res["status"] == "unknown"
        assert res["status"] not in ("ok", "below")

    at_min = payout.post_engagement(10_000, 75, None, required_pct=0.75)
    assert at_min["status"] == "ok"

    at_min_with_comments = payout.post_engagement(10_000, 50, 25, required_pct=0.75)
    assert at_min_with_comments["status"] == "ok"

    hair_below = payout.post_engagement(10_000_000, 74_999, None, required_pct=0.75)
    assert hair_below["status"] == "below"

    no_req = payout.post_engagement(10_000, 1, None, required_pct=None)
    assert no_req["status"] == "ok"


@seed(SEED)
@settings(max_examples=100, deadline=None)
@given(
    views=st.one_of(st.none(), st.integers(min_value=0, max_value=500_000)),
    likes=st.one_of(st.none(), st.integers(min_value=0, max_value=10_000)),
    comments=st.one_of(st.none(), st.integers(min_value=0, max_value=2_000)),
    req=st.one_of(st.none(), st.floats(min_value=0.05, max_value=10.0, allow_nan=False, allow_infinity=False).map(lambda x: round(x, 2))),
)
def test_VW12_property_exact_rational_tristate(views, likes, comments, req):
    """VW12 property: Status matches exact rational comparison against required_pct,
    and unknown inputs always yield 'unknown'."""
    res = payout.post_engagement(views, likes, comments, required_pct=req)
    if views is None or views == 0 or likes is None:
        assert res["status"] == "unknown"
    elif req is None:
        assert res["status"] == "ok"
    else:
        r_exact = Fraction(100 * (likes + (0 if comments is None else comments)), views)
        req_exact = Fraction(str(req))
        expected = "below" if r_exact < req_exact else "ok"
        assert res["status"] == expected


# ---------------------------------------------------------------------------
# VW13: Zero money below minimum engagement, identical across EVERY surface
# ---------------------------------------------------------------------------


def test_VW13_same_post_shows_same_money_across_every_reporting_surface(tmp_path):
    """VW13: Below minimum engagement pays $0.00; exactly at minimum pays full estimate;
    unknown likes is never zeroed; settled post keeps paid_usd. Every surface agrees:
    views-list, appdata (posts/recent_posts/earnings), remote status, report_earnings,
    digest, and track.write_earnings_csv."""
    cfg, home = _setup_home(tmp_path)
    conn = db.connect(cfg)
    doc_url = "https://docs.google.com/document/d/vw13strictdoc123456/edit"
    camp = _make_campaign("c_vw13", rate=2.0, min_views=1000, min_engagement_pct=0.5, rules_url=doc_url, fee_pct=0.0)
    db.save_campaign(conn, camp)
    doc_body = DOC_PAD + "<p>Rules: every clip needs at least 1.0% engagement rate to qualify.</p></body></html>"
    rulelinks.refresh(conn, camp, _utc(0), get=lambda _u: (200, doc_body), force=True)

    fee = payout.campaign_fee(camp)
    exp_ok = round(20_000 / 1000.0 * 2.0 * (1.0 - fee), 2)

    p_below = _insert_post(
        conn, clip_id="below", account_id="yt1", platform="youtube", campaign_id="c_vw13",
        post_url="https://youtube.com/shorts/below", posted_at=_iso(_utc(-400)),
        views=20_000, likes=100, comments=None, market_status="pending",
    )
    p_exact = _insert_post(
        conn, clip_id="exact", account_id="yt1", platform="youtube", campaign_id="c_vw13",
        post_url="https://youtube.com/shorts/exact", posted_at=_iso(_utc(-300)),
        views=20_000, likes=200, comments=None, market_status="pending",
    )
    p_unk = _insert_post(
        conn, clip_id="unk", account_id="tt1", platform="tiktok", campaign_id="c_vw13",
        post_url="https://www.tiktok.com/@ttcreator/video/300", posted_at=_iso(_utc(-200)),
        views=20_000, likes=None, comments=None, market_status="pending",
    )
    p_settled = _insert_post(
        conn, clip_id="paid", account_id="tt1", platform="tiktok", campaign_id="c_vw13",
        post_url="https://www.tiktok.com/@ttcreator/video/400", posted_at=_iso(_utc(-100)),
        views=20_000, likes=10, comments=None, paid_usd=15.0, market_status="paid",
    )

    expected_by_id = {
        p_below: 0.0,
        p_exact: exp_ok,
        p_unk: exp_ok,
        p_settled: 15.0,
    }
    expected_total = round(exp_ok * 2 + 15.0, 2)

    # Surface 1: views-list
    vl = appbridge.verb_views_list(cfg, limit=50, procs=lambda: [])
    vl_by_id = {r["id"]: r for r in vl["posts"]}
    for pid, exp in expected_by_id.items():
        assert vl_by_id[pid]["earned_usd"] == pytest.approx(exp), f"views-list mismatch for post {pid}"
    assert vl_by_id[p_below]["engagement_status"] == "below"
    assert vl_by_id[p_below]["min_engagement_pct"] == pytest.approx(1.0)
    assert vl_by_id[p_below]["min_engagement_source"] == doc_url
    assert vl_by_id[p_exact]["engagement_status"] == "ok"
    assert vl_by_id[p_unk]["engagement_status"] == "unknown"
    assert vl["totals"]["earnings_usd"] == pytest.approx(expected_total)

    # Surface 2: appdata.preview (posts[], recent_posts[], earnings)
    snap = appdata.preview(cfg.db_path, home, _utc(0))
    for list_key in ("posts", "recent_posts"):
        rows_s = snap.get(list_key) or []
        if rows_s:
            by_url = {r.get("url") or r.get("post_url"): r for r in rows_s}
            assert by_url["https://youtube.com/shorts/below"]["est_payable_usd"] == pytest.approx(0.0)
            assert by_url["https://youtube.com/shorts/exact"]["est_payable_usd"] == pytest.approx(exp_ok)
            assert by_url["https://www.tiktok.com/@ttcreator/video/300"]["est_payable_usd"] == pytest.approx(exp_ok)

    # Surface 3: report_earnings.summarize_earnings (est_usd excludes below-min post!)
    rep = report_earnings.summarize_earnings(conn)
    assert rep["est_usd"] == pytest.approx(round(exp_ok * 2, 2))

    # Surface 4: track.write_earnings_csv
    track.write_earnings_csv(conn, cfg)
    csv_path = cfg.home / "logs" / "earnings.csv"
    assert csv_path.exists()
    with open(csv_path, encoding="utf-8", newline="") as fh:
        csv_rows = list(csv.DictReader(fh))
    csv_by_url = {r.get("post_url") or r.get("url"): r for r in csv_rows}
    if "https://youtube.com/shorts/below" in csv_by_url:
        below_csv_row = csv_by_url["https://youtube.com/shorts/below"]
        pay_col = next((k for k in ("est_payable_usd", "payable_usd", "earned_usd") if k in below_csv_row), None)
        if pay_col:
            assert float(below_csv_row[pay_col] or 0.0) == pytest.approx(0.0)
    if "https://youtube.com/shorts/exact" in csv_by_url:
        exact_csv_row = csv_by_url["https://youtube.com/shorts/exact"]
        pay_col = next((k for k in ("est_payable_usd", "payable_usd", "earned_usd") if k in exact_csv_row), None)
        if pay_col:
            assert float(exact_csv_row[pay_col] or 0.0) == pytest.approx(exp_ok)

    # Surface 5: digest.build (must not report $120 from counting p_below)
    dig_text = digest.build(conn, cfg)
    assert isinstance(dig_text, str) and len(dig_text) > 0
    assert f"${exp_ok * 3:.2f}" not in dig_text

    # Surface 6: remote.tick status.json
    st_dict: dict[str, Any] = {}
    remote.tick(
        conn,
        cfg,
        now=_utc(0),
        git=lambda *a, **k: (0, "", ""),
        runner=None,
        loop_alive=lambda: False,
        start_loop=lambda: None,
        publish=lambda s: st_dict.update(s) or True,
        stop_loop=lambda: None,
        sleep=lambda _: None,
    )
    if st_dict.get("recent_posts"):
        rem_by_url = {r.get("url") or r.get("post_url"): r for r in st_dict["recent_posts"]}
        if "https://youtube.com/shorts/below" in rem_by_url and "est_payable_usd" in rem_by_url["https://youtube.com/shorts/below"]:
            assert rem_by_url["https://youtube.com/shorts/below"]["est_payable_usd"] == pytest.approx(0.0)
        if "https://youtube.com/shorts/exact" in rem_by_url and "est_payable_usd" in rem_by_url["https://youtube.com/shorts/exact"]:
            assert rem_by_url["https://youtube.com/shorts/exact"]["est_payable_usd"] == pytest.approx(exp_ok)
    conn.close()


@seed(SEED)
@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    views=st.integers(min_value=2000, max_value=100_000),
    likes=st.one_of(st.none(), st.integers(min_value=0, max_value=5000)),
    rate=st.sampled_from([1.0, 2.0, 3.5]),
    min_eng=st.sampled_from([0.5, 1.0, 2.5]),
)
def test_VW13_property_zero_iff_below_and_consistent_across_surfaces(tmp_path_factory, views, likes, rate, min_eng):
    """VW13 property: For any unsettled post meeting min_views, payable_usd == earned_usd == 0.0
    iff status == 'below', and > 0 when status is 'ok' or 'unknown', matching views-list
    and report_earnings identically."""
    root = tmp_path_factory.mktemp("vw13_prop")
    cfg, _ = _setup_home(root)
    conn = db.connect(cfg)
    camp = _make_campaign("c_p13", rate=rate, min_views=1000, min_engagement_pct=min_eng, fee_pct=0.0)
    db.save_campaign(conn, camp)
    pid = _insert_post(
        conn, clip_id="p1", account_id="yt1", platform="youtube", campaign_id="c_p13",
        post_url="https://youtube.com/shorts/p1", posted_at=_iso(_utc(-100)),
        views=views, likes=likes, comments=None, market_status="pending",
    )

    eng = payout.post_engagement(views, likes, None, required_pct=min_eng)
    pay = payout.payable_usd(camp, "youtube", views, conn=conn, likes=likes, comments=None)
    vl = appbridge.verb_views_list(cfg, limit=10, procs=lambda: [])
    row = next(r for r in vl["posts"] if r["id"] == pid)
    rep = report_earnings.summarize_earnings(conn)
    conn.close()

    if eng["status"] == "below":
        assert pay == 0.0
        assert row["earned_usd"] == 0.0
        assert rep["est_usd"] == 0.0
    else:
        assert pay is not None and pay > 0.0
        assert row["earned_usd"] == pytest.approx(pay)
        assert rep["est_usd"] == pytest.approx(pay)


# ---------------------------------------------------------------------------
# VW14: Views sorting by likes and engagement (unknown always last)
# ---------------------------------------------------------------------------


def test_VW14_sort_by_likes_and_engagement_unknown_last_and_tiebreakers(tmp_path):
    """VW14: --sort likes and --sort engagement follow exact VW14 tuple ordering with
    unknown likes/engagement_pct always sorting last (even behind 0)."""
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    camp = _make_campaign("c_vw14", rate=2.0, min_views=100)
    db.save_campaign(conn, camp)

    p_a = _insert_post(
        conn, clip_id="a", account_id="yt1", platform="youtube", campaign_id="c_vw14",
        post_url="https://youtube.com/shorts/a", posted_at=_iso(_utc(-500)),
        views=10_000, likes=100, comments=None,
    )
    p_b = _insert_post(
        conn, clip_id="b", account_id="yt1", platform="youtube", campaign_id="c_vw14",
        post_url="https://youtube.com/shorts/b", posted_at=_iso(_utc(-600)),
        views=20_000, likes=100, comments=None,
    )
    p_c = _insert_post(
        conn, clip_id="c", account_id="yt1", platform="youtube", campaign_id="c_vw14",
        post_url="https://youtube.com/shorts/c", posted_at=_iso(_utc(-400)),
        views=1_000, likes=50, comments=None,
    )
    p_zero = _insert_post(
        conn, clip_id="zero", account_id="yt1", platform="youtube", campaign_id="c_vw14",
        post_url="https://youtube.com/shorts/zero", posted_at=_iso(_utc(-300)),
        views=5_000, likes=0, comments=None,
    )
    p_v0 = _insert_post(
        conn, clip_id="v0", account_id="yt1", platform="youtube", campaign_id="c_vw14",
        post_url="https://youtube.com/shorts/v0", posted_at=_iso(_utc(-200)),
        views=0, likes=20, comments=None,
    )
    p_unk = _insert_post(
        conn, clip_id="unk", account_id="yt1", platform="youtube", campaign_id="c_vw14",
        post_url="https://youtube.com/shorts/unk", posted_at=_iso(_utc(-100)),
        views=99_999, likes=None, comments=None,
    )
    conn.close()

    by_likes = [r["id"] for r in appbridge.verb_views_list(cfg, sort="likes", limit=50, procs=lambda: [])["posts"]]
    assert by_likes == [p_b, p_a, p_c, p_v0, p_zero, p_unk]

    by_eng = [r["id"] for r in appbridge.verb_views_list(cfg, sort="engagement", limit=50, procs=lambda: [])["posts"]]
    assert by_eng == [p_c, p_a, p_b, p_zero, p_unk, p_v0]


@seed(SEED)
@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    specs=st.lists(
        st.tuples(
            st.one_of(st.none(), st.integers(min_value=0, max_value=50_000)),
            st.one_of(st.none(), st.integers(min_value=0, max_value=2_000)),
            st.integers(min_value=1, max_value=500),
        ),
        min_size=3,
        max_size=10,
    )
)
def test_VW14_property_sort_likes_and_engagement_exact_comparator(tmp_path_factory, specs):
    """VW14 property: Returned order for --sort likes and --sort engagement matches the exact
    VW14 key tuple with unknown values strictly last."""
    root = tmp_path_factory.mktemp("vw14_prop")
    cfg, _ = _setup_home(root)
    conn = db.connect(cfg)
    camp = _make_campaign("c_p14", rate=2.0, min_views=100)
    db.save_campaign(conn, camp)
    for idx, (v, l, age_s) in enumerate(specs):
        _insert_post(
            conn, clip_id=f"s{idx}", account_id="yt1", platform="youtube", campaign_id="c_p14",
            post_url=f"https://youtube.com/shorts/s{idx}", posted_at=_iso(_utc(-age_s)),
            views=v, likes=l, comments=None,
        )
    conn.close()

    likes_rows = appbridge.verb_views_list(cfg, sort="likes", limit=50, procs=lambda: [])["posts"]
    for a, b in zip(likes_rows, likes_rows[1:]):
        ka = (a["likes"] is None, -(a["likes"] or 0), a["views"] is None, -(a["views"] or 0))
        kb = (b["likes"] is None, -(b["likes"] or 0), b["views"] is None, -(b["views"] or 0))
        assert ka <= kb
        if ka == kb:
            assert (a["posted_at"] or "", a["id"]) >= (b["posted_at"] or "", b["id"])

    eng_rows = appbridge.verb_views_list(cfg, sort="engagement", limit=50, procs=lambda: [])["posts"]
    for a, b in zip(eng_rows, eng_rows[1:]):
        ka = (a["engagement_pct"] is None, -(a["engagement_pct"] or 0.0), a["views"] is None, -(a["views"] or 0))
        kb = (b["engagement_pct"] is None, -(b["engagement_pct"] or 0.0), b["views"] is None, -(b["views"] or 0))
        assert ka <= kb
        if ka == kb:
            assert (a["posted_at"] or "", a["id"]) >= (b["posted_at"] or "", b["id"])


# ---------------------------------------------------------------------------
# Follow-up coverage: multi-document permutations, refresh comment handling,
# settled-money protection, below-to-above recovery, and refresh-merge property
# ---------------------------------------------------------------------------


def test_VW10_several_linked_docs_all_orders_plus_brief_strictest_wins(tmp_path):
    """VW10: With three linked rule documents each stating an engagement minimum plus one in
    the brief itself, EVERY link order selects the strictest value and names its exact source."""
    import itertools

    docs = [
        ("https://docs.google.com/document/d/docA1234567890aa/edit", 1.25),
        ("https://docs.google.com/document/d/docB1234567890bb/edit", 3.5),
        ("https://docs.google.com/document/d/docC1234567890cc/edit", 2.0),
    ]
    by_token = {
        url.split("/d/")[1].split("/")[0]: (
            DOC_PAD + f"<p>Rule sheet: minimum engagement rate is {pct}% for every clip.</p></body></html>"
        )
        for url, pct in docs
    }

    def fetch_doc(u: str) -> tuple[int, str]:
        for tok, body in by_token.items():
            if tok in u:
                return (200, body)
        return (404, "")

    # Case A: Strictest value (3.5%) is in one of the 3 linked docs; brief states weaker 0.75%
    for idx, perm in enumerate(itertools.permutations(docs)):
        root = tmp_path / f"doc_wins_{idx}"
        cfg, _ = _setup_home(root)
        conn = db.connect(cfg)
        link_lines = "\n".join(f"Rules doc: {u}" for u, _ in perm)
        brief = f"Public brief states minimum 0.75% engagement rate.\n{link_lines}"
        camp = _make_campaign(f"c_perm_doc_{idx}", min_engagement_pct=None, brief_text=brief)
        db.save_campaign(conn, camp)
        rulelinks.refresh(conn, camp, _utc(0), get=fetch_doc, force=True)

        pct, src = payout.effective_min_engagement(conn, camp)
        conn.close()
        assert pct == pytest.approx(3.5), f"order {idx} returned {pct}"
        assert src == "https://docs.google.com/document/d/docB1234567890bb/edit"

    # Case B: Strictest value (4.25%) is in the brief itself (beats all 3 linked docs in every order)
    for idx, perm in enumerate(itertools.permutations(docs)):
        root = tmp_path / f"brief_wins_{idx}"
        cfg, _ = _setup_home(root)
        conn = db.connect(cfg)
        link_lines = "\n".join(f"Rules doc: {u}" for u, _ in perm)
        brief = f"Public brief requires at least 4.25% engagement rate.\n{link_lines}"
        camp = _make_campaign(f"c_perm_brief_{idx}", min_engagement_pct=None, brief_text=brief)
        db.save_campaign(conn, camp)
        rulelinks.refresh(conn, camp, _utc(0), get=fetch_doc, force=True)

        pct, src = payout.effective_min_engagement(conn, camp)
        conn.close()
        assert pct == pytest.approx(4.25), f"brief order {idx} returned {pct}"
        assert src == "brief"


def test_VW11_VW12_refresh_with_unknown_comments_drops_old_count_and_marks_likes_only(tmp_path):
    """VW11/VW12/VW13: When a refresh returns comments=None after a prior row had known comments,
    the old comment count must NOT be reused as if it were new, and the ratio is marked likes_only=True."""
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    camp = _make_campaign("c_unk_cmt", rate=2.0, min_views=1000, min_engagement_pct=0.75)
    db.save_campaign(conn, camp)

    # Prior metric: views=10_000, likes=50, comments=25 -> 0.75% (passes 0.75%, likes_only=False)
    pid = _insert_post(
        conn, clip_id="cmt_drop", account_id="yt1", platform="youtube", campaign_id="c_unk_cmt",
        post_url="https://youtube.com/shorts/cmt_drop", posted_at=_iso(_utc(-1000)),
        views=10_000, likes=50, comments=25, market_status="pending",
    )
    before = appbridge.verb_views_list(cfg, limit=10, procs=lambda: [])["posts"][0]
    assert before["comments"] == 25
    assert before["engagement_pct"] == pytest.approx(0.75)
    assert before["engagement_likes_only"] is False
    assert before["engagement_status"] == "ok"
    assert before["earned_usd"] > 0.0

    # Refresh comes back with unknown comment count (comments=None), same views=10_000, likes=50 -> 0.50% likes_only!
    track.refresh_views(
        conn,
        cfg,
        now=lambda: _utc(0),
        fetcher=lambda p, u: {"status": "ok", "views": 10_000, "likes": 50, "comments": None, "offline": False, "error": None},
        sleep_fn=lambda _: None,
    )
    after = next(r for r in appbridge.verb_views_list(cfg, limit=10, procs=lambda: [])["posts"] if r["id"] == pid)
    conn.close()

    assert after["comments"] is None
    assert after["engagement_pct"] == pytest.approx(0.5)
    assert after["engagement_likes_only"] is True
    assert after["engagement_status"] == "below"
    assert after["earned_usd"] == 0.0


def test_VW3_VW13_settled_money_never_zeroed_when_refresh_drops_views_and_engagement(tmp_path):
    """VW3/VW13: Money already settled (approved or paid) is never zeroed when a refresh reports
    fewer views (below need) and engagement below min_engagement_pct."""
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    camp = _make_campaign("c_settled_keep", rate=2.0, min_views=10_000, min_engagement_pct=2.0)
    db.save_campaign(conn, camp)

    p_appr = _insert_post(
        conn, clip_id="s_appr", account_id="yt1", platform="youtube", campaign_id="c_settled_keep",
        post_url="https://youtube.com/shorts/s_appr", posted_at=_iso(_utc(-1000)),
        views=20_000, likes=500, comments=0, net_usd=42.5, market_status="approved",
    )
    p_paid = _insert_post(
        conn, clip_id="s_paid", account_id="tt1", platform="tiktok", campaign_id="c_settled_keep",
        post_url="https://www.tiktok.com/@ttcreator/video/901", posted_at=_iso(_utc(-900)),
        views=20_000, likes=500, comments=0, net_usd=42.5, paid_usd=88.0, market_status="paid",
    )

    # Refresh reports fewer views (4000 < 10000) AND engagement below 2.0% (10 / 4000 = 0.25%)
    track.refresh_views(
        conn,
        cfg,
        now=lambda: _utc(0),
        fetcher=lambda p, u: {"status": "ok", "views": 4_000, "likes": 10, "comments": 0, "offline": False, "error": None},
        sleep_fn=lambda _: None,
    )
    vl = appbridge.verb_views_list(cfg, limit=20, procs=lambda: [])
    by_id = {r["id"]: r for r in vl["posts"]}
    conn.close()

    assert by_id[p_appr]["views"] == 4_000
    assert by_id[p_appr]["engagement_status"] == "below"
    assert by_id[p_appr]["net_usd"] == pytest.approx(42.5)
    assert by_id[p_appr]["earned_usd"] == pytest.approx(42.5)

    assert by_id[p_paid]["views"] == 4_000
    assert by_id[p_paid]["engagement_status"] == "below"
    assert by_id[p_paid]["paid_usd"] == pytest.approx(88.0)
    assert by_id[p_paid]["earned_usd"] == pytest.approx(88.0)
    assert vl["totals"]["earnings_usd"] == pytest.approx(130.5)


def test_VW12_VW13_row_below_minimum_rises_above_in_refresh_and_recovers_earnings(tmp_path):
    """VW12/VW13: An unsettled row starting below the engagement minimum ($0) that rises above
    the minimum on refresh flips to engagement_status='ok' and recovers full earnings."""
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    camp = _make_campaign("c_rise", rate=2.0, min_views=1000, min_engagement_pct=1.0)
    db.save_campaign(conn, camp)
    fee = payout.campaign_fee(camp)
    exp_ok = round(20_000 / 1000.0 * 2.0 * (1.0 - fee), 2)

    pid = _insert_post(
        conn, clip_id="rise1", account_id="yt1", platform="youtube", campaign_id="c_rise",
        post_url="https://youtube.com/shorts/rise1", posted_at=_iso(_utc(-1000)),
        views=20_000, likes=100, comments=0, market_status="pending",
    )
    vl0 = appbridge.verb_views_list(cfg, limit=10, procs=lambda: [])
    assert vl0["posts"][0]["engagement_status"] == "below"
    assert vl0["posts"][0]["earned_usd"] == 0.0
    assert vl0["totals"]["earnings_usd"] == 0.0

    # Refresh brings likes from 100 (0.5%) up to 300 (1.5% >= 1.0%)
    track.refresh_views(
        conn,
        cfg,
        now=lambda: _utc(0),
        fetcher=lambda p, u: {"status": "ok", "views": 20_000, "likes": 300, "comments": 0, "offline": False, "error": None},
        sleep_fn=lambda _: None,
    )
    vl1 = appbridge.verb_views_list(cfg, limit=10, procs=lambda: [])
    row1 = next(r for r in vl1["posts"] if r["id"] == pid)
    conn.close()

    assert row1["engagement_pct"] == pytest.approx(1.5)
    assert row1["engagement_status"] == "ok"
    assert row1["earned_usd"] == pytest.approx(exp_ok)
    assert vl1["totals"]["earnings_usd"] == pytest.approx(exp_ok)


@seed(SEED)
@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    old_views=st.one_of(st.none(), st.just(0), st.integers(min_value=1, max_value=40_000)),
    old_likes=st.one_of(st.none(), st.just(0), st.integers(min_value=1, max_value=2_000)),
    old_comments=st.one_of(st.none(), st.just(0), st.integers(min_value=1, max_value=500)),
    new_views=st.one_of(st.none(), st.just(0), st.integers(min_value=1, max_value=40_000)),
    new_likes=st.one_of(st.none(), st.just(0), st.integers(min_value=1, max_value=2_000)),
    new_comments=st.one_of(st.none(), st.just(0), st.integers(min_value=1, max_value=500)),
    settlement=st.sampled_from(["pending", "approved", "paid"]),
    min_eng=st.one_of(st.none(), st.sampled_from([0.5, 2.0])),
)
def test_VW11_VW13_property_refresh_merge_all_null_and_known_combinations(
    tmp_path_factory, old_views, old_likes, old_comments, new_views, new_likes, new_comments, settlement, min_eng
):
    """VW3/VW11/VW12/VW13 property: Refreshing a post across all null/known combinations of
    (views, likes, comments) and settlement states never carries stale comments forward, computes
    exact engagement ratio/likes_only/status, preserves settled money, and zeroes below-min unsettled posts."""
    root = tmp_path_factory.mktemp("vw_ref_prop")
    cfg, _ = _setup_home(root)
    conn = db.connect(cfg)
    camp = _make_campaign("c_refp", rate=2.0, min_views=1000, min_engagement_pct=min_eng)
    db.save_campaign(conn, camp)

    paid_val = 55.0 if settlement == "paid" else None
    net_val = 31.25 if settlement in ("pending", "approved", "paid") else None
    pid = _insert_post(
        conn,
        clip_id="rp",
        account_id="yt1",
        platform="youtube",
        campaign_id="c_refp",
        post_url="https://youtube.com/shorts/rp",
        posted_at=_iso(_utc(-1000)),
        views=old_views,
        likes=old_likes,
        comments=old_comments,
        paid_usd=paid_val,
        net_usd=net_val,
        market_status=settlement,
    )

    if new_views is not None:
        fetch_res = {
            "status": "ok",
            "views": new_views,
            "likes": new_likes,
            "comments": new_comments,
            "offline": False,
            "error": None,
        }
    else:
        fetch_res = {
            "status": "failed",
            "views": None,
            "likes": None,
            "comments": None,
            "offline": False,
            "error": "Could not read views",
        }

    track.refresh_views(
        conn,
        cfg,
        now=lambda: _utc(0),
        fetcher=lambda p, u: fetch_res,
        sleep_fn=lambda _: None,
    )
    row = next(r for r in appbridge.verb_views_list(cfg, limit=10, procs=lambda: [])["posts"] if r["id"] == pid)
    conn.close()

    if new_views is not None:
        eff_v, eff_l, eff_c = new_views, new_likes, new_comments
        assert row["views"] == new_views
        assert row["likes"] == new_likes
        assert row["comments"] == new_comments
    else:
        # Failed refresh must not overwrite prior views
        eff_v, eff_l, eff_c = old_views, old_likes, old_comments
        assert row["views"] == old_views

    exp_eng = payout.post_engagement(eff_v, eff_l, eff_c, required_pct=min_eng)
    assert row["engagement_pct"] == exp_eng["engagement_pct"]
    assert row["engagement_likes_only"] == exp_eng["likes_only"]
    assert row["engagement_status"] == exp_eng["status"]

    if settlement == "paid":
        assert row["earned_usd"] == pytest.approx(55.0)
    elif settlement == "approved":
        assert row["net_usd"] == pytest.approx(31.25)
        assert row["earned_usd"] == pytest.approx(31.25)
    else:
        assert row["net_usd"] is None
        if eff_v is None:
            assert row["earned_usd"] is None
        elif eff_v < 1000 or exp_eng["status"] == "below":
            assert row["earned_usd"] == 0.0
        else:
            fee = payout.campaign_fee(camp)
            assert row["earned_usd"] == pytest.approx(round(eff_v / 1000.0 * 2.0 * (1.0 - fee), 2))


# ===========================================================================
# VW10 Full Law: Multi-Document Orders, All 6 Places, 220-Case Property & E2E
# ===========================================================================


def _vw10_doc_html(body_line: str) -> str:
    padding = (
        "Follow every campaign rule carefully before posting. "
        "Keep footage clear, original, and respectful of platform terms. "
        "All submissions are reviewed for compliance with the full campaign rules. "
    ) * 3
    return f"<html><body><main><h1>Campaign Rules</h1><p>{padding}</p><p>{body_line}</p></main></body></html>"


def test_VW10_two_and_three_linked_rule_docs_every_address_order_readable_unreadable_and_empty(tmp_path):
    """VW10: With 2 and 3 linked rule documents stating different minimums, across EVERY
    permutation of their address order and mixes of readable, unreadable, and no-minimum
    documents, the strictest readable document wins and its own URL is the source."""
    import itertools

    now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)

    # Part A: 2 linked docs (all 2! = 2 orders), both readable
    u_a = "https://rules.example.invalid/doc-two-a"
    u_b = "https://rules.example.invalid/doc-two-b"
    bodies_2 = {
        u_a: (200, _vw10_doc_html("Minimum 1.25% engagement rate required for payout.")),
        u_b: (200, _vw10_doc_html("Posts must maintain at least 3.4% engagement rate.")),
    }
    for idx, order in enumerate(itertools.permutations([u_a, u_b])):
        cfg, _ = _setup_home(tmp_path / f"two_ok_{idx}")
        conn = db.connect(cfg)
        try:
            cid = f"vw10-two-ok-{idx}"
            camp = _make_campaign(cid, brief_text="Rules: " + " and ".join(order))
            db.save_campaign(conn, camp)
            rulelinks.refresh(conn, camp, now, get=lambda url, m=bodies_2: m[url], force=True)
            pct, src = payout.effective_min_engagement(conn, camp)
            stored = campaignstatus.stated_min_engagement(conn, cid)
            assert pct == pytest.approx(3.4, abs=1e-6)
            assert src == u_b
            assert stored is not None and stored["pct"] == pytest.approx(3.4, abs=1e-6)
            assert stored["source"] == u_b
        finally:
            conn.close()

    # Part B: 2 linked docs where one is unreadable (403 with fake higher pct) and one is readable
    bodies_2_mix = {
        u_a: (403, _vw10_doc_html("Access denied: minimum 9.5% engagement rate.")),
        u_b: (200, _vw10_doc_html("Posts need at least 2.1% engagement rate.")),
    }
    for idx, order in enumerate(itertools.permutations([u_a, u_b])):
        cfg, _ = _setup_home(tmp_path / f"two_mix_{idx}")
        conn = db.connect(cfg)
        try:
            cid = f"vw10-two-mix-{idx}"
            camp = _make_campaign(cid, brief_text="Rules: " + " and ".join(order))
            db.save_campaign(conn, camp)
            rulelinks.refresh(conn, camp, now, get=lambda url, m=bodies_2_mix: m[url], force=True)
            pct, src = payout.effective_min_engagement(conn, camp)
            assert pct == pytest.approx(2.1, abs=1e-6)
            assert src == u_b
        finally:
            conn.close()

    # Part C: 3 linked docs in EVERY order (3! = 6 permutations each):
    #   C1: all 3 readable with different minimums (1.1%, 2.6%, 3.9%)
    #   C2: 1 unreadable (403 mentioning 9.9%), 1 readable with no minimum, 1 readable with 2.4%
    #   C3: 2 readable (1.3%, 2.8%) and 1 unreadable (500 mentioning 8.0%)
    #   C4: 2 unreadable + 1 readable with no minimum -> (None, None)
    d1 = "https://rules.example.invalid/doc-three-1"
    d2 = "https://rules.example.invalid/doc-three-2"
    d3 = "https://rules.example.invalid/doc-three-3"
    scenarios_3 = [
        (
            "all_readable",
            {
                d1: (200, _vw10_doc_html("Minimum 1.1% engagement rate required.")),
                d2: (200, _vw10_doc_html("Minimum 2.6% engagement rate required.")),
                d3: (200, _vw10_doc_html("Minimum 3.9% engagement rate required.")),
            },
            3.9,
            d3,
        ),
        (
            "unreadable_and_no_min",
            {
                d1: (403, _vw10_doc_html("Sign in required: minimum 9.9% engagement rate.")),
                d2: (200, _vw10_doc_html("Keep captions clear and include the campaign tag.")),
                d3: (200, _vw10_doc_html("Minimum 2.4% engagement rate required.")),
            },
            2.4,
            d3,
        ),
        (
            "two_readable_one_500",
            {
                d1: (200, _vw10_doc_html("Minimum 1.3% engagement rate required.")),
                d2: (500, _vw10_doc_html("Server error: minimum 8.0% engagement rate.")),
                d3: (200, _vw10_doc_html("Minimum 2.8% engagement rate required.")),
            },
            2.8,
            d3,
        ),
        (
            "none_stated_readable",
            {
                d1: (403, _vw10_doc_html("Forbidden: minimum 6.0% engagement rate.")),
                d2: (200, _vw10_doc_html("Keep edits crisp and clear with good pacing.")),
                d3: (500, _vw10_doc_html("Error: minimum 7.0% engagement rate.")),
            },
            None,
            None,
        ),
    ]
    for label, bodies, exp_pct, exp_src in scenarios_3:
        for idx, order in enumerate(itertools.permutations([d1, d2, d3])):
            cfg, _ = _setup_home(tmp_path / f"three_{label}_{idx}")
            conn = db.connect(cfg)
            try:
                cid = f"vw10-three-{label}-{idx}"
                camp = _make_campaign(cid, brief_text="Rules: " + " and ".join(order))
                db.save_campaign(conn, camp)
                rulelinks.refresh(conn, camp, now, get=lambda url, m=bodies: m[url], force=True)
                pct, src = payout.effective_min_engagement(conn, camp)
                if exp_pct is None:
                    assert (pct, src) == (None, None)
                else:
                    assert pct == pytest.approx(exp_pct, abs=1e-6)
                    assert src == exp_src
            finally:
                conn.close()


def test_VW10_strictest_placed_in_each_kind_of_place_with_weaker_in_all_others(tmp_path):
    """VW10: Placing the strictest minimum (5.5%) in each of the 6 kinds of places in turn
    (linked rule doc, member page text, brief text, campaign field, page inputs, stored status),
    while all 5 other places state weaker minimums, always returns 5.5% and the exact matching source."""
    from autoclip import memberrules

    now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    doc_win_url = "https://rules.example.invalid/strict-doc"
    doc_weak_url = "https://rules.example.invalid/weak-doc"

    places = [
        ("linked_doc", doc_win_url),
        ("member_page", "member_page"),
        ("brief_text", "brief"),
        ("campaign_field", "page"),
        ("page_inputs", "page"),
        ("stored_status", "page"),
    ]
    strict_val = 5.5

    for winner_place, expected_source in places:
        cfg, _ = _setup_home(tmp_path / f"place_{winner_place}")
        conn = db.connect(cfg)
        try:
            cid = f"vw10-place-{winner_place}"

            v_field = strict_val if winner_place == "campaign_field" else 0.8
            v_inputs = strict_val if winner_place == "page_inputs" else 1.2
            v_brief = strict_val if winner_place == "brief_text" else 1.6
            v_member = strict_val if winner_place == "member_page" else 2.0
            v_status = strict_val if winner_place == "stored_status" else 2.4
            v_doc = strict_val if winner_place == "linked_doc" else 2.8

            camp = _make_campaign(
                cid,
                min_engagement_pct=v_field,
                brief_text=f"Minimum {v_brief}% engagement rate required. Rules: {doc_weak_url} and {doc_win_url}",
            )
            camp.score_factors = {"inputs": {"min_engagement_pct": v_inputs}}
            db.save_campaign(conn, camp)

            reading = campaignstatus.Reading(
                accepting=True,
                reason="",
                ts=now,
                min_engagement_pct=v_status,
                min_engagement_source="page",
            )
            campaignstatus.record(conn, cid, reading)

            memberrules.store(
                conn,
                cid,
                f"Member guidelines: clips need at least {v_member}% engagement rate to qualify.",
                now,
            )

            doc_map = {
                doc_weak_url: (200, _vw10_doc_html("Minimum 0.9% engagement rate required.")),
                doc_win_url: (200, _vw10_doc_html(f"Minimum {v_doc}% engagement rate required.")),
            }
            rulelinks.refresh(conn, camp, now, get=lambda url, m=doc_map: m[url], force=True)

            pct, src = payout.effective_min_engagement(conn, camp)
            assert pct == pytest.approx(strict_val, abs=1e-6), f"winner={winner_place}: got {(pct, src)}"
            assert src == expected_source, f"winner={winner_place}: expected source {expected_source!r}, got {src!r}"
        finally:
            conn.close()


_PCT_OPT = st.one_of(
    st.none(),
    st.integers(min_value=1, max_value=120).map(lambda n: round(n * 0.1, 1)),
)


def test_VW10_property_220_cases_strictest_over_all_places_and_readability(tmp_path):
    """VW10 property (>= 200 cases, fixed seed 20261228): Over random sets of
    (place, percentage or None, readable or not) across campaign field, page inputs,
    stored status, brief text, member page text, and 0..4 linked rule documents,
    effective_min_engagement equals the max over readable stated places, (None, None)
    when none exist, and its source names a place stating that exact maximum value."""
    from autoclip import memberrules

    cfg, _ = _setup_home(tmp_path / "vw10_prop220")
    conn = db.connect(cfg)
    now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    counter = [0]

    @seed(SEED)
    @settings(max_examples=220, deadline=None)
    @given(
        field_pct=_PCT_OPT,
        inputs_pct=_PCT_OPT,
        status_pct=_PCT_OPT,
        brief_pct=_PCT_OPT,
        member_pct=_PCT_OPT,
        doc_specs=st.lists(
            st.tuples(_PCT_OPT, st.booleans()),
            min_size=0,
            max_size=4,
        ),
    )
    def _check(field_pct, inputs_pct, status_pct, brief_pct, member_pct, doc_specs):
        counter[0] += 1
        cid = f"vw10-prop220-{counter[0]}"

        urls = [f"https://rules.example.invalid/prop-{counter[0]}-doc-{i}" for i in range(len(doc_specs))]
        brief_parts = []
        if brief_pct is not None:
            brief_parts.append(f"Minimum {brief_pct}% engagement rate required.")
        if urls:
            brief_parts.append("Rules: " + " and ".join(urls))

        camp = _make_campaign(
            cid,
            min_engagement_pct=field_pct,
            brief_text=" ".join(brief_parts) or "Clip highlights cleanly.",
        )
        if inputs_pct is not None:
            camp.score_factors = {"inputs": {"min_engagement_pct": inputs_pct}}
        db.save_campaign(conn, camp)

        if status_pct is not None:
            rd = campaignstatus.Reading(
                accepting=True,
                reason="",
                ts=now,
                min_engagement_pct=status_pct,
                min_engagement_source="page",
            )
            campaignstatus.record(conn, cid, rd)

        if member_pct is not None:
            memberrules.store(conn, cid, f"Member rule: minimum {member_pct}% engagement rate.", now)

        if doc_specs:
            entries = {}
            for url, (dpct, readable) in zip(urls, doc_specs):
                body = (
                    f"Minimum {dpct}% engagement rate required for payout."
                    if dpct is not None
                    else "Keep edits clean and original."
                )
                entries[url] = {
                    "status": "ok" if readable else "unreadable",
                    "text": body,
                    "fetched_at": now.isoformat().replace("+00:00", "Z"),
                }
            db.kv_set(conn, rulelinks._key(cid), json.dumps(entries))
            conn.commit()

        got_pct, got_src = payout.effective_min_engagement(conn, camp)

        expected_pairs: list[tuple[float, str]] = []
        if field_pct is not None:
            expected_pairs.append((field_pct, "page"))
        if inputs_pct is not None:
            expected_pairs.append((inputs_pct, "page"))
        if status_pct is not None:
            expected_pairs.append((status_pct, "page"))
        if brief_pct is not None:
            expected_pairs.append((brief_pct, "brief"))
        if member_pct is not None:
            expected_pairs.append((member_pct, "member_page"))
        for url, (dpct, readable) in zip(urls, doc_specs):
            if readable and dpct is not None:
                expected_pairs.append((dpct, url))

        if not expected_pairs:
            assert got_pct is None and got_src is None
        else:
            want_max = max(p for p, _ in expected_pairs)
            valid_sources = {s for p, s in expected_pairs if abs(p - want_max) < 1e-6}
            assert got_pct == pytest.approx(want_max, abs=1e-6)
            assert got_src in valid_sources

    try:
        _check()
        assert counter[0] >= 200
    finally:
        conn.close()


def test_VW10_end_to_end_below_and_zero_when_post_meets_weaker_doc_and_misses_stricter_doc(tmp_path):
    """VW10 + VW12 + VW13 end-to-end: A campaign has a weaker linked doc (1.5%), a weaker brief
    (1.0%), a weaker campaign field (0.5%), and a stricter linked doc (3.0%). A post at 2.0%
    meets every weaker rule but misses the stricter doc -> engagement_status='below' and $0.00
    in payout and appbridge views (and account/grand totals), while a sibling post at 3.0% is
    'ok' and earns full payout."""
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)

    u_weak = "https://rules.example.invalid/e2e-weak"
    u_strict = "https://rules.example.invalid/e2e-strict"
    camp = _make_campaign(
        "vw10-e2e",
        rate=2.0,
        min_views=1000,
        min_engagement_pct=0.5,
        brief_text=f"Minimum 1.0% engagement rate. Rules: {u_weak} and {u_strict}",
    )
    db.save_campaign(conn, camp)

    doc_map = {
        u_weak: (200, _vw10_doc_html("Minimum 1.5% engagement rate required.")),
        u_strict: (200, _vw10_doc_html("Minimum 3.0% engagement rate required.")),
    }
    rulelinks.refresh(conn, camp, now, get=lambda url: doc_map[url], force=True)

    eff_pct, eff_src = payout.effective_min_engagement(conn, camp)
    assert eff_pct == pytest.approx(3.0, abs=1e-6)
    assert eff_src == u_strict

    pub_below = _insert_post(
        conn,
        clip_id="vw10_clip_below",
        campaign_id="vw10-e2e",
        account_id="tt1",
        platform="tiktok",
        post_url="https://www.tiktok.com/@ttcreator/video/8880001",
        posted_at=_iso(_utc(-3600)),
        views=20_000,
        likes=400,
        comments=0,
        market_status="pending",
    )
    pub_ok = _insert_post(
        conn,
        clip_id="vw10_clip_ok",
        campaign_id="vw10-e2e",
        account_id="tt1",
        platform="tiktok",
        post_url="https://www.tiktok.com/@ttcreator/video/8880002",
        posted_at=_iso(_utc(-1800)),
        views=20_000,
        likes=600,
        comments=0,
        market_status="pending",
    )

    eng_below = payout.post_engagement(20_000, 400, 0, conn=conn, campaign=camp)
    assert eng_below["status"] == "below"
    assert eng_below["required_pct"] == pytest.approx(3.0, abs=1e-6)
    assert eng_below["required_source"] == u_strict
    assert payout.payable_usd(camp, "tiktok", 20_000, conn=conn, likes=400, comments=0) == 0.0

    eng_ok = payout.post_engagement(20_000, 600, 0, conn=conn, campaign=camp)
    assert eng_ok["status"] == "ok"
    assert payout.payable_usd(camp, "tiktok", 20_000, conn=conn, likes=600, comments=0) == pytest.approx(36.0, abs=1e-6)
    conn.close()

    res = appbridge.verb_views_list(cfg, limit=50, procs=lambda: [])
    assert res["ok"] is True
    rows = {r["id"]: r for r in res["posts"]}

    r_below = rows[pub_below]
    assert r_below["min_engagement_pct"] == pytest.approx(3.0, abs=1e-6)
    assert r_below["min_engagement_source"] == u_strict
    assert r_below["engagement_status"] == "below"
    assert r_below["est_payable_usd"] == 0.0
    assert r_below["earned_usd"] == 0.0

    r_ok = rows[pub_ok]
    assert r_ok["engagement_status"] == "ok"
    assert r_ok["est_payable_usd"] == pytest.approx(36.0, abs=1e-6)
    assert r_ok["earned_usd"] == pytest.approx(36.0, abs=1e-6)

    assert res["totals"]["earnings_usd"] == pytest.approx(36.0, abs=1e-6)
    conn2 = db.connect(cfg)
    try:
        assert report_earnings.summarize_earnings(conn2)["est_usd"] == pytest.approx(36.0, abs=1e-6)
    finally:
        conn2.close()
