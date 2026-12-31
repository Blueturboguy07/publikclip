"""Vyro adapter: signed-in `/catalog/campaigns` reader (max 1x/6h, <= 2 requests) with public HTML fallback.

Signed-in mode:
  * Runs only when Vyro is switched on (`fairrules.marketplace_on(conn, "vyro")`), signed in, not paused or stopped,
    not in 24h cooldown after any 401/403/429, and at least 6 hours since the last signed-in read.
  * Acquires the Vyro profile lock non-blocking and uses the existing headless signed-in DPoP adapter.
  * Makes at most 2 requests per read: `GET /social-accounts/me` (updates active linked handles) and
    `GET /catalog/campaigns` (parses full brief, footage, per-platform rates, reserves, tags, mentions, disclosure).
  * Any 401, 403 or 429 stops signed-in reads for 24 hours.
  * Never raises or blocks the rest of a scout pass; the public HTML listing remains the fallback and never
    overwrites richer signed-in data already stored in the database.
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import inspect
import re
import sqlite3
from typing import Any, Callable
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from .. import compliance, connections, db, fairrules, requirements
from ..post import browser as B
from ..submit import session_keepalive, vyro as submit_vyro
from ..types import Campaign
from .base import ScoutContext, log
from .contentrewards import infer_kind

SOURCE = "vyro"
BASE = "https://vyro.com"
BASE_URL = BASE
LIST_URL = f"{BASE}/campaigns"
CATALOG_PATH = "/catalog/campaigns"
PAYOUT_DELAY_DAYS = 21
VYRO_PAYOUT_DELAY_DAYS = PAYOUT_DELAY_DAYS
MIN_VIEWS = 5000
MAX_PAYOUT_PER_CLIP = 1000.0
FEE = 0.0
ASSUMED_BUDGET_USD = 25_000.0

SIGNED_CATALOG_INTERVAL_S = 6 * 3600
SIGNED_CATALOG_COOLDOWN_S = 24 * 3600
SIGNED_MAX_REQUESTS = 2
SIGNED_LAST_READ_KEY = "vyro:signed_catalog_at"
SIGNED_STOP_UNTIL_KEY = "vyro:signed_stop_until"
SIGNED_STOP_REASON_KEY = "vyro:signed_stop_reason"
ACCOUNT_KEY = "marketplace:vyro"

_RATE_RE = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*Per\s*1M\s*Views", re.I)

# Start of the first svg path of each platform icon on the cards (read 2026-12-01).
ICON_PREFIXES = {
    "M16.6169 3H13.5831": "tiktok",
    "M63.4901 2.70967": "youtube",
    "M9.125 2.15625": "instagram",
}

_VYRO_PLAT_MAP = {
    "tiktok": "tiktok",
    "tt": "tiktok",
    "youtube": "youtube",
    "youtube_shorts": "youtube",
    "shorts": "youtube",
    "yt": "youtube",
    "instagram": "instagram",
    "instagram_reels": "instagram",
    "reels": "instagram",
    "ig": "instagram",
    "x": "x",
    "twitter": "x",
}

_FOOTAGE_HOST_HINTS = (
    "drive.google.com",
    "docs.google.com",
    "dropbox.com",
    "f.io",
    "frame.io",
    "app.frame.io",
    "next.frame.io",
    "mega.nz",
    "wetransfer.com",
    "box.com",
    "icloud.com",
    "sharepoint.com",
    "onedrive.live.com",
    "vimeo.com",
    "streamable.com",
    "twitch.tv",
    "kick.com",
)

_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+", re.I)
_SOURCE_LINE_RE = re.compile(
    r"(?:source\s+videos?|footage|raw\s+footage|content\s+folder|video\s+folder|clip\s+folder)\s*:\s*(https?://[^\s\"'<>)\]]+)",
    re.I,
)
_TAG_CUE_RE = re.compile(
    r"\b(?:must\s+tag|tag\s+the\b|tag\s+@|required\s+to\s+tag|make\s+sure\s+to\s+tag)\b",
    re.I,
)
_PROFILE_URL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("instagram", re.compile(r"https?://(?:www\.)?instagram\.com/([A-Za-z0-9._]{2,64})/?", re.I)),
    ("tiktok", re.compile(r"https?://(?:www\.)?tiktok\.com/@([A-Za-z0-9._]{2,64})", re.I)),
    ("youtube", re.compile(r"https?://(?:www\.)?youtube\.com/@([A-Za-z0-9._-]{2,64})", re.I)),
    ("x", re.compile(r"https?://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{2,64})/?", re.I)),
)
_INLINE_TAG_HANDLE_RE = re.compile(r"\btag\s+@\s*([A-Za-z0-9][A-Za-z0-9._]{1,63})", re.I)
_MANDATORY_BLOCK_RE = re.compile(
    r"(?:mandatory\s+(?:text|caption)|required\s+(?:text|caption)|must\s+include\s+(?:the\s+)?(?:exact\s+)?(?:text|caption|sentence|line))\s*:\s*(?:\n\s*)?[\"\u201c]([^\"\u201d\n]{6,240})[\"\u201d]",
    re.I,
)
_CAPTION_ENDS_WITH_RE = re.compile(
    r"\bcaption\s+(?:must\s+end|ends?)\s+with\s*:\s*[\"\u201c]?([^\"\u201d\n]{4,160})[\"\u201d]?",
    re.I,
)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def campaign_id(slug: str) -> str:
    return f"vyro-{slug}"


def _icon_platform(d: str) -> str | None:
    s = (d or "").strip()
    for pre, name in ICON_PREFIXES.items():
        if s.startswith(pre):
            return name
    return None


def _kind(title: str) -> str:
    low = title.lower()
    if any(w in low for w in ("podcast", "interview", "show", "radio")):
        return "podcast"
    if any(w in low for w in ("song", "track", "music", "single", "album", "remix", "ep ")):
        return "music"
    return "clipping"


def _clean_url(url: str) -> str:
    return url.strip().rstrip(".,;)")


def _is_footage_url(url: str) -> bool:
    u = _clean_url(url)
    if not u.startswith(("http://", "https://")):
        return False
    try:
        parsed = urlparse(u)
    except ValueError:
        return False
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").lower()
    if any(host == h or host.endswith("." + h) for h in _FOOTAGE_HOST_HINTS):
        return True
    if host in ("youtu.be", "www.youtu.be"):
        return len(path.strip("/")) >= 6
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        return any(path.startswith(p) for p in ("/watch", "/playlist", "/shorts/"))
    return False


def _extract_vyro_footage_urls(item: dict[str, Any], clean_brief: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    def _add(u: str) -> None:
        clean = _clean_url(u)
        if clean.startswith(("http://", "https://")) and clean not in seen:
            seen.add(clean)
            urls.append(clean)

    media = item.get("media")
    if isinstance(media, dict):
        links = media.get("links")
        if isinstance(links, list):
            for entry in links:
                if isinstance(entry, str):
                    _add(entry)
                elif isinstance(entry, dict):
                    for uk in ("url", "href", "link"):
                        if isinstance(entry.get(uk), str):
                            _add(entry[uk])

    for k in ("footageUrls", "sourceFootageUrls", "contentLinks", "assets", "mediaLinks"):
        val = item.get(k)
        if isinstance(val, list):
            for entry in val:
                if isinstance(entry, str):
                    _add(entry)
                elif isinstance(entry, dict):
                    for uk in ("url", "href", "link"):
                        if isinstance(entry.get(uk), str):
                            _add(entry[uk])
    for k in ("footageUrl", "sourceFootageUrl", "driveUrl", "folderUrl", "contentUrl"):
        val = item.get(k)
        if isinstance(val, str):
            _add(val)

    for m in _SOURCE_LINE_RE.finditer(clean_brief):
        _add(m.group(1))
    for m in _URL_RE.finditer(clean_brief):
        u = m.group(0)
        if _is_footage_url(u):
            _add(u)
    return urls


def _extract_platform_mentions_from_brief(clean_brief: str, accepted_platforms: list[str]) -> dict[str, list[str]]:
    """Extract per-platform `@handle` tags when the brief explicitly demands tagging platform accounts."""
    out: dict[str, list[str]] = {}
    if not clean_brief or not _TAG_CUE_RE.search(clean_brief):
        return out

    def _add(plat: str, handle: str) -> None:
        h = handle.strip().strip("/").lstrip("@")
        if not h or h.lower() in ("p", "reel", "reels", "stories", "explore", "watch", "channel", "shorts"):
            return
        m = f"@{h}"
        bucket = out.setdefault(plat, [])
        if m.lower() not in {x.lower() for x in bucket}:
            bucket.append(m)

    for plat, pat in _PROFILE_URL_PATTERNS:
        for match in pat.finditer(clean_brief):
            _add(plat, match.group(1))

    for match in _INLINE_TAG_HANDLE_RE.finditer(clean_brief):
        h = match.group(1)
        for plat in accepted_platforms:
            _add(plat, h)
    return out


def _extract_mandatory_caption_lines(clean_brief: str) -> list[str]:
    """Extract explicit mandatory caption sentences from a Vyro brief."""
    out: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        s = " ".join(raw.strip().split())
        if not s:
            return
        key = s.lower()
        if key not in seen:
            seen.add(key)
            out.append(s)

    for m in _MANDATORY_BLOCK_RE.finditer(clean_brief):
        _add(m.group(1))
    for m in _CAPTION_ENDS_WITH_RE.finditer(clean_brief):
        _add(m.group(1))
    return out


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
            elif svg.get("width") == "25" and svg.get("height") == "24":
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
        "signed_in": False,
        "payout_type": "cpm" if per_view else str(card.get("payout_label") or "unknown").lower(),
        "detail": False,
        "rate_source": "card",
        "category": None,
        "organization": brand,
        "status": "locked" if card.get("locked") else "active",
        "is_locked": bool(card.get("locked")),
        "fee": FEE,
        "rate_per_1m_usd": rate_1m,
        "age_text": card.get("age_text"),
        "unknown_icons": card.get("unknown_icons", 0),
        "min_clip_views": MIN_VIEWS,
        "payout_after_campaign_end": True,
        "payout_delay_assumed": True,
        "budget_public": False,
    }
    brief = f"{title} ({brand})" if brand else title
    return Campaign(
        id=campaign_id(slug),
        source=SOURCE,
        url=f"{BASE}/campaigns/{slug}",
        title=title,
        kind=infer_kind([], title, brand, brief),
        platforms=platforms,
        cpm_by_platform=cpm,
        min_views=MIN_VIEWS,
        max_payout_per_clip=MAX_PAYOUT_PER_CLIP,
        budget_total=None,
        budget_spent=None,
        ends_at=None,
        requires_application=False,
        brief_text=brief,
        source_footage_urls=[],
        payout_delay_days=VYRO_PAYOUT_DELAY_DAYS,
        score_factors={"slug": slug, "inputs": inputs},
        fetched_at=now_iso,
    )


def _extract_reserves(budget_obj: Any) -> dict[str, dict[str, Any]]:
    """Return normalized `{platform: {status, closed_at, value, spent}}` from `budget.platformReserves`."""
    if not isinstance(budget_obj, dict):
        return {}
    raw = budget_obj.get("platformReserves")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        plat = _VYRO_PLAT_MAP.get(str(k).strip().lower())
        if not plat or not isinstance(v, dict):
            continue
        st = str(v.get("status") or "").strip().lower()
        closed_at = v.get("closedAt")
        if closed_at and not st:
            st = "closed"
        out[plat] = {
            "status": st or "open",
            "closed_at": closed_at,
            "value": v.get("value"),
            "spent": v.get("spent"),
        }
    return out


def _reserve_is_closed(reserve_info: dict[str, Any] | None) -> bool:
    if not isinstance(reserve_info, dict):
        return False
    if reserve_info.get("closed_at"):
        return True
    st = str(reserve_info.get("status") or "open").strip().lower()
    return st != "open"


def _extract_platform_rates(item: dict[str, Any]) -> tuple[dict[str, float], float | None]:
    """Return `(per_platform_cpm, fallback_cpm)` in USD per 1,000 views."""
    rates: dict[str, float] = {}
    fallback: float | None = None

    payout_cfg = item.get("payoutConfig")
    if isinstance(payout_cfg, dict):
        rules = payout_cfg.get("rules")
        if isinstance(rules, list):
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                if isinstance(rule.get("rate"), (int, float)) and float(rule["rate"]) > 0:
                    fallback = float(rule["rate"])
                pr = rule.get("platformRates")
                if isinstance(pr, dict):
                    for k, v in pr.items():
                        plat = _VYRO_PLAT_MAP.get(str(k).strip().lower())
                        if not plat:
                            continue
                        val = v.get("payRate") if isinstance(v, dict) else v
                        if isinstance(val, (int, float)) and float(val) > 0:
                            rates[plat] = round(float(val), 4)

    if fallback is None and isinstance(item.get("headlineRate"), (int, float)) and float(item["headlineRate"]) > 0:
        fallback = float(item["headlineRate"])

    # Legacy flat fallbacks for unit tests or older shapes.
    if fallback is None:
        if isinstance(item.get("cpm"), (int, float)) and float(item["cpm"]) > 0:
            fallback = float(item["cpm"])
        elif isinstance(item.get("ratePer1M"), (int, float)) and float(item["ratePer1M"]) > 0:
            fallback = float(item["ratePer1M"]) / 1000.0
        elif isinstance(item.get("rate"), (int, float)) and float(item["rate"]) > 0:
            r = float(item["rate"])
            fallback = r / 1000.0 if r > 50 else r

    return rates, (round(fallback, 4) if fallback is not None else None)


def _norm_tag(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    return s if s.startswith("#") else f"#{s}"


def _norm_mention(raw: Any) -> str:
    s = str(raw or "").strip().lstrip("@")
    return f"@{s}" if s else ""


def _parse_int_opt(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        n = int(float(val))
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def _parse_float_opt(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def campaign_from_catalog_item(item: dict[str, Any], now_iso: str, *, now_dt: datetime | None = None) -> Campaign:
    """Parse one signed-in `GET /catalog/campaigns` JSON object into a `Campaign`."""
    vyro_id = str(item.get("id") or item.get("_id") or "").strip()
    slug = str(item.get("slug") or vyro_id).strip()
    title = str(item.get("name") or item.get("title") or slug).strip()

    ws = item.get("workspace")
    brand = ""
    if isinstance(ws, dict) and ws.get("name"):
        brand = str(ws["name"]).strip()
    else:
        brand = str(item.get("brandName") or item.get("organizationName") or "").strip()
        if not brand and isinstance(item.get("brand"), dict):
            brand = str(item["brand"].get("name") or "").strip()

    # Budget & per-platform reserves.
    budget_obj = item.get("budget")
    reserves = _extract_reserves(budget_obj)
    pool_status = str(budget_obj.get("poolStatus") or "").strip().lower() if isinstance(budget_obj, dict) else ""
    if isinstance(budget_obj, dict):
        budget_total = _parse_float_opt(budget_obj.get("value"))
        budget_spent = _parse_float_opt(budget_obj.get("spent"))
        budget_left = _parse_float_opt(budget_obj.get("remaining"))
    else:
        budget_total = _parse_float_opt(item.get("totalBudget") or item.get("budget"))
        budget_spent = _parse_float_opt(item.get("spentBudget") or item.get("budgetSpent"))
        budget_left = _parse_float_opt(item.get("remainingBudget") or item.get("budgetRemaining"))
    if budget_total is not None and budget_spent is None and budget_left is not None:
        budget_spent = max(0.0, budget_total - budget_left)
    if budget_total is not None and budget_left is None and budget_spent is not None:
        budget_left = max(0.0, budget_total - budget_spent)

    # Target platforms, excluding any platform whose reserve is closed.
    raw_plats: list[Any] = []
    targeting = item.get("targeting")
    if isinstance(targeting, dict) and isinstance(targeting.get("platforms"), list):
        raw_plats = list(targeting["platforms"])
    elif isinstance(item.get("platforms"), list):
        raw_plats = list(item["platforms"])

    declared_platforms: list[str] = []
    for p in raw_plats:
        mapped = _VYRO_PLAT_MAP.get(str(p).strip().lower())
        if mapped and mapped not in declared_platforms:
            declared_platforms.append(mapped)
    if not declared_platforms and reserves:
        declared_platforms = list(reserves.keys())
    if not declared_platforms:
        declared_platforms = ["tiktok", "youtube", "instagram"]

    closed_reserve_platforms = [p for p in declared_platforms if _reserve_is_closed(reserves.get(p))]
    platforms = [p for p in declared_platforms if not _reserve_is_closed(reserves.get(p))]

    # Per-platform rates (only for accepted open platforms).
    plat_rates, fallback_cpm = _extract_platform_rates(item)
    cpm_by_platform: dict[str, float] = {}
    for p in platforms:
        if p in plat_rates:
            cpm_by_platform[p] = plat_rates[p]
        elif fallback_cpm is not None and fallback_cpm > 0:
            cpm_by_platform[p] = fallback_cpm

    # Requirements block (real Vyro nested JSON).
    req = item.get("requirements") if isinstance(item.get("requirements"), dict) else {}
    req_text = req.get("text") if isinstance(req.get("text"), dict) else {}
    req_pr = req.get("platformRules") if isinstance(req.get("platformRules"), dict) else {}
    req_video = req.get("video") if isinstance(req.get("video"), dict) else {}
    req_social = req.get("socialAccount") if isinstance(req.get("socialAccount"), dict) else {}
    req_logo = req.get("logo") if isinstance(req.get("logo"), dict) else {}
    req_audio = req.get("audio") if isinstance(req.get("audio"), dict) else {}
    req_subs = req.get("subtitles") if isinstance(req.get("subtitles"), dict) else {}

    brief_html = req.get("brief") if isinstance(req.get("brief"), str) else ""
    if not brief_html and isinstance(item.get("brief"), str):
        brief_html = item["brief"]
    if not brief_html and isinstance(item.get("description"), str):
        brief_html = item["description"]
    brief_plain = compliance.strip_html_to_text(brief_html)

    rules_parts: list[str] = []
    if brief_plain:
        rules_parts.append(brief_plain)
    caption_guide = req_text["caption"].strip() if isinstance(req_text.get("caption"), str) else ""
    text_on_screen = req_text["textOnScreen"].strip() if isinstance(req_text.get("textOnScreen"), str) else ""
    if caption_guide:
        rules_parts.append(f"Caption rules: {caption_guide}")
    if text_on_screen:
        rules_parts.append(f"On-screen text: {text_on_screen}")
    if req_social.get("requireFreshProfile") is True:
        rules_parts.append("Dedicated fresh profile required.")

    logo_urls = [str(u).strip() for u in (req_logo.get("urls") or []) if str(u).strip()] if isinstance(req_logo.get("urls"), list) else []
    audio_links = [
        str(u.get("url") if isinstance(u, dict) else u).strip()
        for u in (req_audio.get("links") or [])
        if (isinstance(u, dict) and u.get("url")) or (isinstance(u, str) and u.strip())
    ] if isinstance(req_audio.get("links"), list) else []
    if logo_urls:
        rules_parts.append("Campaign logo overlay required.")
    if audio_links:
        rules_parts.append("Required audio track.")

    # Reminders: detect unaffiliated-content hashtag bans (even when source == "standard"),
    # and append only non-standard custom reminders to brief_text.
    forbids_extra_hashtags = False
    if isinstance(item.get("reminders"), list):
        for rem_item in item["reminders"]:
            if not isinstance(rem_item, dict):
                continue
            rem_key = str(rem_item.get("key") or "").strip().lower()
            rule_txt = str(rem_item.get("rule") or "").strip()
            if rem_key == "unaffiliated-content" or (rule_txt and requirements.forbids_extra_hashtags(rule_txt)):
                forbids_extra_hashtags = True
            if str(rem_item.get("source") or "").strip().lower() != "standard" and rule_txt:
                rules_parts.append(rule_txt)

    creator_prefs = item.get("creatorPreferences") if isinstance(item.get("creatorPreferences"), dict) else {}
    min_followers = _parse_int_opt(creator_prefs.get("minFollowers"))
    if min_followers:
        rules_parts.append(f"Minimum followers required: {min_followers}.")

    clean_brief = "\n\n".join(p for p in rules_parts if p).strip() or title

    # Disclosure hashtags and per-platform disclosure modes.
    disclosure_tags: list[str] = []
    raw_ftc = req_text.get("ftcDisclosureHashtags")
    if isinstance(raw_ftc, list):
        for t in raw_ftc:
            nt = _norm_tag(t)
            if nt and nt.lower() not in {x.lower() for x in disclosure_tags}:
                disclosure_tags.append(nt)

    disclosure_modes: dict[str, str] = {}
    raw_ftc_modes = req_pr.get("ftcDisclosure")
    if isinstance(raw_ftc_modes, dict):
        for k, v in raw_ftc_modes.items():
            plat = _VYRO_PLAT_MAP.get(str(k).strip().lower())
            if not plat:
                continue
            mode = str(v.get("mode") if isinstance(v, dict) else (v or "")).strip().lower()
            if mode:
                disclosure_modes[plat] = mode

    # Required hashtags: structured `requirements.text.hashtags` + `ftcDisclosureHashtags` (exact case preserved).
    req_tags: list[str] = []
    seen_tags: set[str] = set()

    def _add_tag(raw: Any) -> None:
        nt = _norm_tag(raw)
        if nt and nt.lower() not in seen_tags:
            seen_tags.add(nt.lower())
            req_tags.append(nt)

    if isinstance(req_text.get("hashtags"), list):
        for t in req_text["hashtags"]:
            _add_tag(t)
    for tk in ("requiredHashtags", "hashtags", "requiredTags"):
        if isinstance(item.get(tk), list):
            for t in item[tk]:
                _add_tag(t)
    for dt in disclosure_tags:
        _add_tag(dt)

    # Required tagged accounts / mentions per platform.
    platform_mentions: dict[str, list[str]] = {}
    raw_rta = req_pr.get("requiredTaggedAccounts")
    if isinstance(raw_rta, dict):
        for k, vals in raw_rta.items():
            plat = _VYRO_PLAT_MAP.get(str(k).strip().lower())
            if not plat or not isinstance(vals, list):
                continue
            bucket = platform_mentions.setdefault(plat, [])
            for h in vals:
                nm = _norm_mention(h)
                if nm and nm.lower() not in {x.lower() for x in bucket}:
                    bucket.append(nm)

    # Supplement from brief when structured `requiredTaggedAccounts` did not cover a platform (e.g. Monkey YT).
    brief_mentions = _extract_platform_mentions_from_brief(brief_plain, platforms)
    for plat, handles in brief_mentions.items():
        if plat not in platform_mentions:
            platform_mentions[plat] = list(handles)

    # Flat required_mentions: mentions shared across ALL accepted platforms (or single-platform campaigns).
    req_mentions: list[str] = []
    if platforms:
        per_accepted = [platform_mentions.get(p, []) for p in platforms]
        if per_accepted and all(per_accepted):
            common_lower = set.intersection(*({m.lower() for m in ms} for ms in per_accepted))
            for m in per_accepted[0]:
                if m.lower() in common_lower and m.lower() not in {x.lower() for x in req_mentions}:
                    req_mentions.append(m)
    for mk in ("requiredMentions", "mentions", "handles"):
        if isinstance(item.get(mk), list):
            for m in item[mk]:
                nm = _norm_mention(m)
                if nm and nm.lower() not in {x.lower() for x in req_mentions}:
                    req_mentions.append(nm)

    # Mandatory caption sentences.
    mandatory_caption_lines = _extract_mandatory_caption_lines(brief_plain)

    # Footage links.
    footage_urls = _extract_vyro_footage_urls(item, brief_plain)

    # Min views and video length.
    min_views = _parse_int_opt(req.get("minViewsPerClip")) or _parse_int_opt(item.get("minViews")) or _parse_int_opt(item.get("minimumViews")) or MIN_VIEWS
    min_length_s = _parse_int_opt(req_video.get("minLength"))
    max_length_s = _parse_int_opt(req_video.get("maxLength"))

    # Status, locked, enrolled, application needed, restrictions.
    raw_status = item.get("status")
    status_id = str(raw_status.get("id") if isinstance(raw_status, dict) else (raw_status or "")).strip().lower()
    restrictions = [r for r in (item.get("restrictions") or []) if isinstance(r, dict)] if isinstance(item.get("restrictions"), list) else []
    enrolled = bool(item.get("enrolled") or item.get("isEnrolled"))
    says_enrolled = "enrolled" in item or "isEnrolled" in item  # CR8: no key means the site did not say
    visibility = str(item.get("visibility") or "").strip().lower()
    requires_application = bool(
        item.get("requiresApplication")
        or item.get("applicationRequired")
        or item.get("requiresApproval")
        or visibility in ("application", "invite_only", "private")
    )
    is_locked = bool(
        item.get("isLocked")
        or item.get("locked")
        or status_id in ("locked", "ended", "closed", "completed", "paused", "cancelled", "archived")
        or (budget_left is not None and budget_total is not None and budget_total > 0 and budget_left <= 0)
        or not platforms
    )

    ends_at = str(item.get("endDate") or item.get("endsAt") or item.get("deadline") or "").strip() or None
    payout_delay = PAYOUT_DELAY_DAYS
    delay_assumed = True
    if ends_at:
        try:
            end_dt = _aware(datetime.fromisoformat(ends_at.replace("Z", "+00:00")))
            ref_now = _aware(now_dt or datetime.now(timezone.utc))
            days_until_end = max(0, int((end_dt - ref_now).total_seconds() // 86400))
            payout_delay = max(7, days_until_end + 9)
            delay_assumed = False
        except Exception:
            pass

    payout_cfg = item.get("payoutConfig") if isinstance(item.get("payoutConfig"), dict) else {}
    cap_cents = _parse_float_opt(payout_cfg.get("creatorEarningsCapCents"))
    creator_cap_usd = round(cap_cents / 100.0, 2) if cap_cents and cap_cents > 0 else None
    max_clip = _parse_float_opt(item.get("maxPayoutPerClip") or item.get("maxEarningsPerClip")) or MAX_PAYOUT_PER_CLIP

    reserves_summary = {p: info["status"] for p, info in reserves.items()}
    inputs: dict[str, Any] = {
        "signed_in": True,
        "detail": True,
        "status": "locked" if is_locked else (status_id or "active"),
        "is_locked": is_locked,
        "enrolled": enrolled,
        "budget_assumed": budget_total is None,
        "budget_left": budget_left,
        "pool_status": pool_status or None,
        "reserves": reserves_summary,
        "closed_reserve_platforms": closed_reserve_platforms,
        "restrictions": restrictions,
        "creator_preferences": creator_prefs or None,
        "creator_earnings_cap_usd": creator_cap_usd,
        "delay_assumed": delay_assumed,
        "payout_type": "cpm",
        "fee": FEE,
        "brand": brand,
        "organization": brand,
        "campaign_type": str(item.get("type") or "").strip().lower() or None,
        "visibility": visibility or None,
        "service_model": str(item.get("serviceModel") or "").strip().lower() or None,
        "require_fresh_profile": bool(req_social.get("requireFreshProfile")),
        "subtitles_required": bool(req_subs.get("required")),
        "logo_urls": logo_urls,
        "audio_links": audio_links,
        "disclosure_tags": disclosure_tags,
        "disclosure_modes": disclosure_modes,
        "platform_mentions": platform_mentions,
        "mandatory_caption_lines": mandatory_caption_lines,
        "forbids_extra_hashtags": forbids_extra_hashtags,
        "on_screen_text": text_on_screen,
        "caption_guidance": caption_guide,
    }

    score_factors: dict[str, Any] = {
        "vyro_id": vyro_id,
        "slug": slug,
        "vyro_signed": True,
        "vyro_enrolled": enrolled,
        **({"site_joined": enrolled} if says_enrolled else {}),
        "vyro_reserves": reserves_summary,
        "vyro_restrictions": restrictions,
        "disclosure_tags": disclosure_tags,
        "disclosure_modes": disclosure_modes,
        "platform_mentions": platform_mentions,
        "mandatory_caption_lines": mandatory_caption_lines,
        "forbids_extra_hashtags": forbids_extra_hashtags,
        "on_screen_text": text_on_screen,
        "caption_guidance": caption_guide,
        "inputs": inputs,
    }

    return Campaign(
        id=f"vyro-{slug}",
        source="vyro",
        url=f"{BASE_URL}/campaigns/{slug}",
        title=title,
        kind=_kind(title),
        platforms=platforms,
        cpm_by_platform=cpm_by_platform,
        max_payout_per_clip=max_clip,
        min_views=min_views,
        budget_total=budget_total if budget_total is not None else ASSUMED_BUDGET_USD,
        budget_spent=budget_spent if budget_spent is not None else 0.0,
        ends_at=ends_at,
        payout_delay_days=payout_delay,
        requires_application=requires_application,
        brief_text=clean_brief,
        required_tags=req_tags,
        required_mentions=req_mentions,
        min_length_s=min_length_s,
        max_length_s=max_length_s,
        source_footage_urls=footage_urls,
        fetched_at=now_iso,
        score_factors=score_factors,
    )


def _is_paused_or_stopped(conn: sqlite3.Connection, cfg: Any, now_dt: datetime) -> str | None:
    if getattr(cfg, "paused", False):
        return "paused"
    pause_file = getattr(cfg, "pause_file", None)
    if pause_file is not None:
        try:
            if pause_file.exists():
                return "paused"
        except Exception:
            pass
    block_hours = float(getattr(cfg, "block_hours", 48.0) or 48.0)
    if db.blocked_until(conn, ACCOUNT_KEY, block_hours, now=now_dt) is not None:
        return "marketplace_stopped"
    if session_keepalive.needs_login_cooldown_remaining(conn, "vyro", now=now_dt) > 0.0:
        return "needs_login_cooldown"
    return None


def _is_signed_in(conn: sqlite3.Connection, cfg: Any) -> bool:
    try:
        rec = connections._get(conn, cfg, "vyro")
        return str(getattr(rec, "status", "") or "").strip().lower() == "connected"
    except Exception:
        return False


def signed_read_skip_reason(
    conn: sqlite3.Connection | None,
    cfg: Any,
    *,
    now: datetime | None = None,
) -> str | None:
    """Return None when a signed-in Vyro catalog read is allowed right now, else the skip reason."""
    if conn is None or cfg is None:
        return "no_context"
    now_dt = _aware(now or datetime.now(timezone.utc))
    if not fairrules.marketplace_on(conn, "vyro"):
        return "marketplace_off"
    stopped = _is_paused_or_stopped(conn, cfg, now_dt)
    if stopped:
        return stopped
    if not _is_signed_in(conn, cfg):
        return "not_signed_in"
    stop_until = db.kv_time(conn, SIGNED_STOP_UNTIL_KEY)
    if stop_until is not None and now_dt < _aware(stop_until):
        return "cooldown_24h"
    last_at = db.kv_time(conn, SIGNED_LAST_READ_KEY)
    if last_at is not None and (now_dt - _aware(last_at)).total_seconds() < SIGNED_CATALOG_INTERVAL_S:
        return "interval_6h"
    return None


def _record_signed_stop(conn: sqlite3.Connection, now_dt: datetime, status_code: int, path: str) -> None:
    until = (now_dt + timedelta(seconds=SIGNED_CATALOG_COOLDOWN_S)).isoformat(timespec="seconds")
    db.kv_set(conn, SIGNED_STOP_UNTIL_KEY, until)
    db.kv_set(conn, SIGNED_STOP_REASON_KEY, f"HTTP {status_code} on {path}")


def _extract_catalog_items(body: Any) -> list[dict[str, Any]] | None:
    if isinstance(body, dict):
        body = next((body[k] for k in ("data", "campaigns", "items") if isinstance(body.get(k), list)), None)
    if isinstance(body, list):
        return body if all(isinstance(item, dict) and (item.get("slug") or item.get("id") or item.get("_id"))
                           for item in body) else None
    return None


def _catalog_complete(body: Any, count: int) -> bool:
    meta = body.get("meta") if isinstance(body, dict) else None
    if not isinstance(meta, dict):
        return True
    items = meta.get("items")
    total = items.get("totalItems") if isinstance(items, dict) else None
    if type(total) is int:
        return total == count
    page = meta.get("page")
    return not isinstance(page, dict) or (not page.get("next") and page.get("current", 1) == 1)


def read_signed_catalog(
    conn: sqlite3.Connection | None,
    cfg: Any,
    *,
    client: Any = None,
    now: datetime | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    listing_coverage: Callable[[bool], None] | None = None,
) -> list[Campaign] | None:
    """Perform at most one signed-in Vyro catalog read (<= 2 requests: `/social-accounts/me` + `/catalog/campaigns`).

    Returns parsed `list[Campaign]` on success, or `None` when skipped, busy, stopped, or failed. Never raises.
    """
    now_dt = _aware(now or datetime.now(timezone.utc))
    now_iso = now_dt.isoformat(timespec="seconds")
    if signed_read_skip_reason(conn, cfg, now=now_dt) is not None:
        return None
    assert conn is not None

    lock_cm = (
        B.browser_locks(cfg.home, ACCOUNT_KEY, wait_seconds=0)
        if client is None and getattr(cfg, "home", None) is not None
        else nullcontext()
    )
    owned: Any = None
    try:
        with lock_cm:
            api, owned, _pace = submit_vyro.build_vyro_client(cfg, client, sleep_fn=sleep_fn)
            if api is None:
                return None

            # Request 1 of max 2: active linked accounts.
            st_acc, acc_body = api.request_json("GET", submit_vyro.SOCIAL_ACCOUNTS_PATH)
            if st_acc in (401, 403, 429):
                _record_signed_stop(conn, now_dt, st_acc, submit_vyro.SOCIAL_ACCOUNTS_PATH)
                return None
            if 200 <= st_acc < 300:
                submit_vyro.note_linked(conn, acc_body, now_iso=now_iso)

            # Request 2 of max 2: full signed-in catalog.
            st_cat, cat_body = api.request_json("GET", CATALOG_PATH)
            if st_cat in (401, 403, 429):
                _record_signed_stop(conn, now_dt, st_cat, CATALOG_PATH)
                return None
            if not (200 <= st_cat < 300):
                return None

            items = _extract_catalog_items(cat_body)
            db.kv_set(conn, SIGNED_LAST_READ_KEY, now_iso)
            if items is None:
                return None
            campaigns = [campaign_from_catalog_item(item, now_iso, now_dt=now_dt) for item in items]
            if listing_coverage is not None:
                listing_coverage(_catalog_complete(cat_body, len(items)))
            return campaigns
    except (TimeoutError, B.ProfileBusy, B.LockBusy):
        return None
    except Exception:
        return None
    finally:
        if owned is not None:
            try:
                owned.close()
            except Exception:
                pass


def _single_request(fn: Any, url: str) -> Any:
    """Call `fn(url)` with `retries=0` when supported so Vyro stays at one light read per run."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}
    if "retries" in params:
        return fn(url, retries=0)
    return fn(url)


