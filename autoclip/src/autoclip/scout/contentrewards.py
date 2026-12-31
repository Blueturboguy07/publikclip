"""Content Rewards adapter: public pages only (never /api/).

Page structure (read 2026-11-25, see fixtures/):
  * Listing pages (`/c/discover`, `/c/discover/clipping|ugc|tiktok`) are Next.js
    server-rendered. They carry (a) a JSON-LD `ItemList` of about 53 campaign URLs
    and (b) the React Server Component flight stream
    (`self.__next_f.push([1,"..."])`) holding the dehydrated react-query state, whose
    `["discover","feed",...]` queries contain one card per campaign (about 100 per page):
    budget total/spent, rate, platforms, requiresApplication, description, type.
  * Campaign pages (`/c/campaigns/<uuid>`) carry in the same flight stream a
    `["campaigns","detail",<id>]` query: per-platform `payoutModel` (rate, minPayout,
    maxPayout in cents), `configuration.budget`, `metrics.budgetSpentCents`,
    `minClipViews`, `requiresApplication`, `status`, `type` (cpm | pool | perPost |
    retainer) and, on some campaigns, public `configuration.content.guidelines`.
    JSON-LD there holds only name, description, provider.
  * `sitemap.xml` lists every campaign URL with `lastmod`, most recently modified first.
  * In the flight stream a literal "$" is escaped as "$$"; "$undefined" is null and
    "$18:props:..." strings are back-references to another query (treated as missing).
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from typing import Any, Iterable
from urllib.parse import urlparse

from ..types import Campaign
from .base import ScoutContext

BASE = "https://contentrewards.com"
LISTING_PATHS = ("/c/discover", "/c/discover/clipping", "/c/discover/ugc", "/c/discover/tiktok")
SITEMAP_URL = f"{BASE}/sitemap.xml"
SOURCE = "contentrewards"

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', re.S)
_REF_RE = re.compile(r"^\$(?:\d+|[A-Za-z]{1,2}[0-9a-f]*)(?::.*)?$")
_URL_RE = re.compile(r"(?:https?://|(?<![\w/@.])(?:www\.)?(?:youtube\.com|youtu\.be|twitch\.tv|tiktok\.com|instagram\.com|x\.com|twitter\.com|drive\.google\.com|dropbox\.com)/)[^\s)>\]\"']+", re.I)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def campaign_url(cid: str) -> str:
    return f"{BASE}/c/campaigns/{cid}"


# ---------------------------------------------------------------- flight stream

def flight_text(html: str) -> str:
    """Concatenate the decoded `self.__next_f.push` string chunks."""
    parts = []
    for m in _PUSH_RE.finditer(html):
        try:
            parts.append(json.loads('"' + m.group(1) + '"'))
        except json.JSONDecodeError:
            continue
    return "".join(parts)


def _clean(o: Any) -> Any:
    """Undo RSC escaping: "$$x" -> "$x", "$undefined" -> None, back-references -> None."""
    if isinstance(o, str):
        if o == "$undefined":
            return None
        if o.startswith("$$"):
            return o[1:]
        if o.startswith("$") and _REF_RE.match(o):
            return None
        return o
    if isinstance(o, list):
        return [_clean(x) for x in o]
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    return o


def dehydrated_queries(html: str) -> list[dict[str, Any]]:
    """All react-query dehydrated queries found in the flight stream (best effort)."""
    s = flight_text(html)
    dec = json.JSONDecoder()
    out: list[dict[str, Any]] = []
    for m in re.finditer(r'\{"dehydratedAt":', s):
        try:
            obj, _ = dec.raw_decode(s, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "queryKey" in obj:
            out.append(obj)
    return out


def _qdata(q: dict[str, Any]) -> Any:
    return (q.get("state") or {}).get("data")


def _listing_complete(html: str) -> bool:
    feeds = [
        _qdata(q) for q in dehydrated_queries(html)
        if isinstance(q["queryKey"], list) and q["queryKey"][:1] == ["discover"]
    ]
    for feed in feeds:
        pages = feed.get("pages") if isinstance(feed, dict) else None
        if not isinstance(pages, list) or not pages or not isinstance(pages[-1], dict):
            return False
        if pages[-1].get("nextCursor") or not isinstance(pages[-1].get("campaigns"), list):
            return False
    return bool(feeds)


def parse_listing_cards(html: str) -> list[dict[str, Any]]:
    """Discover-feed cards from a listing page, deduplicated by campaign id."""
    cards: dict[str, dict[str, Any]] = {}
    for q in dehydrated_queries(html):
        key = q.get("queryKey")
        if not (isinstance(key, list) and key[:1] == ["discover"]):
            continue
        data = _qdata(q) or {}
        for page in data.get("pages", []) if isinstance(data, dict) else []:
            for card in (page or {}).get("campaigns", []):
                if isinstance(card, dict) and card.get("id"):
                    cards.setdefault(card["id"], _clean(card))
    # Also scan for card objects directly: some listing pages ship their feed outside a
    # parsable dehydrated query. Card keys are alphabetical, so "availableBudgetRaw" is first.
    s = flight_text(html)
    dec = json.JSONDecoder()
    for m in re.finditer(r'\{"availableBudgetRaw"', s):
        try:
            obj, _ = dec.raw_decode(s, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("id"):
            cards.setdefault(obj["id"], _clean(obj))
    return list(cards.values())


def parse_jsonld_item_urls(html: str) -> list[str]:
    """Campaign URLs from the JSON-LD ItemList of a listing page, in order."""
    urls: list[str] = []
    for m in re.finditer(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S):
        try:
            d = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        for node in d.get("@graph", [d]) if isinstance(d, dict) else []:
            if isinstance(node, dict) and node.get("@type") == "ItemList":
                for it in node.get("itemListElement", []):
                    u = it.get("url") if isinstance(it, dict) else None
                    if u:
                        urls.append(u.split("?")[0])
    return urls


def parse_sitemap_campaign_ids(xml: str) -> list[str]:
    """Campaign ids in sitemap order (the sitemap lists most recently modified first)."""
    return list(dict.fromkeys(re.findall(rf"<loc>{re.escape(BASE)}/c/campaigns/({_UUID})</loc>", xml)))


def parse_detail(html: str) -> dict[str, Any] | None:
    """The `["campaigns","detail",id]` payload of a campaign page, or None."""
    for q in dehydrated_queries(html):
        key = q.get("queryKey")
        if isinstance(key, list) and key[:2] == ["campaigns", "detail"]:
            data = _qdata(q)
            if isinstance(data, dict):
                return _clean(data)
    return None


def _requirement_of(rec: Any) -> dict[str, Any] | None:
    cfg = rec.get("configuration") if isinstance(rec, dict) else None
    req = cfg.get("requirement") if isinstance(cfg, dict) else None
    return req if isinstance(req, dict) else None


def _pre_approval_of(rec: Any) -> bool:
    req = _requirement_of(rec)
    return req is not None and req.get("preApproval") is True


def _has_flag_key(rec: Any) -> bool:
    req = _requirement_of(rec)
    return req is not None and "preApproval" in req


def _own_records(o: Any, cid: str, depth: int = 0) -> Iterable[dict[str, Any]]:
    """Dicts inside `o` whose id is `cid` and that carry a configuration record."""
    if depth > 12:
        return
    if isinstance(o, dict):
        if o.get("id") == cid and isinstance(o.get("configuration"), dict):
            yield o
        for v in o.values():
            yield from _own_records(v, cid, depth + 1)
    elif isinstance(o, list):
        for v in o:
            yield from _own_records(v, cid, depth + 1)


_PUSH_LOOSE_RE = re.compile(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', re.S)
_RAW_SCAN_TRIES = 600


def _raw_texts(html: str) -> list[str]:
    """The page text in the forms its embedded data may take: the decoded flight chunks, the page with its
    backslash-escaped quotes unescaped, and the page as it is."""
    out: list[str] = []
    chunks = []
    for m in _PUSH_LOOSE_RE.finditer(html):
        try:
            chunks.append(json.loads('"' + m.group(1) + '"'))
        except json.JSONDecodeError:
            continue
    if chunks:
        out.append("".join(chunks))
    if '\\"' in html:
        out.append(html.replace('\\"', '"'))
    out.append(html)
    return out


def _raw_own_records(html: str, cid: str) -> Iterable[dict[str, Any]]:
    """Objects in the raw page text whose id is exactly `cid`: found by the exact `"id":"<cid>"` marker (the closing
    quote keeps cr-1 apart from cr-10), then the nearest enclosing object that decodes and has that id itself."""
    dec = json.JSONDecoder()
    marker = re.compile(r'"id"\s*:\s*"' + re.escape(cid) + '"')
    for text in _raw_texts(html):
        for m in marker.finditer(text):
            pos, tries = m.start(), 0
            while pos > 0 and tries < _RAW_SCAN_TRIES:
                pos = text.rfind("{", 0, pos)
                if pos < 0:
                    break
                tries += 1
                try:
                    obj, end = dec.raw_decode(text, pos)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and end > m.start() and obj.get("id") == cid:
                    yield _clean(obj)
                    break


def parse_pre_approval(detail: Any, campaign_id: str, html: str = "") -> bool:
    """True when the campaign's OWN record (the one whose id is exactly `campaign_id`) says
    configuration.requirement.preApproval is exactly true: the brand must approve a draft before posting.
    Missing or any other value is False. The decoded detail payload is read first (its id must equal the campaign id,
    or be absent); when it does not carry the key, the raw page text is scanned for the record with exactly this
    campaign's id and the flag is read from that record only. Records of other campaigns never count, and no wording
    ("draft", draftCaptionRequired) is matched."""
    cid = str(campaign_id)
    if isinstance(detail, dict):
        rec_id = detail.get("id")
        if (rec_id is None or rec_id == cid) and _has_flag_key(detail):
            return _pre_approval_of(detail)
        for rec in _own_records(detail, cid):
            if _has_flag_key(rec):
                return _pre_approval_of(rec)
    if html:
        for q in dehydrated_queries(html):
            for rec in _own_records(_qdata(q), cid):
                if _has_flag_key(rec):
                    return _pre_approval_of(_clean(rec))
        for rec in _raw_own_records(html, cid):
            if _has_flag_key(rec):
                return _pre_approval_of(rec)
    return False


def parse_jsonld_service(html: str) -> dict[str, Any]:
    """name, description, provider from the campaign page JSON-LD Service node."""
    for m in re.finditer(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S):
        try:
            d = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        for node in d.get("@graph", []) if isinstance(d, dict) else []:
            if isinstance(node, dict) and node.get("@type") == "Service":
                return {"name": node.get("name"), "description": node.get("description"),
                        "provider": (node.get("provider") or {}).get("name")}
    return {}


# ---------------------------------------------------------------- field helpers

def _usd(cents: Any) -> float | None:
    try:
        return round(float(cents) / 100.0, 2)
    except (TypeError, ValueError):
        return None


def _iso_ms(ms: Any) -> str | None:
    try:
        return datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return None


def find_urls(text: str) -> list[str]:
    out = []
    for m in _URL_RE.finditer(text or ""):
        u = m.group(0).rstrip(".,;:!?")
        if not u.startswith("http"):
            u = "https://" + u
        out.append(u)
    return list(dict.fromkeys(out))


def find_tags(text: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"(?<![\w&/])#[A-Za-z][A-Za-z0-9_]{1,40}", text or "")))


def find_mentions(text: str) -> list[str]:
    ms = re.findall(r"(?<![\w./@])@[A-Za-z0-9_][A-Za-z0-9_.]{1,30}", text or "")
    return list(dict.fromkeys(m.rstrip(".") for m in ms))


def parse_end_date(text: str, today: date | None = None) -> str | None:
    """Heuristic: 'ending 21st of December', 'ends Dec 21', 'through December 21'. None if absent."""
    today = today or date.today()
    t = text or ""
    pats = [
        r"(?:ends?|ending|ended|closes?|closing|until|through|deadline)[^.\n]{0,25}?\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([A-Za-z]{3,9})\b",
        r"(?:ends?|ending|closes?|closing|until|through|deadline)[^.\n]{0,25}?\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b",
    ]
    for i, pat in enumerate(pats):
        m = re.search(pat, t, re.I)
        if not m:
            continue
        day, mon = (m.group(1), m.group(2)) if i == 0 else (m.group(2), m.group(1))
        mon_n = _MONTHS.get(mon[:3].lower())
        if not mon_n:
            continue
        try:
            d = date(today.year, mon_n, int(day))
        except ValueError:
            continue
        if (today - d).days > 180:
            d = date(today.year + 1, mon_n, int(day))
        return datetime(d.year, d.month, d.day, 23, 59, tzinfo=timezone.utc).isoformat(timespec="seconds")
    return None


def infer_kind(content_type_ids: Iterable[str], title: str, category: str, text: str) -> str:
    ids = {str(x).lower() for x in content_type_ids}
    blob = f"{title} {category}".lower()
    # Content type ids come as "ugc", "ugc-with-face", "ugc-faceless". A description that asks for UGC (and never
    # for clips) is a make-your-own-video campaign too: it needs filming, not cutting of provided footage.
    if any(i.startswith("ugc") for i in ids) or re.search(r"\bugc\b", blob) or \
            (re.search(r"\bugc\b", (text or "").lower()) and not re.search(r"\bclip", f"{blob} {(text or '').lower()}")):
        return "ugc"
    if re.search(r"\blogo\b", blob):
        return "logo"
    if re.search(r"\bapp\b|slideshow", blob) or "app_promo" in ids:
        return "app_promo"
    if "music" in blob or re.search(r"\b(song|tour|album|concert|performance)\b", blob):
        return "music"
    return "clipping"


# ---------------------------------------------------------------- Campaign builders

_PTYPE_MAP = {"cpm": "cpm", "pool": "pool", "perpost": "perPost", "per_post": "perPost", "retainer": "retainer"}


def _ptype(t: Any) -> str:
    return _PTYPE_MAP.get(str(t or "cpm").replace("-", "_").lower(), str(t))


def campaign_from_card(card: dict[str, Any], now_iso: str) -> Campaign:
    """Build a Campaign from a discover-feed card. Rates are approximate (one rate for all platforms)."""
    cid = card["id"]
    ptype = _ptype(card.get("type"))
    platforms = [p for p in card.get("platforms", []) if p]
    rate = card.get("payoutSortRaw")
    cpm = {p: float(rate) for p in platforms} if ptype == "cpm" and rate else {}
    desc = card.get("description") or ""
    cap = _usd(card.get("maxPayoutCents"))
    inputs = {
        "payout_type": ptype, "detail": False, "rate_source": "card",
        "category": card.get("category"), "organization": card.get("brand"),
        "org_verified": card.get("isVerified"), "launched_at": _iso_ms(card.get("launchedAtMs")),
        "submission_count": card.get("submissionCountRaw"), "creator_count": card.get("creatorCountRaw"),
        "grouped": bool(card.get("group")), "status": "active",
    }
    if ptype == "perPost":
        inputs["flat_per_post_usd"] = _flat_from_card(card)
    if ptype == "pool":
        inputs["pool_usd"] = _usd(card.get("poolCents"))
    brief = desc
    return Campaign(
        id=cid, source=SOURCE, url=campaign_url(cid), title=card.get("title") or "",
        kind=infer_kind([], card.get("title") or "", card.get("category") or "", desc),
        platforms=platforms, cpm_by_platform=cpm, min_views=0, max_payout_per_clip=cap,
        budget_total=_f(card.get("budgetTotalRaw")), budget_spent=_f(card.get("budgetSpentRaw")),
        ends_at=parse_end_date(desc), requires_application=bool(card.get("requiresApplication")),
        brief_text=brief, source_footage_urls=find_urls(brief),
        required_tags=find_tags(brief), required_mentions=find_mentions(brief),
        payout_delay_days=None, fetched_at=now_iso, score_factors={"inputs": inputs},
        min_engagement_pct=min_eng,
    )


def _f(x: Any) -> float | None:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def _flat_from_card(card: dict[str, Any]) -> float | None:
    label = str(card.get("amountLabel") or "")
    m = re.search(r"(\d[\d,]*\.?\d*)", label)
    return float(m.group(1).replace(",", "")) if m else None


def campaign_from_detail(detail: dict[str, Any], now_iso: str, card: dict[str, Any] | None = None) -> Campaign:
    """Build a Campaign from a campaign-page `detail` payload (optionally merged with its card)."""
    cid = detail["id"]
    cfg = detail.get("configuration") or {}
    content = cfg.get("content") or {}
    ptype = _ptype(detail.get("type"))
    metrics = detail.get("metrics") or {}
    pm = cfg.get("payoutModel") or []
    cpm: dict[str, float] = {}
    min_pay: dict[str, float] = {}
    max_pay: dict[str, float] = {}
    flat: float | None = None
    for row in pm:
        p = row.get("platform")
        if not p:
            continue
        if row.get("rate") is not None and ptype == "cpm":
            cpm[p] = round(float(row["rate"]) / 100.0, 4)
        if row.get("minPayout") is not None:
            min_pay[p] = _usd(row["minPayout"]) or 0.0
        if row.get("maxPayout") is not None:
            max_pay[p] = _usd(row["maxPayout"]) or 0.0
        if ptype == "perPost" and row.get("amount") is not None:
            flat = _usd(row["amount"])
    platforms = [row["platform"] for row in pm if row.get("platform")] or (card or {}).get("platforms", [])
    guidelines = content.get("guidelines") or ""
    desc = detail.get("description") or ""
    brief = desc if not guidelines else f"{desc}\n\nGuidelines:\n{guidelines}"
    org = detail.get("organization") or {}
    cat_names = [c.get("name") for c in content.get("contentCategories", []) if isinstance(c, dict)]
    type_ids = [c.get("id") for c in content.get("contentTypes", []) if isinstance(c, dict)]
    title = detail.get("name") or (card or {}).get("title") or ""
    category = (cat_names[0] if cat_names else None) or (card or {}).get("category") or ""
    budget_total = _usd(cfg.get("budget"))
    if budget_total is None and card:
        budget_total = _f(card.get("budgetTotalRaw"))
    spent = _usd(metrics.get("budgetSpentCents"))
    if spent is None and card:
        spent = _f(card.get("budgetSpentRaw"))
    max_all = max(max_pay.values()) if max_pay else None
    min_views = int(cfg.get("minClipViews") or 0)
    inputs = {
        "payout_type": ptype, "detail": True, "rate_source": "detail",
        "category": category, "organization": org.get("name"), "org_verified": org.get("verified"),
        "launched_at": detail.get("launchDate"), "status": detail.get("status"),
        "status_reason": detail.get("statusReason"), "fee_schedule": detail.get("feeSchedule"),
        "min_payout_usd_by_platform": min_pay, "max_payout_usd_by_platform": max_pay,
        "min_clip_views": min_views, "min_creator_views": cfg.get("minCreatorViews"),
        "creator_count": metrics.get("creatorCount"), "approved_submissions": metrics.get("approvedSubmissionCount"),
        "total_views": metrics.get("totalViews"), "guidelines_public": bool(guidelines),
        "oauth_required": (cfg.get("requirement") or {}).get("oauthRequired"),
        "grouped": bool((card or {}).get("group")),
        "content_types": [str(t) for t in type_ids if t],
    }
    if flat is not None:
        inputs["flat_per_post_usd"] = flat
    if cfg.get("maxSubmissionsPerUser"):
        inputs["max_submissions_per_user"] = cfg.get("maxSubmissionsPerUser")
    from .. import compliance as _comp

    min_eng = _comp.extract_min_engagement_pct(brief, cfg if isinstance(cfg, dict) else None)
    if min_eng is not None:
        inputs["min_engagement_pct"] = min_eng
        inputs["min_engagement_source"] = "page"
    cur = detail.get("currency") or cfg.get("currency") or (detail.get("organization") or {}).get("currency")
    if cur:
        inputs["currency"] = str(cur)
    return Campaign(
        id=cid, source=SOURCE, url=campaign_url(cid), title=title,
        kind=infer_kind(type_ids, title, category, brief), platforms=platforms,
        cpm_by_platform=cpm, min_views=min_views, max_payout_per_clip=max_all,
        budget_total=budget_total, budget_spent=spent, ends_at=parse_end_date(brief),
        requires_application=bool(detail.get("requiresApplication")),
        brief_text=brief, source_footage_urls=find_urls(brief),
        required_tags=find_tags(guidelines or desc), required_mentions=find_mentions(guidelines or desc),
        payout_delay_days=None, fetched_at=now_iso, score_factors={"inputs": inputs},
    )


def _worth_refetching(c: Campaign, now: datetime | None = None) -> bool:
    """A stored campaign is worth another page read unless it is over (not active, or past its end date)."""
    inputs = (c.score_factors or {}).get("inputs") or {}
    if inputs.get("status") not in (None, "active"):
        return False
    if c.ends_at:
        try:
            end = datetime.fromisoformat(c.ends_at.replace("Z", "+00:00"))
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            if end <= (now or datetime.now(timezone.utc)):
                return False
        except ValueError:
            pass
    return True


def pick_sitemap_extras(ids: list[str], on_listing: set[str], known: set[str], fresh: dict[str, Campaign],
                        stored: dict[str, Campaign], limit: int, cfg: Any = None) -> list[str]:
    """Which sitemap campaigns get a page read this run, at most `limit`, in this order:
      1. stored campaigns whose title, category, kind or brief fits an active account's niche and whose 6 h detail
         cache has expired (the sitemap carries only uuids, no slug, so only stored ones can be judged in-lane);
      2. campaigns never seen, in sitemap order (most recently modified first);
      3. other stored campaigns that are still live and whose cache expired.
    Campaigns on a listing page, fresh in the cache, or already over are skipped."""
    from .. import niche as nichemod

    try:
        accounts = list(cfg.active_accounts())
    except Exception:
        accounts = []
    in_lane: list[str] = []
    unseen: list[str] = []
    other: list[str] = []
    for i in ids:
        if i in on_listing or i in fresh:
            continue
        c = stored.get(i)
        if c is None:
            if i not in known:
                unseen.append(i)
            continue
        if not _worth_refetching(c):
            continue
        (in_lane if accounts and nichemod.lane_accounts(accounts, c) else other).append(i)
    return (in_lane + unseen + other)[: max(0, int(limit))]


# ---------------------------------------------------------------- adapter

class ContentRewardsAdapter:
    """Reads public listing, sitemap and campaign pages at 1 request per 3 s."""

    name = SOURCE

    def fetch(self, ctx: ScoutContext) -> list[Campaign]:
        from .base import log

        from ..profit import market

        client, now_iso = ctx.client, ctx.now_iso
        camps: dict[str, Campaign] = {}
        cards: dict[str, dict[str, Any]] = {}

        self.last_listing_complete = False
        listing_complete = True
        # 1. listing pages (cards carry budget, rate, platforms, application flag)
        for path in LISTING_PATHS:
            try:
                html = client.get_text(BASE + path)
            except Exception as e:  # network trouble must not kill the run
                listing_complete = False
                log(ctx, "warn", f"listing fetch failed {path}: {e}")
                if getattr(client, "tripped", None):
                    break
                continue
            listing_complete = listing_complete and _listing_complete(html)
            for card in parse_listing_cards(html):
                cards.setdefault(card["id"], card)
            log(ctx, "info", f"listing {path}", cards=len(cards))
        self.last_listing_complete = listing_complete
        self.last_listed_ids = set(cards)
        for cid, card in cards.items():
            camps[cid] = campaign_from_card(card, now_iso)

        # 2. sitemap: a few campaigns not on any listing page
        extra_ids: list[str] = []
        fresh = ctx.fresh_details()  # id -> Campaign with detail inputs, within TTL
        if ctx.priors.sitemap_extra > 0 and not getattr(client, "tripped", None):
            try:
                ids = parse_sitemap_campaign_ids(client.get_text(SITEMAP_URL))
                extra_ids = pick_sitemap_extras(ids, set(camps), ctx.known_ids, fresh, ctx.stored(SOURCE),
                                                ctx.priors.sitemap_extra, ctx.cfg)
                log(ctx, "info", "sitemap", total=len(ids), extra=len(extra_ids))
            except Exception as e:
                log(ctx, "warn", f"sitemap fetch failed: {e}")

        # 3. detail pages: reuse fresh DB copies, fetch the best-looking rest
        for cid, c in fresh.items():
            if cid in camps:
                camps[cid] = c
        prelim = sorted((c for cid, c in camps.items() if cid not in fresh),
                        key=lambda c: ctx.prelim_score(c), reverse=True)
        want = [c.id for c in prelim if ctx.prelim_score(c) > 0][: ctx.priors.detail_top_n]
        want += [i for i in extra_ids if i not in fresh]
        pages_read = 0
        for cid in want:
            if getattr(client, "tripped", None):
                break
            try:
                html = client.get_text(campaign_url(cid))
            except Exception as e:
                log(ctx, "warn", f"detail fetch failed {cid}: {e}")
                continue
            market.note_page(ctx.conn, cid, html, ctx.now)
            d = parse_detail(html)
            if d is None:
                svc = parse_jsonld_service(html)
                log(ctx, "warn", "no detail payload", id=cid, jsonld=bool(svc))
                continue
            camps[cid] = campaign_from_detail(d, now_iso, cards.get(cid))
            pages_read += 1
        # The returned count is cards plus pages read this run. Detail rows still inside the cache TTL that are not on
        # a listing are neither re-read nor returned (they stay stored, and rescore_all re-scores them), so a run soon
        # after a full one returns far fewer campaigns without skipping anything.
        log(ctx, "info", "coverage", cards=len(cards), detail_pages_read=pages_read, planned=len(want),
            fresh_cached=len(fresh), fresh_cached_not_returned=sum(1 for i in fresh if i not in camps), returned=len(camps))
        # 4. joined campaigns: their own status page is re-read every run, listed or not, accepting or not (campaignstatus)
        if ctx.conn is not None and not getattr(client, "tripped", None):
            from .. import campaignstatus

            campaignstatus.refresh_joined(ctx.conn, ctx.cfg, ctx.now, skip=ctx.status_done, client=client)
        return list(camps.values())
