"""Read stored view observations and classify reach for one account at a time."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any

SAMPLE_SIZE = 5
MIN_READING_AGE = timedelta(hours=48)


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _newest(observed: Mapping[int, tuple[datetime, datetime, int]]) -> list[int]:
    pids = sorted(observed, key=lambda pid: (observed[pid][0], pid), reverse=True)[:SAMPLE_SIZE]
    return [observed[pid][2] for pid in pids]


def _level(m: float) -> int:
    return 0 if m < 10 else 1 if m < 100 else 2


def calculate(platform: str, posts: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Classify one account from its post observations in input order for tied readings."""
    by_id: dict[int, tuple[datetime, datetime, int]] = {}
    any_age: dict[int, tuple[datetime, datetime, int]] = {}
    for post in posts:
        if post.get("status") != "published" or post.get("offline"):
            continue
        pid, views = post.get("id"), post.get("views")
        if type(pid) is not int or type(views) is not int or views < 0:
            continue
        posted_at = _timestamp(post.get("posted_at"))
        views_at = _timestamp(post.get("views_at"))
        if posted_at is None or views_at is None:
            continue
        previous = any_age.get(pid)
        if previous is None or views_at >= previous[1]:
            any_age[pid] = (posted_at, views_at, views)
        if views_at - posted_at < MIN_READING_AGE:
            continue
        previous = by_id.get(pid)
        if previous is None or views_at >= previous[1]:
            by_id[pid] = (posted_at, views_at, views)

    sample = _newest(by_id)
    m = median(sample) if len(sample) == SAMPLE_SIZE else None
    if m is not None:
        # SB5: views only grow, so an early count is a floor. The newest five posts can lift a flag, never set one.
        recent = _newest(any_age)
        if _level(median(recent)) > _level(m):
            sample, m = recent, median(recent)
    suggestions = []
    if m is None:
        state = "unknown"
        reason = "Fewer than five published posts have eligible view readings taken at least 48 hours after posting."
    elif m < 10:
        state = "likely_shadowbanned"
        reason = f"A median of {m} views across five posts suggests the platform may be limiting this account's reach."
        suggestions = [
            {"code": "appeal", "text": "Ask the platform to review the account's reach by sending an appeal."},
            {"code": "change_niche", "text": "Try posting in a different niche and track how views change."},
        ]
        if platform.strip().lower() == "instagram":
            suggestions.append({
                "code": "follow_back",
                "text": "Follow and follow back relevant accounts slowly and by hand, because automated following can make it worse.",
            })
    elif m < 100:
        state = "low"
        reason = f"The median of {m} views across five posts falls in the low reach range."
        suggestions = [{"code": "change_niche", "text": "Try posting in a different niche and track how views change."}]
    else:
        state = "ok"
        reason = f"The median of {m} views across five posts meets the reach threshold."
    return {"state": state, "median": m, "sampled": len(sample), "views": sample,
            "reason": reason, "suggestions": suggestions}


def read_posts(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    """Group stored observations by account without using the status post list."""
    from .track import post_refresh_meta

    refresh = post_refresh_meta(conn)
    observations: dict[str, list[dict[str, Any]]] = {}
    try:
        rows = conn.execute(
            "SELECT p.account_id, p.id, p.status, p.posted_at, m.ts, m.views "
            "FROM posts p JOIN metrics m ON m.post_id = p.id "
            "WHERE p.status = 'published' AND typeof(m.views) = 'integer' AND m.views >= 0 "
            "ORDER BY m.rowid"
        )
        for aid, pid, status, posted_at, views_at, views in rows:
            if aid:
                observations.setdefault(aid, []).append({
                    "id": pid, "status": status, "posted_at": posted_at, "views_at": views_at,
                    "views": views, "offline": bool(refresh.get(pid, {}).get("offline")),
                })
    except sqlite3.Error:
        return {}
    return observations
