"""Research: what to clip next and why (docs/RESEARCH.md).

`run(conn, cfg)` finds, per active campaign, source videos inside the campaign's allowed sources that are gaining views
faster than their channel's normal pace, and "proof" clips by small accounts that over-performed. Sources become
suggestions that may be fetched and clipped. References are look only: they are never downloaded or re-uploaded (HC-1).
Public, logged-out data only (HC-5). Research never writes campaigns, clips, posts, submissions, metrics or
account_events (HC-3).
"""

from __future__ import annotations

import json
import sqlite3
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .. import db
from ..config import iso, log_event
from ..types import LIVE_CAMPAIGN_STATUSES
from . import discover as D
from . import moments as mo
from . import rank, store
from .allowed import AllowedSources, resolve_allowed  # noqa: F401
from .client import ResearchClient
from .extract import Extractor, ExtractorError, default_extractor, redact  # noqa: F401
from .params import DEFAULTS  # noqa: F401
from .params import params as _params
from .rank import canonical_url, fmt_ts, suggestion_id  # noqa: F401
from .models import (BadState, CampaignNotEligible, Moment, QueueResult, ReferenceNotQueueable, ReferenceReupload,
                    ResearchResult, ScoreParts, Suggestion, UnknownSuggestion, VideoMeta, iso_z, parse_ts)

STAGE = "research"
HEARTBEAT_FRESH_MIN = 10

__all__ = ["run", "list_suggestions", "get_suggestion", "queue", "set_status", "dismiss", "restore", "mark_used",
           "preferred_urls", "source_priority", "moment_hints", "reference_hooks", "assert_not_reference", "digest_lines",
           "attribution", "ResearchResult", "Suggestion", "Moment", "VideoMeta", "ScoreParts", "QueueResult",
           "ReferenceReupload", "BadState", "ReferenceNotQueueable", "CampaignNotEligible", "UnknownSuggestion"]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---- eligibility --------------------------------------------------------------------------------------------------

def campaign_problem(c: Any, now: datetime) -> str | None:
    """None when research may work on the campaign, else the skipped key: campaign_gated or not_eligible."""
    if c is None:
        return "not_eligible"
    if c.status == "gated" or (c.score_factors or {}).get("gated"):
        return "campaign_gated"
    if c.status not in LIVE_CAMPAIGN_STATUSES or c.kind == "ugc":
        return "not_eligible"
    end = parse_ts(c.ends_at)
    if end is not None and end < now:
        return "not_eligible"
    return None


def _eligible(conn: sqlite3.Connection, cfg: Any, now: datetime, campaign_ids: list[str] | None,
              skipped: dict[str, int]) -> list[Any]:
    from .. import loop  # lazy: loop imports this package lazily too

    ranked: list[tuple[int, Any]] = []
    if campaign_ids:
        for i, cid in enumerate(dict.fromkeys(campaign_ids)):
            ranked.append((i, db.get_campaign(conn, cid)))
        items = ranked
    else:
        order, _note = loop.report_order(conn, cfg, now)
        items = [(i, c) for i, (_lane, _rank, c) in enumerate(order)]
    out: list[tuple[int, Any]] = []
    for i, c in items:
        problem = campaign_problem(c, now)
        if problem:
            skipped[problem] = skipped.get(problem, 0) + 1
            continue
        out.append((i, c))

    def key(t: tuple[int, Any]):
        last = db.kv_time(conn, f"research:last_checked:{t[1].id}")
        return (0, "") if last is None else (1, iso_z(_aware(last)) or ""), t[0]

    out.sort(key=key)
    return [c for _i, c in out]


# ---- the run ------------------------------------------------------------------------------------------------------

