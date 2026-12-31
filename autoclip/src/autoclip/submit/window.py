"""The submit window, one guard for every marketplace submitter (SPEC section 5, HW1).

A post can only be given to a campaign within the window of its source: 30 minutes on Content Rewards, 24 hours on
Vyro, no limit on Clipster. Past that (or with no posted_at to
measure from) the post is never submitted: an `expired` submissions row is written so nothing retries it, and no
browser is opened. Content Rewards, Vyro and Clipster all call `expire_if_stale` before they touch anything.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from autoclip.types import Submission, canonical_marketplace

WINDOW_MINUTES = 30  # Content Rewards' own rule; also used for a source we know nothing about
VYRO_WINDOW_MINUTES = 24 * 60  # Vyro states no limit and took clips 2 h and 8 h after they went live (2026-12-30)
INTAKE_RECHECK_MINUTES = 3
INTAKE_WAIT = "campaign_not_accepting"
_INTAKE_KEY = "submit:intake_hold:"


def window_minutes(source: str | None) -> int | None:
    """Submit deadline in minutes from going live, or None when the source has no deadline."""
    norm = canonical_marketplace(source)
    if norm in ("clipster", "clipping"):
        return None
    return VYRO_WINDOW_MINUTES if norm == "vyro" else WINDOW_MINUTES


def hand_in_deadline(post: Any, source: str | None) -> datetime | None:
    """UTC deadline by which `post` must be handed in on `source`, or None if no deadline applies (SITE-7)."""
    wmin = window_minutes(source)
    if wmin is None:
        return None
    posted = posted_at(post)
    if posted is None:
        return None
    return posted + timedelta(minutes=wmin)


def hand_in_seconds_left(post: Any, source: str | None, now: datetime | None = None) -> int | None:
    """Nonnegative whole seconds remaining until `hand_in_deadline`, or None when no deadline applies."""
    deadline = hand_in_deadline(post, source)
    if deadline is None:
        return None
    return max(0, int((deadline - (now or utcnow())).total_seconds()))


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def posted_at(post: Any) -> datetime | None:
    """posts.posted_at (a row or a mapping) as an aware datetime, or None when missing or unreadable."""
    try:
        v = post["posted_at"]
    except (KeyError, IndexError, TypeError):
        return None
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_stale(post: Any, now: datetime | None = None, source: str | None = None) -> bool:
    wmin = window_minutes(source)
    if wmin is None:
        return False
    posted = posted_at(post)
    return posted is None or (now or utcnow()) - posted > timedelta(minutes=wmin)


def note_intake_hold(conn: Any, post: Any, reason: str, now: datetime) -> None:
    from autoclip import db

    retry_at = now + timedelta(minutes=INTAKE_RECHECK_MINUTES)
    published = posted_at(post)
    if published is not None:
        last_look = published + timedelta(minutes=WINDOW_MINUTES - 1)
        if now < last_look:
            retry_at = min(retry_at, last_look)
    db.kv_set(conn, f"{_INTAKE_KEY}{post['id']}", json.dumps([retry_at.isoformat(), reason]))


def intake_hold(conn: Any, post_id: Any) -> tuple[datetime, str] | None:
    from autoclip import db

    try:
        when, reason = json.loads(db.kv_get(conn, f"{_INTAKE_KEY}{post_id}") or "null")
        retry_at = datetime.fromisoformat(when)
        if retry_at.tzinfo is not None and isinstance(reason, str) and reason:
            return retry_at, reason
    except (TypeError, ValueError):
        pass
    return None


def clear_intake_hold(conn: Any, post_id: Any) -> None:
    conn.execute("DELETE FROM kv WHERE key=?", (f"{_INTAKE_KEY}{post_id}",))
    conn.commit()


def expire_if_stale(conn: Any, post: Any, campaign_id: str, now: datetime | None = None,
                    source: str | None = None, *, cfg: Any = None) -> Submission | None:
    """None while the post is inside the source's window (or the source has none). Otherwise write `expired`."""
    from autoclip import campaignstatus, db

    if source is None and conn is not None:
        try:
            camp = db.get_campaign(conn, campaign_id)
            if camp is not None:
                source = camp.source
        except Exception:  # noqa: BLE001
            pass
    wmin = window_minutes(source)
    if wmin is None:
        return None
    now = now or utcnow()
    if not is_stale(post, now, source=source):
        return None
    post_id = post["id"]
    hold = intake_hold(conn, post_id)
    ref = f"older than {wmin} min at submit time"
    if hold is not None:
        ref = f"{campaignstatus.PAUSED_REF}{hold[1]} | Never submitted within {wmin} minutes."
    sid = db.new_id()
    inserted = conn.execute(
        "INSERT OR IGNORE INTO submissions(id,post_id,campaign_id,status,marketplace_ref,submitted_at) "
        "VALUES(?,?,?,?,?,?)", (sid, post_id, campaign_id, "expired", ref, now.isoformat(timespec="seconds")),
    ).rowcount
    conn.commit()
    if not inserted:
        row = conn.execute(
            "SELECT id, campaign_id, status, marketplace_ref FROM submissions WHERE post_id=?", (post_id,),
        ).fetchone()
        return Submission(str(row["id"]), str(post_id), row["campaign_id"], row["status"], row["marketplace_ref"])
    if hold is not None and cfg is not None:
        from autoclip.config import log_event

        log_event(cfg, "submit", "warn", f"Post {post_id} expired before it could be submitted",
                  post_id=post_id, campaign_id=campaign_id, detail=f"Campaign stopped accepting clips: {hold[1]}",
                  notify_owner=True)
    return Submission(sid, str(post_id), campaign_id, "expired", ref)
