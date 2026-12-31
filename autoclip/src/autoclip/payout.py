"""The least that pays (RS10, RS11 in docs/INVARIANTS.md): how many views a post needs before its campaign pays anything,
and whether an account can expect that many."""

from __future__ import annotations

import dataclasses
from datetime import datetime
from fractions import Fraction
import math
import sqlite3
from typing import Any

DEFAULT_FEE = 0.10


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
    if least is None:
        least = _amount(inputs.get("min_payout_usd"))
    if least is None:
        least = _amount(getattr(campaign, "min_payout_usd", None))
    paid = math.ceil(1000 * least / rate) if rate and least is not None else None
    known = [x for x in (views, paid) if x is not None]
    return max(known) if known else None


def campaign_with_terms(conn: sqlite3.Connection | None, campaign: Any, now: datetime | None = None) -> Any:
    """Overlay read page terms on a copy of a stored campaign."""
    if conn is None or campaign is None:
        return campaign
    from . import campaignstatus
    from .profit import market

    camp = market.fill_terms(conn, dataclasses.replace(campaign), now)
    stated = campaignstatus.stated_min_payout(conn, camp.id)
    if stated:
        factors = dict(camp.score_factors or {})
        inputs = dict(factors["inputs"]) if isinstance(factors.get("inputs"), dict) else {}
        inputs["min_payout_usd_by_platform"] = {**stated, **(inputs.get("min_payout_usd_by_platform") or {})}
        camp.score_factors = {**factors, "inputs": inputs}
    return camp


def effective_need(
    conn: sqlite3.Connection | None,
    campaign: Any,
    platform: str,
    *,
    said: int | None = None,
) -> int | None:
    """AD20 / VW1: campaign terms and the marketplace-stated total view threshold."""
    if campaign is None:
        return None
    p = str(platform or "").strip().lower()
    camp = campaign_with_terms(conn, campaign)
    inputs = (camp.score_factors or {}).get("inputs")
    inputs = inputs if isinstance(inputs, dict) else {}
    if inputs.get("rate_source") == "card":
        # The listing rate is an approximation shared by all platforms.
        view_floor = need(dataclasses.replace(camp, cpm_by_platform={}, platform_rates_usd={}), p)
        return max(said, view_floor or 0) if said is not None else view_floor
    base = need(camp, p)
    explicit = _amount(_for(inputs.get("min_payout_usd_by_platform"), p)) is not None
    rate = country_rate(camp, p)
    if rate is None:
        rate = _amount(_for(camp.cpm_by_platform, p))
    if rate is None:
        rate = _amount(_for(camp.platform_rates_usd, p))
    if said is not None and not (explicit and rate):
        return max(said, base or 0)
    return base


def _nonneg_int(v: Any) -> int | None:
    if v is None or isinstance(v, (bool, bytes)):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f < 0:
        return None
    return int(f)


def submission_threshold(value: Any) -> int | None:
    """A positive integral total supplied by the marketplace."""
    count = _amount(value)
    return int(count) if count and count.denominator == 1 else None


def said_need_maps(conn: sqlite3.Connection) -> tuple[dict[int, int], dict[tuple[str, str], int]]:
    """AD20: read marketplace-stated total thresholds per post and per (campaign_id, platform)."""
    need_of_post: dict[int, int] = {}
    need_of: dict[tuple[str, str], int] = {}
    try:
        rows = conn.execute(
            "SELECT s.post_id, s.campaign_id, s.views_to_min, p.platform "
            "FROM submissions s JOIN posts p ON p.id = s.post_id ORDER BY s.id"
        ).fetchall()
    except sqlite3.Error:
        return need_of_post, need_of
    for r in rows:
        pid = _nonneg_int(r["post_id"])
        total = submission_threshold(r["views_to_min"])
        if pid is None or total is None:
            continue
        need_of_post[pid] = total
        plat = str(r["platform"] or "").strip().lower()
        key = (str(r["campaign_id"] or ""), plat)
        need_of[key] = min(need_of.get(key, total), total)
    return need_of_post, need_of