def run(conn: sqlite3.Connection, cfg: Any, *, campaign_ids: list[str] | None = None, limit: int | None = None,
        now: datetime | None = None, extractor: Extractor | None = None, offline: bool = False, refresh: bool = False,
        api_client: Any = None, sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None) -> ResearchResult:
    """One idempotent research pass. Never raises for network or data problems; a held lock gives status busy."""
    from ..post.browser import LockBusy, file_lock

    p = _params(cfg)
    now = _aware(now) if now else _utcnow()
    result = ResearchResult(run_id=db.new_id(), status="ok", started_at=now)
    if not p["enabled"]:
        result.status = "disabled"
        result.finished_at = now
        return result
    try:
        with file_lock(Path(cfg.home) / "locks" / "research.lock", wait_seconds=0):
            return _run_locked(conn, cfg, p, result, campaign_ids, limit, now, extractor, offline, refresh, api_client,
                               sleep, clock)
    except LockBusy:
        result.status = "busy"
        result.finished_at = now
        return result


def _run_locked(conn, cfg, p, result: ResearchResult, campaign_ids, limit, now, extractor, offline, refresh, api_client,
                sleep, clock) -> ResearchResult:
    run_id = result.run_id
    stats: dict[str, Any] = {"dropped": {}, "dropped_ref": {}, "errors": 0}
    skipped = result.skipped
    store.start_run(conn, run_id, now)
    client = ResearchClient(conn, cfg, extractor or default_extractor(), now=now, params=p, offline=offline, refresh=refresh,
                            sleep=sleep, clock=clock, api_client=api_client)
    touched: list[Suggestion] = []
    try:
        store.housekeeping(conn, now)
        _mark_clipped_used(conn, now)
        result.expired += _expire_dead_campaigns(conn, now)
        campaigns = _eligible(conn, cfg, now, campaign_ids, skipped)
        result.campaigns_considered = len(campaigns)
        if limit is not None and limit >= 0:
            campaigns = campaigns[: int(limit)]
        checked = 0
        for camp in campaigns:
            if client.requests >= int(p["max_requests_per_run"]):
                skipped["request_budget"] = skipped.get("request_budget", 0) + 1
                continue
            client.begin_campaign()
            try:
                done, rows, created = _research_campaign(conn, cfg, client, p, now, camp, stats, skipped, run_id)
            except Exception as e:  # noqa: BLE001  (one bad campaign never stops the others)
                stats["errors"] += 1
                log_event(cfg, STAGE, "error", f"campaign {camp.id} failed: {redact(repr(e))}",
                          tb=redact(traceback.format_exc(limit=5)))
                continue
            touched.extend(rows)
            result.new += created
            result.updated += len(rows) - created
            if done:
                checked += 1
                db.kv_set(conn, f"research:last_checked:{camp.id}", iso(now))
        stats["campaigns_checked"] = checked
        cutoff = store.now_iso(now - timedelta(hours=float(p["expire_after_h"])))
        cur = conn.execute("UPDATE research_suggestions SET status='expired', updated_at=? WHERE status='new' AND updated_at < ?",
                           (store.now_iso(now), cutoff))
        result.expired += cur.rowcount or 0
        conn.commit()
        client.finish()
        result.requests = client.requests
        result.cache_hits = client.cache_hits
        result.rate_limited_hosts = list(client.rate_limited_hosts)
        if result.rate_limited_hosts:
            result.status = "rate_limited"
        elif skipped.get("request_budget") or stats["errors"]:
            result.status = "partial"
        stats.update({"campaigns_considered": result.campaigns_considered, "skipped": dict(skipped),
                      "requests": client.requests, "cache_hits": client.cache_hits,
                      "rate_limited_hosts": list(client.rate_limited_hosts), "api_calls": client.api_calls,
                      "new": result.new, "updated": result.updated, "expired": result.expired, "offline": bool(offline)})
    except Exception as e:  # noqa: BLE001
        result.status = "error"
        stats["error"] = redact(repr(e))[:300]
        log_event(cfg, STAGE, "error", "research run failed", error=redact(repr(e)), tb=redact(traceback.format_exc(limit=6)))
    result.finished_at = now
    result.stats = stats
    seen: set[str] = set()
    result.suggestions = [s for s in touched if not (s.id in seen or seen.add(s.id))]
    store.finish_run(conn, run_id, result.finished_at, result.status, stats)
    db.kv_set(conn, "last:research", iso(now))
    log_event(cfg, STAGE, "info", "research run done", status=result.status, new=result.new, updated=result.updated,
              expired=result.expired, requests=result.requests, cache_hits=result.cache_hits)
    return result


