"""Tests for profit store rules PR3, PR6, PR8, PR11, PR12 (plus PR7 DB precedence) on a real SQLite DB.

Written from docs/INVARIANTS.md (PR3, PR6, PR7, PR8, PR11, PR12).
"""

from __future__ import annotations

import dataclasses
import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from autoclip import db, profit, track
from autoclip.config import iso
from autoclip.profit import choose, store
from conftest import make_campaign

UTC = timezone.utc
NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)

ACCOUNTS = [
    {"id": "yt1", "platform": "youtube", "niche": "podcasts", "created_at": "2026-09-01T00:00:00+00:00", "handle": "@yt1"},
    {"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": "2026-09-01T00:00:00+00:00", "handle": "@ig1"},
    {"id": "tt1", "platform": "tiktok", "niche": "podcasts", "created_at": "2026-09-01T00:00:00+00:00", "handle": "@tt1"},
]


def _save_camp(conn: sqlite3.Connection, c, *, status: str = "joined", score: float = 10.0) -> str:
    c.status = status
    c.score = score
    conn.execute(
        "INSERT OR REPLACE INTO campaigns(id, source, url, json, score, status, fetched_at) VALUES (?,?,?,?,?,?,?)",
        (c.id, c.source, c.url, c.to_json(), score, status, iso(NOW)),
    )
    conn.commit()
    return c.id


def _camp(cid: str, **over):
    defaults = dict(
        id=cid,
        source="contentrewards",
        title=f"Campaign {cid}",
        platforms=["youtube", "instagram"],
        cpm_by_platform={"youtube": 3.0, "instagram": 2.5},
        min_views=1_000,
        max_payout_per_clip=100.0,
        budget_total=5_000.0,
        budget_spent=500.0,
        ends_at="2027-06-01T00:00:00+00:00",
        score_factors={"inputs": {"payout_type": "cpm", "fee": 0.10}},
    )
    defaults.update(over)
    return make_campaign(**defaults)


def _add_clip(
    conn: sqlite3.Connection,
    cid: str,
    *,
    status: str = "ready",
    created_at: datetime = NOW,
    clip_id: str | None = None,
) -> str:
    cur = conn.execute("SELECT COUNT(*) + 1 FROM clips").fetchone()[0]
    kid = clip_id if clip_id is not None else f"clip-{int(cur):05d}"
    sha = f"sha-{cid}-{kid}"
    conn.execute(
        "INSERT OR IGNORE INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
        (sha, cid, f"/tmp/{sha}.mp4", iso(created_at)),
    )
    conn.execute(
        "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (kid, cid, sha, f"/tmp/{kid}.mp4", "{}", 80.0, status, iso(created_at)),
    )
    conn.commit()
    return kid


def _add_published_post(
    conn: sqlite3.Connection,
    cid: str,
    *,
    account_id: str = "yt1",
    platform: str = "youtube",
    posted_at: datetime,
    views: int | None,
    measured_at: datetime | None = None,
    cr_status: str | None = None,
    cr_views: int | None = None,
    paid_usd: float | None = None,
    accrued_net_usd: float | None = None,
    warmup: bool = False,
    post_status: str = "published",
    clip_status: str = "posted",
) -> tuple[str, int]:
    kid = _add_clip(conn, cid, status=clip_status, created_at=posted_at)
    pid = int(conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM posts").fetchone()[0])
    conn.execute(
        "INSERT INTO posts(id, clip_id, account_id, platform, idempotency_key, status, post_url, post_id, "
        "verified_public, short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,1,1,?)",
        (pid, kid, account_id, platform, f"k-{pid}", post_status, f"https://example.com/{pid}", f"p{pid}", iso(posted_at)),
    )
    if warmup:
        conn.execute(
            "INSERT INTO warmups(clip_id, account_id, item_key, person, source_url, moment_json, "
            "permission_url, permission_quote, why, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (kid, account_id, f"item-{kid}", "tester", "https://example.com/s", "{}", "https://example.com/p", "ok", "", iso(posted_at)),
        )
    if views is not None:
        conn.execute(
            "INSERT INTO metrics(post_id, ts, views) VALUES (?,?,?)",
            (pid, iso(measured_at or NOW), views),
        )
    if any(x is not None for x in (cr_status, cr_views, paid_usd, accrued_net_usd)):
        conn.execute(
            "INSERT INTO submissions(post_id, campaign_id, status, cr_status, cr_views, paid_usd, accrued_net_usd, submitted_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (pid, cid, "submitted", cr_status, cr_views, paid_usd, accrued_net_usd, iso(posted_at)),
        )
    conn.commit()
    return kid, pid


def _snapshot_tables(conn: sqlite3.Connection) -> dict[str, list[tuple]]:
    tables = ("campaigns", "clips", "posts", "submissions", "metrics", "kv", "profit_scores", "market_snapshots")
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}").fetchall()] for t in tables}


