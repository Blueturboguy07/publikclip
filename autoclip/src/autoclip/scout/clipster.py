"""Clipster adapter: reads the RENDERED public discover pages https://www.clipster.com/discover (never /api).

Live finding (2026-12-09): the site is client-rendered, so a plain HTTP read finds no cards (the 2026-12-01 finding). The
adapter therefore gets rendered HTML through an injectable `render(url) -> str`; the default is a headless browser with
no profile and no login. Real captured pages are the parsing reference: fixtures/clipster_live_*.html.

One scout run: render discover?type=clipping once, parse the cards (a `<button id="discover-campaign-card-<uuid>">`
whose text reads "Clipping · 5d ago <title> $750 Per 1M views $1,387 left"), keep the Clipping ones, then render the
detail URL discover?type=clipping&openedCampaignId=<uuid> of at most MAX_DETAILS (30, read at run time) of them (page
order, a polite pause between requests) and parse the role=dialog: platforms, rate, "Max per post", "$L left of $T", "Posts are paid once
they pass N views", the Requirements and Rules lists and the asset links. A card whose detail was not read this run
(render failed, no dialog, beyond the cap) is NOT returned: no card-only campaigns. The scout never closes a campaign
that a source did not return, so its stored row stays as it was. Any failure of the list render is logged once and the adapter returns [] (the scout run goes on).

Facts from research/campaigns.md 1.3: no follower minimum, payout after campaigns end (reported 2 to 3 weeks; 21 days
used), 5 percent withdrawal fee (reported), posts must stay up 30 days after the end. Submit is by hand for now (there
is no join step on Clipster; submit/stubs.py records the owner step).

The older static-page parser (parse_cards, campaign_from_card, fixtures/clipster_discover.html, which is SYNTHETIC)
stays for the old tests; the live fixtures are the truth.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from ..types import Campaign
from .base import ScoutContext, log
from .contentrewards import infer_kind

SOURCE = "clipster"
BASE = "https://www.clipster.com"
DISCOVER_URL = f"{BASE}/discover"
MIN_VIEWS = 0
FEE = 0.05
CLIPSTER_PAYOUT_DELAY_DAYS = 21
# Cards show no platform list. Clipster accepts TikTok, Instagram and YouTube (research 1.3, no per-card detail), so all
# three are assumed and flagged in inputs.platforms_assumed; the owner sees the real set when joining by hand.
ASSUMED_PLATFORMS = ("instagram", "youtube", "tiktok")

CATEGORIES = {"music", "streamers", "gaming", "movies", "brands", "logo", "ugc", "clipping", "sports", "entertainment"}
_MULT = {"": 1.0, "k": 1e3, "m": 1e6}
_AMOUNT = r"\$\s*([\d,]+(?:\.\d+)?)\s*([KkMm]?)"
_RATE_RE = re.compile(_AMOUNT + r"\s*per\s*1\s*m\s*views?", re.I)
_LEFT_RE = re.compile(_AMOUNT + r"\s*left", re.I)
_CTA_RE = re.compile(r"^\s*view\s+campaign\s*$", re.I)


def _usd(num: str, suffix: str) -> float:
    return float(num.replace(",", "")) * _MULT[suffix.lower()]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


def parse_cards(html: str) -> list[dict[str, Any]]:
    """Cards anchored on their "View campaign" link: category, title, rate_per_1m_usd, left_usd, href. [] when the
    page carries none (client-rendered shell)."""
    soup = BeautifulSoup(html or "", "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    ctas = [e for e in soup.find_all(["a", "button"]) if _CTA_RE.match(e.get_text(" ", strip=True))]
    cards: dict[str, dict[str, Any]] = {}
    for cta in ctas:
        root = cta
        while root.parent is not None and root.parent.name not in ("body", "html", "[document]"):
            siblings = [e for e in root.parent.find_all(["a", "button"]) if _CTA_RE.match(e.get_text(" ", strip=True))]
            if len(siblings) != 1:
                break
            root = root.parent
        tokens = [t.strip() for t in root.get_text("\n").split("\n") if t.strip()]
        text = " ".join(tokens)
        rate = _RATE_RE.search(text)
        left = _LEFT_RE.search(text)
        category = next((t for t in tokens if t.lower() in CATEGORIES), "")
        title = next((t for t in tokens if t != category and "$" not in t and not _CTA_RE.match(t)
                      and not re.match(r"^per\s", t, re.I)), "")
        href = cta.get("href") if cta.name == "a" else None
        if not href:
            link = root.find("a", href=True)
            href = link["href"] if link else None
        if not title and not href:
            continue
        key = (href or "").rstrip("/").split("?")[0] or _slug(title)
        if key in cards:
            continue
        cards[key] = {
            "category": category, "title": title, "href": href,
            "rate_per_1m_usd": _usd(rate.group(1), rate.group(2)) if rate else None,
            "left_usd": _usd(left.group(1), left.group(2)) if left else None,
        }
    return list(cards.values())


def _card_id(card: dict[str, Any]) -> str:
    href = (card.get("href") or "").rstrip("/").split("?")[0]
    tail = href.rsplit("/", 1)[-1] if href else ""
    return f"clipster-{_slug(tail) or _slug(card.get('title') or '')}"


def _card_url(card: dict[str, Any]) -> str:
    href = card.get("href") or ""
    if href.startswith("http"):
        return href
    return BASE + (href if href.startswith("/") else f"/{href}") if href else DISCOVER_URL


def campaign_from_card(card: dict[str, Any], now_iso: str) -> Campaign:
    title = card.get("title") or ""
    category = card.get("category") or ""
    rate_1m = card.get("rate_per_1m_usd")
    kind = infer_kind([], title, category, "")  # the category chip ("Music", "Logo") decides music and logo kinds
    cpm_rate = round(float(rate_1m) / 1000.0, 4) if rate_1m else None
    inputs = {
        "payout_type": "cpm", "detail": False, "rate_source": "card", "category": category,
        "status": "active", "fee": FEE, "rate_per_1m_usd": rate_1m,
        "budget_remaining_usd": card.get("left_usd"), "min_clip_views": MIN_VIEWS,
        "payout_after_campaign_end": True, "payout_delay_assumed": True, "platforms_assumed": True, "budget_public": card.get("left_usd") is not None,
    }
    brief = f"{title} ({category})" if category else title
    return Campaign(
        id=_card_id(card), source=SOURCE, url=_card_url(card), title=title, kind=kind,
        platforms=list(ASSUMED_PLATFORMS), cpm_by_platform={p: cpm_rate for p in ASSUMED_PLATFORMS} if cpm_rate else {},
        min_views=MIN_VIEWS, max_payout_per_clip=None,
        budget_total=None, budget_spent=None, ends_at=None, requires_application=False, brief_text=brief,
        source_footage_urls=[], required_tags=[], required_mentions=[],
        payout_delay_days=CLIPSTER_PAYOUT_DELAY_DAYS, fetched_at=now_iso,
        score_factors={"inputs": {**inputs, "cpm_per_1k_usd": cpm_rate}},
    )


# ------------------------------------------------------------------ live (rendered) pages
LIST_URL = f"{DISCOVER_URL}?type=clipping"
MAX_DETAILS = 30  # detail pages rendered per scout run; read when the adapter runs, so a test can monkeypatch it
DETAIL_PAUSE_S = 3.0  # polite pause before each detail request
RENDER_TIMEOUT_S = 30.0  # wait for cards or the dialog to appear
CARD_ID_PREFIX = "discover-campaign-card-"
_CARD_SELECTOR = f'button[id^="{CARD_ID_PREFIX}"]'
_DIALOG_SELECTOR = '[role="dialog"]'
_PLATFORM_NAMES = {"tiktok": "tiktok", "instagram": "instagram", "youtube": "youtube", "x": "x", "twitter": "x"}

_AMT = r"\$\s*([\d,]+(?:\.\d+)?)"
# "$750 Per 1M views" and "$3 + $1,500 Per post + 1M views" (only the per 1M part counts: the last amount before "per")
_LIVE_RATE_RE = re.compile(r"(?:\$\s*[\d,]+(?:\.\d+)?\s*\+\s*)*" + _AMT + r"\s*per\s+(?:post\s*\+\s*)?1\s*m\s*views?", re.I)
_LIVE_LEFT_RE = re.compile(_AMT + r"\s*left(?!\s+of)", re.I)
_LEFT_OF_RE = re.compile(_AMT + r"\s*left\s+of\s*" + _AMT, re.I)
_MAX_POST_RE = re.compile(r"max\s+per\s+post\s*" + _AMT, re.I)
_MIN_VIEWS_RE = re.compile(r"paid\s+once\s+they\s+pass\s+([\d,]+)\s*views?", re.I)
_META_RE = re.compile(r"^\s*([^·]+?)\s*·\s*(.+?)\s*$")
_WS_RE = re.compile(r"\s+")
_SOCIAL_HOSTS = ("twitter.com", "x.com", "instagram.com", "tiktok.com", "youtube.com", "youtu.be", "facebook.com",
                 "linkedin.com", "threads.net", "reddit.com", "t.me")


def _num(text: str) -> float:
    return float(text.replace(",", ""))


def _norm(text: str) -> str:
    return _WS_RE.sub(" ", text or "").strip()


def _strings(el: Any) -> list[str]:
    """Visible text pieces of an element, svg and script content left out."""
    out = []
    for s in el.find_all(string=True):
        if any(getattr(p, "name", None) in ("svg", "script", "style") for p in s.parents):
            continue
        t = _norm(str(s))
        if t:
            out.append(t)
    return out


def parse_live_cards(html: str) -> list[dict[str, Any]]:
    """Cards of a rendered discover page, anchored on the button id prefix. Each: uuid, category, title, age,
    rate_per_1m_usd, left_usd. Duplicate ids are dropped; page order is kept. [] when the page holds none."""
    soup = BeautifulSoup(html or "", "html.parser")
    cards: dict[str, dict[str, Any]] = {}
    for btn in soup.select(_CARD_SELECTOR):
        uuid = str(btn.get("id") or "")[len(CARD_ID_PREFIX):]
        if not uuid or uuid in cards:
            continue
        tokens = _strings(btn)
        text = " ".join(tokens)
        category = age = title = ""
        for i, t in enumerate(tokens):
            m = _META_RE.match(t)
            if m:
                category, age = m.group(1).strip(), m.group(2).strip()
                title = next((x for x in tokens[i + 1:] if "$" not in x), "")
                break
        if not category:
            m = re.match(r"^\s*([A-Za-z][\w ]*?)\s*·", text)
            category = m.group(1) if m else ""
        rate = _LIVE_RATE_RE.search(text)
        left = _LIVE_LEFT_RE.search(text)
        cards[uuid] = {
            "uuid": uuid, "category": category, "title": title, "age": age,
            "rate_per_1m_usd": _num(rate.group(1)) if rate else None,
            "left_usd": _num(left.group(1)) if left else None,
        }
    return list(cards.values())


def _find_dialog(soup: BeautifulSoup) -> Any:
    dialogs = soup.select(_DIALOG_SELECTOR)
    for d in dialogs:
        if d.select_one("section[aria-label=Earnings]") or re.search(r"per\s+1\s*m\s*views|max\s+per\s+post|\bleft\s+of\b",
                                                                       _norm(d.get_text(" ")), re.I):
            return d
    return None


def _section_lines(dialog: Any, heading: str) -> list[str]:
    for h in dialog.find_all(["h3", "h4"]):
        if _norm(h.get_text(" ")).lower() != heading.lower():
            continue
        box = h.parent
        ul = h.find_next_sibling("ul") or (box.find("ul") if box is not None else None)
        if ul is None:
            return []
        lines = []
        for li in ul.find_all("li", recursive=False) or ul.find_all("li"):
            label = li.find("span")
            lab = _norm(label.get_text()) if label is not None else ""
            full = _norm(li.get_text())
            if lab and label is not None and lab.endswith(":"):
                label.extract()
                body = _norm(li.get_text())
                lines.append(f"{lab} {body}".strip())
            else:
                lines.append(full)
        return [x for x in lines if x]
    return []


def _asset_links(dialog: Any) -> list[str]:
    out: list[str] = []
    for a in dialog.find_all("a", href=True):
        href = str(a["href"]).strip()
        if not re.match(r"^https?://", href, re.I):
            continue  # relative links are clipster pages (rules, terms)
        host = (urlparse(href).hostname or "").lower()
        if host == "clipster.com" or host.endswith(".clipster.com") or host.endswith("clipcdn.com"):
            continue
        if host == "discord.gg" or host.endswith("discord.com") or host.endswith("discordapp.com"):
            continue
        if "clipster" in href.lower() and any(host == h or host.endswith("." + h) for h in _SOCIAL_HOSTS):
            continue  # Clipster's own social links
        if href not in out:
            out.append(href)
    return out


def parse_live_detail(html: str) -> dict[str, Any] | None:
    """The open campaign dialog of a rendered detail page, or None when it holds none. Keys: title, platforms,
    rate_per_1m_usd, max_per_post_usd, left_usd, total_usd, min_views, requirements, rules, assets."""
    soup = BeautifulSoup(html or "", "html.parser")
    dialog = _find_dialog(soup)
    if dialog is None:
        return None
    text = _norm(" ".join(_strings(dialog)))
    title = ""
    for h in dialog.find_all(["h1", "h2"]):
        title = _norm(h.get_text(" "))
        if title:
            break
    platforms: list[str] = []
    earn = dialog.select_one("section[aria-label=Earnings]")
    row = earn.find_previous_sibling() if earn is not None else None
    for t in (_strings(row) if row is not None else []):
        p = _PLATFORM_NAMES.get(t.lower())
        if p and p not in platforms:
            platforms.append(p)
    rate = _LIVE_RATE_RE.search(text)
    mx = _MAX_POST_RE.search(text)
    lo = _LEFT_OF_RE.search(text)
    mv = _MIN_VIEWS_RE.search(text)
    return {
        "title": title, "platforms": platforms,
        "rate_per_1m_usd": _num(rate.group(1)) if rate else None,
        "max_per_post_usd": _num(mx.group(1)) if mx else None,
        "left_usd": _num(lo.group(1)) if lo else None, "total_usd": _num(lo.group(2)) if lo else None,
        "min_views": int(_num(mv.group(1))) if mv else 0,
        "requirements": _section_lines(dialog, "Requirements"), "rules": _section_lines(dialog, "Rules"),
        "assets": _asset_links(dialog),
    }


def detail_url(uuid: str) -> str:
    return f"{LIST_URL}&openedCampaignId={uuid}"


def campaign_from_live(card: dict[str, Any], detail: dict[str, Any] | None, now_iso: str) -> Campaign:
    """One Campaign from a live card plus its parsed detail dialog (None: the card alone)."""
    d = detail or {}
    category = card.get("category") or ""
    title = d.get("title") or card.get("title") or ""
    rate_1m = d.get("rate_per_1m_usd") if d.get("rate_per_1m_usd") else card.get("rate_per_1m_usd")
    cpm = round(float(rate_1m) / 1000.0, 4) if rate_1m else None
    platforms = list(d.get("platforms") or []) if detail else []
    cpm_plats = platforms if detail else list(ASSUMED_PLATFORMS)
    left = d.get("left_usd") if d.get("left_usd") is not None else card.get("left_usd")
    total = d.get("total_usd")
    spent = round(total - d["left_usd"], 2) if total is not None and d.get("left_usd") is not None else None
    min_views = int(d.get("min_views") or 0)
    lines: list[str] = []
    if d.get("requirements"):
        lines += ["Requirements:", *d["requirements"]]
    if d.get("rules"):
        lines += ["Rules:", *d["rules"]]
    url = detail_url(card["uuid"])
    inputs = {
        "payout_type": "cpm", "detail": bool(detail), "rate_source": "detail" if detail else "card",
        "category": category, "status": "active", "fee": FEE, "rate_per_1m_usd": rate_1m,
        "budget_remaining_usd": left, "min_clip_views": min_views,
        "payout_after_campaign_end": True, "payout_delay_assumed": True,
        "platforms_assumed": not detail, "budget_public": left is not None,
    }
    return Campaign(
        id=f"clipster-{card['uuid']}", source=SOURCE, url=url, title=title, kind="clipping",
        platforms=platforms, cpm_by_platform={p: cpm for p in cpm_plats} if cpm else {},
        min_views=min_views, max_payout_per_clip=d.get("max_per_post_usd"),
        budget_total=total, budget_spent=spent, ends_at=None, requires_application=False,
        brief_text="\n".join(lines), source_footage_urls=list(d.get("assets") or []),
        required_tags=[], required_mentions=[],
        payout_delay_days=CLIPSTER_PAYOUT_DELAY_DAYS, fetched_at=now_iso,
        score_factors={"inputs": {**inputs, "cpm_per_1k_usd": cpm}},
    )



PUBLIC_API_BASE = "https://api.clipster.com"
PUBLIC_API_LIST_URL = (
    f"{PUBLIC_API_BASE}/campaigns/public"
    "?limit=50&page=1&include_discord_exclusive=false"
    "&status=CAMPAIGN_STATUS_ACTIVE&type=CAMPAIGN_TYPE_CLIPPING"
    "&sort=-is_popular,-rate_per_one_thousand_views"
)
PUBLIC_API_DETAIL_URL = f"{PUBLIC_API_BASE}/campaigns/public/{{uuid}}"

_CLIPSTER_PLAT_MAP: dict[str, str] = {
    "instagram": "instagram",
    "instagram_reels": "instagram",
    "reels": "instagram",
    "tiktok": "tiktok",
    "youtube": "youtube",
    "youtube_shorts": "youtube",
    "shorts": "youtube",
    "x": "x",
    "twitter": "x",
}

_URL_EXTRACT_RE = re.compile(r'https?://[^\s<>"\)\]]+', re.I)


def _norm_clipster_platforms(raw: Any) -> list[str]:
    out: list[str] = []
    items = raw if isinstance(raw, (list, tuple, set)) else ([raw] if raw else [])
    for item in items:
        if isinstance(item, dict):
            val = str(item.get("platform") or item.get("name") or item.get("id") or "")
        else:
            val = str(item or "")
        key = re.sub(r"^platform_type_|^social_platform_", "", val.strip().lower())
        key = re.sub(r"[^a-z0-9_]", "_", key).strip("_")
        mapped = _CLIPSTER_PLAT_MAP.get(key)
        if not mapped:
            for k, v in _CLIPSTER_PLAT_MAP.items():
                if k in key:
                    mapped = v
                    break
        if mapped and mapped not in out:
            out.append(mapped)
    return out


def _extract_api_asset_links(merged: dict[str, Any], brief_text: str) -> list[str]:
    urls: list[str] = []
    for field_name in ("asset_links", "assets", "footage_links", "source_links", "content_links"):
        raw = merged.get(field_name)
        if isinstance(raw, str) and raw.strip():
            raw = [raw.strip()]
        if isinstance(raw, list):
            for entry in raw:
                cand = ""
                if isinstance(entry, str):
                    cand = entry.strip()
                elif isinstance(entry, dict):
                    cand = str(entry.get("url") or entry.get("link") or entry.get("href") or "").strip()
                if cand and re.match(r"^https?://", cand, re.I):
                    urls.append(cand)
    for m in _URL_EXTRACT_RE.finditer(brief_text or ""):
        urls.append(m.group(0).rstrip(".,;)"))
    clean: list[str] = []
    for u in urls:
        host = (urlparse(u).hostname or "").lower()
        if not host or host == "clipster.com" or host.endswith(".clipster.com") or host.endswith("clipcdn.com"):
            continue
        if host == "discord.gg" or host.endswith("discord.com") or host.endswith("discordapp.com"):
            continue
        if u not in clean:
            clean.append(u)
    return clean


def _extract_caption_reqs(merged: dict[str, Any], brief_text: str) -> tuple[list[str], list[str], str]:
    from .. import compliance

    chunks: list[str] = []
    explicit_tags: list[str] = []
    explicit_mentions: list[str] = []
    cap_req = merged.get("caption_requirements")
    if isinstance(cap_req, str) and cap_req.strip():
        chunks.append(cap_req.strip())
    elif isinstance(cap_req, dict):
        for k in ("text", "description", "requirements", "instructions"):
            if isinstance(cap_req.get(k), str) and cap_req[k].strip():
                chunks.append(cap_req[k].strip())
        for t in cap_req.get("hashtags") or cap_req.get("tags") or []:
            s = str(t).strip()
            if s:
                explicit_tags.append(s if s.startswith("#") else f"#{s}")
        for m in cap_req.get("mentions") or cap_req.get("handles") or []:
            s = str(m).strip()
            if s:
                explicit_mentions.append(s if s.startswith("@") else f"@{s}")
    elif isinstance(cap_req, list):
        for item in cap_req:
            if isinstance(item, str) and item.strip():
                s = item.strip()
                chunks.append(s)
                if s.startswith("#"):
                    explicit_tags.append(s)
                elif s.startswith("@"):
                    explicit_mentions.append(s)
            elif isinstance(item, dict):
                txt = str(item.get("value") or item.get("text") or item.get("tag") or "").strip()
                kind = str(item.get("type") or item.get("kind") or "").strip().lower()
                if txt:
                    chunks.append(txt)
                    if "tag" in kind or "hash" in kind or txt.startswith("#"):
                        explicit_tags.append(txt if txt.startswith("#") else f"#{txt}")
                    elif "mention" in kind or "handle" in kind or txt.startswith("@"):
                        explicit_mentions.append(txt if txt.startswith("@") else f"@{txt}")

    combined_text = "\n".join([x for x in [brief_text, *chunks] if x]).strip()
    parsed_tags, parsed_mentions = compliance.extract_required_tags_and_mentions(combined_text)
    tags = list(dict.fromkeys([*explicit_tags, *parsed_tags]))
    mentions = list(dict.fromkeys([*explicit_mentions, *parsed_mentions]))
    extra_note = "\n".join(chunks)
    return tags, mentions, extra_note


def campaign_from_api(item: dict[str, Any], now_iso: str, detail: dict[str, Any] | None = None) -> Campaign:
    """Build a normalized `Campaign` from Clipster's `/campaigns/public` (+ optional `/campaigns/public/{uuid}`) JSON."""
    from .. import compliance

    merged: dict[str, Any] = dict(item or {})
    if isinstance(detail, dict):
        for k, v in detail.items():
            if v is not None and v != [] and v != {}:
                merged[k] = v

    uuid = str(merged.get("id") or merged.get("uuid") or merged.get("campaign_id") or "").strip()
    title = _norm(str(merged.get("title") or merged.get("name") or ""))
    raw_rate = merged.get("rate_per_one_thousand_views")
    if raw_rate is None and merged.get("rate_per_million_views") is not None:
        raw_rate = float(merged["rate_per_million_views"]) / 1000.0
    cpm = round(float(raw_rate), 4) if raw_rate is not None else None
    rate_1m = round(cpm * 1000.0, 2) if cpm is not None else None

    min_views = int(float(merged.get("minimum_views_for_earnings") or merged.get("min_views") or 0))
    budget_total = float(merged["max_earnings"]) if merged.get("max_earnings") is not None else None
    stats = merged.get("statistics") if isinstance(merged.get("statistics"), dict) else {}
    raw_spent = stats.get("potential_earnings")
    if raw_spent is None:
        raw_spent = stats.get("total_earnings") if stats.get("total_earnings") is not None else merged.get("budget_spent")
    budget_spent = round(float(raw_spent), 2) if raw_spent is not None else (0.0 if budget_total is not None else None)
    left_usd = (
        round(max(0.0, budget_total - budget_spent), 2)
        if budget_total is not None and budget_spent is not None
        else None
    )
    max_per_sub = (
        float(merged["max_earnings_per_submission"])
        if merged.get("max_earnings_per_submission") is not None
        else None
    )
    is_app_only = bool(merged.get("is_application_only"))
    disable_dash = bool(merged.get("disable_dashboard_submissions"))
    min_dur = (
        float(merged["minimum_submission_duration_seconds"])
        if merged.get("minimum_submission_duration_seconds") is not None
        else None
    )
    max_dur = (
        float(merged["maximum_submission_duration_seconds"])
        if merged.get("maximum_submission_duration_seconds") is not None
        else None
    )

    platforms = _norm_clipster_platforms(merged.get("allowed_platforms") or merged.get("platforms"))
    if not platforms:
        platforms = list(ASSUMED_PLATFORMS)

    desc_parts: list[str] = []
    for k in ("description", "brief", "guidelines", "rules", "requirements"):
        val = merged.get(k)
        if isinstance(val, str) and val.strip():
            desc_parts.append(val.strip())
        elif isinstance(val, list):
            desc_parts.extend(str(x).strip() for x in val if str(x).strip())
    base_brief = "\n".join(desc_parts)
    req_tags, req_mentions, cap_note = _extract_caption_reqs(merged, base_brief)
    brief_text = "\n".join([p for p in (base_brief, f"Caption requirements: {cap_note}" if cap_note else "") if p]).strip()
    assets = _extract_api_asset_links(merged, brief_text)

    geo_enabled = bool(merged.get("geo_restrictions_enabled"))
    geo_rules = merged.get("geo_rules") if (geo_enabled or merged.get("geo_rules")) else None

    status_str = "locked" if str(merged.get("status") or "").upper() in ("CAMPAIGN_STATUS_ENDED", "CAMPAIGN_STATUS_PAUSED", "CLOSED", "LOCKED") else "active"
    if disable_dash:
        status_str = "locked"

    inputs: dict[str, Any] = {
        "payout_type": "cpm",
        "detail": True,
        "rate_source": "api",
        "category": "Music" if str(merged.get("category") or "").upper().endswith("_MUSIC") else "Clipping",
        "status": status_str,
        "fee": FEE,
        "rate_per_1m_usd": rate_1m,
        "cpm_per_1k_usd": cpm,
        "budget_remaining_usd": left_usd,
        "min_clip_views": min_views,
        "payout_after_campaign_end": True,
        "payout_delay_assumed": merged.get("ends_at") is None and merged.get("end_date") is None,
        "platforms_assumed": not bool(merged.get("allowed_platforms") or merged.get("platforms")),
        "budget_public": budget_total is not None,
        "disable_dashboard_submissions": disable_dash,
        "geo_restrictions_enabled": geo_enabled,
    }
    if min_dur is not None:
        inputs["min_length_s"] = min_dur
    if max_dur is not None:
        inputs["max_length_s"] = max_dur

    sf: dict[str, Any] = {"inputs": inputs}
    if geo_rules is not None:
        sf["geo_rules"] = geo_rules

    cpm_map = {p: cpm for p in platforms} if cpm is not None else {}
    camp = Campaign(
        id=f"clipster-{uuid}",
        source=SOURCE,
        url=detail_url(uuid),
        title=title,
        kind="clipping",
        platforms=platforms,
        cpm_by_platform=dict(cpm_map),
        min_views=min_views,
        max_payout_per_clip=max_per_sub,
        budget_total=budget_total,
        budget_spent=budget_spent,
        ends_at=str(merged.get("ends_at") or merged.get("end_date") or "") or None,
        requires_application=is_app_only,
        brief_text=brief_text,
        source_footage_urls=assets,
        required_tags=req_tags,
        required_mentions=req_mentions,
        payout_delay_days=CLIPSTER_PAYOUT_DELAY_DAYS,
        fetched_at=now_iso,
        score_factors=sf,
        min_length_s=min_dur,
        max_length_s=max_dur,
    )

    if geo_rules is not None:
        us_rates: dict[str, float] = {}
        for p in platforms:
            eff = compliance.effective_platform_rate_in_country(camp, p, "US")
            if eff is not None:
                us_rates[p] = round(float(eff), 4)
        if us_rates:
            camp.platform_rates_usd = us_rates
            camp.cpm_by_platform = dict(us_rates)
    return camp