def _research_campaign(conn, cfg, client: ResearchClient, p, now, camp, stats, skipped, run_id) -> tuple[bool, list[Suggestion], int]:
    allowed = resolve_allowed(camp, cfg)
    if not allowed.entries:
        skipped["no_allowed_sources"] = skipped.get("no_allowed_sources", 0) + 1
        return False, [], 0
    for _e in allowed.opaque:
        skipped["opaque_source"] = skipped.get("opaque_source", 0) + 1
    if not allowed.usable:
        return False, [], 0
    ctx = D.Ctx(conn, cfg, client, p, now, camp, allowed, stats)
    unavailable0 = stats.get("entry_unavailable", 0)
    scan = D.discover_sources(ctx)
    top = D.top_sources(scan.candidates, int(p["per_campaign_sources"]))
    refs: list[D.RefCandidate] = []
    if ctx.stopped not in ("request_budget", "rate_limited") or ctx.data_ok:
        try:
            refs = D.discover_references(ctx, scan, top)
        except D.CampaignStop:
            pass
    if refs and scan.candidates:
        D.apply_viral_shorts_bonus(scan.candidates, refs, p)
        top = D.top_sources(scan.candidates, int(p["per_campaign_sources"]))
    if stats.get("entry_unavailable", 0) > unavailable0:
        skipped["entry_unavailable"] = skipped.get("entry_unavailable", 0) + stats["entry_unavailable"] - unavailable0
    rows: list[Suggestion] = []
    created_n = 0
    requires_join = not allowed.authoritative
    for c in top:
        moms = list(c.moments)
        for r in refs:
            if r.moment is not None and r.related == c.meta.url:
                moms.append(r.moment)
        c.moments = mo.merge_moments(moms)
        stale_h = c.stale_h if c.stale_h is not None else ctx.stale_h.get(c.meta.id)
        s = Suggestion(
            id=suggestion_id(camp.id, "source", c.meta.url), campaign_id=camp.id, kind="source", source_url=c.meta.url,
            platform=c.meta.platform, title=c.meta.title, channel_name=c.meta.channel, channel_id=c.meta.channel_id,
            thumbnail=c.meta.thumbnail, score=c.parts.score, reason=D.source_reason(c, stale_h), moments=c.moments,
            metrics=D.candidate_metrics(c, requires_join, now), related_source_url=None, stale=int(stale_h is not None))
        stored, created = store.upsert(conn, s, now, run_id)
        if stored.status in ("new", "queued") and _clipped(conn, camp.id, stored.source_url):
            store.force_status(conn, stored.id, "used", now)
            stored = store.require(conn, stored.id)
        rows.append(stored)
        created_n += int(created)
    for r in refs:
        m = r.meta
        s = Suggestion(
            id=suggestion_id(camp.id, "reference", m.url), campaign_id=camp.id, kind="reference", source_url=m.url,
            platform=m.platform, title=m.title, channel_name=m.channel, channel_id=m.channel_id, thumbnail=m.thumbnail,
            score=r.parts.score, reason=D.reference_reason(m.followers or 0, m.view_count or 0, r.creator, r.parts.perf or 0.0, r.stale_h),
            moments=[r.moment] if r.moment else [], metrics=D.reference_metrics(r, now), related_source_url=r.related,
            stale=int(r.stale_h is not None))
        stored, created = store.upsert(conn, s, now, run_id)
        rows.append(stored)
        created_n += int(created)
    if not rows and ctx.data_ok:
        skipped["no_candidates"] = skipped.get("no_candidates", 0) + 1
    if ctx.stopped in ("request_budget", "rate_limited"):
        key = ctx.stopped
        skipped[key] = skipped.get(key, 0) + 1
        return False, rows, created_n
    return ctx.data_ok, rows, created_n


def _clipped(conn: sqlite3.Connection, campaign_id: str, url: str) -> bool:
    for r in conn.execute("SELECT sha256 FROM source_origin WHERE campaign_id=? AND video_url=?", (campaign_id, url)):
        if db.kv_get(conn, f"clipped:{r['sha256']}") is not None:
            return True
    return False


