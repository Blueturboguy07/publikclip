"""scout stage: find and rank campaigns (SPEC.md section 1).

Public API (INTERFACES.md):
    run(conn, cfg) -> list[Campaign]     fetch all adapters, score, upsert into campaigns
    score(c, cfg) -> Campaign            pure scoring with hard gates

Extras: `top(conn, n)`, `format_report(campaigns, n)` for `scout report`.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any, Sequence

from .. import db
from ..config import iso, log_event
from ..types import Campaign
from .base import Adapter, ScoutContext
from .clipster import ClipsterAdapter
from .contentrewards import ContentRewardsAdapter
from .elev8or import Elev8orAdapter
from .http import PoliteClient
from .scoring import Priors, score

__all__ = ["run", "rescore_all", "score", "top", "format_report", "default_adapters", "enabled_sources", "Priors", "PoliteClient"]

# Statuses the scout may overwrite. Anything else (picked, fetched, clipping, done...) belongs
# to a later stage and is kept.
_SCOUT_STATUSES = ("new", "open", "gated")  # "new" is the pre-vocabulary default, treated as open

_RETIRED_GATE = "requirements_unmet:audience_requirement"  # no longer a gate (requirements.WARN_ONLY)

DEFAULT_SOURCES = ["contentrewards", "clipster", "vyro"]


def _sh_lane_muted(conn: sqlite3.Connection, cfg: Any, lane: str, now: Any = None) -> bool:
    try:
        from .. import selfheal

        sig = selfheal.lane_muted(conn, lane, cfg)
        if sig:
            selfheal.skip_note(cfg, conn, lane, sig, now)
        return bool(sig)
    except Exception:
        return False


def _sh_capture(conn: sqlite3.Connection, cfg: Any, lane: str, exc: BaseException) -> None:
    try:
        from .. import selfheal

        selfheal.capture(conn, cfg, "scout", exc, lane=lane, context={"source": lane.partition(":")[2]})
    except Exception:
        pass


def _sh_success(conn: sqlite3.Connection, lane: str) -> None:
    try:
        from .. import selfheal

        selfheal.record_success(conn, lane)
    except Exception:
        pass


def _adapter_classes() -> dict[str, type]:
    from .vyro import VyroAdapter

    return {"contentrewards": ContentRewardsAdapter, "clipster": ClipsterAdapter, "vyro": VyroAdapter,
            "elev8or": Elev8orAdapter}


def enabled_sources(cfg: Any = None) -> list[str]:
    """`settings.sources` from accounts.yaml (a list, or a comma separated string); default DEFAULT_SOURCES.
    Names are lowercased and de-duplicated, order kept (the order is the fetch order)."""
    raw = ((getattr(cfg, "settings", None) or {}).get("sources")) if cfg is not None else None
    if raw is None:
        return list(DEFAULT_SOURCES)
    if isinstance(raw, str):
        raw = raw.split(",")
    return list(dict.fromkeys(str(s).strip().lower() for s in raw if str(s).strip()))


def default_adapters(cfg: Any = None) -> list[Adapter]:
    """Adapters for the configured sources. Unknown names are logged and skipped."""
    classes = _adapter_classes()
    out: list[Adapter] = []
    for name in enabled_sources(cfg):
        cls = classes.get(name)
        if cls is None:
            if cfg is not None:
                log_event(cfg, "scout", "warn", f"unknown source in settings.sources: {name}")
            continue
        out.append(cls())
    return out


def _score_read(conn: sqlite3.Connection, cfg: Any, c: Campaign, now: datetime, priors: Priors) -> Campaign:
    """`score` with everything stored about the campaign: its approved logo and the facts of CR3, CR4 and CR6."""
    from .. import campaignlogo, campaignreads

    campaignreads.stamp(conn, c)
    if c.source == "clipster" and c.requires_application and c.id not in set(priors.accepted_campaign_ids):
        c.score_factors["site_joined"] = False  # CR8: an application the site has not accepted is no membership
    return score(c, cfg, now=now, priors=priors, has_logo=campaignlogo.has_logo(conn, c.id))


def _upsert(conn: sqlite3.Connection, c: Campaign) -> str:
    """Write a scored campaign. Scout owns only open/gated: picked, joined and done are kept. Footage links the
    loop collected after joining survive a rescout (the public listing has none behind the join wall)."""
    scored_status = "gated" if c.score_factors.get("gated") else "open"
    row = conn.execute("SELECT status, json FROM campaigns WHERE id=?", (c.id,)).fetchone()
    status = scored_status
    if row is not None:
        if row["status"] not in (None, *_SCOUT_STATUSES):
            status = row["status"]
        try:
            before = json.loads(row["json"]) or {}
        except ValueError:
            before = {}
        before_sf = before.get("score_factors") if isinstance(before.get("score_factors"), dict) else {}
        before_in = before_sf.get("inputs") if isinstance(before_sf.get("inputs"), dict) else {}
        cur_sf = c.score_factors if isinstance(c.score_factors, dict) else {}
        cur_in = cur_sf.get("inputs") if isinstance(cur_sf.get("inputs"), dict) else {}
        before_signed = bool(before_in.get("signed_in") or before_sf.get("vyro_signed"))
        cur_signed = bool(cur_in.get("signed_in") or cur_sf.get("vyro_signed"))
        if c.source == "vyro" and before_signed and not cur_signed:
            # Public HTML card is fallback only: never overwrite richer signed-in Vyro data.
            return str(row["status"] or status)
        if not c.source_footage_urls and c.source != "clipster":
            c.source_footage_urls = list(before.get("source_footage_urls") or [])
        if row["status"] == "joined":  # what was read from the full rules after joining: the listing does not carry it
            lane = (before.get("score_factors") or {}).get("niche")
            if lane and not (c.score_factors or {}).get("niche"):
                c.score_factors = {**(c.score_factors or {}), "niche": lane}
            if c.source != "clipster":
                c.min_length_s = c.min_length_s if c.min_length_s is not None else before.get("min_length_s")
                c.max_length_s = c.max_length_s if c.max_length_s is not None else before.get("max_length_s")
    site_joined = (c.score_factors or {}).get("site_joined")  # CR8: a successful read corrects the mark
    if status == "joined" and site_joined is False:
        status = scored_status
    elif status in ("open", "picked") and site_joined is True and scored_status == "open":
        status = "joined"
    c.status = status
    conn.execute(
        """INSERT INTO campaigns(id,source,url,json,score,status,fetched_at) VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET source=excluded.source, url=excluded.url, json=excluded.json,
             score=excluded.score, fetched_at=excluded.fetched_at, status=excluded.status""",
        (c.id, c.source, c.url, c.to_json(), c.score, status, c.fetched_at or iso()),
    )
    return status


def rescore_all(conn: sqlite3.Connection, cfg: Any, now: datetime | None = None, priors: Priors | None = None,
                skip: set[str] | None = None) -> dict[str, int]:
    """Re-score and re-gate every stored row in status open (or the pre-vocabulary "new") or picked from its stored
    inputs: no network. A scout run only re-scores the rows it re-reads, so without this a code change (a new gate, a
    fixed rate) leaves old scores and old gates on the rest. A row that now fails a gate becomes `gated` (a picked one
    stops being worked on); one that still passes keeps its status. Rows in `skip` (just scored by the run) are left
    alone. A row gated only by the retired audience gate is rescored too (it reopens when no other gate holds). Returns counts: rescored, newly_gated, score_changed."""
    priors = priors or Priors.from_cfg(cfg)
    now = now or datetime.now(timezone.utc)
    from ..profit import market

    counts = {"rescored": 0, "newly_gated": 0, "score_changed": 0}
    from .. import approval_policy, handcampaign

    rows = conn.execute("SELECT id, json, score, status FROM campaigns WHERE status IN ('open','new','picked')").fetchall()
    # Re-evaluate gated rows whose gate was retired (audience) or depends on a stored campaign logo (required_logo / legacy required_overlay).
    gated_rows = conn.execute(
        "SELECT id, json, score, status FROM campaigns WHERE status='gated' "
        "AND (json LIKE ? OR json LIKE ? OR json LIKE ? OR json LIKE ? OR json LIKE ? OR json LIKE ?)",
        (f"%{_RETIRED_GATE}%", "%requirements_unmet:required_logo%", "%requirements_unmet:required_overlay%",
         "%requirements_unmet:account_minimum%", "%no_linked_account_on_campaign_platforms%",
         "%logo could not be read or recognised%"),
    ).fetchall()
    seen_ids = {r["id"] for r in rows}
    rows.extend(r for r in gated_rows if r["id"] not in seen_ids)
    _hand_ph = ",".join("?" for _ in handcampaign.SOURCES)
    rows.extend(conn.execute(
        f"SELECT id, json, score, status FROM campaigns WHERE status='joined' AND source IN ({_hand_ph})",
        tuple(handcampaign.SOURCES),
    ).fetchall())
    for r in rows:
        if skip and r["id"] in skip:
            continue
        try:
            old = Campaign.from_json(r["json"])
            hand = approval_policy.pasted_campaign(old)
            if hand:
                c = handcampaign.score(conn, cfg, old, now, priors=priors)
            else:
                old = market.fill_terms(conn, old, now)
                c = _score_read(conn, cfg, old, now, priors)
        except Exception as e:
            log_event(cfg, "scout", "warn", f"rescore failed {r['id']}: {e}")
            continue
        status = "gated" if c.score_factors.get("gated") else (r["status"] if r["status"] == "picked" else "open")
        if hand:
            status = r["status"]
        c.status = status
        c.fetched_at = old.fetched_at  # a rescore reads nothing: keep the time the page was read
        result = conn.execute("UPDATE campaigns SET json=?, score=?, status=? WHERE id=? AND json=? AND status=?",
                              (c.to_json(), c.score, status, r["id"], r["json"], r["status"]))
        if not result.rowcount:
            continue
        counts["rescored"] += 1
        counts["newly_gated"] += int(status == "gated" and r["status"] != "gated")
        counts["score_changed"] += int(abs(float(r["score"] or 0.0) - c.score) > 1e-9)
    return counts


def _refresh_joined_status(conn: sqlite3.Connection, cfg: Any, ctx: ScoutContext, adapters: Sequence[Adapter],
                           now: datetime) -> None:
    """Re-read the public status page of every joined, not ended Content Rewards campaign this run did not already
    read (the adapter does it itself), so a campaign gone from the listings is still seen pausing or reopening."""
    if not any(re.sub(r"[^a-z0-9]", "", str(getattr(a, "name", "") or "").lower()) == "contentrewards" for a in adapters):
        return
    if getattr(ctx.client, "tripped", None):
        return
    try:
        from .. import campaignstatus

        campaignstatus.refresh_joined(conn, cfg, now, skip=ctx.status_done, client=ctx.client)
    except Exception as e:  # noqa: BLE001  a status read never kills the scout run
        log_event(cfg, "scout", "warn", f"campaign status refresh failed: {type(e).__name__}")


def run(
    conn: sqlite3.Connection,
    cfg: Any,
    adapters: Sequence[Adapter] | None = None,
    client: PoliteClient | None = None,
    now: datetime | None = None,
    *,
    stamp_success: bool = False,
) -> list[Campaign]:
    """Fetch every adapter, score, upsert. Returns ranked campaigns: passing ones by score
    descending, then gated ones. Gated rows get status='gated' and the reasons live in
    `score_factors["gate_reasons"]`. Adapters that fail are logged and skipped.
    With stamp_success, a confirmed listing read also updates the loop's scout schedule."""
    priors = Priors.from_cfg(cfg)
    now = now or datetime.now(timezone.utc)
    own_client = client is None
    client = client or PoliteClient()
    from .. import approval_policy, profit
    from ..profit import market

    known = {r["id"] for r in conn.execute("SELECT id FROM campaigns")}
    ctx = ScoutContext(conn=conn, cfg=cfg, priors=priors, client=client, now=now,
                       scorer=lambda c: _score_read(conn, cfg, c, now, priors),
                       known_ids=known)
    scored: dict[str, Campaign] = {}
    seen_by_source: dict[str, set[str]] = {}
    complete_sources: set[str] = set()
    try:
        adapter_list = list(adapters if adapters is not None else default_adapters(cfg))
        for ad in adapter_list:
            if approval_policy.hand_campaign(getattr(ad, "name", "")):
                continue
            lane = f"scout:{str(getattr(ad, 'name', '') or 'unknown').lower()}"
            if _sh_lane_muted(conn, cfg, lane, now):
                continue  # self-heal: this adapter keeps failing the same way, skip it until it is fixed
            try:
                found = ad.fetch(ctx)
            except Exception as e:
                log_event(cfg, "scout", "error", f"adapter {ad.name} failed: {e}")
                _sh_capture(conn, cfg, lane, e)
                continue
            _sh_success(conn, lane)
            log_event(cfg, "scout", "info", f"adapter {ad.name}", campaigns=len(found))
            ad_src = re.sub(r"[^a-z0-9]", "", str(getattr(ad, "name", "") or "").lower())
            listed_ids = getattr(ad, "last_listed_ids", None)
            for c in found:
                if approval_policy.hand_campaign(c.source):
                    continue
                market.fill_terms(conn, c, now)
                scored[c.id] = _score_read(conn, cfg, c, now, priors)
                src = re.sub(r"[^a-z0-9]", "", str(c.source or ad_src or "").lower())
                if src and (src != ad_src or listed_ids is None):
                    seen_by_source.setdefault(src, set()).add(c.id)
            if ad_src and listed_ids:
                seen_by_source.setdefault(ad_src, set()).update(listed_ids)
            # An empty result needs explicit confirmation that the listing was read successfully.
            # A read the marketplace cut short proves nothing about the campaigns that are missing from it.
            if ad_src and not getattr(client, "tripped", None) and getattr(ad, "last_listing_complete", bool(found)):
                complete_sources.add(ad_src)
        _refresh_joined_status(conn, cfg, ctx, adapter_list, now)
        for c in scored.values():
            _upsert(conn, c)
        if profit.enabled(conn, cfg) and not getattr(client, "tripped", None):
            pages = market.collect(conn, now, client, int(profit.setting(cfg, "pages_per_pass")))
            log_event(cfg, "profit", "info", "campaign pages read", **pages)
            for c in scored.values():  # the pages just read may carry better terms than the listing did
                before = dict(c.cpm_by_platform), c.score_factors.get("inputs")
                market.fill_terms(conn, c, now)
                if (c.cpm_by_platform, c.score_factors.get("inputs")) != before:
                    scored[c.id] = _score_read(conn, cfg, c, now, priors)
                    _upsert(conn, scored[c.id])
    finally:
        if own_client:
            client.close()
    # Keep lifecycle state and records intact. Consumers close missing campaigns through campaign_over.
    if seen_by_source or complete_sources:
        for r in conn.execute("SELECT id, source FROM campaigns").fetchall():
            src = re.sub(r"[^a-z0-9]", "", str(r["source"] or "").lower())
            if approval_policy.hand_campaign(src):
                continue
            cid = r["id"]
            key = f"unseen:{cid}"
            if cid in seen_by_source.get(src, ()):
                conn.execute("DELETE FROM kv WHERE key=?", (key,))
            elif src in complete_sources:
                db.kv_set(conn, key, db.unseen_count(conn, cid) + 1, commit=False)
    # Every open or picked row not re-read above gets today's scoring and gates too (no network).
    counts = rescore_all(conn, cfg, now=now, priors=priors, skip=set(scored))
    log_event(cfg, "scout", "info", "rescored stored rows", **counts)
    conn.commit()
    profit.update(conn, cfg, now)
    ranked = sorted(scored.values(), key=lambda c: (bool(c.score_factors.get("gated")), -c.score,
                                                    -float(c.score_factors.get("score_ungated") or 0)))
    gated = sum(1 for c in ranked if c.score_factors.get("gated"))
    log_event(cfg, "scout", "info", "run done", total=len(ranked), gated=gated,
              requests=getattr(client, "request_count", None),
              top=[{"id": c.id, "score": c.score} for c in ranked[:10]])
    if stamp_success and (seen_by_source or complete_sources):
        from ..loop import mark_ran

        mark_ran(conn, "scout", True, cfg.scout_every_h, now)
    return ranked


