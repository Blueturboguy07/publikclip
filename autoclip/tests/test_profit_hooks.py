"""Tests for profit engine hooks: loop order and fallback, tick/scout triggers, AD29, and CLI.

Written from docs/INVARIANTS.md (PR2, PR6, PR7, PR8, PR9, PR10, PR12, AD29).
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from autoclip import appdata, cli, db, learn, loop, profit, scout
from autoclip.config import iso
from autoclip.scout import contentrewards as cr
from autoclip.types import Campaign
from conftest import make_campaign

UTC = timezone.utc

ACCOUNTS = [
    {"id": "yt1", "platform": "youtube", "niche": "podcasts", "created_at": "2026-09-01T00:00:00+00:00", "handle": "@yt1"},
    {"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": "2026-09-01T00:00:00+00:00", "handle": "@ig1"},
]

AD29_KEYS = {
    "rank", "state", "platform", "usd_per_clip", "p_paid",
    "typical_views", "need", "measured", "made", "reason",
}


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _store_camp(conn: sqlite3.Connection, c: Campaign, *, status: str = "joined", score: float = 10.0) -> Campaign:
    c.status = status
    c.score = score
    conn.execute(
        "INSERT OR REPLACE INTO campaigns(id, source, url, json, score, status, fetched_at) VALUES (?,?,?,?,?,?,?)",
        (c.id, c.source, c.url, c.to_json(), score, status, iso(_now())),
    )
    conn.commit()
    return c


def _camp(cid: str, *, score: float = 10.0, rate_yt: float = 3.0, **over) -> Campaign:
    defaults = dict(
        id=cid,
        source="contentrewards",
        title=f"Podcast {cid}",
        platforms=["youtube"],
        cpm_by_platform={"youtube": rate_yt},
        min_views=1_000,
        max_payout_per_clip=200.0,
        budget_total=10_000.0,
        budget_spent=1_000.0,
        ends_at="2027-06-01T00:00:00+00:00",
        score=score,
        score_factors={"inputs": {"payout_type": "cpm", "fee": 0.10}},
    )
    defaults.update(over)
    return make_campaign(**defaults)


def _insert_score(
    conn: sqlite3.Connection,
    cid: str,
    *,
    usd: float,
    value: float | None = None,
    measured: int = 0,
    updated_at: datetime | None = None,
    platform: str = "youtube",
    account_id: str = "yt1",
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO profit_scores(campaign_id, platform, account_id, usd, value, p_paid, paid_usd, "
        "typical_views, need, measured, profile, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (cid, platform, account_id, usd, usd if value is None else value, 0.5, usd * 2.0, 2_000.0, 1_000.0,
         measured, "max", iso(updated_at or _now())),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Loop hook: _learned_order uses profit.order, falls back to learn / original order
# ---------------------------------------------------------------------------

def test_loop_learned_order_uses_profit_and_falls_back_to_old_order(make_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """PR6/PR8: _learned_order uses profit.order when fresh; falls back to learn.campaign_multiplier then loaded order."""
    e = make_env(ACCOUNTS)
    now = _now()
    # Base score order: a (50) > b (30) > c (10)
    ca = _store_camp(e.conn, _camp("a", score=50.0, rate_yt=1.0), status="joined", score=50.0)
    cb = _store_camp(e.conn, _camp("b", score=30.0, rate_yt=2.0), status="joined", score=30.0)
    cc = _store_camp(e.conn, _camp("c", score=10.0, rate_yt=8.0), status="joined", score=10.0)
    loaded = [(0, ca), (1, cb), (2, cc)]

    # Learn multipliers would order: b (30*4=120) > a (50*1=50) > c (10*1=10)
    monkeypatch.setattr(learn, "campaign_multiplier", lambda conn, c, cfg: 4.0 if c.id == "b" else 1.0)

    # 1. Cold (no profit scores) -> falls back to learn order [b, a, c]
    cold = loop._learned_order(loaded, e.conn, e.cfg)
    assert [c.id for _, c in cold] == ["b", "a", "c"]

    # 2. Fresh profit scores (c > a > b) -> profit order WINS over learn order!
    _insert_score(e.conn, "c", usd=9.0, updated_at=now)
    _insert_score(e.conn, "a", usd=5.0, updated_at=now)
    _insert_score(e.conn, "b", usd=1.0, updated_at=now)
    fresh = loop._learned_order(loaded, e.conn, e.cfg)
    assert [c.id for _, c in fresh] == ["c", "a", "b"]
    assert [i for i, _ in fresh] == [0, 1, 2]

    # 3. Engine switched off -> falls back to learn order [b, a, c]
    db.kv_set(e.conn, profit.OFF_KEY, "1")
    off_res = loop._learned_order(loaded, e.conn, e.cfg)
    assert [c.id for _, c in off_res] == ["b", "a", "c"]
    e.conn.execute("DELETE FROM kv WHERE key=?", (profit.OFF_KEY,))
    e.conn.commit()

    # 4. Stale (> 48h) -> falls back to learn order [b, a, c]
    old_ts = now - timedelta(hours=49)
    e.conn.execute("UPDATE profit_scores SET updated_at=?", (iso(old_ts),))
    e.conn.commit()
    stale = loop._learned_order(loaded, e.conn, e.cfg)
    assert [c.id for _, c in stale] == ["b", "a", "c"]

    # 5. Profit raising an exception -> falls back to learn order [b, a, c]
    monkeypatch.setattr(profit, "order", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    err_res = loop._learned_order(loaded, e.conn, e.cfg)
    assert [c.id for _, c in err_res] == ["b", "a", "c"]

    # 6. Malformed profit.order (drops a campaign!) -> rejected, falls back to learn order [b, a, c]
    monkeypatch.setattr(profit, "order", lambda *a, **k: ["c", "a"])
    bad_perm = loop._learned_order(loaded, e.conn, e.cfg)
    assert [c.id for _, c in bad_perm] == ["b", "a", "c"]

    # 7. When learn also returns 1.0 everywhere -> exact original loaded order [a, b, c]
    monkeypatch.setattr(learn, "campaign_multiplier", lambda conn, c, cfg: 1.0)
    monkeypatch.setattr(profit, "order", lambda *a, **k: None)
    assert [c.id for _, c in loop._learned_order(loaded, e.conn, e.cfg)] == ["a", "b", "c"]


def test_loop_work_order_uses_profit_and_preserves_gates(make_env) -> None:
    """PR6: work_order applies profit ordering while still excluding gated/done campaigns."""
    e = make_env(ACCOUNTS)
    now = _now()
    _store_camp(e.conn, _camp("lo-score-hi-profit", score=5.0, rate_yt=12.0), status="joined", score=5.0)
    _store_camp(e.conn, _camp("hi-score-lo-profit", score=50.0, rate_yt=0.5), status="joined", score=50.0)
    _store_camp(e.conn, _camp("gated-camp", score=90.0, rate_yt=14.0), status="gated", score=90.0)
    _store_camp(e.conn, _camp("done-camp", score=90.0, rate_yt=14.0), status="done", score=90.0)
    profit.update(e.conn, e.cfg, now)

    ordered = loop.work_order(e.conn, e.cfg, now=now, no_account_filter=True)
    ids = [c.id for _lane, _rank, c in ordered]
    assert ids == ["lo-score-hi-profit", "hi-score-lo-profit"]
    assert "gated-camp" not in ids and "done-camp" not in ids


# ---------------------------------------------------------------------------
# PR2 triggers: loop.tick (after track) and scout.run (at end of scouting pass)
# ---------------------------------------------------------------------------

def test_loop_tick_calls_profit_update_only_when_track_succeeds(make_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """PR2: loop.tick runs profit.update after a successful track pass, and skips it when track fails."""
    e = make_env(ACCOUNTS)
    now = _now()
    calls: list[tuple[str, str]] = []

    def fake_due(conn, name, every_h, cur):
        return name == "track"

    def fake_call_stage(cfg, stage_name, mod, fn, *args, **kwargs):
        calls.append((mod, fn))
        if mod == "autoclip.track":
            return (track_ok, None)
        return (True, None)

    monkeypatch.setattr(loop, "due", fake_due)
    monkeypatch.setattr(loop, "mark_ran", lambda *a, **k: None)
    monkeypatch.setattr(loop, "call_stage", fake_call_stage)
    monkeypatch.setattr(loop, "disk_guard", lambda *a, **k: False)
    monkeypatch.setattr(loop, "recheck_stage", lambda *a, **k: {})
    monkeypatch.setattr(loop, "post_stage", lambda *a, **k: {})
    monkeypatch.setattr(loop, "submit_stage", lambda *a, **k: {})
    monkeypatch.setattr(loop.session_keepalive, "maybe_keepalive_marketplaces", lambda *a, **k: {})
    db.kv_set(e.conn, "last:digest_date", now.astimezone().date().isoformat())

    st = loop.State()
    track_ok = True
    loop.tick(e.conn, e.cfg, st, now=now, check_updates=False)
    assert ("autoclip.profit", "update") in calls

    calls.clear()
    track_ok = False
    loop.tick(e.conn, e.cfg, st, now=now, check_updates=False)
    assert ("autoclip.profit", "update") not in calls


def test_scout_run_collects_market_pages_fills_terms_and_runs_profit_update(make_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """PR2/PR9/PR10: scout.run reads campaign pages (up to pages_per_pass), fills terms, and calls profit.update."""
    e = make_env(ACCOUNTS)
    now = _now()
    cid = "00000001-1111-4222-8333-000000000001"
    listing_camp = _camp(
        cid,
        rate_yt=1.0,
        min_views=0,
        source_footage_urls=["https://www.youtube.com/watch?v=dQw4w9WgXcQ"],
        score_factors={"inputs": {"payout_type": "cpm"}},
    )

    class StubAdapter:
        name = "contentrewards"

        def fetch(self, ctx):
            return [listing_camp]

    card = {
        "payoutType": "cpm",
        "budgetCents": 400_000,
        "payouts": [{"platform": "YOUTUBE", "rateCents": 450, "minPayoutCents": 1000, "maxPayoutCents": 8000}],
        "metrics": {"budgetSpentCents": 50_000, "approvedSubmissionCount": 10, "totalViews": 50_000},
    }
    payload = "1a:" + json.dumps({"dehydratedAt": 1, "queryKey": ["campaigns", "discover-card", cid], "state": {"data": card}}) + "\n"
    html = f'<html><script>self.__next_f.push([1,{json.dumps(payload)}])</script></html>'

    class StubClient:
        tripped = None
        request_count = 0

        def __init__(self) -> None:
            self.urls: list[str] = []

        def get_text(self, url: str) -> str:
            self.urls.append(url)
            self.request_count += 1
            return html

        def close(self) -> None:
            pass

    client = StubClient()
    cfg = dataclasses.replace(e.cfg, deadline=(now + timedelta(days=90)).date())
    scout.run(e.conn, cfg, adapters=[StubAdapter()], client=client, now=now)

    assert client.urls == [cr.campaign_url(cid)]
    stored = json.loads(e.conn.execute("SELECT json FROM campaigns WHERE id=?", (cid,)).fetchone()["json"])
    assert stored["cpm_by_platform"]["youtube"] == pytest.approx(4.5)
    assert stored["score_factors"]["inputs"]["rate_source"] == "page"
    # profit.update ran at the end of scout.run and populated profit_scores
    ps = e.conn.execute("SELECT * FROM profit_scores WHERE campaign_id=?", (cid,)).fetchone()
    assert ps is not None and ps["usd"] > 0.0


# ---------------------------------------------------------------------------
# AD29: campaigns[].profit shape, null when off/cold/stale, never in money/earnings
# ---------------------------------------------------------------------------

def test_ad29_profit_field_shape_null_states_and_never_in_money_or_earnings(make_env) -> None:
    """AD29: exact 10-key profit object on campaigns[]; null when off/cold/stale; never alters money or earnings."""
    e = make_env(ACCOUNTS)
    now = _now()
    _store_camp(e.conn, _camp("c-scored", rate_yt=5.0), status="joined", score=20.0)
    _store_camp(e.conn, _camp("c-pool", score_factors={"inputs": {"payout_type": "pool"}}), status="joined", score=15.0)

    # Cold: campaigns[].profit is None
    st_cold = appdata.preview(e.cfg.db_path, e.home, now=now)
    by_cold = {c["id"]: c for c in st_cold["campaigns"]}
    assert by_cold["c-scored"]["profit"] is None
    assert by_cold["c-pool"]["profit"] is None

    # Fresh with huge expected usd_per_clip ($456.789 -> rounded 456.79)
    _insert_score(e.conn, "c-scored", usd=456.789, value=456.789, measured=6, updated_at=now)
    scores_list = profit.scores(e.conn, e.cfg, now)
    assert len(scores_list) == 1
    st_fresh = appdata.preview(e.cfg.db_path, e.home, now=now)
    by_fresh = {c["id"]: c for c in st_fresh["campaigns"]}
    pf = by_fresh["c-scored"]["profit"]
    assert pf is not None
    assert set(pf.keys()) == AD29_KEYS
    assert pf["rank"] == scores_list[0]["rank"]
    assert pf["state"] in {"keep", "test", "wait", "drop"}
    assert pf["platform"] == "youtube"
    assert pf["usd_per_clip"] == pytest.approx(456.79)
    assert pf["p_paid"] == pytest.approx(scores_list[0]["p_paid"])
    assert pf["typical_views"] == scores_list[0]["typical_views"]
    assert pf["need"] == scores_list[0]["need"]
    assert pf["measured"] == 6
    assert pf["made"] == scores_list[0]["made"]
    assert pf["reason"] == scores_list[0]["reason"]
    # Campaign without a score stays None
    assert by_fresh["c-pool"]["profit"] is None

    # AD29: usd_per_clip is NEVER in any field of money or earnings!
    assert st_fresh.get("money") == st_cold.get("money")
    assert st_fresh.get("earnings") == st_cold.get("earnings")
    assert "456.79" not in json.dumps(st_fresh.get("money"))
    assert "456.79" not in json.dumps(st_fresh.get("earnings"))

    # Stale (> 48h): profit is None
    st_stale = appdata.preview(e.cfg.db_path, e.home, now=now + timedelta(hours=48, seconds=1))
    assert {c["id"]: c["profit"] for c in st_stale["campaigns"]}["c-scored"] is None

    # Engine off via profit:off: profit is None
    db.kv_set(e.conn, profit.OFF_KEY, "1")
    st_off = appdata.preview(e.cfg.db_path, e.home, now=now)
    assert {c["id"]: c["profit"] for c in st_off["campaigns"]}["c-scored"] is None
    e.conn.execute("DELETE FROM kv WHERE key=?", (profit.OFF_KEY,))
    e.conn.commit()

    # Engine off via settings.profit.enabled = False: profit is None
    cfg_off = dataclasses.replace(e.cfg, settings={**(e.cfg.settings or {}), "profit": {"enabled": False}})
    assert appdata.profit_of(e.conn, cfg_off, now) == {}


# ---------------------------------------------------------------------------
# CLI: autoclip profit {list, on, off, profile} and autoclip learn off
# ---------------------------------------------------------------------------

def test_cli_profit_subcommands_end_to_end(make_env, capsys: pytest.CaptureFixture[str]) -> None:
    """PR7/PR8/PR12: CLI profit off/on, profile, list --refresh/--json/--limit, and learn off."""
    e = make_env(ACCOUNTS)
    _store_camp(e.conn, _camp("c-alpha", title="Alpha Show", rate_yt=4.0), status="joined", score=20.0)
    _store_camp(e.conn, _camp("c-beta", title="Beta Show", rate_yt=1.5), status="joined", score=10.0)

    # Cold list prints "no fresh ranking"
    assert cli.main(["profit", "list"]) == 0
    assert "no fresh ranking" in capsys.readouterr().out

    # Refresh + JSON output
    assert cli.main(["profit", "list", "--refresh", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["enabled"] is True
    assert data["profile"] == "max"
    assert [r["campaign_id"] for r in data["campaigns"]] == ["c-alpha", "c-beta"]

    # Plain list with --limit 1
    assert cli.main(["profit", "list", "--limit", "1"]) == 0
    out_txt = capsys.readouterr().out
    assert "Alpha Show" in out_txt
    assert "Beta Show" not in out_txt

    # Profile switch via CLI updates kv and recalculates scores
    assert cli.main(["profit", "profile", "steady"]) == 0
    assert "profile steady" in capsys.readouterr().out
    assert db.kv_get(e.conn, profit.PROFILE_KEY) == "steady"
    assert e.conn.execute("SELECT profile FROM profit_scores WHERE campaign_id='c-alpha'").fetchone()["profile"] == "steady"

    # Profile read without arg
    assert cli.main(["profit", "profile"]) == 0
    assert "profile steady" in capsys.readouterr().out

    # Switch off and back on
    assert cli.main(["profit", "off"]) == 0
    assert "off" in capsys.readouterr().out
    assert profit.enabled(e.conn, e.cfg) is False
    assert profit.order(e.conn, e.cfg, ["c-alpha", "c-beta"]) is None

    assert cli.main(["profit", "on"]) == 0
    assert "on" in capsys.readouterr().out
    assert profit.enabled(e.conn, e.cfg) is True
    assert profit.order(e.conn, e.cfg, ["c-alpha", "c-beta"]) == ["c-alpha", "c-beta"]

    # autoclip learn off also disables profit engine (PR8)
    assert cli.main(["learn", "off"]) == 0
    capsys.readouterr()
    assert profit.enabled(e.conn, e.cfg) is False
    assert profit.order(e.conn, e.cfg, ["c-alpha", "c-beta"]) is None