# ---------------------------------------------------------------------------
# PR3: Terms (country rate, $15 rate cap, $2.50 flat cap, pools/retainers, max_submissions_per_user, need)
# ---------------------------------------------------------------------------

def test_pr3_rate_precedence_and_15_dollar_limit() -> None:
    """PR3: country rate beats platform rate; rate <= $15 kept, rate > $15 left out; missing/0/negative left out."""
    # Instagram country rate ($0.40) beats headline cpm_by_platform ($4.00)
    c_geo = _camp(
        "geo",
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 4.0, "youtube": 15.0},
        score_factors={
            "inputs": {
                "payout_type": "cpm",
                "instagram_rates": {"rest": 0.40, "tiers": [{"country": "US", "rate_usd": 3.0}]},
            }
        },
    )
    t = store.terms_of(c_geo)
    assert t["instagram"].rate == pytest.approx(0.40)
    assert t["youtube"].rate == pytest.approx(15.0)  # exact $15.00 limit is included

    # $15.01 is not believed (left out); $14.99 is included
    c_lim = _camp(
        "lim",
        platforms=["youtube", "instagram", "tiktok"],
        cpm_by_platform={"youtube": 14.99, "instagram": 15.00, "tiktok": 15.01},
    )
    t_lim = store.terms_of(c_lim)
    assert set(t_lim) == {"youtube", "instagram"}
    assert t_lim["youtube"].rate == pytest.approx(14.99)
    assert t_lim["instagram"].rate == pytest.approx(15.00)

    # Zero country rate on Instagram -> left out
    c_zero_geo = _camp(
        "zgeo",
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 5.0, "youtube": 2.0},
        score_factors={"inputs": {"payout_type": "cpm", "instagram_rates": {"rest": 0.0, "tiers": []}}},
    )
    assert "instagram" not in store.terms_of(c_zero_geo)
    assert "youtube" in store.terms_of(c_zero_geo)

    # Fallback to platform_rates_usd when cpm_by_platform has no entry; broken rates omitted
    c_fb = _camp(
        "fb",
        platforms=["youtube", "instagram", "tiktok"],
        cpm_by_platform={"instagram": math.nan, "tiktok": -3.0},
        platform_rates_usd={"youtube": 2.25},
    )
    t_fb = store.terms_of(c_fb)
    assert set(t_fb) == {"youtube"}
    assert t_fb["youtube"].rate == pytest.approx(2.25)


def test_pr3_flat_cap_2_50_and_pools_retainers_excluded() -> None:
    """PR3: flat fee perPost counts for at most $2.50; pools and retainers are left out."""
    for raw_flat, expected in [(2.49, 2.49), (2.50, 2.50), (2.51, 2.50), (50.0, 2.50)]:
        c = _camp(
            f"flat-{raw_flat}",
            platforms=["youtube"],
            cpm_by_platform={},
            score_factors={"inputs": {"payout_type": "perPost", "flat_per_post_usd": raw_flat}},
        )
        t = store.terms_of(c)
        assert set(t) == {"youtube"}
        assert t["youtube"].rate == 0.0
        assert t["youtube"].flat == pytest.approx(expected)

    # Missing/zero/negative/NaN flat -> left out
    for bad_flat in (None, 0.0, -1.0, math.nan, "bad"):
        c = _camp(
            "bad-flat",
            platforms=["youtube"],
            cpm_by_platform={},
            score_factors={"inputs": {"payout_type": "perPost", "flat_per_post_usd": bad_flat}},
        )
        assert store.terms_of(c) == {}

    # Pools and retainers are left out
    for kind in ("pool", "retainer", "unknown_kind"):
        c = _camp(
            f"kind-{kind}",
            platforms=["youtube", "instagram"],
            cpm_by_platform={"youtube": 5.0, "instagram": 5.0},
            score_factors={"inputs": {"payout_type": kind}},
        )
        assert store.terms_of(c) == {}