def campaign_fee(campaign: Any) -> float:
    """Fee fraction in [0, 1) taken by the marketplace, defaulting to 0.10."""
    inputs = (getattr(campaign, "score_factors", None) or {}).get("inputs")
    inputs = inputs if isinstance(inputs, dict) else {}
    raw = inputs.get("fee")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and 0 <= raw < 1:
        return float(raw)
    return DEFAULT_FEE


def _valid_pct(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f, 4) if 0 < f <= 100 else None


def effective_min_engagement(
    conn: sqlite3.Connection | None,
    campaign: Any,
) -> tuple[float | None, str | None]:
    """VW10: strictest stated minimum engagement or like ratio percentage for `campaign` and its source.
    Checks page/inputs, campaign field, brief text, stored campaignstatus `mineng:<id>`, member page rules,
    and stored linked rule documents. Returns (pct, source) or (None, None) when none is stated."""
    if campaign is None:
        return None, None
    from . import campaignstatus, compliance, memberrules, rulelinks

    cands: list[tuple[float, str]] = []
    cid = str(getattr(campaign, "id", "") or "")
    if conn is not None and cid:
        stated = campaignstatus.stated_min_engagement(conn, cid)
        if stated is not None:
            cands.append((stated["pct"], stated["source"]))
    inputs = (getattr(campaign, "score_factors", None) or {}).get("inputs")
    inputs = inputs if isinstance(inputs, dict) else {}
    iv = _valid_pct(inputs.get("min_engagement_pct"))
    if iv is not None:
        cands.append((iv, str(inputs.get("min_engagement_source") or "page").strip()[:300] or "page"))
    cv = _valid_pct(getattr(campaign, "min_engagement_pct", None))
    if cv is not None:
        cands.append((cv, "page"))
    bv = _valid_pct(compliance.extract_min_engagement_pct(getattr(campaign, "brief_text", "") or ""))
    if bv is not None:
        cands.append((bv, "brief"))
    if conn is not None and cid:
        try:
            m = memberrules.stored(conn, cid)
            if m and m.get("text"):
                mv = _valid_pct(compliance.extract_min_engagement_pct(str(m["text"])))
                if mv is not None:
                    cands.append((mv, "member_page"))
        except Exception:  # noqa: BLE001
            pass
        try:
            rl = rulelinks.stored(conn, cid)
            for url in sorted(rl):
                entry = rl.get(url)
                if isinstance(entry, dict) and entry.get("status") == "ok" and entry.get("text"):
                    rv = _valid_pct(compliance.extract_min_engagement_pct(str(entry["text"])))
                    if rv is not None:
                        cands.append((rv, str(url)[:300]))
        except Exception:  # noqa: BLE001
            pass
    if not cands:
        return None, None
    best_pct, best_src = cands[0]
    for pct, src_name in cands[1:]:
        if pct > best_pct:
            best_pct, best_src = pct, src_name
    return best_pct, best_src


def post_engagement(
    views: Any,
    likes: Any,
    comments: Any = None,
    *,
    required_pct: float | None = None,
    required_source: str | None = None,
    conn: sqlite3.Connection | None = None,
    campaign: Any = None,
) -> dict[str, Any]:
    """VW11 / VW12: single canonical per-post engagement calculation.
    Returns:
      - likes: int | None
      - comments: int | None
      - engagement_pct: 100 * (likes + comments) / views, or 100 * likes / views when comments is None;
        None when views is None or 0 or likes is None
      - likes_only: bool (True iff engagement_pct is known and comments is None)
      - required_pct: float | None
      - required_source: str | None
      - status: "ok" | "below" | "unknown" (ALWAYS "unknown" when engagement_pct is None)
    """
    v = _nonneg_int(views)
    l = _nonneg_int(likes)
    c = _nonneg_int(comments)
    req = _valid_pct(required_pct)
    src_name = str(required_source).strip()[:300] if (req is not None and required_source) else None
    if req is None and campaign is not None:
        req, src_name = effective_min_engagement(conn, campaign)
    if v is None or v == 0 or l is None:
        return {
            "likes": l,
            "comments": c,
            "engagement_pct": None,
            "likes_only": False,
            "required_pct": req,
            "required_source": src_name,
            "status": "unknown",
        }
    likes_only = c is None
    numer = l if likes_only else (l + c)
    ratio_exact = Fraction(100 * numer, v)
    pct = round(float(ratio_exact), 4)
    if req is None:
        status = "ok"
    elif ratio_exact < Fraction(str(req)):
        status = "below"
    else:
        status = "ok"
    return {
        "likes": l,
        "comments": c,
        "engagement_pct": pct,
        "likes_only": likes_only,
        "required_pct": req,
        "required_source": src_name,
        "status": status,
    }


