"""Rules a Content Rewards campaign shows only to members ("Creator requirements: 1 requirement, visible once you
join"). The loop reads the campaign page as a member (submit.contentrewards.join_campaign or read_member_page) and
`store` keeps the text in kv `memberrules:<campaign id>` as JSON {"text", "at"}. The requirements check reads it
together with the brief (loop.campaign_block). Nothing here touches the network."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from . import db

SOURCE = "contentrewards"
MAX_TEXT = 8000


def _key(campaign_id: str) -> str:
    return f"memberrules:{campaign_id}"


def store(conn: sqlite3.Connection, campaign_id: str, text: str, now: datetime) -> None:
    """Keep the member page text for the campaign (cut to MAX_TEXT characters) with the time it was read."""
    at = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    db.kv_set(conn, _key(campaign_id), json.dumps({"text": (text or "")[:MAX_TEXT], "at": at}, sort_keys=True))
    from . import campaignstatus

    campaignstatus.sync_min_engagement(conn, campaign_id)


def stored(conn: sqlite3.Connection, campaign_id: str) -> dict | None:
    """{"text", "at"} as stored, or None when nothing (or something unreadable) is stored."""
    try:
        d = json.loads(db.kv_get(conn, _key(campaign_id)) or "null")
    except ValueError:
        return None
    return d if isinstance(d, dict) and "text" in d else None


def text(conn: sqlite3.Connection, campaign: Any) -> str:
    """The stored member text of the campaign, "" when nothing is stored."""
    d = stored(conn, campaign.id)
    return str(d.get("text") or "") if d else ""


def needed(conn: sqlite3.Connection, campaign: Any) -> bool:
    """True for a joined Content Rewards campaign whose member page has not been read and stored yet."""
    src = "".join(ch for ch in (getattr(campaign, "source", "") or "").lower() if ch.isalnum())
    return src == SOURCE and getattr(campaign, "status", "") == "joined" and stored(conn, campaign.id) is None
