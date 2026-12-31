"""Rule pages a campaign brief links to (for example https://reachclipping.com/Emiru). Many campaigns keep their real
rules there, so the requirements check reads that text too. `links` finds the URLs, `fetch_text` reads one page,
`refresh` keeps the stored copies (kv `rulelinks:<campaign id>`) up to date, `text` and `unread` read the store.
Only `fetch_text` and `refresh` touch the network, and only through the injectable `get`."""

from __future__ import annotations

from collections.abc import Iterable
import html
import json
import ipaddress
import socket
import re
import sqlite3
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

from . import approval_policy, clipsterbrief, db

RULE_HOSTS = ("reachclipping.com", "docs.google.com", "notion.so", "notion.site")
NOTION_HOSTS = ("notion.so", "notion.site", "notion.com")
NOT_RULE_HOSTS = ("youtube.com", "youtu.be", "instagram.com", "tiktok.com", "twitch.tv", "kick.com", "x.com",
                  "twitter.com", "facebook.com", "discord.gg", "discord.com", "drive.google.com", "dropbox.com", "t.me")
RULE_WORDS = re.compile(r"\b(?:rules|requirements|guidelines|brief|details|instructions)\b", re.I)
MAX_LINKS = 3
CLIPSTER_MAX_READS = 12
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


@lru_cache(maxsize=4096)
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
    if clipsterbrief.applies(campaign) and clipsterbrief.data(campaign):
        from .fetch import gdrive_folder_id, is_frameio

        return list(dict.fromkeys([*clipsterbrief.rule_links(campaign), *(
            u for u in campaign.source_footage_urls if gdrive_folder_id(u) or is_frameio(u)
        )]))
    hand = approval_policy.hand_campaign(getattr(campaign, "source", ""))
    brief = getattr(campaign, "brief_text", "") or ""
    out: list[str] = []
    for m in _URL.finditer(brief):
        url = m.group(0).rstrip(_TRAIL)
        if not url or url in out or _host_in(url, NOT_RULE_HOSTS):
            continue
        if _host_in(url, RULE_HOSTS + NOTION_HOSTS) or RULE_WORDS.search(brief[max(0, m.start() - 80):m.start()]):
            out.append(url)
            if not hand and len(out) >= MAX_LINKS:
                return out
    footage = getattr(campaign, "source_footage_urls", None)
    if hand:
        footage = (campaign.score_factors.get("inputs") or {}).get("pasted_footage", footage)
    if isinstance(footage, Iterable) and not isinstance(footage, (str, bytes)):
        for raw in footage:
            if not isinstance(raw, str):
                continue
            url = raw.strip().rstrip(_TRAIL)
            if not url or url in out or not _is_footage_rule_url(url):
                continue
            out.append(url)
            if not hand and len(out) >= MAX_LINKS:
                break
    return out


def _pasted_urls(campaign, entries: dict[str, dict]) -> list[str]:
    from dataclasses import replace

    urls = links(campaign)
    seen = set(urls)
    for url in urls:
        entry = entries.get(url, {})
        if entry.get("status") != "ok":
            continue
        for nested in links(replace(campaign, brief_text=entry["text"])):
            if nested not in seen:
                seen.add(nested)
                urls.append(nested)
    return urls


def pasted_entries(campaign, documents: dict[str, str], now: datetime) -> dict[str, dict]:
    entries = {}
    for url, raw in documents.items():
        value = raw.strip()
        if not value or len(value) > MAX_TEXT or _PASSWORD.search(value) or (
                len(value) < PRIVATE_BELOW and _PRIVATE.search(value)):
            raise ValueError(f"Paste the readable rules text for {url}.")
        entries[url] = {"status": "ok", "text": value, "fetched_at": _aware(now).isoformat()}
    referenced = set(_pasted_urls(campaign, entries))
    if extra := documents.keys() - referenced:
        raise ValueError(f"Rule document is not referenced: {sorted(extra)[0]}")
    return entries


def save_pasted(conn, campaign_id, entries):
    db.kv_set(conn, _key(campaign_id), json.dumps(entries, sort_keys=True), commit=False)


def _default_get(url: str) -> tuple[int, str]:
    import httpx

    with httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": UA},
                      event_hooks={"request": [approval_policy.exclude_hand_market_request]}) as client:
        r = client.get(url)
    return r.status_code, r.text