def payable_usd(
    campaign: Any,
    platform: str,
    views: Any,
    *,
    conn: sqlite3.Connection | None = None,
    need: int | None = None,
    said: int | None = None,
    require_known_need: bool = False,
    likes: Any = None,
    comments: Any = None,
    engagement_status: str | None = None,
    min_engagement_pct: float | None = None,
) -> float | None:
    """VW2 / VW13 / AD8: single truthful payable estimate for a post.
    Returns 0.0 whenever views < effective_need, engagement status is "below" a stated minimum,
    country_rate == 0, or rate <= 0.
    Unknown engagement ratio is never treated as below.
    When require_known_need is True, returns None if effective_need is unknown (unless engagement is already below)."""
    v = _nonneg_int(views)
    if v is None:
        return None
    if campaign is None:
        return None if require_known_need else 0.0
    eng_st = engagement_status
    if eng_st is None and likes is not None:
        req_pct = _valid_pct(min_engagement_pct)
        if req_pct is None:
            req_pct, _ = effective_min_engagement(conn, campaign)
        if req_pct is not None:
            eng_st = post_engagement(v, likes, comments, required_pct=req_pct)["status"]
    if eng_st == "below":
        return 0.0
    plat = (platform or "").strip().lower()
    campaign = campaign_with_terms(conn, campaign)
    eff_need = need if need is not None else effective_need(None, campaign, plat, said=said)
    if require_known_need and eff_need is None:
        return None
    if country_rate(campaign, plat) == 0:
        return 0.0
    if eff_need is not None and v < eff_need:
        return 0.0
    rates = {
        str(k).strip().lower(): float(val)
        for k, val in (getattr(campaign, "platform_rates_usd", None) or {}).items()
        if val is not None
    }
    if plat and plat in rates and rates[plat] <= 0.0:
        return 0.0
    cpm_map = {
        str(k).strip().lower(): float(val)
        for k, val in (getattr(campaign, "cpm_by_platform", None) or {}).items()
        if val is not None
    }
    if plat and plat in cpm_map:
        cpm = cpm_map[plat]
    elif plat and plat in rates:
        cpm = rates[plat]
    else:
        cpm = max(cpm_map.values()) if cpm_map else (max(rates.values()) if rates else 0.0)
    if cpm <= 0.0:
        return 0.0
    est = v / 1000.0 * float(cpm) * (1.0 - campaign_fee(campaign))
    max_pay = getattr(campaign, "max_payout_per_clip", None)
    if max_pay:
        est = min(est, float(max_pay))
    return round(est, 2)


def post_earned_usd(
    *,
    paid_usd: float | None,
    net_usd: float | None,
    est_payable_usd: float | None,
    est_usd: float | None,
    need: int | None,
    settled: bool,
    excluded: bool,
    engagement_status: str | None = None,
) -> float | None:
    """VW3 / VW13: canonical per-post earnings figure used for row display, sorting, and account/grand totals.
    Never counts money below the campaign minimum views or minimum engagement."""
    if excluded:
        return 0.0
    if paid_usd is not None and paid_usd > 0:
        return round(float(paid_usd), 2)
    if settled and net_usd is not None:
        return round(float(net_usd), 2)
    if engagement_status == "below":
        return 0.0
    if est_payable_usd is not None:
        return round(float(est_payable_usd), 2)
    if need is not None and est_usd is not None:
        return round(float(est_usd), 2)
    return None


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
