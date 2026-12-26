"""Rule pages a campaign brief links to (for example https://reachclipping.com/Emiru). Many campaigns keep their real
rules there, so the requirements check reads that text too. `links` finds the URLs, `fetch_text` reads one page,
`refresh` keeps the stored copies (kv `rulelinks:<campaign id>`) up to date, `text` and `unread` read the store.
Only `fetch_text` and `refresh` touch the network, and only through the injectable `get`."""

from __future__ import annotations

from collections.abc import Iterable
import html
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlparse

from . import db

RULE_HOSTS = ("reachclipping.com", "docs.google.com", "notion.so", "notion.site")
NOTION_HOSTS = ("notion.so", "notion.site", "notion.com")
NOT_RULE_HOSTS = ("youtube.com", "youtu.be", "instagram.com", "tiktok.com", "twitch.tv", "kick.com", "x.com",
                  "twitter.com", "facebook.com", "discord.gg", "discord.com", "drive.google.com", "dropbox.com", "t.me")
RULE_WORDS = re.compile(r"\b(?:rules|requirements|guidelines|brief|details|instructions)\b", re.I)
MAX_LINKS = 3
MAX_TEXT = 20000
MIN_TEXT = 200
PRIVATE_BELOW = 1000  # a page shorter than this that talks of access codes, sign in and the like is a gate, not rules
_PRIVATE = re.compile(r"access code|password|passcode|is private|restricted|sign in|log in|login", re.I)
OK_TTL = timedelta(hours=24)
UNREADABLE_TTL = timedelta(hours=6)
READ_KEEP = timedelta(days=7)  # a read page whose re-read keeps failing stays read this long
_URL = re.compile(r"https?://[^\s<>\"]+", re.I)
_TRAIL = ".,;:)]!?"
_GDOC = re.compile(r"^https?://docs\.google\.com/document/d/([\w-]+)", re.I)
_PASSWORD = re.compile(r"""type\s*=\s*["']password["']""", re.I)
UA = "Mozilla/5.0 (compatible; autoclip rule reader)"


DOC_PREFIX = "rules_doc:"  # kv rules_doc:<campaign id> = a document found among the footage links, never read


def _parse_url(url: str):
    try:
        parsed = urlparse(url)
        _ = parsed.port
    except ValueError:
        return None
    return parsed


def _host_in(url: str, hosts: tuple[str, ...]) -> bool:
    parsed = _parse_url(url)
    if parsed is None:
        return False
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return any(host == h or host.endswith("." + h) for h in hosts)


def _is_footage_rule_url(url: str) -> bool:
    if any(ch.isspace() for ch in url):
        return False
    parsed = _parse_url(url)
    if parsed is None or parsed.scheme.lower() not in ("http", "https"):
        return False
    if _host_in(url, NOT_RULE_HOSTS) or not _host_in(url, RULE_HOSTS + NOTION_HOSTS):
        return False
    if _host_in(url, ("docs.google.com",)):
        return parsed.path.lower().startswith("/document/")
    return True


def links(campaign: Any) -> list[str]:
    """Rule page URLs in the campaign brief and source footage links, in order, without duplicates, at most MAX_LINKS."""
    brief = getattr(campaign, "brief_text", "") or ""
    out: list[str] = []
    for m in _URL.finditer(brief):
        url = m.group(0).rstrip(_TRAIL)
        if not url or url in out or _host_in(url, NOT_RULE_HOSTS):
            continue
        if _host_in(url, RULE_HOSTS + NOTION_HOSTS) or RULE_WORDS.search(brief[max(0, m.start() - 80):m.start()]):
            out.append(url)
            if len(out) >= MAX_LINKS:
                return out
    footage = getattr(campaign, "source_footage_urls", None)
    if isinstance(footage, Iterable) and not isinstance(footage, (str, bytes)):
        for raw in footage:
            if not isinstance(raw, str):
                continue
            url = raw.strip().rstrip(_TRAIL)
            if not url or url in out or not _is_footage_rule_url(url):
                continue
            out.append(url)
            if len(out) >= MAX_LINKS:
                break
    return out


def _default_get(url: str) -> tuple[int, str]:
    import httpx

    r = httpx.get(url, timeout=20.0, follow_redirects=True, headers={"User-Agent": UA})
    return r.status_code, r.text


def _visible(body: str) -> str:
    t = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>", " ", body)
    t = re.sub(r"(?s)<!--.*?-->", " ", t)
    t = re.sub(r"(?s)<[^>]*>", " ", t)
    return re.sub(r"\s+", " ", html.unescape(t)).strip()[:MAX_TEXT]