def _public_request(request) -> None:
    """Validate each outgoing URL, including redirect targets."""
    approval_policy.exclude_hand_market_request(request)
    url = _parse_url(str(request.url))
    if (url is None or url.scheme not in ("http", "https") or not url.hostname
            or url.username is not None or url.password is not None or url.port not in (None, 80, 443)):
        raise ValueError("expected a public HTTP link")
    addresses = socket.getaddrinfo(url.hostname, url.port, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError("link does not resolve to a public address")


def public_client(timeout: float = 15.0):
    import httpx

    return httpx.Client(timeout=timeout, follow_redirects=True, max_redirects=5, trust_env=False,
                        headers={"User-Agent": UA}, event_hooks={"request": [_public_request]})


_BINARY_PREFIXES = (b"%PDF-", b"PK\x03\x04", b"\x89PNG", b"\xff\xd8\xff", b"GIF8")
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".avif", ".svg"}
_FOLDER_RULES = re.compile(
    r"read[ _-]*first|(?:campaign|clipping|content)[ _-]+(?:rules|guidelines|brief|instructions)",
    re.I,
)
_GDOC_ANCHOR = re.compile(
    r'<a\b[^>]*href=["\']https://docs\.google\.com/document/d/([\w-]+)[^"\']*["\'][^>]*>(.*?)</a>',
    re.I | re.S,
)


def _strict_get(url: str) -> tuple[int, str]:
    plain_download = bool(re.fullmatch(r"https://drive\.google\.com/uc\?export=download&id=[\w-]+", url))
    types = ("text/plain", "application/octet-stream") if plain_download else ("text/plain", "text/html")
    with public_client() as client, client.stream("GET", url) as resp:
        if (_host_in(str(resp.url), ("accounts.google.com",))
                or re.search(r"/(?:log-?in|sign-?in|auth)(?:/|$)", resp.url.path.lower())
                or not resp.headers.get("content-type", "").lower().startswith(types)):
            return 415, ""
        body = bytearray()
        for chunk in resp.iter_bytes(32768):
            body.extend(chunk)
            if len(body) > 2 * 1024 * 1024:
                return 413, ""
        if b"\x00" in body or (plain_download and bytes(body[:8]).startswith(_BINARY_PREFIXES)):  # no text file holds a zero byte
            return 415, ""
        return resp.status_code, body.decode(resp.encoding or "utf-8", errors="strict")