def test_pr3_need_precedence_stated_least_payment_scout_assumption() -> None:
    """PR3: need = what campaign states, else least payment / rate, else what scout assumes."""
    # 1. Stated min_views
    c_stated = _camp("s", platforms=["youtube"], cpm_by_platform={"youtube": 2.0}, min_views=3_500)
    assert store.need_of(c_stated, "youtube") == pytest.approx(3_500.0)

    # 2. Least payment divided by rate ($5 / ($2/1000) = 2,500)
    c_minpay = _camp(
        "m",
        platforms=["youtube"],
        cpm_by_platform={"youtube": 2.0},
        min_views=0,
        score_factors={"inputs": {"payout_type": "cpm", "min_payout_usd_by_platform": {"youtube": 5.0}}},
    )
    assert store.need_of(c_minpay, "youtube") == pytest.approx(2_500.0)

    # 3. Scout assumption fallback when neither stated min_views nor min_payout is present
    c_scout = _camp(
        "sc",
        platforms=["youtube"],
        cpm_by_platform={"youtube": 2.0},
        min_views=0,
        score_factors={"inputs": {"payout_type": "cpm"}, "platforms": {"youtube": {"min_views_needed": 4_200}}},
    )
    assert store.need_of(c_scout, "youtube") == pytest.approx(4_200.0)

    # 4. Neither stated nor assumed -> 0.0
    c_none = _camp("n", platforms=["youtube"], cpm_by_platform={"youtube": 2.0}, min_views=0, score_factors={"inputs": {"payout_type": "cpm"}})
    assert store.need_of(c_none, "youtube") == 0.0


def test_pr3_max_submissions_per_user_exact_limit_and_thrown_away_clips(make_env) -> None:
    """PR3: when max_submissions_per_user == n and we made n non-thrown-away clips, campaign gets no number."""
    e = make_env(ACCOUNTS)
    c_cap = _camp(
        "capped",
        score_factors={"inputs": {"payout_type": "cpm", "max_submissions_per_user": 3}},
    )
    c_open = _camp("open-other")
    _save_camp(e.conn, c_cap, status="joined")
    _save_camp(e.conn, c_open, status="joined")

    # 2 kept clips + 5 thrown-away (excluded/failed) clips -> made = 2 < 3 -> gets a number!
    _add_clip(e.conn, "capped", status="ready", created_at=NOW - timedelta(hours=2))
    _add_clip(e.conn, "capped", status="posted", created_at=NOW - timedelta(hours=3))
    for st in ("excluded", "excluded", "failed", "failed", "excluded"):
        _add_clip(e.conn, "capped", status=st, created_at=NOW - timedelta(hours=1))

    profit.update(e.conn, e.cfg, NOW)
    ids = {r["campaign_id"] for r in profit.scores(e.conn, e.cfg, NOW)}
    assert "capped" in ids and "open-other" in ids

    # 3rd non-thrown-away clip (status='posting') -> made = 3 == n -> gets NO number!
    _add_clip(e.conn, "capped", status="posting", created_at=NOW - timedelta(minutes=10))
    profit.update(e.conn, e.cfg, NOW)
    ids_after = {r["campaign_id"] for r in profit.scores(e.conn, e.cfg, NOW)}
    assert "capped" not in ids_after
    assert "open-other" in ids_after


# ---------------------------------------------------------------------------
# PR6: Permutation, unscored at end, read-only, never passes gates
# ---------------------------------------------------------------------------