def _mark_clipped_used(conn: sqlite3.Connection, now: datetime) -> None:
    for r in conn.execute("SELECT sha256, campaign_id, video_url, suggestion_id FROM source_origin").fetchall():
        if db.kv_get(conn, f"clipped:{r['sha256']}") is None:
            continue
        sid = r["suggestion_id"] or suggestion_id(r["campaign_id"], "source", r["video_url"])
        s = store.get(conn, sid)
        if s is not None and s.kind == "source" and s.status in ("new", "queued"):
            store.force_status(conn, sid, "used", now)


def _expire_dead_campaigns(conn: sqlite3.Connection, now: datetime) -> int:
    n = 0
    rows = conn.execute("SELECT id, campaign_id FROM research_suggestions WHERE status IN ('new','queued')").fetchall()
    live: dict[str, bool] = {}
    for r in rows:
        cid = r["campaign_id"]
        if cid not in live:
            live[cid] = campaign_problem(db.get_campaign(conn, cid), now) is None
        if not live[cid]:
            store.force_status(conn, r["id"], "expired", now)
            n += 1
    return n


# ---- reading and changing suggestions ---------------------------------------------------------------------------

def list_suggestions(conn: sqlite3.Connection, *, campaign_id: str | None = None, kind: str | None = None,
                     statuses: tuple[str, ...] = ("new", "queued"), limit: int = 20) -> list[Suggestion]:
    rows = store.query(conn, campaign_id=campaign_id, kind=kind, statuses=tuple(statuses) if statuses else None)
    rows.sort(key=lambda s: (0 if s.status == "queued" else 1, 0 if s.kind == "source" else 1, -s.score, s.id))
    return rows[: max(int(limit), 0)] if limit else rows


def get_suggestion(conn: sqlite3.Connection, suggestion_id: str) -> Suggestion | None:
    return store.get(conn, suggestion_id)


def set_status(conn: sqlite3.Connection, suggestion_id: str, new_status: str) -> Suggestion:
    """Status change allowed by docs/RESEARCH.md 8.4 (BadState otherwise)."""
    s = store.require(conn, suggestion_id)
    if s.kind == "reference" and new_status == "queued":
        raise ReferenceNotQueueable(suggestion_id)
    return store.set_status_row(conn, suggestion_id, new_status, store.TRANSITIONS)


def dismiss(conn: sqlite3.Connection, suggestion_id: str) -> Suggestion:
    return set_status(conn, suggestion_id, "dismissed")


def restore(conn: sqlite3.Connection, suggestion_id: str) -> Suggestion:
    return set_status(conn, suggestion_id, "new")


def mark_used(conn: sqlite3.Connection, suggestion_id: str) -> Suggestion:
    return set_status(conn, suggestion_id, "used")


def _mark_source_used(conn: sqlite3.Connection, s: Suggestion) -> None:
    if s.kind == "source" and s.status in ("new", "queued"):
        store.force_status(conn, s.id, "used")


def record_origin(conn: sqlite3.Connection, sha256: str, campaign_id: str, video_url: str,
                  suggestion: str | None = None) -> None:
    """Remember which video a downloaded source file came from (fetch calls this for every file it records)."""
    from ..config import iso as _iso

    conn.execute("INSERT OR IGNORE INTO source_origin(sha256,campaign_id,video_url,suggestion_id,created_at) VALUES(?,?,?,?,?)",
                 (sha256, campaign_id, video_url, suggestion, _iso()))
    conn.commit()


def origin_url(conn: sqlite3.Connection, sha256: str) -> str | None:
    r = conn.execute("SELECT video_url FROM source_origin WHERE sha256=?", (sha256,)).fetchone()
    return r["video_url"] if r else None


def on_clipped(conn: sqlite3.Connection, sha256: str) -> None:
    """A downloaded source has been clipped: its suggestion becomes used."""
    r = conn.execute("SELECT campaign_id, video_url, suggestion_id FROM source_origin WHERE sha256=?", (sha256,)).fetchone()
    if r is None:
        return
    sid = r["suggestion_id"] or suggestion_id(r["campaign_id"], "source", r["video_url"])
    s = store.get(conn, sid)
    if s is not None:
        _mark_source_used(conn, s)


# ---- guards and selection helpers ---------------------------------------------------------------------------------