def _strict_html(body: str, *, main_only: bool = False, pictures: bool = False) -> str:
    """The whole text of a rule page, "" when part of it cannot be read. `pictures` (Google Docs, CB7): pictures in a
    document that carries its rules as written text are decoration; a document of screenshots stays unreadable."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(body, "html.parser")
    main = soup.find("main") if main_only else (soup.find("main") or soup.body or soup)
    if main is None or main.find(["video", "audio", "iframe", "object", "embed", "canvas"]):
        return ""
    if has_pictures := main.find("img") is not None:
        if not pictures:
            return ""
    for tag in main.find_all(["script", "style", "noscript", "header", "footer", "nav"]):
        tag.decompose()
    from .fetch import _unwrap_google_redirect

    for anchor in main.find_all("a", href=True):
        target = _unwrap_google_redirect(str(anchor["href"]))
        if target.startswith(("http://", "https://")):
            label = anchor.get_text().strip()
            anchor.replace_with(f"[{label}]({target})" if label and label != target else target)
    for tag in main.find_all(["p", "li", "h1", "h2", "h3", "h4", "br", "td"]):
        tag.append("\n")
    text = "\n".join(" ".join(line.split()) for line in main.get_text().splitlines() if line.strip())
    if has_pictures:
        from .fetch import NOTION_STRICT_MEDIA_MIN_TEXT

        if sum(len(line) for line in text.splitlines()[1:]) < NOTION_STRICT_MEDIA_MIN_TEXT:
            return ""
    return text


def _plain_document(text: str) -> str:
    rows: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or re.fullmatch(r"[-=]+", line) or re.match(r"^(?:- |[0-9]+[.)] )", line):
            if current:
                rows.append(" ".join(current))
                current = []
        if line and not re.fullmatch(r"[-=]+", line):
            current.append(line)
    if current:
        rows.append(" ".join(current))
    return "\n".join(rows)


def _inspect_gdrive_folder(folder: str, get: Callable[[str], tuple[int, str]], asset_names_out: list[str] | None = None) -> tuple[str | None, str]:
    from pathlib import Path
    from . import fetch

    try:
        status, body = get(f"https://drive.google.com/embeddedfolderview?id={folder}")
        items = fetch.parse_gdrive_folder_entries(body) if status == 200 else []
    except Exception:
        return None, ""
    if not items:
        return None, ""
    if asset_names_out is not None:
        tm = re.search(r"<title[^>]*>(.*?)</title>", body if isinstance(body, str) else "", re.I | re.S)
        if tm:
            ftitle = html.unescape(re.sub(r"\s+", " ", tm.group(1))).strip()
            if ftitle:
                asset_names_out.append(ftitle)
        for _it in items:
            if _it.get("name"):
                asset_names_out.append(str(_it["name"]))
    links_out: list[str] = []
    seen_targets: set[str] = set()
    for item in items:
        if item["kind"] == "file" and _FOLDER_RULES.search(item["name"]):
            target = f"https://drive.google.com/uc?export=download&id={item['id']}"
            if target not in seen_targets:
                seen_targets.add(target)
                links_out.append(f"Read instructions [in this folder]({target})")
    for m in _GDOC_ANCHOR.finditer(body if isinstance(body, str) else ""):
        label = html.unescape(re.sub(r"<[^>]+>", " ", m.group(2))).strip()
        if _FOLDER_RULES.search(label):
            target = f"https://docs.google.com/document/d/{m.group(1)}/edit"
            if target not in seen_targets:
                seen_targets.add(target)
                links_out.append(f"Read instructions [in this folder]({target})")
    videos = 0
    images = 0
    subfolders = []
    for item in items:
        if item["kind"] == "folder":
            subfolders.append(item)
            continue
        ext = Path(item["name"]).suffix.lower()
        if ext in fetch.VIDEO_EXTS:
            videos += 1
        elif ext in _IMAGE_EXTS:
            images += 1
    media = ""
    if videos > 0:
        media = "video"
    elif subfolders:
        complete = len(subfolders) <= 10
        for sub in subfolders[:10]:
            try:
                sub_status, sub_body = get(f"https://drive.google.com/embeddedfolderview?id={sub['id']}")
                sub_items = fetch.parse_gdrive_folder_entries(sub_body) if sub_status == 200 else []
            except Exception:
                complete = False
                continue
            if sub_status != 200 or not sub_items:
                complete = False
                continue
            for entry in sub_items:
                if asset_names_out is not None and entry.get("name"):
                    asset_names_out.append(str(entry["name"]))
                if entry["kind"] == "folder":
                    complete = False
                    continue
                ext = Path(entry["name"]).suffix.lower()
                if ext in fetch.VIDEO_EXTS:
                    videos += 1
                    break
                if ext in _IMAGE_EXTS:
                    images += 1
            if videos > 0:
                break
        if videos > 0:
            media = "video"
        elif complete and images > 0:
            media = "pictures_only"
    elif images > 0:
        media = "pictures_only"
    return "\n".join(links_out), media


def _inspect_frameio_folder(url: str, get: Callable[[str], tuple[int, str]] | None = None, asset_names_out: list[str] | None = None) -> tuple[str | None, str]:
    from pathlib import Path
    from . import fetch

    try:
        info = fetch.list_frameio_share(url, require_downloads=False)
    except Exception:
        return None, ""
    if not info.get("downloading_enabled", True):
        return None, ""
    entries = list(info.get("entries") or [])
    if asset_names_out is not None:
        if info.get("title"):
            asset_names_out.append(str(info["title"]))
        for _e in entries:
            if _e.name:
                asset_names_out.append(str(_e.name))
            for _fp in (_e.folder_path or ()):
                if _fp:
                    asset_names_out.append(str(_fp))
    if not entries:
        return None, ""
    videos = sum(1 for e in entries if e.kind == "video")
    images = sum(1 for e in entries if e.kind == "image")
    media = "video" if videos > 0 else ("pictures_only" if images > 0 else "")
    rule_chunks: list[str] = []
    fetcher = get or _strict_get
    for entry in entries:
        if entry.kind in ("video", "image") or not _FOLDER_RULES.search(entry.name):
            continue
        ext = Path(entry.name).suffix.lower()
        is_text = ext in (".txt", ".md", ".html", ".htm") or (entry.mime_type or "").startswith("text/")
        if not is_text or not entry.download_url:
            return None, media
        try:
            status, body = fetcher(entry.download_url)
            if status != 200 or _PASSWORD.search(body):
                return None, media
            piece = _strict_html(body) if re.search(r"<[a-z!][^>]*>", body, re.I) else _plain_document(body.strip())
        except Exception:
            return None, media
        if not piece or len(piece) > MAX_TEXT:
            return None, media
        rule_chunks.append(piece)
    return "\n".join(rule_chunks), media


def _strict_text(url: str, get=None) -> str | None:
    get = get or _strict_get
    parsed = _parse_url(url)
    if parsed is None or parsed.path.lower().endswith((".mp3", ".wav", ".mp4", ".mov", ".pdf")):
        return None
    from . import fetch

    if folder := fetch.gdrive_folder_id(url):
        text, _ = _inspect_gdrive_folder(folder, get)
        return text
    if fetch.is_frameio(url):
        text, _ = _inspect_frameio_folder(url, get)
        return text
    if _host_in(url, NOTION_HOSTS):
        try:
            text = fetch.notion_text(url, strict=True)
        except Exception:
            return None
    else:
        doc = _GDOC.match(url)
        target = f"https://docs.google.com/document/d/{doc[1]}/export?format=html" if doc else url
        try:
            status, body = get(target)
            if status != 200 or _PASSWORD.search(body):
                return None
            if re.search(r"<[a-z!][^>]*>", body, re.I):
                text = _strict_html(body, main_only=url == clipsterbrief.GENERAL_RULES, pictures=bool(doc))
            else:
                text = body.strip()
                if target.startswith("https://drive.google.com/uc?export=download&id="):
                    text = _plain_document(text)
        except Exception:
            return None
    if not text or len(text) > MAX_TEXT or (len(text) < PRIVATE_BELOW and _PRIVATE.search(text)):
        return None
    if url == clipsterbrief.GENERAL_RULES:
        # The shared page has different sections for music and logo marketplaces.
        text = re.split(r"(?im)^Music Campaign Guidelines\s*$", text, maxsplit=1)[0].strip()
    return text or None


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
    if approval_policy.hand_campaign(getattr(campaign, "source", "")):
        return False
    st = stored(conn, campaign.id)
    strict = clipsterbrief.applies(campaign)
    urls = _strict_urls(campaign, st) if strict else links(campaign)
    from .fetch import gdrive_folder_id, is_frameio

    return any(
        _stale(st.get(u), now)
        or (strict and not st.get(u, {}).get("strict"))
        or (strict and (gdrive_folder_id(u) or is_frameio(u)) and "folder_media" not in (st.get(u) or {}))
        for u in urls[:CLIPSTER_MAX_READS]
    )


def refresh(conn: sqlite3.Connection, campaign: Any, now: datetime,
            get: Callable[[str], tuple[int, str]] | None = None, *, force: bool = False) -> dict[str, dict]:
    """Fetch each rule link that is not stored or is out of date (24 h when read, 6 h when unreadable), store and
    return the full stored dict. Links no longer in the brief are dropped."""
    if approval_policy.hand_campaign(getattr(campaign, "source", "")):
        return stored(conn, campaign.id)
    urls = links(campaign)
    strict = clipsterbrief.applies(campaign)
    old = stored(conn, campaign.id)
    if not urls:
        if old:
            db.kv_set(conn, _key(campaign.id), "{}")
        return {}
    new: dict[str, dict] = {}
    for i, url in enumerate(urls):
        if strict and i >= CLIPSTER_MAX_READS:
            break
        from .fetch import gdrive_folder_id, is_frameio

        entry = old.get(url)
        folder_id = gdrive_folder_id(url) if strict else None
        is_fio = bool(strict and not folder_id and is_frameio(url))
        needs_folder_media = bool((folder_id or is_fio) and "folder_media" not in (entry or {}))
        if force or _stale(entry, now) or (strict and not (entry or {}).get("strict")) or needs_folder_media:
            folder_media = ""
            found_assets: list[str] = []
            if folder_id:
                text, folder_media = _inspect_gdrive_folder(folder_id, get or _strict_get, found_assets)
            elif is_fio:
                text, folder_media = _inspect_frameio_folder(url, get or _strict_get, found_assets)
            else:
                text = _strict_text(url, get) if strict else fetch_text(url, get)
            if found_assets:
                from . import joinpolicy
                joinpolicy.record_asset_names(conn, campaign.id, found_assets)
            stamp = _aware(now).astimezone(timezone.utc).isoformat(timespec="seconds")
            if text is not None:
                entry = {"status": "ok", "text": text, "fetched_at": stamp}
                if folder_id or is_fio:
                    entry["folder_media"] = folder_media
            elif not strict and entry and entry.get("status") == "ok" and (fetched := _when(entry.get("fetched_at"))) is not None \
                    and _aware(now) - fetched <= READ_KEEP:
                entry = {**entry, "failed_at": stamp}  # one hiccup never blocks a campaign whose rules were read
            else:
                entry = {"status": "unreadable", "text": "", "fetched_at": stamp}
        if strict:
            entry = {**entry, "strict": True}
        new[url] = entry
        if strict and entry["status"] == "ok":
            urls.extend(u for u in _text_links(entry["text"]) if u not in urls)
    if new != old:
        db.kv_set(conn, _key(campaign.id), json.dumps(new, sort_keys=True))
    from . import campaignstatus

    campaignstatus.sync_min_engagement(conn, campaign.id, campaign=campaign)
    return new


def _text_links(value: str) -> list[str]:
    return list(dict.fromkeys(u for line in value.splitlines()
                              for u in clipsterbrief.row_rule_links(clipsterbrief.row("linked", line))))


def _strict_urls(campaign, entries: dict[str, dict]) -> list[str]:
    urls = links(campaign)
    for i, url in enumerate(urls):
        if i >= CLIPSTER_MAX_READS:
            break
        entry = entries.get(url, {})
        if entry.get("status") == "ok" and entry.get("strict"):
            urls.extend(u for u in _text_links(entry.get("text", "")) if u not in urls)
    return urls


def text(conn: sqlite3.Connection, campaign: Any, *, entries: dict[str, dict] | None = None) -> str:
    """Stored texts of the campaign's current rule links that were read, joined by a newline."""
    st = stored(conn, campaign.id) if entries is None else entries
    strict = clipsterbrief.applies(campaign)
    urls = (_pasted_urls(campaign, st) if approval_policy.hand_campaign(getattr(campaign, "source", ""))
            else _strict_urls(campaign, st) if strict else links(campaign))
    return "\n".join(st[u].get("text", "") for u in urls if st.get(u, {}).get("status") == "ok"
                     and (not strict or st[u].get("strict")))