class VyroAdapter:
    name = "vyro"

    def _record_listing_coverage(self, complete: bool) -> None:
        self.last_listing_complete = complete

    def fetch(self, ctx: ScoutContext) -> list[Campaign]:
        self.last_listing_complete = False
        try:
            signed_camps = read_signed_catalog(
                ctx.conn, ctx.cfg, now=ctx.now, listing_coverage=self._record_listing_coverage,
            )
        except Exception as e:
            log(ctx, "warn", f"vyro signed catalog read failed: {e}")
            signed_camps = None
        if signed_camps is not None:
            log(
                ctx,
                "info",
                "vyro signed catalog",
                campaigns=len(signed_camps),
                open=sum(1 for c in signed_camps if not (c.score_factors.get("inputs") or {}).get("is_locked")),
            )
            return signed_camps

        try:
            html = _single_request(ctx.client.get_text, LIST_URL)
        except Exception as e:
            log(ctx, "warn", f"vyro list fetch failed: {e}")
            return []
        cards = parse_listing(html)
        if not cards:
            log(ctx, "info", "vyro: no public listing readable without login, returning []")
            return []
        camps = [campaign_from_card(c, ctx.now_iso) for c in cards]
        log(
            ctx,
            "info",
            "vyro list",
            cards=len(cards),
            locked=sum(1 for c in cards if c["locked"]),
            unknown_icons=sum(c["unknown_icons"] for c in cards),
        )
        return camps