def test_pr6_order_is_permutation_keeps_unscored_at_end_and_is_read_only(make_env) -> None:
    """PR6: profit.order(L) is a permutation of L, keeps unscored campaigns in order at end, mutates nothing."""
    e = make_env(ACCOUNTS)
    _save_camp(e.conn, _camp("low", cpm_by_platform={"youtube": 0.50}), status="joined")
    _save_camp(e.conn, _camp("high", cpm_by_platform={"youtube": 8.00}), status="joined")
    _save_camp(e.conn, _camp("pool-unscored", score_factors={"inputs": {"payout_type": "pool"}}), status="joined")
    _save_camp(e.conn, _camp("gated-unscored", cpm_by_platform={"youtube": 10.0}), status="gated")
    profit.update(e.conn, e.cfg, NOW)

    before = _snapshot_tables(e.conn)
    candidates = ["unscored-z", "low", "pool-unscored", "high", "gated-unscored", "unscored-a"]
    ranked = profit.order(e.conn, e.cfg, candidates, NOW)
    after = _snapshot_tables(e.conn)

    assert ranked is not None
    assert sorted(ranked) == sorted(candidates)
    assert len(ranked) == len(candidates)
    # Scored campaigns first in profit order (high before low), unscored keep exact original order at end
    assert ranked == ["high", "low", "unscored-z", "pool-unscored", "gated-unscored", "unscored-a"]
    assert before == after

    # All unscored candidates -> returns None
    assert profit.order(e.conn, e.cfg, ["unscored-z", "unscored-a"], NOW) is None
    assert profit.order(e.conn, e.cfg, [], NOW) is None


# ---------------------------------------------------------------------------
# PR8: Falls back on off switches, cold, 48h exact boundary, errors; never raises
# ---------------------------------------------------------------------------

def test_pr8_fallback_switches_48h_exact_boundary_and_toggle(make_env) -> None:
    """PR8: off switches, cold DB, and >48h stale numbers return None; toggling back on restores order."""
    e = make_env(ACCOUNTS)
    _save_camp(e.conn, _camp("a", cpm_by_platform={"youtube": 2.0}), status="joined")
    _save_camp(e.conn, _camp("b", cpm_by_platform={"youtube": 6.0}), status="joined")

    # Cold DB -> None
    assert profit.order(e.conn, e.cfg, ["a", "b"], NOW) is None
    assert profit.scores(e.conn, e.cfg, NOW) == []

    # Populate fresh scores
    res = profit.update(e.conn, e.cfg, NOW)
    assert res["active"] is True
    assert profit.order(e.conn, e.cfg, ["a", "b"], NOW) == ["b", "a"]

    # 48h exact boundary: 47h59m59s (fresh), 48h00m00s (fresh), 48h00m01s (stale -> None)
    assert profit.order(e.conn, e.cfg, ["a", "b"], NOW + timedelta(hours=47, minutes=59, seconds=59)) == ["b", "a"]
    assert profit.order(e.conn, e.cfg, ["a", "b"], NOW + timedelta(hours=48)) == ["b", "a"]
    assert profit.order(e.conn, e.cfg, ["a", "b"], NOW + timedelta(hours=48, seconds=1)) is None
    assert profit.scores(e.conn, e.cfg, NOW + timedelta(hours=48, seconds=1)) == []

    # Switch off via profit:off -> None, then back on -> works again
    db.kv_set(e.conn, profit.OFF_KEY, "1")
    assert profit.enabled(e.conn, e.cfg) is False
    assert profit.order(e.conn, e.cfg, ["a", "b"], NOW) is None
    e.conn.execute("DELETE FROM kv WHERE key=?", (profit.OFF_KEY,))
    e.conn.commit()
    assert profit.order(e.conn, e.cfg, ["a", "b"], NOW) == ["b", "a"]

    # Switch off via settings.profit.enabled = False
    cfg_off = dataclasses.replace(e.cfg, settings={**(e.cfg.settings or {}), "profit": {"enabled": False}})
    assert profit.enabled(e.conn, cfg_off) is False
    assert profit.order(e.conn, cfg_off, ["a", "b"], NOW) is None

    # Switch off via autoclip learn off (kv learn:off = 1)
    db.kv_set(e.conn, "learn:off", "1")
    assert profit.enabled(e.conn, e.cfg) is False
    assert profit.order(e.conn, e.cfg, ["a", "b"], NOW) is None
    e.conn.execute("DELETE FROM kv WHERE key='learn:off'")
    e.conn.commit()
    assert profit.order(e.conn, e.cfg, ["a", "b"], NOW) == ["b", "a"]


