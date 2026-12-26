"""Vyro adapter: reads the PUBLIC campaign list https://vyro.com/campaigns, one request per scout run.

Read 2026-12-01 (see fixtures/vyro_campaigns.html, a trimmed copy of the real page):
  * robots.txt allows everything except /admin. No login, no private API, no cookies.
  * The list is server-rendered: one `<a href="/campaigns/<slug>">` card per campaign with the brand (h3), the campaign
    name (first p), "Per View", an optional "Locked for new posts" badge, platform icons (inline svg, no text) and the
    payout "$1,050 Per 1M Views". Budget left, end date, brief and footage are behind the login and never read.
  * Platform icons are matched by the start of their svg path (TikTok, YouTube, Instagram). An icon that matches none
    (X, a new platform) is counted in `unknown_icons` and ignored.

The creator terms ban scraping (research/campaigns.md 1.2), so this stays at one light page read per run, from a
logged-out client, and never touches the app. Facts from research/campaigns.md: 5,000 views minimum per post, $1,000
maximum per clip, no platform fee on the clipper, pending balance paid 7 to 10 days after the campaign ENDS (Whop).
The public pages show no end date, so the payout delay is assumed (VYRO_PAYOUT_DELAY_DAYS).
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from ..types import Campaign
from .base import ScoutContext, log
from .contentrewards import infer_kind

SOURCE = "vyro"
BASE = "https://vyro.com"
LIST_URL = f"{BASE}/campaigns"
PUBLIC_CATALOG_URL = "https://api.vyro.com/catalog/public/campaigns?sort=startDate.desc&limit=50&page=1"
MIN_VIEWS = 5000            # per post, counted per post (help: how many views before I earn)
MAX_PAYOUT_PER_CLIP = 1000.0  # help: what's the most I can earn per clip
FEE = 0.0                   # Vyro states no fee on the clipper (the payment provider may deduct)
# Pays after the campaign ends, plus 7 to 10 days. The public page has no end date, so assume the campaign has about
# 11 more days to run: 11 + 10 = 21. With a 3 week window this gates most Vyro campaigns as cannot_cash_out, as the
# research says it should, until an end date is known.
VYRO_PAYOUT_DELAY_DAYS = 21

# Start of the first svg path of each platform icon on the cards (read 2026-12-01).
ICON_PREFIXES = {
    "M16.6169 3H13.5831": "tiktok",
    "M63.4901 2.70967": "youtube",
    "M9.125 2.15625": "instagram",
}
_RATE_RE = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*per\s*1\s*m\s*views?", re.I)


def campaign_id(slug: str) -> str:
    return f"vyro-{slug}"


def _icon_platform(d: str) -> str | None:
    d = (d or "").strip()
    for pre, name in ICON_PREFIXES.items():
        if d.startswith(pre):
            return name
    return None


def parse_listing(html: str) -> list[dict[str, Any]]:
    """One dict per campaign card of the public list: slug, brand, title, rate_per_1m_usd, platforms, locked,
    payout_label, age_text, unknown_icons. Duplicate links are merged; cards without a slug are skipped."""
    soup = BeautifulSoup(html or "", "html.parser")
    out: dict[str, dict[str, Any]] = {}
    for a in soup.find_all("a", href=True):
        m = re.match(r"^(?:https?://(?:www\.)?vyro\.com)?/campaigns/([A-Za-z0-9_-]+)/?(?:[?#].*)?$", a["href"])
        if not m or m.group(1) in out:
            continue
        slug = m.group(1)
        text = a.get_text(" ", strip=True)
        h3 = a.find("h3")
        ps = [p.get_text(" ", strip=True) for p in a.find_all("p")]
        rate = _RATE_RE.search(text)
        platforms: list[str] = []
        unknown = 0
        for svg in a.find_all("svg"):
            path = svg.find("path")
            if path is None:
                continue
            name = _icon_platform(path.get("d", ""))
            if name:
                if name not in platforms:
                    platforms.append(name)
            elif svg.get("width") == "25" and svg.get("height") == "24":  # a platform-sized icon we do not know
                unknown += 1
        label = ""
        age = ""
        for sp in a.find_all("span"):
            t = sp.get_text(" ", strip=True)
            if re.match(r"^per\s+\w+", t, re.I) and not label:
                label = t
            elif re.search(r"\bago$", t) and not age:
                age = t
        out[slug] = {
            "slug": slug,
            "brand": h3.get_text(" ", strip=True) if h3 else "",
            "title": ps[0] if ps else (h3.get_text(" ", strip=True) if h3 else slug),
            "rate_per_1m_usd": float(rate.group(1).replace(",", "")) if rate else None,
            "platforms": platforms,
            "locked": bool(re.search(r"\blocked\b", text, re.I)),
            "payout_label": label,
            "age_text": age,
            "unknown_icons": unknown,
        }
    return list(out.values())


def campaign_from_card(card: dict[str, Any], now_iso: str) -> Campaign:
    """Normalize one card. Rate per 1M views becomes a CPM per 1K views."""
    slug = card["slug"]
    title = card.get("title") or slug
    brand = card.get("brand") or ""
    per_view = (card.get("payout_label") or "per view").lower().replace(" ", "") == "perview"
    rate_1m = card.get("rate_per_1m_usd")
    platforms = list(card.get("platforms") or [])
    cpm = {p: round(float(rate_1m) / 1000.0, 4) for p in platforms} if per_view and rate_1m else {}
    inputs = {
        "payout_type": "cpm" if per_view else str(card.get("payout_label") or "unknown").lower(),
        "detail": False, "rate_source": "card", "category": None, "organization": brand,
        "status": "locked" if card.get("locked") else "active",
        "fee": FEE, "rate_per_1m_usd": rate_1m, "age_text": card.get("age_text"),
        "unknown_icons": card.get("unknown_icons", 0), "min_clip_views": MIN_VIEWS,
        "payout_after_campaign_end": True, "payout_delay_assumed": True,
        "budget_public": False,
    }
    brief = f"{title} ({brand})" if brand else title
    return Campaign(
        id=campaign_id(slug), source=SOURCE, url=f"{BASE}/campaigns/{slug}", title=title,
        kind=infer_kind([], title, brand, brief), platforms=platforms, cpm_by_platform=cpm,
        min_views=MIN_VIEWS, max_payout_per_clip=MAX_PAYOUT_PER_CLIP, budget_total=None, budget_spent=None,
        ends_at=None, requires_application=False, brief_text=brief, source_footage_urls=[],
        required_tags=[], required_mentions=[], payout_delay_days=VYRO_PAYOUT_DELAY_DAYS,
        fetched_at=now_iso, score_factors={"inputs": inputs},
    )


_VYRO_URL_RE = re.compile(r'https?://[^\s<>"\)\]]+', re.I)
_FOOTAGE_HOST_HINTS = (
    "f.io",
    "frame.io",
    "drive.google.com",
    "docs.google.com",
    "dropbox.com",
    "dl.dropboxusercontent.com",
    "youtube.com",
    "youtu.be",
    "twitch.tv",
    "kick.com",
)

_VYRO_PLAT_MAP = {
    "tiktok": "tiktok",
    "instagram": "instagram",
    "instagram_reels": "instagram",
    "reels": "instagram",
    "youtube": "youtube",
    "youtube_shorts": "youtube",
    "shorts": "youtube",
    "x": "x",
    "twitter": "x",
}


def _parse_iso_dt(val: Any) -> datetime | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _extract_vyro_footage_urls(item: dict[str, Any], brief_raw: str) -> list[str]:
    found: list[str] = []
    for key in ("assets", "assetLinks", "footageUrls", "sourceLinks", "contentLinks", "resources", "links"):
        raw = item.get(key)
        if isinstance(raw, str) and raw.strip():
            found.extend(m.group(0).rstrip(".,;)") for m in _VYRO_URL_RE.finditer(raw))
        elif isinstance(raw, list):
            for el in raw:
                if isinstance(el, str):
                    found.extend(m.group(0).rstrip(".,;)") for m in _VYRO_URL_RE.finditer(el))
                elif isinstance(el, dict):
                    for uk in ("url", "link", "href", "assetUrl", "downloadUrl"):
                        u = str(el.get(uk) or "").strip()
                        if u.startswith(("http://", "https://")):
                            found.append(u)
    for m in _VYRO_URL_RE.finditer(brief_raw or ""):
        u = m.group(0).rstrip(".,;)")
        host = (urlparse(u).hostname or "").lower()
        if any(host == h or host.endswith("." + h) for h in _FOOTAGE_HOST_HINTS):
            found.append(u)
    deduped: list[str] = []
    for u in found:
        host = (urlparse(u).hostname or "").lower()
        if not host or host in ("vyro.com", "www.vyro.com", "app.vyro.com"):
            continue
        if host == "discord.gg" or host.endswith("discord.com"):
            continue
        if u not in deduped:
            deduped.append(u)
    return deduped


def campaign_from_catalog_item(
    item: dict[str, Any], now_iso: str, now_dt: datetime | None = None
) -> Campaign:
    """Convert one public catalog item from `https://api.vyro.com/catalog/public/campaigns` to a `Campaign`."""
    from .. import compliance

    vyro_id = str(item.get("_id") or item.get("id") or "").strip()
    slug = str(item.get("slug") or vyro_id).strip()
    title = str(item.get("title") or item.get("name") or "").strip()
    brand_raw = item.get("brandName") or item.get("organizationName")
    if not brand_raw and isinstance(item.get("brand"), dict):
        brand_raw = item["brand"].get("name")
    if not brand_raw and isinstance(item.get("organization"), dict):
        brand_raw = item["organization"].get("name")
    brand = str(brand_raw or "").strip()

    raw_plats = item.get("platforms") or item.get("allowedPlatforms") or item.get("socialPlatforms") or []
    platforms: list[str] = []
    if isinstance(raw_plats, list):
        for p in raw_plats:
            pname = str(p.get("platform") or p.get("name") if isinstance(p, dict) else p or "").strip().lower()
            mapped = _VYRO_PLAT_MAP.get(pname)
            if mapped and mapped not in platforms:
                platforms.append(mapped)

    cpm: float | None = None
    for k1k in ("cpm", "ratePerThousandViews", "ratePer1kViews", "payoutPerThousandViews"):
        if item.get(k1k) is not None:
            cpm = round(float(item[k1k]), 4)
            break
    rate_1m: float | None = None
    for k1m in ("ratePerMillionViews", "payoutPerMillionViews", "ratePer1MViews", "rpmMillion"):
        if item.get(k1m) is not None:
            rate_1m = float(item[k1m])
            if cpm is None:
                cpm = round(rate_1m / 1000.0, 4)
            break
    if rate_1m is None and cpm is not None:
        rate_1m = round(cpm * 1000.0, 2)

    cpm_by_plat: dict[str, float] = {}
    pr_raw = item.get("platformRates") or item.get("ratesByPlatform")
    if isinstance(pr_raw, dict):
        for pk, pv in pr_raw.items():
            mp = _VYRO_PLAT_MAP.get(str(pk).strip().lower())
            if mp and pv is not None:
                val = float(pv)
                cpm_by_plat[mp] = round(val / 1000.0 if val > 50 else val, 4)
    if not cpm_by_plat and cpm is not None:
        cpm_by_plat = {p: cpm for p in platforms}

    budget_total: float | None = None
    for bt_k in ("totalBudget", "budgetTotal", "budget", "maxBudget"):
        if item.get(bt_k) is not None:
            budget_total = round(float(item[bt_k]), 2)
            break
    rem_budget: float | None = None
    for br_k in ("remainingBudget", "budgetRemaining", "budgetLeft"):
        if item.get(br_k) is not None:
            rem_budget = round(float(item[br_k]), 2)
            break
    budget_spent: float | None = None
    for bs_k in ("spentBudget", "budgetSpent"):
        if item.get(bs_k) is not None:
            budget_spent = round(float(item[bs_k]), 2)
            break
    if budget_spent is None and budget_total is not None and rem_budget is not None:
        budget_spent = round(max(0.0, budget_total - rem_budget), 2)

    ends_at_raw = item.get("endDate") or item.get("endsAt")
    ends_at = str(ends_at_raw).strip() if ends_at_raw else None
    end_dt = _parse_iso_dt(ends_at)
    ref_dt = now_dt or _parse_iso_dt(now_iso) or datetime.now(timezone.utc)
    if end_dt is not None:
        days_until_end = max(0, math.ceil((end_dt - ref_dt).total_seconds() / 86400.0))
        payout_delay_days = max(7, days_until_end + 9)
        delay_assumed = False
    else:
        payout_delay_days = VYRO_PAYOUT_DELAY_DAYS
        delay_assumed = True

    brief_chunks: list[str] = []
    if brand and title:
        brief_chunks.append(f"{brand} - {title}")
    elif title:
        brief_chunks.append(title)
    for bk in ("brief", "description", "guidelines", "requirements", "instructions", "captionRequirements"):
        bval = item.get(bk)
        if isinstance(bval, str) and bval.strip():
            brief_chunks.append(bval.strip())
        elif isinstance(bval, list):
            brief_chunks.extend(str(x).strip() for x in bval if str(x).strip())
    raw_brief = "\n".join(brief_chunks)
    clean_brief = compliance.strip_html_to_text(raw_brief) or title

    req_tags, req_mentions = compliance.extract_required_tags_and_mentions(raw_brief)
    for tk in ("requiredHashtags", "hashtags", "requiredTags"):
        if isinstance(item.get(tk), list):
            for t in item[tk]:
                s = str(t).strip()
                if s:
                    nt = s if s.startswith("#") else f"#{s}"
                    if nt.lower() not in {x.lower() for x in req_tags}:
                        req_tags.append(nt)
    for mk in ("requiredMentions", "mentions", "handles"):
        if isinstance(item.get(mk), list):
            for m in item[mk]:
                s = str(m).strip()
                if s:
                    nm = s if s.startswith("@") else f"@{s}"
                    if nm.lower() not in {x.lower() for x in req_mentions}:
                        req_mentions.append(nm)

    footage_urls = _extract_vyro_footage_urls(item, raw_brief)
    min_views = int(float(item.get("minViews") or item.get("minimumViews") or MIN_VIEWS))
    max_clip = float(item.get("maxPayoutPerClip") or item.get("maxEarningsPerClip") or MAX_PAYOUT_PER_CLIP)

    status_raw = str(item.get("status") or "").strip().lower()
    is_locked = bool(
        item.get("isLocked")
        or item.get("locked")
        or status_raw in ("locked", "ended", "closed", "completed", "paused")
        or (rem_budget is not None and rem_budget <= 0.0 and budget_total is not None and budget_total > 0.0)
    )
    kind = infer_kind([], title, brand, clean_brief)
    inputs: dict[str, Any] = {
        "payout_type": "cpm",
        "detail": True,
        "rate_source": "catalog_api",
        "brand": brand,
        "status": "locked" if is_locked else "active",
        "fee": FEE,
        "rate_per_1m_usd": rate_1m,
        "cpm_per_1k_usd": cpm,
        "min_clip_views": min_views,
        "max_payout_per_clip": max_clip,
        "budget_remaining_usd": rem_budget,
        "payout_after_campaign_end": True,
        "payout_delay_assumed": delay_assumed,
        "platforms_assumed": False,
        "budget_public": budget_total is not None or rem_budget is not None,
    }
    sf: dict[str, Any] = {
        "vyro_id": vyro_id,
        "slug": slug,
        "inputs": inputs,
    }
    return Campaign(
        id=campaign_id(slug),
        source=SOURCE,
        url=f"{BASE}/campaigns/{slug}",
        title=title,
        kind=kind,
        platforms=platforms,
        cpm_by_platform=cpm_by_plat,
        min_views=min_views,
        max_payout_per_clip=max_clip,
        budget_total=budget_total,
        budget_spent=budget_spent,
        ends_at=ends_at,
        requires_application=bool(item.get("requiresApplication")),
        brief_text=clean_brief,
        source_footage_urls=footage_urls,
        required_tags=req_tags,
        required_mentions=req_mentions,
        payout_delay_days=payout_delay_days,
        fetched_at=now_iso,
        score_factors=sf,
    )


class VyroAdapter:
    """One public catalog read per run (JSON API when supported by client, else HTML listing). Never logs in."""

    name = SOURCE

    def _fetch_catalog_json(self, ctx: ScoutContext) -> list[Campaign] | None:
        get_json = getattr(ctx.client, "get_json", None) if ctx.client is not None else None
        if not callable(get_json):
            return None
        try:
            payload = get_json(PUBLIC_CATALOG_URL)
        except Exception as e:
            if getattr(ctx.client, "tripped", None):
                log(ctx, "warn", f"vyro catalog blocked: {e}")
                return []
            log(ctx, "warn", f"vyro catalog api failed, falling back to listing html: {e}")
            return None
        items: list[Any] = []
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            for key in ("campaigns", "items", "data", "results"):
                val = payload.get(key)
                if isinstance(val, list):
                    items = val
                    break
                if isinstance(val, dict) and isinstance(val.get("campaigns"), list):
                    items = val["campaigns"]
                    break
        if not items:
            return None
        out = [
            campaign_from_catalog_item(raw, ctx.now_iso, now_dt=ctx.now)
            for raw in items
            if isinstance(raw, dict) and (raw.get("slug") or raw.get("_id") or raw.get("id"))
        ]
        log(ctx, "info", "vyro public catalog", campaigns=len(out))
        return out if out else None

    def fetch(self, ctx: ScoutContext) -> list[Campaign]:
        if getattr(ctx.client, "tripped", None):
            log(ctx, "warn", "vyro skipped: http client stopped", why=ctx.client.tripped)
            return []
        api_out = self._fetch_catalog_json(ctx)
        if api_out is not None:
            return api_out
        try:
            html = ctx.client.get_text(LIST_URL)
        except Exception as e:  # network trouble must not kill the run
            log(ctx, "warn", f"vyro list fetch failed: {e}")
            return []
        cards = parse_listing(html)
        if not cards:
            log(ctx, "info", "vyro: no public listing readable without login, returning []")
            return []
        camps = [campaign_from_card(c, ctx.now_iso) for c in cards]
        log(ctx, "info", "vyro list", cards=len(cards), locked=sum(1 for c in cards if c["locked"]),
            unknown_icons=sum(c["unknown_icons"] for c in cards))
        return camps
