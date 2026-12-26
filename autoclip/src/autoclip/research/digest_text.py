"""The Research section of the daily digest (docs/RESEARCH.md 8.2)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from .. import db
from . import store
from .moments import fmt_ts as mo_fmt
from .params import params
from .models import Moment, parse_ts


def _age_text(hours: float) -> str:
    return f"{round(hours)} hours ago" if hours < 48 else f"{round(hours / 24)} days ago"


def work_positions(conn: sqlite3.Connection, cfg: Any, now: datetime) -> dict[str, int]:
    try:
        from .. import loop

        order, _note = loop.report_order(conn, cfg, now)
        return {c.id: i for i, (_l, _r, c) in enumerate(order)}
    except Exception:  # noqa: BLE001
        return {}


def ordered(conn: sqlite3.Connection, cfg: Any, now: datetime, rows: list) -> list:
    """8.3 order: queued first, then campaign work-order position (campaigns not in it last), source before reference,
    score descending, id."""
    pos = work_positions(conn, cfg, now)
    big = 10 ** 6
    return sorted(rows, key=lambda s: (0 if s.status == "queued" else 1, pos.get(s.campaign_id, big),
                                       0 if s.kind == "source" else 1, -s.score, s.id))


def cooldown_until(conn: sqlite3.Connection, now: datetime) -> list[tuple[str, datetime]]:
    out = []
    for r in conn.execute("SELECT key, value FROM kv WHERE key LIKE 'research:cooldown_until:%'").fetchall():
        until = parse_ts(r["value"])
        if until is not None and until > now:
            out.append((r["key"].split(":", 2)[2], until))
    return sorted(out)


def moments_text(moments: list[Moment], annotate: bool = False) -> str:
    """`mm:ss-mm:ss, ...`. annotate adds ` (replay peak)` to the first heatmap moment (the CLI list only, never the digest)."""
    parts = []
    first_heat = True
    for m in moments:
        t = f"{mo_fmt(m.start_s)}-{mo_fmt(m.end_s)}"
        if annotate and m.origin == "heatmap" and first_heat:
            t += " (replay peak)"
            first_heat = False
        parts.append(t)
    return ", ".join(parts)


def fit_line(head: str, moments: list[Moment], limit: int = 220) -> str:
    """`head` plus ` Moments: ...` cut to `limit` characters. Whole moments are dropped from the end rather than cut."""
    head = head[:limit]
    while moments:
        line = f"{head} Moments: {moments_text(moments)}"
        if len(line) <= limit:
            return line
        moments = moments[:-1]
    return head


def digest_lines(conn: sqlite3.Connection, cfg: Any, now: datetime, limit: int = 5) -> list[str]:
    if not params(cfg)["enabled"]:
        return []
    last = store.last_run(conn)
    if last is None:
        return []
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    fin = parse_ts(last["finished_at"]) or now
    age = _age_text(max((now - fin).total_seconds() / 3600.0, 0.0))
    n = int((last["stats"] or {}).get("campaigns_checked", 0))
    cool = cooldown_until(conn, now)
    rows = ordered(conn, cfg, now, store.query(conn, kind="source", statuses=("new", "queued")))
    lines: list[str] = []
    per: dict[str, int] = {}
    for s in rows:
        if per.get(s.campaign_id, 0) >= 2:
            continue
        per[s.campaign_id] = per.get(s.campaign_id, 0) + 1
        camp = db.get_campaign(conn, s.campaign_id)
        title = (camp.title if camp else s.campaign_id)[:30]
        line = f"  {len(lines) + 1}. [{title}] {s.title[:50]} by {s.channel_name} (score {s.score:.1f}): {s.reason}"
        lines.append(fit_line(line, s.moments))
        if len(lines) >= limit:
            break
    if cool:
        head = [f"Research: paused until {cool[0][1].astimezone():%H:%M} (YouTube asked us to slow down), showing saved results."]
    elif lines:
        head = [f"Research: what to make next (checked {age}, {n} campaigns):"]
    else:
        return [f"Research: nothing new (last run {age}, {n} campaigns checked)."]
    out = head + lines
    refs = ordered(conn, cfg, now, store.query(conn, kind="reference", statuses=("new",)))
    if refs and lines:
        best = max(refs, key=lambda r: (r.score, r.id))
        out.append(f"  References saved: {len(refs)} proof clips, best: \"{best.title[:40]}\" "
                   f"({int(best.metrics.get('followers') or 0):,} followers, {int(best.metrics.get('views') or 0):,} views). "
                   f"Look only, never re-uploaded.")
    return out