def unread(conn: sqlite3.Connection, campaign: Any, *, entries: dict[str, dict] | None = None) -> list[str]:
    """Current rule links with no stored result or an unreadable one."""
    st = stored(conn, campaign.id) if entries is None else entries
    strict = clipsterbrief.applies(campaign)
    urls = (_pasted_urls(campaign, st) if approval_policy.hand_campaign(getattr(campaign, "source", ""))
            else _strict_urls(campaign, st) if strict else links(campaign))
    return [u for i, u in enumerate(urls) if st.get(u, {}).get("status") != "ok"
            or (strict and (not st.get(u, {}).get("strict") or i >= CLIPSTER_MAX_READS))]

def footage_problem(conn: sqlite3.Connection, campaign: Any, *, entries: dict[str, dict] | None = None) -> str | None:
    """Return a plain refusal when every linked public footage folder contains pictures only (no video files)."""
    from .fetch import gdrive_folder_id, is_frameio

    urls = [u for u in (getattr(campaign, "source_footage_urls", None) or []) if isinstance(u, str) and u.strip()]
    if not urls:
        return None
    folders = [u for u in urls if gdrive_folder_id(u) or is_frameio(u)]
    if not folders or len(folders) != len(urls):
        return None
    st = stored(conn, campaign.id) if entries is None else entries
    if all(st.get(u, {}).get("status") == "ok" and st.get(u, {}).get("folder_media") == "pictures_only" for u in folders):
        return "The public footage folder contains pictures only, and the clip maker requires video files."
    return None