def assert_not_reference(conn: sqlite3.Connection, url: str) -> None:
    """HC-1: raise ReferenceReupload when `url` is a reference (proof clip) suggestion in any campaign."""
    c = canonical_url(url)
    row = conn.execute("SELECT id FROM research_suggestions WHERE kind='reference' AND source_url=? LIMIT 1", (c,)).fetchone()
    if row is None and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='recipe_refs'").fetchone():
        row = conn.execute("SELECT id FROM recipe_refs WHERE url=? LIMIT 1", (c,)).fetchone()  # VR8
    if row is not None:
        raise ReferenceReupload(f"{url} is a reference clip, look only")


def _campaign_footage_has(conn: sqlite3.Connection, campaign_id: str, url: str) -> bool:
    camp = db.get_campaign(conn, campaign_id)
    if camp is None:
        return False
    c = canonical_url(url)
    return any(canonical_url(u) == c or u.rstrip("/") == url.rstrip("/") for u in camp.source_footage_urls or [])


def _source_rows(conn: sqlite3.Connection, campaign_id: str, statuses=("queued", "new")) -> list[Suggestion]:
    return store.query(conn, campaign_id=campaign_id, kind="source", statuses=statuses)


def _usable_for_fetch(conn: sqlite3.Connection, s: Suggestion) -> bool:
    """A row built from brief URLs (requires_join) is never fetched. Once the campaign lists the same link in its
    footage URLs, a later research run rebuilds the row from that authoritative origin and it becomes fetchable."""
    return not s.metrics.get("requires_join")


def preferred_urls(conn: sqlite3.Connection, campaign_id: str, limit: int = 3) -> list[str]:
    """Source video URLs to fetch first: queued rows, then new, best score first; never a brief-derived row the
    campaign has not confirmed through its footage links (requires_join)."""
    rows = [s for s in _source_rows(conn, campaign_id) if _usable_for_fetch(conn, s)]
    rows.sort(key=lambda s: (0 if s.status == "queued" else 1, -s.score, s.id))
    return [s.source_url for s in rows[: max(int(limit), 0)]]


def preferred_rows(conn: sqlite3.Connection, campaign_id: str, limit: int = 3) -> list[Suggestion]:
    rows = [s for s in _source_rows(conn, campaign_id) if _usable_for_fetch(conn, s)]
    rows.sort(key=lambda s: (0 if s.status == "queued" else 1, -s.score, s.id))
    return rows[: max(int(limit), 0)]


def source_priority(conn: sqlite3.Connection, campaign_id: str, origin_url: str) -> float:
    """queued +1000, then the suggestion score; no row, 0."""
    if not origin_url:
        return 0.0
    row = conn.execute(
        "SELECT status, score FROM research_suggestions WHERE campaign_id=? AND kind='source' AND source_url=? "
        "AND status IN ('new','queued')", (campaign_id, canonical_url(origin_url))).fetchone()
    if row is None:
        return 0.0
    return float(row["score"]) + (1000.0 if row["status"] == "queued" else 0.0)


def moment_hints(conn: sqlite3.Connection, campaign_id: str, source_url: str | None) -> list[dict]:
    """[{"start_s","end_s","weight"}]: the source's own moments plus those of reference rows tied to it."""
    if not source_url:
        return []
    url = canonical_url(source_url)
    moms: list[Moment] = []
    for r in conn.execute("SELECT kind, moments_json, related_source_url, source_url FROM research_suggestions "
                          "WHERE campaign_id=? AND status IN ('new','queued','used') AND "
                          "((kind='source' AND source_url=?) OR (kind='reference' AND related_source_url=?))",
                          (campaign_id, url, url)).fetchall():
        try:
            moms.extend(Moment.from_dict(m) for m in json.loads(r["moments_json"] or "[]"))
        except (ValueError, TypeError):
            continue
    return [{"start_s": m.start_s, "end_s": m.end_s, "weight": m.weight} for m in mo.merge_moments(moms)]


