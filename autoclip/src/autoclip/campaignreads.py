"""What a campaign read from a live marketplace needs checked beyond the score (docs/INVARIANTS.md CR2 to CR8)."""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from . import campaignlogo, clipsterbrief, db, joinpolicy, requirements

ELIGIBILITY_PREFIX = "clipster:eligibility:"
KNOWN_TYPES = ("", "CLIPPING", "UGC", "MUSIC", "LOGO")

def _source(campaign: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(getattr(campaign, "source", "") or "").lower())


def _factors(campaign: Any) -> dict[str, Any]:
    f = getattr(campaign, "score_factors", None)
    return f if isinstance(f, dict) else {}


def _inputs(campaign: Any) -> dict[str, Any]:
    i = _factors(campaign).get("inputs")
    return i if isinstance(i, dict) else {}


def cannot(campaign: Any) -> list[str]:
    """Reason codes for what this campaign asks that the bot cannot do (CR2)."""
    if _source(campaign) != "clipster":
        return []
    inputs = _inputs(campaign)
    kind = str(inputs.get("campaign_type") or "")
    out: list[str] = []
    if kind not in KNOWN_TYPES:
        out.append("unsupported:campaign_type")
    if str(inputs.get("content_type") or "") == "IMAGE":
        out.append("unsupported:image_post")
    # A clipping campaign that names a sound keeps its by-hand step (CB2, AQ4). On the other types the sound
    # or song is the whole job.
    if kind == "MUSIC" or (kind not in ("", "CLIPPING") and getattr(campaign, "must_use_provided_sound", False)):
        out.append("unsupported:library_sound")
    if kind == "UGC" and not requirements.post_unchanged(campaign):
        out.append("not_clipping:ugc")
    if kind == "LOGO" and clipsterbrief.visual(campaign) is None:
        out.append("unsupported:brand_overlay")
    return out


def eligibility_answer(payload: Any) -> bool | None:
    """The `eligible` answer of a Clipster account-eligibility body, or None when it gives none."""
    if not isinstance(payload, dict):
        return None
    data = payload["data"] if isinstance(payload.get("data"), dict) else payload
    for key in ("eligible", "is_eligible"):
        if isinstance(data.get(key), bool):
            return data[key]
    return None


def note_eligibility(conn: sqlite3.Connection, campaign_id: str, payload: Any, *, now_iso: str | None = None) -> bool:
    answer = eligibility_answer(payload)
    if answer is None or not campaign_id:
        return False
    from .db import iso

    db.kv_set(conn, ELIGIBILITY_PREFIX + campaign_id,
              json.dumps({"eligible": answer, "read_at": now_iso or iso()}))
    return True


def _stored_json(conn: sqlite3.Connection, key: str) -> Any:
    try:
        return json.loads(db.kv_get(conn, key) or "null")
    except ValueError:
        return None


def linked_platforms(conn: sqlite3.Connection) -> list[str] | None:
    """Platforms with a connected account on Clipster, or None while the account list is unknown (CR3)."""
    from .submit.clipster import LINKED_ACCOUNTS_KEY

    records = _stored_json(conn, LINKED_ACCOUNTS_KEY)
    if not isinstance(records, list) or not records:
        return None
    return sorted({str(r.get("platform") or "") for r in records
                   if isinstance(r, dict) and r.get("state") == "linked" and r.get("platform")})


def policy_refusal(conn: sqlite3.Connection, campaign: Any) -> str | None:
    """The refusal no other rule can override: never_join, a refused or unreadable logo, gambling (CR4)."""
    cid = str(getattr(campaign, "id", "") or "")
    never = db.kv_get(conn, joinpolicy.NEVER_PREFIX + cid)
    if never is not None:
        return f"not_allowed:{never}"
    refused = campaignlogo.campaign_refusal(conn, cid)
    if refused:
        return "not_allowed:" + refused.removeprefix("not allowed:").strip()
    held = campaignlogo.campaign_hold(conn, cid)
    if held:
        return held
    if joinpolicy.topic(campaign, conn=conn) == "gambling or betting":
        return "not_allowed:gambling or betting"
    return None


def stamp(conn: sqlite3.Connection, campaign: Any) -> None:
    """Put the stored facts the pure scorer needs on the campaign object (nothing is saved here)."""
    factors = dict(_factors(campaign))
    cid = str(getattr(campaign, "id", "") or "")
    answer = _stored_json(conn, ELIGIBILITY_PREFIX + cid)
    facts = {
        "account_eligible": answer.get("eligible") if isinstance(answer, dict) else None,
        "linked_platforms": linked_platforms(conn),
        "policy_refusal": policy_refusal(conn, campaign),
    }
    for key, value in facts.items():
        if value is None:
            factors.pop(key, None)
        else:
            factors[key] = value
    campaign.score_factors = factors
