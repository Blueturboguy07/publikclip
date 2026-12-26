"""The least that pays (RS10, RS11 in docs/INVARIANTS.md): how many views a post needs before its campaign pays anything,
and whether an account can expect that many."""

from __future__ import annotations

import math
import sqlite3
from fractions import Fraction
from typing import Any


def _amount(v: Any) -> Fraction | None:
    """A number at or above 0 as an exact fraction of its written form, else None."""
    if v is None or isinstance(v, bool):
        return None
    try:
        out = Fraction(str(v))
    except (ValueError, ZeroDivisionError):
        return None
    return out if out >= 0 else None


def _for(table: Any, platform: str) -> Any:
    if not isinstance(table, dict):
        return None
    return next((v for k, v in table.items() if str(k).strip().lower() == platform), None)


ZERO_RATE = "pays $0.00 per 1,000 views on Instagram for this account"  # IR4


def country_rate(campaign: Any, platform: str) -> Fraction | None:
    """IR1: what one of our accounts really gets per 1,000 views on a campaign with Instagram country rates: the lowest
    rate, because the site pays it under 100 followers and without country data, and no account's countries are known.
    None for every other campaign and platform."""
    if (platform or "").strip().lower() != "instagram":
        return None
    inputs = (getattr(campaign, "score_factors", None) or {}).get("inputs")
    if not isinstance(inputs, dict) or str(inputs.get("payout_type") or "cpm").lower() != "cpm":
        return None
    kept = inputs.get("instagram_rates") if "instagram_rates" in inputs else _for(inputs.get("geo_tiers"), "instagram")
    if not isinstance(kept, dict):
        return None
    countries = [kept.get("rest"), *(t.get("rate_usd") for t in kept.get("tiers") or [] if isinstance(t, dict))]
    rates = [x for x in map(_amount, countries) if x is not None]
    base = _amount(kept.get("base"))
    return min([*rates, *([base] if base is not None else [])]) if rates else None


def pays_zero(campaign: Any, account: Any) -> bool:
    """IR4: the campaign pays this Instagram account nothing and the owner has not allowed that."""
    return country_rate(campaign, account.platform) == 0 and not getattr(account, "zero_rate_ok", False)


def need(campaign: Any, platform: str) -> int | None:
    """RS10: max(smallest view count, smallest payout at this rate) on this platform. None when the site states neither
    in a usable form. A view count of 0 is what the readers store when the site says nothing, so it states nothing."""
    p = (platform or "").strip().lower()
    inputs = (getattr(campaign, "score_factors", None) or {}).get("inputs")
    inputs = inputs if isinstance(inputs, dict) else {}
    counts = [_amount(x) for x in (getattr(campaign, "min_views", None), inputs.get("min_clip_views"))]
    views = max((math.ceil(x) for x in counts if x), default=None)
    rate = country_rate(campaign, p)  # IR2
    if rate is None:
        rate = _amount(_for(getattr(campaign, "cpm_by_platform", None), p))
    if rate is None:
        rate = _amount(_for(getattr(campaign, "platform_rates_usd", None), p))
    least = _amount(_for(inputs.get("min_payout_usd_by_platform"), p))
    paid = math.ceil(1000 * least / rate) if rate and least is not None else None
    known = [x for x in (views, paid) if x is not None]
    return max(known) if known else None


def needs(campaign: Any) -> dict[str, int | None]:
    """`need` for every platform of the campaign."""
    return {str(p).lower(): need(campaign, p) for p in getattr(campaign, "platforms", None) or []}


def in_reach(conn: sqlite3.Connection, campaign: Any, account: Any) -> bool:
    """RS11: the account can expect the views this campaign needs, or nobody knows how many that is."""
    from . import track

    if country_rate(campaign, account.platform) == 0:
        return False  # IR2: no number of views earns anything
    n = need(campaign, account.platform)
    return n is None or n <= track.expected_views(conn, (account.platform or "").strip().lower(), account.id)