def test_pr8_never_raises_on_broken_db_or_corrupt_rows(make_env) -> None:
    """PR8: update and order never raise even on broken DBs, missing tables, or corrupt rows."""
    # Empty in-memory DB without schema
    bare = sqlite3.connect(":memory:")
    bare.row_factory = sqlite3.Row
    e = make_env(ACCOUNTS)
    assert profit.order(bare, e.cfg, ["a", "b"], NOW) is None
    u_bare = profit.update(bare, e.cfg, NOW)
    assert u_bare.get("active") is False

    # Closed connection
    bare.close()
    assert profit.order(bare, e.cfg, ["a", "b"], NOW) is None
    assert profit.update(bare, e.cfg, NOW).get("active") is False

    # Corrupt profit_scores row -> order returns None without raising
    _save_camp(e.conn, _camp("good"), status="joined")
    e.conn.execute(
        "INSERT INTO profit_scores(campaign_id, platform, account_id, usd, value, p_paid, paid_usd, "
        "typical_views, need, measured, profile, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("good", "youtube", "yt1", "not-a-float", "not-a-float", 0.5, 1.0, 1000, 500, 0, "max", iso(NOW)),
    )
    e.conn.commit()
    assert profit.order(e.conn, e.cfg, ["good"], NOW) is None

    # Corrupt kv profit:states next to good campaigns -> update never raises
    e.conn.execute("DELETE FROM profit_scores")
    db.kv_set(e.conn, "profit:states", "not-json{")
    e.conn.commit()
    res = profit.update(e.conn, e.cfg, NOW)
    assert res["active"] is True

    # Corrupt campaign JSON row next to a good campaign -> update must not raise
    e.conn.execute(
        "INSERT INTO campaigns(id, source, url, json, score, status, fetched_at) VALUES (?,?,?,?,?,?,?)",
        ("broken-json", "contentrewards", "https://example.com", "{not-json", 5.0, "open", iso(NOW)),
    )
    e.conn.commit()
    res2 = profit.update(e.conn, e.cfg, NOW)
    assert isinstance(res2, dict)


# ---------------------------------------------------------------------------
# PR11: No pay, no estimate (track.estimate_usd)
# ---------------------------------------------------------------------------

def test_pr11_estimate_usd_zero_under_need_and_positive_at_need() -> None:
    """PR11: estimated earnings of a post under need views are 0; at/above need are positive."""
    # Stated min_views = 2000
    c_min = _camp("c1", platforms=["youtube"], cpm_by_platform={"youtube": 2.0}, min_views=2_000)
    assert track.estimate_usd(c_min, "youtube", 0) == 0.0
    assert track.estimate_usd(c_min, "youtube", -50) == 0.0
    assert track.estimate_usd(c_min, "youtube", 1_999) == 0.0
    assert track.estimate_usd(c_min, "youtube", 2_000) == pytest.approx(3.60)  # 2 * 2.0 * (1 - 0.10)
    assert track.estimate_usd(c_min, "youtube", 2_001) >= 3.60

    # Min payout / rate: $5.00 at $2.00/1k -> need = 2,500
    c_pay = _camp(
        "c2",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 2.0},
        min_views=0,
        score_factors={"inputs": {"payout_type": "cpm", "fee": 0.10, "min_payout_usd_by_platform": {"instagram": 5.0}}},
    )
    assert track.estimate_usd(c_pay, "instagram", 2_499) == 0.0
    assert track.estimate_usd(c_pay, "instagram", 2_500) == pytest.approx(4.50)

    # Instagram country rate ($0.50) + min payout $5.00 -> need = 10,000
    c_geo = _camp(
        "c3",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 3.0},
        min_views=0,
        score_factors={
            "inputs": {
                "payout_type": "cpm",
                "fee": 0.10,
                "instagram_rates": {"rest": 0.50, "tiers": []},
                "min_payout_usd_by_platform": {"instagram": 5.0},
            }
        },
    )
    assert track.estimate_usd(c_geo, "instagram", 9_999) == 0.0
    assert track.estimate_usd(c_geo, "instagram", 10_000) > 0.0

    # None campaign, zero platform rate, cap, and invalid fee fallback
    assert track.estimate_usd(None, "youtube", 10_000) == 0.0
    c_zrate = _camp("c4", platform_rates_usd={"instagram": 0.0}, cpm_by_platform={"instagram": 3.0}, min_views=0)
    assert track.estimate_usd(c_zrate, "instagram", 50_000) == 0.0
    c_capped = _camp("c5", cpm_by_platform={"youtube": 5.0}, min_views=1_000, max_payout_per_clip=10.0,
                     score_factors={"inputs": {"fee": "bad"}})
    assert track.estimate_usd(c_capped, "youtube", 100_000) == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# PR12 + PR7 DB precedence + full time-sequence test