def parse_rsc_campaigns(html: str) -> list[dict[str, Any]]:
    """Extract embedded Next.js RSC flight campaign objects if present, falling back to `parse_live_cards`."""
    out: list[dict[str, Any]] = []
    if not html:
        return out
    seen: set[str] = set()
    for m in re.finditer(r'self\.__next_f\.push\(\[\d+,\s*"(.*?)"\]\)', html, re.S):
        try:
            chunk = bytes(m.group(1), "utf-8").decode("unicode_escape", errors="ignore")
        except Exception:
            chunk = m.group(1)
        for obj_m in re.finditer(r'\{[^{}]*"rate_per_one_thousand_views"\s*:[^{}]*\}', chunk):
            try:
                import json as _json
                obj = _json.loads(obj_m.group(0))
            except Exception:
                continue
            uid = str(obj.get("id") or obj.get("uuid") or "").strip()
            if uid and uid not in seen:
                seen.add(uid)
                out.append(obj)
    return out


# ------------------------------------------------------------------ default render: headless browser, no login
def browser_render(url: str) -> str:
    """Open `url` in a plain headless browser (no profile, no login, closed after the call) and return the page HTML
    once the cards or the opened campaign dialog are on the page. Raises on a timeout or a launch failure."""
    from patchright.sync_api import sync_playwright

    timeout_ms = int(RENDER_TIMEOUT_S * 1000)
    want_dialog = "openedCampaignId=" in url
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True, timeout=timeout_ms)
        except Exception:
            browser = p.chromium.launch(headless=True, timeout=timeout_ms)
        try:
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page.set_default_timeout(timeout_ms)
            page.set_default_navigation_timeout(timeout_ms)
            page.goto(url, wait_until="domcontentloaded")
            # "attached", not "visible": the dialog's submit button sits in the DOM but is not reported visible
            page.wait_for_selector(f"{_DIALOG_SELECTOR} section[aria-label=Earnings]" if want_dialog else _CARD_SELECTOR,
                                   state="attached", timeout=timeout_ms)
            page.wait_for_timeout(500)  # let the dialog body settle
            return page.content()
        finally:
            try:
                browser.close()
            except Exception:
                pass


