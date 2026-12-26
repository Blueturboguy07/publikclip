"""SQLite access of the research module. Only the research_* tables, source_origin, marketplace_connections and the
kv keys of docs/RESEARCH.md section 5 are ever written here (HC-3)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .models import BadState, Moment, ReferenceNotQueueable, Suggestion, UnknownSuggestion, iso_z, parse_ts

STATUSES = ("new", "queued", "used", "dismissed", "expired")
# 8.4: (from, to) pairs that set_status may perform. The run itself also does new/queued -> expired and expired -> new.
TRANSITIONS = {
    ("new", "queued"), ("new", "dismissed"), ("queued", "used"), ("queued", "new"), ("queued", "dismissed"),
    ("dismissed", "new"),
}
RUN_TRANSITIONS = TRANSITIONS | {("new", "expired"), ("queued", "expired"), ("expired", "new")}


def now_iso(dt: datetime) -> str:
    return iso_z(dt) or ""


# ---- suggestions -----------------------------------------------------------------------------------------------

def row_to_suggestion(row: sqlite3.Row) -> Suggestion:
    try:
        moments = [Moment.from_dict(m) for m in json.loads(row["moments_json"] or "[]")]
    except (ValueError, TypeError):
        moments = []
    try:
        metrics = json.loads(row["metrics_json"] or "{}")
    except ValueError:
        metrics = {}
    return Suggestion(
        id=row["id"], campaign_id=row["campaign_id"], kind=row["kind"], source_url=row["source_url"],
        platform=row["platform"], title=row["title"], channel_name=row["channel_name"], channel_id=row["channel_id"],
        thumbnail=row["thumbnail"], score=float(row["score"]), reason=row["reason"], moments=moments, metrics=metrics,
        related_source_url=row["related_source_url"], status=row["status"], stale=int(row["stale"] or 0),
        run_id=row["run_id"], created_at=row["created_at"], updated_at=row["updated_at"])


def get(conn: sqlite3.Connection, suggestion_id: str) -> Suggestion | None:
    row = conn.execute("SELECT * FROM research_suggestions WHERE id=?", (suggestion_id,)).fetchone()
    return row_to_suggestion(row) if row else None


def require(conn: sqlite3.Connection, suggestion_id: str) -> Suggestion:
    s = get(conn, suggestion_id)
    if s is None:
        raise UnknownSuggestion(suggestion_id)
    return s


def upsert(conn: sqlite3.Connection, s: Suggestion, now: datetime, run_id: str | None) -> tuple[Suggestion, bool]:
    """Insert or refresh a row. Keeps id, created_at and status (queued, used and dismissed are never reset to new;
    an expired row found again becomes new). Returns (row as stored, created)."""
    ts = now_iso(now)
    cur = conn.execute("SELECT id, status, created_at FROM research_suggestions WHERE campaign_id=? AND kind=? AND source_url=?",
                       (s.campaign_id, s.kind, s.source_url)).fetchone()
    fields = (s.platform, s.title, s.channel_name, s.channel_id, s.thumbnail, float(s.score), s.reason,
              json.dumps([m.to_dict() for m in s.moments]), json.dumps(s.metrics, default=str, sort_keys=True),
              s.related_source_url, int(bool(s.stale)), run_id, ts)
    if cur is None:
        conn.execute(
            "INSERT INTO research_suggestions(id,campaign_id,kind,source_url,platform,title,channel_name,channel_id,"
            "thumbnail,score,reason,moments_json,metrics_json,related_source_url,status,stale,run_id,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (s.id, s.campaign_id, s.kind, s.source_url, s.platform, s.title, s.channel_name, s.channel_id, s.thumbnail,
             float(s.score), s.reason, fields[7], fields[8], s.related_source_url, s.status or "new",
             int(bool(s.stale)), run_id, ts, ts))
        created = True
    else:
        status = "new" if cur["status"] == "expired" else cur["status"]
        conn.execute(
            "UPDATE research_suggestions SET platform=?,title=?,channel_name=?,channel_id=?,thumbnail=?,score=?,reason=?,"
            "moments_json=?,metrics_json=?,related_source_url=?,stale=?,run_id=?,updated_at=?,status=? WHERE id=?",
            (*fields, status, cur["id"]))
        created = False
    conn.commit()
    return require(conn, s.id if cur is None else cur["id"]), created


def set_status_row(conn: sqlite3.Connection, suggestion_id: str, new_status: str, allowed: set[tuple[str, str]],
                   now: datetime | None = None) -> Suggestion:
    s = require(conn, suggestion_id)
    if (s.status, new_status) not in allowed:
        raise BadState(f"{s.status} -> {new_status} is not allowed")
    if s.kind == "reference" and new_status in ("queued", "used"):
        raise ReferenceNotQueueable(suggestion_id)
    ts = now_iso(now or datetime.now(timezone.utc))
    conn.execute("UPDATE research_suggestions SET status=?, updated_at=? WHERE id=?", (new_status, ts, suggestion_id))
    conn.commit()
    return require(conn, suggestion_id)


def force_status(conn: sqlite3.Connection, suggestion_id: str, new_status: str, now: datetime | None = None) -> None:
    ts = now_iso(now or datetime.now(timezone.utc))
    conn.execute("UPDATE research_suggestions SET status=?, updated_at=? WHERE id=?", (new_status, ts, suggestion_id))
    conn.commit()


def query(conn: sqlite3.Connection, *, campaign_id: str | None = None, kind: str | None = None,
          statuses: tuple[str, ...] | None = None) -> list[Suggestion]:
    sql = "SELECT * FROM research_suggestions WHERE 1=1"
    args: list[Any] = []
    if campaign_id:
        sql += " AND campaign_id=?"
        args.append(campaign_id)
    if kind and kind != "all":
        sql += " AND kind=?"
        args.append(kind)
    if statuses:
        sql += f" AND status IN ({','.join('?' * len(statuses))})"
        args.extend(statuses)
    sql += " ORDER BY score DESC, id ASC"
    return [row_to_suggestion(r) for r in conn.execute(sql, args).fetchall()]


# ---- cache ---------------------------------------------------------------------------------------------------------

def cache_key(kind: str, request: str) -> str:
    return hashlib.sha1(f"{kind}|{request}".encode("utf-8")).hexdigest()


def cache_read(conn: sqlite3.Connection, kind: str, request: str) -> tuple[Any, datetime, int] | None:
    row = conn.execute("SELECT * FROM research_cache WHERE key=?", (cache_key(kind, request),)).fetchone()
    if row is None:
        return None
    at = parse_ts(row["observed_at"])
    if at is None:
        return None
    try:
        payload = json.loads(row["payload_json"])
    except ValueError:
        return None
    return payload, at, int(row["ttl_s"])


def cache_write(conn: sqlite3.Connection, kind: str, request: str, observed_at: datetime, ttl_s: int, payload: Any) -> None:
    conn.execute(
        "INSERT INTO research_cache(key,kind,observed_at,ttl_s,payload_json) VALUES(?,?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET kind=excluded.kind, observed_at=excluded.observed_at, ttl_s=excluded.ttl_s, "
        "payload_json=excluded.payload_json",
        (cache_key(kind, request), kind, now_iso(observed_at), int(ttl_s), json.dumps(payload, default=str)))
    conn.commit()


# ---- snapshots, runs, housekeeping --------------------------------------------------------------------------------

def snapshots_for(conn: sqlite3.Connection, url: str) -> list[tuple[datetime, int]]:
    out = []
    for r in conn.execute("SELECT observed_at, views FROM research_snapshots WHERE url=? ORDER BY observed_at", (url,)):
        at = parse_ts(r["observed_at"])
        if at is not None:
            out.append((at, int(r["views"])))
    return out


def add_snapshot(conn: sqlite3.Connection, url: str, observed_at: datetime, views: int, dedupe_min: float = 30.0) -> bool:
    """Record (url, observed_at, views) unless one exists within dedupe_min minutes of observed_at."""
    for at, _v in snapshots_for(conn, url):
        if abs((observed_at - at).total_seconds()) < dedupe_min * 60.0:
            return False
    conn.execute("INSERT OR IGNORE INTO research_snapshots(url,observed_at,views) VALUES(?,?,?)",
                 (url, now_iso(observed_at), int(views)))
    conn.commit()
    return True


def start_run(conn: sqlite3.Connection, run_id: str, started: datetime) -> None:
    conn.execute("INSERT OR REPLACE INTO research_runs(id,started_at,status,stats_json) VALUES(?,?,?,?)",
                 (run_id, now_iso(started), "running", "{}"))
    conn.commit()


def finish_run(conn: sqlite3.Connection, run_id: str, finished: datetime, status: str, stats: dict[str, Any]) -> None:
    conn.execute("UPDATE research_runs SET finished_at=?, status=?, stats_json=? WHERE id=?",
                 (now_iso(finished), status, json.dumps(stats, default=str, sort_keys=True), run_id))
    conn.commit()


def last_run(conn: sqlite3.Connection) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM research_runs WHERE finished_at IS NOT NULL ORDER BY finished_at DESC, rowid DESC LIMIT 1").fetchone()
    if r is None:
        return None
    try:
        stats = json.loads(r["stats_json"] or "{}")
    except ValueError:
        stats = {}
    return {"id": r["id"], "status": r["status"], "started_at": r["started_at"], "finished_at": r["finished_at"], "stats": stats}


def housekeeping(conn: sqlite3.Connection, now: datetime) -> None:
    """Cache and snapshots older than 14 days, expired and dismissed rows older than 30 days, runs beyond the last 50."""
    cut14 = now_iso(now - timedelta(days=14))
    cut30 = now_iso(now - timedelta(days=30))
    conn.execute("DELETE FROM research_cache WHERE observed_at < ?", (cut14,))
    conn.execute("DELETE FROM research_snapshots WHERE observed_at < ?", (cut14,))
    conn.execute("DELETE FROM research_suggestions WHERE status IN ('expired','dismissed') AND updated_at < ?", (cut30,))
    conn.execute("DELETE FROM research_runs WHERE id NOT IN (SELECT id FROM research_runs ORDER BY started_at DESC, rowid DESC LIMIT 50)")
    conn.commit()