# ---------------------------------------------------------------------------

def test_pr12_joined_first_and_judged_only_against_joined(make_env) -> None:
    """PR12: joined campaigns come first in profit.scores and are judged only against joined ones."""
    e = make_env(ACCOUNTS)
    # Joined campaign with 6 measured clips and moderate rate ($2/1k)
    _save_camp(e.conn, _camp("j-mod", cpm_by_platform={"youtube": 2.0}), status="joined")
    for i in range(6):
        _add_published_post(e.conn, "j-mod", posted_at=NOW - timedelta(days=5 + i), views=2_500)
    # Unjoined OPEN campaign with huge rate ($14/1k) and 0 measured clips
    _save_camp(e.conn, _camp("open-huge", cpm_by_platform={"youtube": 14.0}), status="open")
    _save_camp(e.conn, _camp("picked-mid", cpm_by_platform={"youtube": 5.0}), status="picked")

    profit.update(e.conn, e.cfg, NOW)
    rows = profit.scores(e.conn, e.cfg, NOW)
    assert [r["campaign_id"] for r in rows] == ["j-mod", "open-huge", "picked-mid"]
    assert [r["rank"] for r in rows] == [1, 2, 3]
    # Because j-mod is the only joined campaign (no untested joined campaign), j-mod MUST be KEEP, not DROP!
    assert rows[0]["state"] == choose.KEEP
    # Every row has a non-empty single-line plain English reason
    for r in rows:
        assert isinstance(r["reason"], str) and len(r["reason"]) >= 10 and "\n" not in r["reason"]