class ClipsterAdapter:
    """Scouts Clipster via public `/campaigns/public` REST JSON when available, falling back to rendered `/discover` HTML."""

    name = SOURCE

    def __init__(self, render: Callable[[str], str] | None = None, sleep: Callable[[float], None] | None = None,
                 max_details: int | None = None, pause_s: float = DETAIL_PAUSE_S) -> None:
        self._custom_render = render is not None
        self.render = render or browser_render
        self.sleep = sleep or time.sleep
        self.max_details = max_details  # None: the module's MAX_DETAILS at run time
        self.pause_s = pause_s
        self.last_listed_ids: set[str] = set()

    def _fetch_public_api(self, ctx: ScoutContext) -> list[Campaign] | None:
        get_json = getattr(ctx.client, "get_json", None) if ctx.client is not None else None
        if self._custom_render or not callable(get_json) or getattr(ctx.client, "tripped", None):
            return None
        try:
            payload = get_json(PUBLIC_API_LIST_URL)
        except Exception as e:
            log(ctx, "warn", f"clipster public api list failed, falling back to html: {e}")
            return None
        items: list[Any] = []
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            for key in ("campaigns", "data", "items", "results"):
                val = payload.get(key)
                if isinstance(val, list):
                    items = val
                    break
                if isinstance(val, dict) and isinstance(val.get("campaigns"), list):
                    items = val["campaigns"]
                    break
        if not items:
            return None

        cap = self.max_details if self.max_details is not None else MAX_DETAILS
        out: list[Campaign] = []
        for idx, raw in enumerate(items):
            if not isinstance(raw, dict):
                continue
            uid = str(raw.get("id") or raw.get("uuid") or raw.get("campaign_id") or "").strip()
            if not uid:
                continue
            ctype = str(raw.get("type") or raw.get("campaign_type") or "CAMPAIGN_TYPE_CLIPPING").upper()
            if "CLIPPING" not in ctype and ctype not in ("", "CLIP"):
                continue
            detail: dict[str, Any] | None = None
            needs_detail = idx < cap and not any(
                k in raw for k in ("asset_links", "caption_requirements", "geo_rules", "description")
            )
            if needs_detail and not getattr(ctx.client, "tripped", None):
                try:
                    d_resp = get_json(PUBLIC_API_DETAIL_URL.format(uuid=uid))
                    if isinstance(d_resp, dict):
                        detail = d_resp.get("campaign") if isinstance(d_resp.get("campaign"), dict) else d_resp
                except Exception as e:
                    log(ctx, "warn", f"clipster public api detail failed for {uid}: {e}")
            out.append(campaign_from_api(raw, ctx.now_iso, detail=detail))
        self.last_listed_ids = {
            c.id for c in out
            if str(((c.score_factors or {}).get('inputs') or {}).get('status') or '') != 'locked'
        }
        log(ctx, "info", "clipster public api", count=len(out))
        return out if out else None

    def fetch(self, ctx: ScoutContext) -> list[Campaign]:
        self.last_listed_ids = set()
        api_out = self._fetch_public_api(ctx)
        if api_out is not None:
            return api_out
        try:
            html = self.render(LIST_URL)
        except Exception as e:
            log(ctx, "warn", f"clipster discover render failed: {e}")
            return []
        try:
            cards = [c for c in parse_live_cards(html) if (c.get("category") or "").strip().lower() == "clipping"]
        except Exception as e:
            log(ctx, "warn", f"clipster discover parse failed: {e}")
            return []
        if not cards:
            log(ctx, "info", "clipster: no clipping cards on the rendered discover page, returning []")
            return []
        self.last_listed_ids = {f"clipster-{c['uuid']}" for c in cards if c.get('uuid')}
        cap = self.max_details if self.max_details is not None else MAX_DETAILS
        out: list[Campaign] = []
        failed = skipped = 0
        for i, card in enumerate(cards):
            if i >= cap:
                skipped += 1  # beyond the cap: not read, so not returned (a campaign is never worked without its requirements)
                continue
            detail = None
            try:
                self.sleep(self.pause_s)
                detail = parse_live_detail(self.render(detail_url(card["uuid"])))
            except Exception as e:
                log(ctx, "warn", f"clipster detail render failed: {card['uuid']}: {e}")
            if detail is None:
                failed += 1  # no detail read this run: the campaign is left out, its stored row is untouched
                continue
            out.append(campaign_from_live(card, detail, ctx.now_iso))
        log(ctx, "info", "clipster discover", cards=len(cards), details=len(out), detail_failed=failed, beyond_cap=skipped)
        return out