def fetch_text(url: str, get: Callable[[str], tuple[int, str]] | None = None,
               post: Callable[[str, dict[str, Any]], Any] | None = None) -> str | None:
    """Visible text of the page, or None when it cannot be read (not 200, a password form, under MIN_TEXT characters,
    a short page that is a sign-in or access-code gate, or any error from `get`). A Google Docs document is read through
    its plain-text export, or through its public mobile page when the owner switched downloads off. A public Notion page
    is an empty shell to a plain GET, so its text comes from the page data (`post`)."""
    get = get or _default_get
    gdoc = _GDOC.match(url)
    if gdoc:
        base = f"https://docs.google.com/document/d/{gdoc.group(1)}"
        return (_read(f"{base}/export?format=txt", get, lambda body: re.sub(r"\s+", " ", body).strip()[:MAX_TEXT])
                or _read(f"{base}/mobilebasic", get, _visible))
    if _host_in(url, NOTION_HOSTS):
        from . import fetch  # lazy: fetch imports this module

        try:
            text = re.sub(r"\s+", " ", fetch.notion_text(url, post)).strip()[:MAX_TEXT]
        except Exception:  # noqa: BLE001  (any failure means unreadable)
            text = ""
        return text if len(text) >= MIN_TEXT else _read(url, get, _visible)
    return _read(url, get, _visible)


def _read(target: str, get: Callable[[str], tuple[int, str]], clean: Callable[[str], str]) -> str | None:
    try:
        status, body = get(target)
        if status != 200 or not isinstance(body, str) or _PASSWORD.search(body):
            return None
        text = clean(body)
    except Exception:  # noqa: BLE001  (any failure means unreadable)
        return None
    if len(text) < MIN_TEXT or (len(text) < PRIVATE_BELOW and _PRIVATE.search(text)):
        return None
    return text


def _key(campaign_id: str) -> str:
    return f"rulelinks:{campaign_id}"


def stored(conn: sqlite3.Connection, campaign_id: str) -> dict[str, dict]:
    """What is stored for the campaign, per URL {"status": "ok" | "unreadable", "text", "fetched_at"}; {} when nothing."""
    try:
        d = json.loads(db.kv_get(conn, _key(campaign_id)) or "{}")
    except ValueError:
        return {}
    return {u: e for u, e in d.items() if isinstance(e, dict)} if isinstance(d, dict) else {}


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _when(v: Any) -> datetime | None:
    try:
        return _aware(datetime.fromisoformat(str(v)))
    except ValueError:
        return None


def _stale(entry: dict | None, now: datetime) -> bool:
    if not entry:
        return True
    fetched = _when(entry.get("fetched_at"))
    if fetched is None:
        return True
    if entry.get("status") != "ok":
        return _aware(now) - fetched >= UNREADABLE_TTL
    failed = _when(entry.get("failed_at")) if entry.get("failed_at") else None
    if failed is not None:  # a failed re-read of a page that was read: try again 6 h after that attempt
        return _aware(now) - failed >= UNREADABLE_TTL
    return _aware(now) - fetched >= OK_TTL


def due(conn: sqlite3.Connection, campaign: Any, now: datetime) -> bool:
    """True when at least one of the campaign's rule links has to be fetched now."""
    st = stored(conn, campaign.id)
    return any(_stale(st.get(u), now) for u in links(campaign))


def refresh(conn: sqlite3.Connection, campaign: Any, now: datetime,
            get: Callable[[str], tuple[int, str]] | None = None) -> dict[str, dict]:
    """Fetch each rule link that is not stored or is out of date (24 h when read, 6 h when unreadable), store and
    return the full stored dict. Links no longer in the brief are dropped."""
    urls = links(campaign)
    old = stored(conn, campaign.id)
    if not urls:
        if old:
            db.kv_set(conn, _key(campaign.id), "{}")
        return {}
    new: dict[str, dict] = {}
    for url in urls:
        entry = old.get(url)
        if _stale(entry, now):
            text = fetch_text(url, get)
            stamp = _aware(now).astimezone(timezone.utc).isoformat(timespec="seconds")
            if text is not None:
                entry = {"status": "ok", "text": text, "fetched_at": stamp}
            elif entry and entry.get("status") == "ok" and (fetched := _when(entry.get("fetched_at"))) is not None \
                    and _aware(now) - fetched <= READ_KEEP:
                entry = {**entry, "failed_at": stamp}  # one hiccup never blocks a campaign whose rules were read
            else:
                entry = {"status": "unreadable", "text": "", "fetched_at": stamp}
        new[url] = entry
    if new != old:
        db.kv_set(conn, _key(campaign.id), json.dumps(new, sort_keys=True))
    return new


def text(conn: sqlite3.Connection, campaign: Any) -> str:
    """Stored texts of the campaign's current rule links that were read, joined by a newline."""
    st = stored(conn, campaign.id)
    return "\n".join(st[u].get("text", "") for u in links(campaign) if st.get(u, {}).get("status") == "ok")


def unread(conn: sqlite3.Connection, campaign: Any) -> list[str]:
    """Current rule links with no stored result or an unreadable one."""
    st = stored(conn, campaign.id)
    return [u for u in links(campaign) if st.get(u, {}).get("status") != "ok"]
