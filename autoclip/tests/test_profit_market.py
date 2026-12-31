"""Tests for market reading and true terms rules PR9 and PR10 using a fake client (no network).

Written from docs/INVARIANTS.md (PR9, PR10).
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from autoclip import campaignstatus, profit
from autoclip.config import iso
from autoclip.profit import market
from autoclip.scout import contentrewards as cr
from autoclip.scout import rescore_all
from conftest import make_campaign

UTC = timezone.utc
NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
SCRIPTS_CAMPAIGN_STATUS = True


def _uuid(n: int) -> str:
    return f"{n:08x}-1111-4222-8333-{n:012x}"


def _flight_html(card: dict[str, Any], cid: str) -> str:
    """Wrap a Content Rewards discover-card query in a Next.js RSC flight stream script tag."""
    q = {
        "dehydratedAt": 1766836800000,
        "queryKey": ["campaigns", "discover-card", cid],
        "state": {"data": card},
    }
    payload = "1a:" + json.dumps(q) + "\n"
    return f'<html><body><script>self.__next_f.push([1,{json.dumps(payload)}])</script></body></html>'


def _sample_card(
    *,
    rate_yt_cents: int = 350,
    min_yt_cents: int = 1_000,
    max_yt_cents: int = 15_000,
    rate_ig_cents: int = 200,
    min_ig_cents: int = 500,
    max_ig_cents: int = 5_000,
    budget_cents: int = 500_000,
    spent_cents: int = 120_000,
) -> dict[str, Any]:
    """Card with both numeric market metrics AND sensitive PII fields that must NEVER be stored (PR9)."""
    return {
        "payoutType": "cpm",
        "budgetCents": budget_cents,
        "title": "Secret Creator Brand Name",
        "description": "Private description text by @creator_handle https://evil.example/bio",
        "creator": {"name": "Alice Personal", "handle": "@alice_clipper", "avatarUrl": "https://cdn.example/a.png"},
        "payouts": [
            {
                "platform": "YOUTUBE",
                "rateCents": rate_yt_cents,
                "minPayoutCents": min_yt_cents,
                "maxPayoutCents": max_yt_cents,
                "minViews": 1_000,
            },
            {
                "platform": "Instagram",
                "rateCents": rate_ig_cents,
                "minPayoutCents": min_ig_cents,
                "maxPayoutCents": max_ig_cents,
                "minViews": 500,
            },
        ],
        "metrics": {
            "budgetSpentCents": spent_cents,
            "approvedSubmissionCount": 42,
            "totalViews": 350_000,
            "chartPoints": [
                {"date": "2026-12-25", "totalViews": 40_000, "approvedSubmissionCount": 4, "note": "secret-chart-note"},
                {"date": "2026-12-26", "totalViews": 60_000, "approvedSubmissionCount": 6},
            ],
            "topClips": [
                {
                    "totalViews": 120_000,
                    "creatorName": "Bob Clipper",
                    "handle": "@bob_clips",
                    "url": "https://youtube.com/shorts/BOBSECRET",
                    "caption": "Bob's viral clip text",
                },
                {
                    "totalViews": 85_000,
                    "creatorName": "Carol Clipper",
                    "handle": "@carol_clips",
                    "url": "https://instagram.com/reel/CAROLSECRET",
                },
            ],
        },
    }


class FakeClient:
    """Fake scout slow client (no network): records URLs, returns canned HTML or raises, supports tripped."""

    def __init__(self, responses: dict[str, str | Exception] | None = None, *, default: str | Exception = "") -> None:
        self.responses = dict(responses or {})
        self.default = default
        self.urls: list[str] = []
        self.tripped: str | None = None
        self.trip_after: int | None = None

    def get_text(self, url: str) -> str:
        self.urls.append(url)
        if self.trip_after is not None and len(self.urls) >= self.trip_after:
            self.tripped = "429 too many requests"
        resp = self.responses.get(url, self.default)
        if isinstance(resp, Exception):
            raise resp
        return resp


def _insert_cr_campaign(
    conn: sqlite3.Connection,
    cid: str,
    *,
    source: str = "contentrewards",
    status: str = "open",
    score: float = 10.0,
    detail: bool = False,
    cpm: dict[str, float] | None = None,
    platforms: list[str] | None = None,
    payout_type: str = "cpm",
) -> Any:
    c = make_campaign(
        id=cid,
        source=source,
        platforms=platforms or ["youtube", "instagram"],
        cpm_by_platform=cpm if cpm is not None else {"youtube": 1.0, "instagram": 1.0},
        min_views=0,
        max_payout_per_clip=500.0,
        ends_at="2027-06-01T00:00:00+00:00",
        score=score,
        status=status,
        score_factors={"inputs": {"payout_type": payout_type, "detail": detail}},
    )
    conn.execute(
        "INSERT OR REPLACE INTO campaigns(id, source, url, json, score, status, fetched_at) VALUES (?,?,?,?,?,?,?)",
        (c.id, c.source, c.url, c.to_json(), score, status, iso(NOW)),
    )
    conn.commit()
    return c


# ---------------------------------------------------------------------------
# PR9: Public pages only, limit, 20h cooldown, refusal/5-failure stop, 1/day, 120d retention, privacy
# ---------------------------------------------------------------------------

def test_pr9_read_page_privacy_only_numbers_kept(make_env) -> None:
    """PR9: no names, handles, links, or texts of other people are stored in market_snapshots."""
    e = make_env()
    cid = _uuid(1)
    html = _flight_html(_sample_card(), cid)
    assert market.note_page(e.conn, cid, html, NOW) is True

    raw = e.conn.execute("SELECT json FROM market_snapshots WHERE campaign_id=?", (cid,)).fetchone()["json"]
    for forbidden in (
        "Alice", "Bob", "Carol", "@alice", "@bob", "@carol", "@creator",
        "BOBSECRET", "CAROLSECRET", "http://", "https://", "evil.example",
        "Secret Creator", "Private description", "viral clip", "secret-chart-note",
    ):
        assert forbidden not in raw

    facts = json.loads(raw)
    assert facts["type"] == "cpm"
    assert facts["terms"]["youtube"] == {"rate": 3.5, "min": 10.0, "max": 150.0, "min_views": 1000.0}
    assert facts["terms"]["instagram"] == {"rate": 2.0, "min": 5.0, "max": 50.0, "min_views": 500.0}
    assert facts["budget"] == pytest.approx(5_000.0)
    assert facts["spent"] == pytest.approx(1_200.0)
    assert facts["clips"] == 42
    assert facts["views"] == 350_000
    assert facts["week_views"] == 100_000
    assert facts["week_clips"] == 10
    assert facts["tops"] == [120_000, 85_000]


def test_pr9_collect_only_cr_uuid_pages_and_respects_limit(make_env) -> None:
    """PR9: only public Content Rewards campaign pages are read; limit and priority order are respected."""
    e = make_env()
    j_id = _uuid(10)
    o_hi = _uuid(11)
    o_lo = _uuid(12)
    o_extra = _uuid(13)
    _insert_cr_campaign(e.conn, j_id, status="joined", score=1.0)
    _insert_cr_campaign(e.conn, o_hi, status="open", score=20.0)
    _insert_cr_campaign(e.conn, o_lo, status="picked", score=5.0)
    _insert_cr_campaign(e.conn, o_extra, status="open", score=2.0)
    # Must be excluded: non-CR source, gated, done, zero-score open, non-UUID id
    _insert_cr_campaign(e.conn, _uuid(20), source="clipster", status="joined", score=50.0)
    _insert_cr_campaign(e.conn, _uuid(21), source="vyro", status="open", score=50.0)
    _insert_cr_campaign(e.conn, _uuid(22), status="gated", score=50.0)
    _insert_cr_campaign(e.conn, _uuid(23), status="done", score=50.0)
    _insert_cr_campaign(e.conn, _uuid(24), status="open", score=0.0)
    _insert_cr_campaign(e.conn, "not-a-uuid-slug", status="joined", score=50.0)

    cands = market.candidates(e.conn, NOW)
    assert cands == [j_id, o_hi, o_lo, o_extra]

    responses = {cr.campaign_url(cid): _flight_html(_sample_card(), cid) for cid in cands}
    client = FakeClient(responses)

    # limit = 0 -> reads nothing
    assert market.collect(e.conn, NOW, client, limit=0) == {"read": 0, "failed": 0}
    assert client.urls == []

    # limit = 2 -> reads top 2 only, only public /c/campaigns/<uuid> URLs (never /api/)
    out = market.collect(e.conn, NOW, client, limit=2)
    assert out == {"read": 2, "failed": 0}
    assert client.urls == [cr.campaign_url(j_id), cr.campaign_url(o_hi)]
    assert all(u.startswith("https://contentrewards.com/c/campaigns/") and "/api/" not in u for u in client.urls)

    # Default setting pages_per_pass is 40
    assert profit.setting(e.cfg, "pages_per_pass") == 40


def test_pr9_20_hour_cooldown_exact_boundary(make_env) -> None:
    """PR9: each page is read at most every 20 hours (exact limit and +/- 1 second)."""
    e = make_env()
    cid = _uuid(30)
    _insert_cr_campaign(e.conn, cid, status="joined", score=10.0)
    market.save(e.conn, cid, {"terms": {"youtube": {"rate": 2.0}}}, NOW)

    assert cid not in market.candidates(e.conn, NOW + timedelta(hours=19, minutes=59, seconds=59))
    assert cid not in market.candidates(e.conn, NOW + timedelta(hours=20))
    assert cid in market.candidates(e.conn, NOW + timedelta(hours=20, seconds=1))


def test_pr9_stops_on_client_refusal_and_stop_callback(make_env) -> None:
    """PR9: collection stops immediately when client.tripped is set or stop() returns True."""
    e = make_env()
    ids = [_uuid(40 + i) for i in range(6)]
    for cid in ids:
        _insert_cr_campaign(e.conn, cid, status="joined", score=10.0)

    # Client trips after 2nd request -> stops before 3rd
    client = FakeClient({cr.campaign_url(cid): _flight_html(_sample_card(), cid) for cid in ids})
    client.trip_after = 2
    out = market.collect(e.conn, NOW, client, limit=6)
    assert out == {"read": 2, "failed": 0}
    assert len(client.urls) == 2

    # Stop callback triggers immediately -> 0 further requests
    client2 = FakeClient({cr.campaign_url(cid): _flight_html(_sample_card(), cid) for cid in ids})
    out2 = market.collect(e.conn, NOW + timedelta(hours=21), client2, limit=6, stop=lambda: True)
    assert out2 == {"read": 0, "failed": 0}
    assert client2.urls == []


def test_pr9_stops_after_5_exception_failures(make_env) -> None:
    """PR9: stops after 5 failures when client raises exceptions (4 fails + 1 ok + 1 fail = stops at 6th)."""
    e = make_env()
    ids = [_uuid(50 + i) for i in range(10)]
    for i, cid in enumerate(ids):
        _insert_cr_campaign(e.conn, cid, status="joined", score=100.0 - i)

    responses: dict[str, str | Exception] = {cr.campaign_url(cid): RuntimeError("boom") for cid in ids}
    responses[cr.campaign_url(ids[2])] = _flight_html(_sample_card(), ids[2])  # 3rd succeeds
    client = FakeClient(responses)
    out = market.collect(e.conn, NOW, client, limit=10)
    assert out == {"read": 1, "failed": 5}
    assert len(client.urls) == 6  # 1 ok + 5 failures, stopped before 7th


def test_pr9_stops_after_5_unreadable_page_failures(make_env) -> None:
    """PR9: stops after 5 failures when pages return HTML with no discover-card (note_page == False)."""
    e = make_env()
    ids = [_uuid(70 + i) for i in range(9)]
    for i, cid in enumerate(ids):
        _insert_cr_campaign(e.conn, cid, status="joined", score=100.0 - i)

    client = FakeClient(default="<html><body>blocked or empty shell</body></html>")
    out = market.collect(e.conn, NOW, client, limit=9)
    assert out == {"read": 0, "failed": 5}, f"PR9 violated: expected stop at 5 failures, got {out} ({len(client.urls)} fetches)"
    assert len(client.urls) == 5


def test_pr9_unreadable_pages_and_exceptions_both_count_toward_5_failures(make_env) -> None:
    """PR9: unreadable pages and fetch exceptions share the same 5-failure stop limit."""
    e = make_env()
    ids = [_uuid(700 + i) for i in range(9)]
    for i, cid in enumerate(ids):
        _insert_cr_campaign(e.conn, cid, status="joined", score=100.0 - i)

    bad_html = "<html><body>no card payload here</body></html>"
    responses: dict[str, str | Exception] = {
        cr.campaign_url(ids[0]): bad_html,                   # fail 1 (unreadable)
        cr.campaign_url(ids[1]): RuntimeError("timeout"),    # fail 2 (exception)
        cr.campaign_url(ids[2]): _flight_html(_sample_card(), ids[2]),  # read 1
        cr.campaign_url(ids[3]): bad_html,                   # fail 3 (unreadable)
        cr.campaign_url(ids[4]): OSError("reset"),           # fail 4 (exception)
        cr.campaign_url(ids[5]): bad_html,                   # fail 5 (unreadable -> stop!)
        cr.campaign_url(ids[6]): _flight_html(_sample_card(), ids[6]),  # must not be fetched
    }
    client = FakeClient(responses, default=bad_html)
    out = market.collect(e.conn, NOW, client, limit=9)
    assert out == {"read": 1, "failed": 5}
    assert len(client.urls) == 6
    assert cr.campaign_url(ids[6]) not in client.urls


def test_pr9_one_row_per_campaign_day_and_120_day_retention(make_env) -> None:
    """PR9: one row per campaign and day; kept for 120 days, pruned at 121 days."""
    e = make_env()
    cid = _uuid(80)
    # Two saves on same UTC day -> single row updated in place
    market.save(e.conn, cid, {"clips": 10}, NOW)
    market.save(e.conn, cid, {"clips": 25}, NOW + timedelta(hours=3))
    rows = e.conn.execute("SELECT day, json FROM market_snapshots WHERE campaign_id=?", (cid,)).fetchall()
    assert len(rows) == 1
    assert json.loads(rows[0]["json"])["clips"] == 25

    # Retention boundaries: 121d (deleted), 120d (kept), 119d (kept)
    for age_d in (121, 120, 119):
        t = NOW - timedelta(days=age_d)
        e.conn.execute(
            "INSERT INTO market_snapshots(campaign_id, day, at, json) VALUES (?,?,?,?)",
            (cid, t.date().isoformat(), iso(t), json.dumps({"age": age_d})),
        )
    e.conn.commit()
    market.prune(e.conn, NOW)
    kept_days = {r["day"] for r in e.conn.execute("SELECT day FROM market_snapshots WHERE campaign_id=?", (cid,))}
    assert (NOW - timedelta(days=121)).date().isoformat() not in kept_days
    assert (NOW - timedelta(days=120)).date().isoformat() in kept_days
    assert (NOW - timedelta(days=119)).date().isoformat() in kept_days
    assert NOW.date().isoformat() in kept_days


def test_pr9_broken_html_and_broken_card_values_next_to_good_rows(make_env) -> None:
    """PR9: broken HTML or NaN/inf/negative/bool/text values never raise; broken DB row skipped next to good ones."""
    e = make_env()
    assert market.read_page("") is None
    assert market.read_page("<html>not next_f</html>") is None
    assert market.read_page(None) is None  # type: ignore[arg-type]

    dirty_card = {
        "payoutType": "cpm",
        "budgetCents": math.nan,
        "payouts": [
            None,
            "bad",
            {"platform": "", "rateCents": 300},
            {"platform": "youtube", "rateCents": -50, "minPayoutCents": True, "maxPayoutCents": math.nan},
            {"platform": "instagram", "rateCents": math.inf, "minPayoutCents": "500"},
            {"platform": "tiktok", "rateCents": 250, "minPayoutCents": 1000, "maxPayoutCents": 5000},
        ],
        "metrics": {
            "budgetSpentCents": -10,
            "approvedSubmissionCount": True,
            "totalViews": "9999",
            "chartPoints": ["bad", {"totalViews": -5, "approvedSubmissionCount": 2}, {"totalViews": 500, "approvedSubmissionCount": 1}],
            "topClips": [None, {"totalViews": -10}, {"totalViews": 0}, {"totalViews": 4_000}],
        },
    }
    facts = market.from_card(dirty_card)
    assert facts is not None
    assert facts["terms"]["tiktok"] == {"rate": 2.5, "min": 10.0, "max": 50.0}
    assert facts["terms"].get("youtube", {}) == {}
    assert facts["terms"].get("instagram", {}) == {}
    assert facts["budget"] is None and facts["spent"] is None
    assert facts["clips"] == 0 and facts["views"] == 0
    assert facts["week_views"] == 500 and facts["week_clips"] == 3
    assert facts["tops"] == [4_000]

    # Corrupt row next to good row in market_snapshots -> latest() skips corrupt and keeps good
    good_id, bad_id = _uuid(90), _uuid(91)
    market.save(e.conn, good_id, {"clips": 5, "views": 10_000}, NOW)
    e.conn.execute(
        "INSERT INTO market_snapshots(campaign_id, day, at, json) VALUES (?,?,?,?)",
        (bad_id, NOW.date().isoformat(), "not-a-timestamp", "{broken-json"),
    )
    e.conn.commit()
    got = market.latest(e.conn)
    assert good_id in got and bad_id not in got
    assert market.one(e.conn, bad_id) is None


# ---------------------------------------------------------------------------
# PR10: True terms fill_terms (14-day exact limit, detail untouched, hooks)
# ---------------------------------------------------------------------------

def test_pr10_fill_terms_14_day_boundary_and_detail_untouched(make_env) -> None:
    """PR10: listing campaign gets page rate/min/cap within 14 days; detail campaign is never changed."""
    e = make_env()
    cid = _uuid(100)
    page_facts = market.from_card(_sample_card())
    assert page_facts is not None
    market.save(e.conn, cid, page_facts, NOW)

    # Listing campaign at 13d23h59m59s and exact 14d -> updated!
    for delta in (timedelta(days=13, hours=23, minutes=59, seconds=59), timedelta(days=14)):
        c_list = make_campaign(
            id=cid,
            source="contentrewards",
            platforms=["youtube", "instagram"],
            cpm_by_platform={"youtube": 1.0, "instagram": 1.0},
            max_payout_per_clip=999.0,
            score_factors={"inputs": {"payout_type": "cpm"}},
        )
        out = market.fill_terms(e.conn, c_list, NOW + delta)
        assert out.cpm_by_platform == {"youtube": 3.5, "instagram": 2.0}
        inp = out.score_factors["inputs"]
        assert inp["min_payout_usd_by_platform"] == {"youtube": 10.0, "instagram": 5.0}
        assert inp["max_payout_usd_by_platform"] == {"youtube": 150.0, "instagram": 50.0}
        assert inp["rate_source"] == "page"
        assert out.max_payout_per_clip == pytest.approx(150.0)

    # 14d + 1 second -> stale, NOT applied!
    c_stale = make_campaign(
        id=cid,
        source="contentrewards",
        platforms=["youtube", "instagram"],
        cpm_by_platform={"youtube": 1.0, "instagram": 1.0},
        max_payout_per_clip=999.0,
        score_factors={"inputs": {"payout_type": "cpm"}},
    )
    out_stale = market.fill_terms(e.conn, c_stale, NOW + timedelta(days=14, seconds=1))
    assert out_stale.cpm_by_platform == {"youtube": 1.0, "instagram": 1.0}
    assert "min_payout_usd_by_platform" not in out_stale.score_factors["inputs"]

    # Detail campaign (inputs.detail == True) -> NOT changed!
    c_detail = make_campaign(
        id=cid,
        source="contentrewards",
        platforms=["youtube", "instagram"],
        cpm_by_platform={"youtube": 7.77, "instagram": 6.66},
        max_payout_per_clip=888.0,
        score_factors={"inputs": {"payout_type": "cpm", "detail": True, "min_payout_usd_by_platform": {"youtube": 25.0}}},
    )
    out_det = market.fill_terms(e.conn, c_detail, NOW)
    assert out_det.cpm_by_platform == {"youtube": 7.77, "instagram": 6.66}
    assert out_det.max_payout_per_clip == 888.0
    assert out_det.score_factors["inputs"]["min_payout_usd_by_platform"] == {"youtube": 25.0}

    # Non-CR source, pool payout_type, conn=None -> untouched without raising
    c_clipster = make_campaign(id=cid, source="clipster", cpm_by_platform={"youtube": 1.0}, score_factors={"inputs": {"payout_type": "cpm"}})
    assert market.fill_terms(e.conn, c_clipster, NOW).cpm_by_platform == {"youtube": 1.0}
    c_pool = make_campaign(id=cid, source="contentrewards", cpm_by_platform={"youtube": 1.0}, score_factors={"inputs": {"payout_type": "pool"}})
    assert market.fill_terms(e.conn, c_pool, NOW).cpm_by_platform == {"youtube": 1.0}
    assert market.fill_terms(None, c_stale, NOW).cpm_by_platform == {"youtube": 1.0, "instagram": 1.0}


def test_pr9_pr10_hooks_campaignstatus_and_rescore_all(make_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """PR9/PR10: campaignstatus.read_public + record saves market facts; scout.rescore_all applies fill_terms."""
    e = make_env()
    cid = _uuid(110)
    # Build HTML containing BOTH detail payload (for campaignstatus) and discover-card payload (for market)
    q_detail = {
        "dehydratedAt": 1766836800000,
        "queryKey": ["campaigns", "detail", cid],
        "state": {
            "data": {
                "id": cid,
                "status": "active",
                "configuration": {"payoutModel": [{"platform": "YOUTUBE", "minPayout": 1000}]},
            }
        },
    }
    q_card = {
        "dehydratedAt": 1766836800000,
        "queryKey": ["campaigns", "discover-card", cid],
        "state": {"data": _sample_card()},
    }
    payload = "1a:" + json.dumps(q_detail) + "\n2b:" + json.dumps(q_card) + "\n"
    html = f'<html><body><p>Status: Accepting submissions</p><script>self.__next_f.push([1,{json.dumps(payload)}])</script></body></html>'

    c = _insert_cr_campaign(e.conn, cid, status="open", score=10.0, detail=False, cpm={"youtube": 1.0, "instagram": 1.0})
    monkeypatch.setattr(campaignstatus, "_fetch", lambda client, url: html)
    reading = campaignstatus.read_public(c)
    assert reading.accepting is True
    assert reading.market is not None and reading.market["terms"]["youtube"]["rate"] == 3.5

    campaignstatus.record(e.conn, cid, reading, e.cfg)
    saved = market.one(e.conn, cid)
    assert saved is not None and saved[1]["terms"]["youtube"]["rate"] == 3.5

    # Now scout.rescore_all must apply fill_terms to the listing-only stored campaign!
    rescore_all(e.conn, e.cfg, now=reading.ts)
    updated_json = json.loads(e.conn.execute("SELECT json FROM campaigns WHERE id=?", (cid,)).fetchone()["json"])
    assert updated_json["cpm_by_platform"]["youtube"] == pytest.approx(3.5)
    assert updated_json["score_factors"]["inputs"]["rate_source"] == "page"