def top(conn: sqlite3.Connection, n: int = 10) -> list[Campaign]:
    """Top-n non-gated campaigns from state.db by score."""
    rows = conn.execute("SELECT json, score FROM campaigns WHERE status IN ('open','picked','joined') ORDER BY score DESC LIMIT ?",
                        (n,)).fetchall()
    out = []
    for r in rows:
        c = Campaign.from_json(r["json"])
        c.score = r["score"]
        out.append(c)
    return out


def format_report(campaigns: Sequence[Campaign], n: int = 10) -> str:
    """Plain text ranking with every factor shown."""
    lines = []
    for i, c in enumerate(list(campaigns)[:n], 1):
        f = c.score_factors
        bp = f.get("best_platform")
        pp = (f.get("platforms") or {}).get(bp or "", {})
        spent = "?" if c.budget_spent is None else f"{c.budget_spent:,.0f}"
        total = "?" if c.budget_total is None else f"{c.budget_total:,.0f}"
        lines.append(
            f"{i:>2}. {c.score:7.2f}  {c.title[:58]}\n"
            f"      id={c.id} kind={c.kind} plats={','.join(c.platforms)} budget=${spent}/${total}"
            f" app={'Y' if c.requires_application else 'n'}\n"
            f"      best={bp} r=${pp.get('r')} V={pp.get('V')} C={pp.get('C')} fee={f.get('fee')}"
            f" min_views={pp.get('min_views_needed')} Pmin={pp.get('Pmin')} Pa={f.get('Pa')} Pb={f.get('Pb')}"
            f" Pc={f.get('Pc')} Pr={f.get('Pr')} E_clip=${f.get('e_clip')} min/clip={f.get('minutes_per_clip')}"
            f" rates={f.get('inputs', {}).get('rate_source')}")
    return "\n".join(lines)
