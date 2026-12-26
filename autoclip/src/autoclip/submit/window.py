"""The 30 minute submit window, one guard for every marketplace submitter (SPEC section 5).

A post can only be given to a campaign within 30 minutes of going live. Past that (or with no posted_at to
measure from) the post is never submitted: an `expired` submissions row is written so nothing retries it, and no
browser is opened. Content Rewards, Vyro and Clipster all call `expire_if_stale` before they touch anything.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from autoclip.types import Submission

WINDOW_MINUTES = 30


def window_minutes(source: str | None) -> int | None:
    """Submit deadline in minutes from going live, or None when the source has no deadline."""
    norm = re.sub(r"[^a-z0-9]", "", str(source or "").lower())
    if norm == "clipster":
        return None
    return WINDOW_MINUTES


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


def expire_if_stale(conn: Any, post: Any, campaign_id: str, now: datetime | None = None,
                    source: str | None = None) -> Submission | None:
    """None while the post is inside the source's window (or the source has none). Otherwise write `expired`."""
    from autoclip import db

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
    existing = conn.execute("SELECT id FROM submissions WHERE post_id=?", (post_id,)).fetchone()
    if existing is not None:  # one submission per post, ever
        return Submission(str(existing["id"]), str(post_id), campaign_id, "expired", f"older than {wmin} min")
    sid = db.new_id()
    conn.execute(
        "INSERT INTO submissions(id,post_id,campaign_id,status,marketplace_ref,submitted_at) VALUES(?,?,?,?,?,?)",
        (sid, post_id, campaign_id, "expired", f"older than {wmin} min at submit time",
         now.isoformat(timespec="seconds")),
    )
    conn.commit()
    return Submission(sid, str(post_id), campaign_id, "expired", f"older than {wmin} min")
