"""The profit engine's database side: gathers what the bot knows, asks the two pure parts, keeps the answers.

`update` (after every tracking and scouting round) fits the model on every clip we posted and stores what one more clip is
worth on each campaign. `order` (each time work is picked) only sorts the stored numbers with the clips made so far.
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import db, niche, payout
from ..config import iso, log_event
from ..types import LIVE_CAMPAIGN_STATUSES, Campaign
from . import choose, market
from .model import Campaign as MCampaign
from .model import Model, Obs, Outlook, Terms, maturity

STAGE = "profit"
OFF_KEY = "profit:off"
PROFILE_KEY = "profit:profile"
MAX_AGE_H = 48.0        # stored numbers older than this are not used (PR8)
RATE_MAX = 15.0         # dollars per 1,000 views: more than this is a typing error or a trap (PR3)
FLAT_MAX = 2.5          # a fixed fee per clip counts for at most this: big ones are for hand-made videos (PR3)
SEEN_ENOUGH = 0.6       # a clip counts as tested once about this share of its views is in
PLATFORMS = ("youtube", "tiktok", "instagram")
DEFAULTS: dict[str, Any] = {"enabled": True, "profile": choose.MAX, "test_clips": choose.TEST_CLIPS, "pages_per_pass": 40}


# ---------------------------------------------------------------- settings and switches

def setting(cfg: Any, name: str) -> Any:
    """settings.profit.<name>, or the default when it is missing or not usable."""
    raw = (getattr(cfg, "settings", None) or {}).get("profit")
    v = raw.get(name, DEFAULTS[name]) if isinstance(raw, dict) else DEFAULTS[name]
    if name == "enabled":
        return v if isinstance(v, bool) else DEFAULTS[name]
    if name == "profile":
        return v if v in choose.PROFILES else DEFAULTS[name]
    lo, hi = (2, 20) if name == "test_clips" else (0, 200)
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi else DEFAULTS[name]


def profile(conn: sqlite3.Connection, cfg: Any) -> str:
    """The profile chosen with `autoclip profit profile`, else the one in the settings."""
    v = db.kv_get(conn, PROFILE_KEY)
    return v if v in choose.PROFILES else setting(cfg, "profile")


def enabled(conn: sqlite3.Connection, cfg: Any) -> bool:
    try:
        if db.kv_get(conn, "learn:off") == "1":
            return False
        off = db.kv_get(conn, OFF_KEY)
        if off == "1":
            return False
        if off == "0":
            return True
        return bool(setting(cfg, "enabled"))
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- what the bot knows -> plain records

def _time(v: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _float(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f >= 0 else None


def _low(table: Any) -> dict[str, Any]:
    return {str(k).strip().lower(): v for k, v in table.items()} if isinstance(table, dict) else {}


def need_of(c: Campaign, platform: str, said: int | None = None) -> float:
    """Views before the campaign pays: what it states, else the minimum the scout assumes for it."""
    n = payout.effective_need(None, c, platform, said=said)
    if n is not None:
        return float(n)
    per = _low((c.score_factors or {}).get("platforms"))
    row = per.get(platform)
    return _float(row.get("min_views_needed")) or 0.0 if isinstance(row, dict) else 0.0


def terms_of(c: Campaign, said: dict[tuple[str, str], int] | None = None) -> dict[str, Terms]:
    """PR3: what one clip is paid per platform. Platforms with no usable rate are left out."""
    from ..track import _campaign_fee

    inputs = (c.score_factors or {}).get("inputs")
    inputs = inputs if isinstance(inputs, dict) else {}
    kind = str(inputs.get("payout_type") or "cpm")
    rates, caps = {**_low(c.platform_rates_usd), **_low(c.cpm_by_platform)}, _low(inputs.get("max_payout_usd_by_platform"))
    fee = _campaign_fee(c)
    out: dict[str, Terms] = {}
    for p in dict.fromkeys(str(x).strip().lower() for x in c.platforms or []):
        need = need_of(c, p, (said or {}).get((c.id, p)))
        cap = _float(caps.get(p, c.max_payout_per_clip))
        cap = math.inf if not cap else cap
        if kind == "perPost":
            flat = _float(inputs.get("flat_per_post_usd"))
            if flat:
                out[p] = Terms(0.0, need, cap, fee, min(flat, FLAT_MAX))
            continue
        if kind != "cpm":
            continue  # a pool or a retainer does not pay for one clip
        country = payout.country_rate(c, p)
        rate = float(country) if country is not None else _float(rates.get(p))
        if rate and rate <= RATE_MAX:
            out[p] = Terms(rate, need, cap, fee)
    return out


def full(c: Campaign, made: int) -> bool:
    """PR3: we already made as many clips as the campaign takes from one person."""
    inputs = (c.score_factors or {}).get("inputs")
    slots = _float(inputs.get("max_submissions_per_user")) if isinstance(inputs, dict) else None
    return bool(slots) and made >= slots


def _burn(c: Campaign, facts: dict[str, Any], now: datetime) -> float:
    """Dollars a day that the campaign spends now, everybody together."""
    spent = _float(facts.get("spent"))
    spent = _float(c.budget_spent) if spent is None else spent
    if not spent:
        return 0.0
    views = _float(facts.get("views"))
    if views and facts.get("week_views") is not None:
        return float(facts["week_views"]) * spent / views / 7.0
    began = _time(((c.score_factors or {}).get("inputs") or {}).get("launched_at"))
    return spent / max(1.0, (now - began).total_seconds() / 86400.0) if began else 0.0


def to_model(
    c: Campaign, seen: tuple[datetime, dict[str, Any]] | None, now: datetime,
    said: dict[tuple[str, str], int] | None = None,
) -> MCampaign:
    facts = seen[1] if seen else {}
    total, spent = _float(facts.get("budget")), _float(facts.get("spent"))
    total = _float(c.budget_total) if total is None else total
    spent = _float(c.budget_spent) if spent is None else spent
    end = _time(c.ends_at) if c.ends_at else None
    return MCampaign(
        id=c.id, terms=terms_of(c, said), source=c.source,
        budget_left=(c.budget_left_usd if c.budget_left_usd is not None
                     else math.inf if not total else max(0.0, total - (spent or 0.0))),
        burn_per_day=_burn(c, facts, now),
        market_clips=int(facts.get("clips") or 0), market_views=float(facts.get("views") or 0),
        market_tops=tuple(facts.get("tops") or ()),
        days_left=math.inf if end is None else (end - now).total_seconds() / 86400.0)


def our_clips(conn: sqlite3.Connection, now: datetime) -> tuple[list[Obs], dict[str, set[str]], int]:
    """(what each posted clip got, {campaign: clips with enough of their views in}, clips that paid). No warm-ups.

    Of several readings of a post the highest one counts, with the time it was last read: a count and a time never come
    from two different readings. A reading that is no usable number does not exist."""
    obs: list[Obs] = []
    seen: dict[str, set[str]] = {}
    paid: set[str] = set()
    good = "typeof(views) IN ('integer','real') AND views>=0 AND views<1e15"
    for r in conn.execute(
            "SELECT p.clip_id, p.platform, p.account_id, p.posted_at, c.campaign_id cc, s.campaign_id sc, s.cr_status, "
            "s.cr_views, s.paid_usd, s.accrued_net_usd, m.views, m.ts FROM posts p LEFT JOIN clips c ON c.id=p.clip_id "
            "LEFT JOIN submissions s ON s.post_id=p.id LEFT JOIN (SELECT a.post_id, a.views, MAX(a.ts) ts FROM metrics a JOIN "
            f"(SELECT post_id, MAX(views) top FROM metrics WHERE {good} GROUP BY post_id) b ON b.post_id=a.post_id "
            f"AND b.top=a.views GROUP BY a.post_id) m ON m.post_id=p.id WHERE p.status='published' AND {db.NOT_WARMUP}"):
        said = str(r["cr_status"] or "").lower()
        if said != "rejected" and (_float(r["paid_usd"]) or (said == "approved" and _float(r["accrued_net_usd"]))):
            paid.add(r["clip_id"])
        cid, at = r["sc"] or r["cc"], _time(r["posted_at"])
        views = max((v for v in (_float(r["views"]), _float(r["cr_views"])) if v is not None), default=None)
        if not cid or at is None or views is None:
            continue
        read = _time(r["ts"]) or now
        age_h = max(0.0, (read - at).total_seconds() / 3600.0)
        p = str(r["platform"] or "").lower()
        obs.append(Obs(cid, p, r["account_id"] or "", float(views), age_h,
                       True if said == "approved" else False if said == "rejected" else None,
                       max(0.0, (now - at).total_seconds() / 86400.0)))
        if maturity(p, age_h) >= SEEN_ENOUGH:
            seen.setdefault(cid, set()).add(r["clip_id"])
    return obs, seen, len(paid)


def made_clips(conn: sqlite3.Connection, now: datetime) -> dict[str, tuple[int, int, int]]:
    """{campaign: clips made (all, last 7 days, last 24 hours)}. Clips that were thrown away do not count."""
    day, week, end = iso(now - timedelta(days=1)), iso(now - timedelta(days=7)), iso(now)
    out = {}
    for r in conn.execute("SELECT campaign_id, created_at FROM clips WHERE status IN ('ready','posting','posted') "
                          "AND campaign_id IS NOT NULL AND campaign_id != ''"):
        n, w, d = out.get(r["campaign_id"], (0, 0, 0))
        at = r["created_at"] or ""
        out[r["campaign_id"]] = (n + 1, w + (week <= at <= end), d + (day <= at <= end))
    return out


# ---------------------------------------------------------------- the model's answer, kept

def _best(m: Model, c: Campaign, accounts: list[Any], prof: str, wins: int) -> tuple[Outlook, float] | None:
    """The best of our accounts for one more clip on this campaign."""
    best = None
    for a in accounts:
        p = str(a.platform).strip().lower()
        if p not in m.campaigns[c.id].terms or p not in PLATFORMS or payout.pays_zero(c, a):
            continue
        o = m.outlook(c.id, p, a.id)
        v = choose.value_of(o.usd, o.p_paid, o.paid_usd, prof, wins)
        if best is None or v > best[1]:
            best = (o, v)
    return best


def update(conn: sqlite3.Connection, cfg: Any, now: datetime | None = None) -> dict[str, Any]:
    """PR1, PR2: fit the model on all clips so far and store the worth of the next clip per campaign. Never raises."""
    now = now or datetime.now(timezone.utc)
    try:
        if not enabled(conn, cfg):
            return {"active": False, "reason": "disabled"}
        return _update(conn, cfg, now)
    except Exception as e:  # noqa: BLE001  the engine must never stop the loop
        try:
            if conn.in_transaction:
                conn.rollback()
            log_event(cfg, STAGE, "error", "profit update failed", error=repr(e))
        except Exception:  # noqa: BLE001
            pass
        return {"active": False, "error": repr(e)}


def _update(conn: sqlite3.Connection, cfg: Any, now: datetime) -> dict[str, Any]:
    if conn.in_transaction:
        conn.commit()
    market.prune(conn, now)
    facts = market.latest(conn)
    _, said = payout.said_need_maps(conn)
    obs, seen, wins = our_clips(conn, now)
    ours = {o.campaign for o in obs}
    from .. import approval_policy, loop

    live: dict[str, Campaign] = {}
    models: list[MCampaign] = []
    for r in conn.execute("SELECT * FROM campaigns").fetchall():
        if r["status"] not in LIVE_CAMPAIGN_STATUSES and r["id"] not in ours:
            continue
        try:
            c = db.load_campaign(r)
            if c is None:
                continue
            models.append(to_model(payout.campaign_with_terms(conn, c, now), facts.get(c.id), now, said))
        except Exception:  # noqa: BLE001  one unreadable campaign does not stop the others
            continue
        if r["status"] in LIVE_CAMPAIGN_STATUSES:
            if approval_policy.pasted_campaign(c) and (
                loop.campaign_over(c, now, conn) or loop.campaign_block(conn, c, now, cfg=cfg)
            ):
                continue
            live[c.id] = c
    m = Model(models, obs)
    prof, n = profile(conn, cfg), int(setting(cfg, "test_clips"))
    accounts = cfg.active_accounts()
    made = made_clips(conn, now)
    rows = []
    for c in live.values():
        if full(c, made.get(c.id, (0, 0, 0))[0]):
            continue
        got = _best(m, c, niche.lane_accounts(accounts, c), prof, wins)
        if got is None:
            continue
        o, v = got
        t = m.campaigns[c.id].terms[o.platform]
        rows.append((c.id, o.platform, o.account, o.usd, v, o.p_paid, o.paid_usd, o.typical_views, t.need,
                     len(seen.get(c.id, ())), prof, iso(now)))
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM profit_scores")
    conn.executemany("INSERT INTO profit_scores(campaign_id, platform, account_id, usd, value, p_paid, paid_usd, typical_views, "
                     "need, measured, profile, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    ranked = scores(conn, cfg, now)
    out = {"active": True, "campaigns": len(rows), "clips": len(obs), "wins": wins, "profile": prof, "test_clips": n,
           "states": {s: sum(1 for x in ranked if x["state"] == s) for s in (choose.KEEP, choose.TEST, choose.WAIT, choose.DROP)}}
    _log_changes(conn, cfg, ranked, out)
    return out


def _log_changes(conn: sqlite3.Connection, cfg: Any, ranked: list[dict[str, Any]], out: dict[str, Any]) -> None:
    """One log line when a tested campaign is kept or dropped, so that the owner can see each switch."""
    key = "profit:states"
    try:
        old = json.loads(db.kv_get(conn, key) or "{}")
    except ValueError:
        old = {}
    new = {x["campaign_id"]: x["state"] for x in ranked if x["measured"] or x["made"]}
    for x in ranked:
        s = new.get(x["campaign_id"])
        if s in (choose.KEEP, choose.DROP) and old.get(x["campaign_id"]) != s:
            log_event(cfg, STAGE, "info", x["reason"], campaign_id=x["campaign_id"])
    db.kv_set(conn, key, json.dumps(new, sort_keys=True))
    log_event(cfg, STAGE, "info", "profit update", **{k: v for k, v in out.items() if k != "active"})


# ---------------------------------------------------------------- reading the answer

def _rows(conn: sqlite3.Connection, now: datetime) -> dict[str, sqlite3.Row]:
    """The stored numbers that are not too old."""
    return {r["campaign_id"]: r for r in conn.execute("SELECT * FROM profit_scores")
            if (at := _time(r["updated_at"])) is not None and abs(now - at) <= timedelta(hours=MAX_AGE_H)}


def _arranged(conn: sqlite3.Connection, cfg: Any, now: datetime, only: set[str] | None = None
              ) -> list[tuple[sqlite3.Row, str, tuple[int, int, int]]]:
    stored = _rows(conn, now)
    if only is not None:
        stored = {k: r for k, r in stored.items() if k in only}
    if not stored:
        return []
    made = made_clips(conn, now)
    n = int(setting(cfg, "test_clips"))
    rows = []
    for k, r in stored.items():
        a, w, d = made.get(k, (0, 0, 0))
        rows.append(choose.Row(k, r["value"], r["measured"], max(a, r["measured"]), w, d))
    return [(stored[k], s, made.get(k, (0, 0, 0))) for k, s in choose.arrange(rows, n, max(choose.TEST_AHEAD, 3 * n))]


def order(conn: sqlite3.Connection, cfg: Any, campaign_ids: list[str], now: datetime | None = None) -> list[str] | None:
    """PR4 to PR8: the same campaigns, the best place for the next clips first. Campaigns the engine cannot judge keep
    their order and come last. None (the caller keeps its own order) when the engine is off, cold, stale or failing."""
    now = now or datetime.now(timezone.utc)
    try:
        if not enabled(conn, cfg):
            return None
        first = [r["campaign_id"] for r, _s, _m in _arranged(conn, cfg, now, set(campaign_ids))]
        known = set(first)
        first = [c for c in first for _ in range(campaign_ids.count(c))]
        return first + [c for c in campaign_ids if c not in known] if first else None
    except Exception:  # noqa: BLE001
        return None


def _money(v: float) -> str:
    return f"${v:,.2f}"


def reason(r: Any, state: str, made: int, n: int) -> str:
    """One plain line for the owner."""
    worth = f"about {_money(r['usd'])} per clip"
    if state == choose.KEEP:
        return f"Working: {r['measured']} clips measured, {worth}. It gets more clips."
    if state == choose.TEST:
        if made == 0:
            return f"Next to test: {worth} expected."
        return f"Testing: {min(r['measured'], n)} of {n} clips measured, {worth} expected."
    if state == choose.WAIT:
        return f"Waiting for views: {made} clips made, {r['measured']} measured."
    return f"Dropped: {r['measured']} clips measured, only {worth}. Other campaigns look better."


def scores(conn: sqlite3.Connection, cfg: Any, now: datetime | None = None) -> list[dict[str, Any]]:
    """The ranking with its numbers, for the app and the command line: joined campaigns first. [] when nothing is fresh."""
    now = now or datetime.now(timezone.utc)
    n = int(setting(cfg, "test_clips"))
    joined = {r["id"] for r in conn.execute("SELECT id FROM campaigns WHERE status='joined'")}
    others = set(_rows(conn, now)) - joined
    out = []  # joined campaigns are judged against each other: one we may never join must not make a good one look bad
    from .. import approval_policy

    for i, (r, s, m) in enumerate(_arranged(conn, cfg, now, joined) + _arranged(conn, cfg, now, others)):
        made = max(m[0], r["measured"])
        campaign = db.get_campaign(conn, r["campaign_id"])
        need = (campaign.min_views if approval_policy.pasted_campaign(campaign)
                else int(math.ceil(r["need"])))
        out.append({"campaign_id": r["campaign_id"], "rank": i + 1, "state": s, "platform": r["platform"],
                    "account_id": r["account_id"], "usd": round(r["usd"], 4), "p_paid": round(r["p_paid"], 4),
                    "typical_views": int(r["typical_views"]), "need": need, "measured": r["measured"],
                    "made": made, "reason": reason(r, s, made, n), "profile": r["profile"], "updated_at": r["updated_at"]})
    return out