def test_pr12_log_line_on_keep_drop_transitions_and_full_lifecycle(make_env) -> None:
    """PR2/PR4/PR12: sequence test -> wait -> keep -> drop -> keep; logs once per keep/drop switch; ignores warmups."""
    e = make_env(ACCOUNTS)
    _save_camp(e.conn, _camp("hero", cpm_by_platform={"youtube": 3.0}), status="joined")
    _save_camp(e.conn, _camp("bench", cpm_by_platform={"youtube": 2.0}), status="joined")

    def profit_switch_logs() -> list[dict]:
        p = e.cfg.logs_dir / "profit.jsonl"
        if not p.exists():
            return []
        out = []
        for line in p.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            if rec.get("stage") == "profit" and rec.get("campaign_id"):
                out.append(rec)
        return out

    # Step 1: initial TEST state -> no keep/drop transition log
    profit.update(e.conn, e.cfg, NOW)
    by_id = {r["campaign_id"]: r for r in profit.scores(e.conn, e.cfg, NOW)}
    assert by_id["hero"]["state"] == choose.TEST
    assert "Next to test" in by_id["hero"]["reason"]
    assert profit_switch_logs() == []

    # Step 2: add 18 clips (not yet measured) + 4 warmup posts with huge views (must NOT count as measured!)
    for _ in range(18):
        _add_clip(e.conn, "hero", status="ready", created_at=NOW - timedelta(hours=2))
    for i in range(4):
        _add_published_post(e.conn, "hero", posted_at=NOW - timedelta(days=3 + i), views=50_000, warmup=True)
    # Also add 2 young posts (< 60% maturity: YouTube at 6h is 40% maturity) -> must NOT count in measured m(c)!
    for _ in range(2):
        _add_published_post(e.conn, "hero", posted_at=NOW - timedelta(hours=6), views=5_000)

    profit.update(e.conn, e.cfg, NOW)
    by_id = {r["campaign_id"]: r for r in profit.scores(e.conn, e.cfg, NOW)}
    assert by_id["hero"]["measured"] == 0
    assert by_id["hero"]["state"] == choose.WAIT
    assert "Waiting for views" in by_id["hero"]["reason"]
    assert profit_switch_logs() == []

    # Step 3: 6 mature non-warmup clips with strong views -> hero becomes KEEP -> exactly ONE log line!
    for i in range(6):
        _add_published_post(e.conn, "hero", posted_at=NOW - timedelta(days=3 + i), views=8_000, cr_status="approved")
    profit.update(e.conn, e.cfg, NOW)
    by_id = {r["campaign_id"]: r for r in profit.scores(e.conn, e.cfg, NOW)}
    assert by_id["hero"]["measured"] == 6
    assert by_id["hero"]["state"] == choose.KEEP
    assert "Working:" in by_id["hero"]["reason"]
    logs_after_keep = profit_switch_logs()
    assert len(logs_after_keep) == 1 and logs_after_keep[0]["campaign_id"] == "hero"

    # Step 4: repeat update with unchanged state -> NO duplicate log line!
    profit.update(e.conn, e.cfg, NOW + timedelta(minutes=5))
    assert len(profit_switch_logs()) == 1

    # Step 5: new joined untested campaign with huge rate ($14) raises bar -> hero becomes DROP -> 2nd log line!
    _save_camp(e.conn, _camp("rocket", cpm_by_platform={"youtube": 14.0}, min_views=1_000), status="joined")
    profit.update(e.conn, e.cfg, NOW + timedelta(minutes=10))
    by_id = {r["campaign_id"]: r for r in profit.scores(e.conn, e.cfg, NOW + timedelta(minutes=10))}
    assert by_id["hero"]["state"] == choose.DROP
    assert "Dropped:" in by_id["hero"]["reason"]
    logs_after_drop = profit_switch_logs()
    assert len(logs_after_drop) == 2 and logs_after_drop[-1]["campaign_id"] == "hero"

    # Step 6: rocket gets poor measured results (finishes testing, bar drops below hero) -> hero switches DROP -> KEEP -> 3rd log line!
    for i in range(6):
        _add_published_post(e.conn, "rocket", posted_at=NOW - timedelta(days=3 + i), views=100, cr_status="approved")
    profit.update(e.conn, e.cfg, NOW + timedelta(minutes=20))
    by_id = {r["campaign_id"]: r for r in profit.scores(e.conn, e.cfg, NOW + timedelta(minutes=20))}
    assert by_id["hero"]["state"] == choose.KEEP
    assert by_id["rocket"]["state"] == choose.DROP
    hero_logs = [r for r in profit_switch_logs() if r["campaign_id"] == "hero"]
    rocket_logs = [r for r in profit_switch_logs() if r["campaign_id"] == "rocket"]
    assert len(hero_logs) == 3
    assert len(rocket_logs) == 1


def test_pr7_db_profile_precedence_and_wins_count_boundary(make_env) -> None:
    """PR7: kv profit:profile wins over settings.profit.profile; unknown falls back to max; wins flips at 8 paid."""
    e = make_env(ACCOUNTS)
    cfg_steady = dataclasses.replace(e.cfg, settings={**(e.cfg.settings or {}), "profit": {"profile": "steady"}})
    assert profit.profile(e.conn, cfg_steady) == "steady"

    # kv choice wins over settings.profit.profile
    db.kv_set(e.conn, profit.PROFILE_KEY, "bold")
    assert profit.profile(e.conn, cfg_steady) == "bold"

    # Unknown name in settings -> max
    cfg_bad = dataclasses.replace(e.cfg, settings={**(e.cfg.settings or {}), "profit": {"profile": "not-a-profile"}})
    e.conn.execute("DELETE FROM kv WHERE key=?", (profit.PROFILE_KEY,))
    e.conn.commit()
    assert profit.profile(e.conn, cfg_bad) == "max"

    # wins profile switches at 7 vs 8 paid clips (warmups excluded)
    _save_camp(e.conn, _camp("big", cpm_by_platform={"youtube": 10.0}, min_views=1_000, max_payout_per_clip=200.0), status="joined")
    db.kv_set(e.conn, profit.PROFILE_KEY, "wins")
    # 7 paid posts + 3 paid warmups (warmups must not count!) -> wins == 7 < 8
    for i in range(7):
        _add_published_post(e.conn, "big", posted_at=NOW - timedelta(days=2 + i), views=10_000, paid_usd=5.0)
    for i in range(3):
        _add_published_post(e.conn, "big", posted_at=NOW - timedelta(days=2 + i), views=10_000, paid_usd=5.0, warmup=True)
    profit.update(e.conn, e.cfg, NOW)
    v7 = e.conn.execute("SELECT value, usd FROM profit_scores WHERE campaign_id='big'").fetchone()
    assert v7["value"] < v7["usd"]  # capped at $3 when it pays

    # 8th paid non-warmup post -> wins == 8 -> switches to usd!
    _add_published_post(e.conn, "big", posted_at=NOW - timedelta(days=10), views=10_000, cr_status="approved", accrued_net_usd=1.0)
    profit.update(e.conn, e.cfg, NOW)
    v8 = e.conn.execute("SELECT value, usd FROM profit_scores WHERE campaign_id='big'").fetchone()
    assert v8["value"] == pytest.approx(v8["usd"], rel=1e-9)