def reference_hooks(conn: sqlite3.Connection, campaign_id: str, limit: int = 3, *,
                    outliers_first: bool = True) -> list[str]:
    """Titles of the campaign's reference clips (best first), each cut to 80 characters."""
    rows = store.query(conn, campaign_id=campaign_id, kind="reference", statuses=("new", "queued", "used"))
    try:
        from .. import postquality

        if outliers_first:  # else as ranked (PQ8)
            top = postquality.outliers(rows)  # most views first
            rows = top + [r for r in rows if r not in top]
    except Exception:  # noqa: BLE001
        pass
    return [r.title[:80] for r in rows[: max(int(limit), 0)] if r.title]


def attribution(conn: sqlite3.Connection, clip_id: str) -> dict | None:
    """For a clip made from a researched source: its suggestion, ratio, rising flag, moment origins and hint use."""
    clip = conn.execute("SELECT source_sha256 FROM clips WHERE id=?", (clip_id,)).fetchone()
    if clip is None:
        return None
    o = conn.execute("SELECT campaign_id, video_url, suggestion_id FROM source_origin WHERE sha256=?", (clip["source_sha256"],)).fetchone()
    if o is None:
        return None
    s = store.get(conn, o["suggestion_id"] or suggestion_id(o["campaign_id"], "source", o["video_url"]))
    if s is None:
        return None
    parts = (s.metrics or {}).get("score_parts") or {}
    return {"suggestion_id": s.id, "kind": s.kind, "score": s.score, "ratio": (s.metrics or {}).get("ratio"),
            "rising": float(parts.get("rising_w") or 1.0) > 1.0,
            "moment_origins": sorted({m.origin for m in s.moments}), "used_hints": bool(s.moments)}


# ---- queue --------------------------------------------------------------------------------------------------------

def hints_path(cfg: Any, suggestion_id_: str) -> Path:
    return Path(cfg.home) / "research" / "hints" / f"{suggestion_id_}.json"


def queue(conn: sqlite3.Connection, cfg: Any, suggestion_id: str, *, mode: str = "auto",
          now: datetime | None = None) -> QueueResult:
    """Mark a source suggestion queued and write its hints file. A reference queues its related source row."""
    now = _aware(now) if now else _utcnow()
    s = store.require(conn, suggestion_id)
    target = s
    if s.kind == "reference":
        if not s.related_source_url:
            raise ReferenceNotQueueable(suggestion_id)
        row = conn.execute("SELECT id FROM research_suggestions WHERE campaign_id=? AND kind='source' AND source_url=?",
                           (s.campaign_id, canonical_url(s.related_source_url))).fetchone()
        if row is None:
            raise ReferenceNotQueueable(suggestion_id)
        target = store.require(conn, row["id"])
    camp = db.get_campaign(conn, target.campaign_id)
    if campaign_problem(camp, now) is not None:
        raise CampaignNotEligible(target.campaign_id)
    already = target.status == "queued"
    if not already:
        if target.status != "new":
            raise BadState(f"{target.status} -> queued is not allowed")
        store.set_status_row(conn, target.id, "queued", store.TRANSITIONS, now)
    if mode == "auto":
        from .. import loop

        hb = db.kv_time(conn, "heartbeat")
        fresh = hb is not None and now - _aware(hb) < timedelta(minutes=HEARTBEAT_FRESH_MIN)
        in_order = False
        if fresh:
            order, _n = loop.report_order(conn, cfg, now)
            in_order = any(c.id == target.campaign_id for _l, _r, c in order)
        mode = "loop" if fresh and in_order else "app"
    elif mode not in ("loop", "app"):
        raise ValueError(f"bad mode {mode}")
    hints = moment_hints(conn, target.campaign_id, target.source_url)
    hooks = reference_hooks(conn, target.campaign_id, 3)
    path = hints_path(cfg, target.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"source_url": target.source_url, "campaign_id": target.campaign_id,
                                "moment_hints": hints, "reference_hooks": hooks}, indent=1), encoding="utf-8")
    return QueueResult(target.id, already, mode, target.campaign_id, target.source_url, str(path), hints, hooks,
                       requested_id=s.id)


def digest_lines(conn: sqlite3.Connection, cfg: Any, now: datetime, limit: int = 5) -> list[str]:
    from .digest_text import digest_lines as _dl

    return _dl(conn, cfg, now, limit)
