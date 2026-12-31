"""What a public Content Rewards campaign page says about the market (PR9, PR10): the true terms per platform, the money
left, and how the accepted clips of other people do. Read signed out. Nothing personal is kept: no names, no links."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import db
from ..config import iso
from ..types import Campaign

SOURCE = "contentrewards"
KEEP_DAYS = 120
TERMS_MAX_AGE_D = 14


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        return None
    return float(v)


def _usd(v: Any) -> float | None:
    n = _num(v)
    return None if n is None else round(n / 100.0, 4)


def read_page(html: str) -> dict[str, Any] | None:
    """The market facts of one campaign page, or None when the page has no such part. Never raises."""
    try:
        from ..scout import contentrewards as cr

        facts = None
        for q in cr.dehydrated_queries(html):
            key = q.get("queryKey")
            if isinstance(key, list) and key[:2] == ["campaigns", "discover-card"]:
                card = cr._clean(cr._qdata(q))
                if isinstance(card, dict):
                    facts = from_card(card)
                    if facts and facts["terms"]:
                        return facts
        detail = cr.parse_detail(html)
        if detail:
            rows = (detail.get("configuration") or {}).get("payoutModel") or []
            detail_facts = from_card({
                "payoutType": cr._ptype(detail.get("type")),
                "payouts": [
                    {"platform": r.get("platform"), "rateCents": r.get("rate"),
                     "minPayoutCents": r.get("minPayout"), "maxPayoutCents": r.get("maxPayout"),
                     "amountCents": r.get("amount"), "minViews": r.get("minViews")}
                    for r in rows if isinstance(r, dict)
                ],
                "budgetCents": (detail.get("configuration") or {}).get("budget"),
                "metrics": detail.get("metrics"),
            })
            if detail_facts:
                return detail_facts
        return facts
    except Exception:  # noqa: BLE001  a market reading is extra, it never breaks the caller
        return None
    return None


def from_card(card: dict[str, Any]) -> dict[str, Any] | None:
    m = card.get("metrics") if isinstance(card.get("metrics"), dict) else {}
    terms: dict[str, dict[str, float]] = {}
    for p in card.get("payouts") or []:
        if not isinstance(p, dict) or not p.get("platform"):
            continue
        t = {"rate": _usd(p.get("rateCents")), "min": _usd(p.get("minPayoutCents")), "max": _usd(p.get("maxPayoutCents")),
             "flat": _usd(p.get("amountCents")), "min_views": _num(p.get("minViews"))}
        terms[str(p["platform"]).strip().lower()] = {k: v for k, v in t.items() if v is not None}
    if not terms and not m:
        return None
    week = [d for d in (m.get("chartPoints") or []) if isinstance(d, dict)][-7:]
    return {
        "type": str(card.get("payoutType") or ""),
        "terms": terms,
        "budget": _usd(card.get("budgetCents")),
        "spent": _usd(m.get("budgetSpentCents")),
        "clips": int(_num(m.get("approvedSubmissionCount")) or 0),
        "views": int(_num(m.get("totalViews")) or 0),
        "week_views": int(sum(_num(d.get("totalViews")) or 0 for d in week)),
        "week_clips": int(sum(_num(d.get("approvedSubmissionCount")) or 0 for d in week)),
        "tops": sorted((int(v) for v in (_num(t.get("totalViews")) for t in m.get("topClips") or [] if isinstance(t, dict))
                        if v), reverse=True)[:10],
    }


# ---------------------------------------------------------------- storage: one row per campaign and day

def save(conn: sqlite3.Connection, campaign_id: str, facts: dict[str, Any] | None, now: datetime | None = None) -> bool:
    if not facts:
        return False
    now = now or datetime.now(timezone.utc)
    conn.execute("INSERT INTO market_snapshots(campaign_id, day, at, json) VALUES(?,?,?,?) "
                 "ON CONFLICT(campaign_id, day) DO UPDATE SET at=excluded.at, json=excluded.json",
                 (campaign_id, now.astimezone(timezone.utc).date().isoformat(), iso(now), json.dumps(facts, sort_keys=True)))
    conn.commit()
    return True


def note_page(conn: sqlite3.Connection | None, campaign_id: str, html: str, now: datetime | None = None) -> bool:
    """Keep the market facts of a page the bot has just read for another reason. Never raises."""
    if conn is None:
        return False
    try:
        return save(conn, campaign_id, read_page(html), now)
    except Exception:  # noqa: BLE001
        return False


def latest(conn: sqlite3.Connection) -> dict[str, tuple[datetime, dict[str, Any]]]:
    """The newest facts per campaign: {id: (when, facts)}."""
    out: dict[str, tuple[datetime, dict[str, Any]]] = {}
    for r in conn.execute("SELECT s.campaign_id, s.at, s.json FROM market_snapshots s JOIN (SELECT campaign_id, MAX(day) d "
                          "FROM market_snapshots GROUP BY campaign_id) m ON m.campaign_id=s.campaign_id AND m.d=s.day"):
        try:
            at = datetime.fromisoformat(r["at"])
            facts = json.loads(r["json"])
        except (TypeError, ValueError):
            continue
        if isinstance(facts, dict):
            out[r["campaign_id"]] = (at if at.tzinfo else at.replace(tzinfo=timezone.utc), facts)
    return out


def one(conn: sqlite3.Connection, campaign_id: str) -> tuple[datetime, dict[str, Any]] | None:
    r = conn.execute("SELECT at, json FROM market_snapshots WHERE campaign_id=? ORDER BY day DESC LIMIT 1",
                     (campaign_id,)).fetchone()
    try:
        at = datetime.fromisoformat(r["at"])
        facts = json.loads(r["json"])
        return (at if at.tzinfo else at.replace(tzinfo=timezone.utc), facts) if isinstance(facts, dict) else None
    except (TypeError, ValueError):
        return None


def prune(conn: sqlite3.Connection, now: datetime) -> None:
    conn.execute("DELETE FROM market_snapshots WHERE day < ?", ((now - timedelta(days=KEEP_DAYS)).date().isoformat(),))
    conn.commit()


# ---------------------------------------------------------------- the true terms

def fill_terms(conn: sqlite3.Connection | None, c: Campaign, now: datetime | None = None) -> Campaign:
    """PR10: a campaign known only from its listing card has one rate for all platforms and no minimum payout. When its
    own page was read in the last TERMS_MAX_AGE_D days, take the rate, the minimum and the cap of each platform from it.
    Changes `c` in place and gives it back; without a fresh reading, or for a campaign read in detail, nothing."""
    try:
        inputs = (c.score_factors or {}).get("inputs")
        inputs = inputs if isinstance(inputs, dict) else {}
        if conn is None or c.source != SOURCE or inputs.get("detail"):
            return c
        got = one(conn, c.id)
        if got is None or (now or datetime.now(timezone.utc)) - got[0] > timedelta(days=TERMS_MAX_AGE_D):
            return c
        terms = got[1].get("terms") or {}
        if str(inputs.get("payout_type") or "cpm") != "cpm" or not terms:
            return c
        plats = [p for p in c.platforms if terms.get(str(p).lower(), {}).get("rate")]
        if not plats:
            return c
        c.cpm_by_platform = {**c.cpm_by_platform, **{p: terms[p.lower()]["rate"] for p in plats}}
        mins = {p: terms[p.lower()]["min"] for p in plats if "min" in terms[p.lower()]}
        caps = {p: terms[p.lower()]["max"] for p in plats if terms[p.lower()].get("max")}
        inputs = {**inputs, "min_payout_usd_by_platform": {**(inputs.get("min_payout_usd_by_platform") or {}), **mins},
                  "rate_source": "page"}
        if caps:
            inputs["max_payout_usd_by_platform"] = caps
            c.max_payout_per_clip = max(caps.values())
        c.score_factors = {**(c.score_factors or {}), "inputs": inputs}
    except Exception:  # noqa: BLE001  the listing values stay
        pass
    return c


def candidates(conn: sqlite3.Connection, now: datetime, max_age_h: float = 20.0) -> list[str]:
    """Campaigns whose page is worth a look now: ones we work on or could, not read in the last `max_age_h` hours. Joined
    first, then never read, then the best score."""
    seen = {r["campaign_id"]: r["at"] for r in conn.execute("SELECT campaign_id, MAX(at) at FROM market_snapshots GROUP BY campaign_id")}
    line = iso(now - timedelta(hours=max_age_h))
    rows = conn.execute("SELECT id, status, score FROM campaigns WHERE source=? AND (status='joined' OR "
                        "(status IN ('open','picked') AND score > 0))", (SOURCE,)).fetchall()
    todo = [r for r in rows if (seen.get(r["id"]) or "") < line and re.fullmatch(r"[0-9a-f-]{36}", str(r["id"]))]
    todo.sort(key=lambda r: (r["status"] != "joined", r["id"] in seen, -(r["score"] or 0.0), r["id"]))
    return [r["id"] for r in todo]


def collect(conn: sqlite3.Connection, now: datetime, client: Any, limit: int, stop: Any = None) -> dict[str, int]:
    """Read up to `limit` public campaign pages through the scout's own slow client. Stops at the first refusal."""
    from ..scout import contentrewards as cr

    n = {"read": 0, "failed": 0}
    for cid in candidates(conn, now)[:max(0, limit)]:
        if getattr(client, "tripped", None) or (stop is not None and stop()):
            break
        try:
            ok = note_page(conn, cid, client.get_text(cr.campaign_url(cid)), now)
        except Exception:  # noqa: BLE001
            ok = False
        n["read" if ok else "failed"] += 1
        if n["failed"] >= 5:
            break
    return n