def test_pr7_rejected_clip_with_accrued_money_is_no_win(make_env) -> None:
    """PR7: a rejected clip with accrued_net_usd > 0 has not paid and does not count as a win."""
    e = make_env(ACCOUNTS)
    _save_camp(
        e.conn,
        _camp("big", cpm_by_platform={"youtube": 10.0}, min_views=1_000, max_payout_per_clip=200.0),
        status="joined",
    )
    db.kv_set(e.conn, profit.PROFILE_KEY, "wins")

    # One rejected clip carrying accrued_net_usd > 0 alone counts as 0 wins
    _add_published_post(
        e.conn,
        "big",
        posted_at=NOW - timedelta(days=2),
        views=10_000,
        cr_status="rejected",
        accrued_net_usd=12.50,
    )
    _obs, _seen, wins0 = store.our_clips(e.conn, NOW)
    assert wins0 == 0

    # Add 7 paid clips + another rejected clip with accrued_net_usd > 0 -> wins == 7 (< 8, still wins formula)
    for i in range(7):
        _add_published_post(e.conn, "big", posted_at=NOW - timedelta(days=3 + i), views=10_000, paid_usd=5.0)
    _add_published_post(
        e.conn,
        "big",
        posted_at=NOW - timedelta(days=11),
        views=10_000,
        cr_status="rejected",
        accrued_net_usd=8.0,
    )
    _obs, _seen, wins7 = store.our_clips(e.conn, NOW)
    assert wins7 == 7
    profit.update(e.conn, e.cfg, NOW)
    r7 = e.conn.execute("SELECT value, usd FROM profit_scores WHERE campaign_id='big'").fetchone()
    assert r7["value"] < r7["usd"]

    # Adding 1 non-rejected accrued clip reaches 8 wins -> switches to max (value == usd)
    _add_published_post(
        e.conn,
        "big",
        posted_at=NOW - timedelta(days=12),
        views=10_000,
        cr_status="approved",
        accrued_net_usd=4.0,
    )
    _obs, _seen, wins8 = store.our_clips(e.conn, NOW)
    assert wins8 == 8
    profit.update(e.conn, e.cfg, NOW)
    r8 = e.conn.execute("SELECT value, usd FROM profit_scores WHERE campaign_id='big'").fetchone()
    assert r8["value"] == pytest.approx(r8["usd"], rel=1e-9)


def test_pr12_store_determinism(make_env) -> None:
    """PR12: repeated update/scores/order on identical DB state and timestamp produce identical results."""
    e = make_env(ACCOUNTS)
    _save_camp(e.conn, _camp("c1", cpm_by_platform={"youtube": 2.0}), status="joined")
    _save_camp(e.conn, _camp("c2", cpm_by_platform={"youtube": 4.0}), status="joined")
    _add_published_post(e.conn, "c1", posted_at=NOW - timedelta(days=3), views=3_000)

    profit.update(e.conn, e.cfg, NOW)
    s1 = profit.scores(e.conn, e.cfg, NOW)
    o1 = profit.order(e.conn, e.cfg, ["c1", "c2"], NOW)
    profit.update(e.conn, e.cfg, NOW)
    s2 = profit.scores(e.conn, e.cfg, NOW)
    o2 = profit.order(e.conn, e.cfg, ["c1", "c2"], NOW)
    assert s1 == s2
    assert o1 == o2
