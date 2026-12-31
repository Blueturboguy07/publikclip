"""Posting modes and marketplace restrictions."""

import re
import sqlite3
from urllib.parse import urlsplit

from .types import canonical_marketplace

HAND_CAMPAIGN_HOSTS = {
    "promotefun": "promote.fun",
    "tryshoot": "tryshoot.com",
    "clipping": "clipping.net",
}

# Marketplaces with required owner involvement.
MANUAL_REASONS = {
    "vyro": "Vyro restricts automation. Post and hand in clips yourself.",
    "clipping": "Approve each clip before posting. Join and hand in on CLIPPING.",
    "promotefun": "Approve each clip before posting. Join and hand in on Promote.fun.",
    "tryshoot": "Approve each clip before posting. Join and hand in on Try Shoot.",
}
OWNER_CHOICE = {
    "vyro": "Vyro's terms restrict automated posting. Use Automatic only if you are allowed to.",
}
ASK = "ask_first"
AUTO = "automatic"


def source_key(source: str | None) -> str:
    canon = canonical_marketplace(source)
    return re.sub(r"[^a-z0-9]", "", canon)


def hand_campaign(source: str | None) -> bool:
    return source_key(source) in HAND_CAMPAIGN_HOSTS


def pasted_campaign(campaign) -> bool:
    if not hand_campaign(getattr(campaign, "source", "")):
        return False
    factors = getattr(campaign, "score_factors", None)
    inputs = factors.get("inputs") if isinstance(factors, dict) else None
    return isinstance(inputs, dict) and inputs.get("pasted_campaign") is True


def is_hand_market_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in HAND_CAMPAIGN_HOSTS.values())


def exclude_hand_market_request(request) -> None:
    if is_hand_market_url(str(request.url)):
        raise ValueError("Use a link outside CLIPPING, Try Shoot, and Promote.fun.")


def _stored(conn, key: str) -> str | None:
    from . import db

    try:
        return db.kv_get(conn, f"approval_mode:{key}")
    except sqlite3.Error:
        return ASK  # unreadable choice: a person decides


def terms_note(source: str | None) -> str:
    """The warning beside the posting mode of a restricted marketplace where the user decides, else ''."""
    return OWNER_CHOICE.get(source_key(source), "")


def manual_reason(conn, source: str | None) -> str:
    """Why this marketplace requires owner involvement, or '' if it allows automatic mode."""
    key = source_key(source)
    key = {"promote": "promotefun", "shoot": "tryshoot"}.get(key, key)
    if key in OWNER_CHOICE and _stored(conn, key) == AUTO:
        return ""
    return MANUAL_REASONS.get(key, "")


def submission_reason(conn, source: str | None) -> str:
    if hand_campaign(source):
        return "Hand in this post on the campaign page."
    return manual_reason(conn, source)


def mode(conn, source: str | None) -> str:
    if manual_reason(conn, source):
        return ASK
    return ASK if _stored(conn, source_key(source)) == ASK else AUTO


def clip_manual_reason(conn, campaign, rules_text: str = "", platform: str = "") -> str:
    """Why a person must post this clip manually instead of the bot auto-posting, else ''."""
    if campaign is None:
        return ""
    base = "" if pasted_campaign(campaign) else manual_reason(conn, getattr(campaign, "source", None))
    from . import requirements
    ny = requirements.needs_you_flag(campaign, rules_text, platform=platform)
    if base and ny:
        return f"{ny} ({base})"
    return ny or base
