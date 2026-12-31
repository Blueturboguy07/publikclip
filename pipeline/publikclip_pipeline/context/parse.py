"""Input classification, HTML parsing, social profile discovery, and YouTube XML parsing."""

from __future__ import annotations

import html as html_mod
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

SOCIAL_PLATFORMS = ("instagram", "tiktok", "youtube")

_RESERVED_PATHS: dict[str, frozenset[str]] = {
    "instagram": frozenset({
        "p", "reel", "reels", "tv", "stories", "explore", "accounts", "about",
        "privacy", "terms", "legal", "login", "signup", "share", "sharer",
        "direct", "developer", "developers", "directory", "press", "blog",
        "api", "static", "assets", "oauth", "challenge", "web", "tags",
    }),
    "tiktok": frozenset({
        "video", "tag", "music", "discover", "explore", "foryou", "following",
        "friends", "live", "login", "signup", "upload", "about", "legal",
        "privacy", "terms", "community-guidelines", "safety", "business",
        "creators", "t", "embed", "share", "api", "search",
    }),
    "youtube": frozenset({
        "watch", "shorts", "playlist", "feed", "results", "embed", "live",
        "gaming", "premium", "about", "ads", "creators", "t", "howyoutubeworks",
        "account", "signin", "redirect", "attribution_link", "channel", "c", "user",
    }),
}

_HANDLE_IG_TT_RE = re.compile(r"^[A-Za-z0-9._]{1,64}$")
_HANDLE_YT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_YT_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_YT_CHANNEL_ID_IN_TEXT_RE = re.compile(
    r'(?:"(?:channelId|externalId|browseId)"\s*:\s*"(UC[A-Za-z0-9_-]{22})")'
    r'|(?:youtube\.com/channel/(UC[A-Za-z0-9_-]{22}))'
    r'|(?:itemprop=["\']identifier["\'][^>]*content=["\'](UC[A-Za-z0-9_-]{22})["\'])'
)
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:"
    r"pk_[A-Za-z0-9_-]{8,}"
    r"|sk_[A-Za-z0-9_-]{8,}"
    r"|sk-[A-Za-z0-9_-]{12,}"
    r"|AIza[0-9A-Za-z_-]{8,}"
    r"|gh[pousr]_[0-9A-Za-z]{16,}"
    r"|xox[baprs]-[0-9A-Za-z-]{12,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|Bearer\s+[A-Za-z0-9._~+/-]{16,}"
    r")\b"
)
_DOCTYPE_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


class InputParseError(ValueError):
    """Plain user-facing error for an unsupported or malformed input."""


@dataclass(frozen=True)
class ParsedSource:
    id: str
    kind: str  # "website" | "instagram" | "tiktok" | "youtube"
    url: str
    handle: str | None = None
    channel_id: str | None = None


def tidy_text(text: str | None, max_chars: int = 0) -> str:
    """Remove control characters, strip secret tokens, collapse whitespace, and optionally cap length."""
    if not text:
        return ""
    cleaned = html_mod.unescape(str(text))
    cleaned = "".join(ch if (ch.isspace() or ord(ch) >= 32) and ord(ch) != 127 else " " for ch in cleaned)
    cleaned = _SECRET_TOKEN_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if max_chars > 0 and len(cleaned) > max_chars:
        cut = cleaned[:max_chars].rsplit(" ", 1)[0].strip()
        cleaned = cut if len(cut) >= max_chars // 2 else cleaned[:max_chars].strip()
    return cleaned


def _canonical_social_host(hostname: str) -> tuple[str, str]:
    """Map known social domains and subdomains (www., m., mobile., vm., vt., etc.) to their root domain."""
    full = (hostname or "").lower().rstrip(".")
    if full == "instagram.com" or full.endswith(".instagram.com") or full == "instagr.am" or full.endswith(".instagr.am"):
        return "instagram.com", full
    if full == "tiktok.com" or full.endswith(".tiktok.com"):
        return "tiktok.com", full
    if full == "youtube.com" or full.endswith(".youtube.com"):
        return "youtube.com", full
    if full == "youtu.be" or full.endswith(".youtu.be"):
        return "youtu.be", full
    return full, full


def _validate_url_parts(raw_url: str, *, require_dot: bool = False):
    """Parse and validate URL structure, rejecting userinfo, bad ports, or empty/malformed hosts."""
    try:
        parts = urlsplit(raw_url)
        port = parts.port
    except ValueError as exc:
        raise InputParseError("That does not look like a valid web address.") from exc
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise InputParseError("Addresses with a user name or password are not allowed.")
    if "\\" in parts.netloc:
        raise InputParseError("That does not look like a valid web address.")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or any(ch in host for ch in ("/", " ", "@", "[", "]")):
        raise InputParseError("That does not look like a valid web address.")
    if require_dot and "." not in host:
        raise InputParseError("Enter a website like example.com or a handle like @northstar.")
    return parts, host, port


def _normalize_website_url(raw_url: str) -> str:
    parts, host, port = _validate_url_parts(raw_url)
    scheme = parts.scheme.lower()
    path = parts.path or ""
    if path == "/":
        path = ""
    elif path.endswith("/") and len(path) > 1:
        path = path.rstrip("/")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        default_port = 443 if scheme == "https" else 80
        if port != default_port:
            netloc = f"{netloc}:{port}"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def _extract_social_from_url(url: str) -> ParsedSource | None:
    """Recognize an Instagram, TikTok, or YouTube profile URL, or raise InputParseError on non-profile social links."""
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        return None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise InputParseError("Addresses with a user name or password are not allowed.")
    host, full_host = _canonical_social_host(parts.hostname or "")

    segs = [s for s in (parts.path or "").split("/") if s]

    if host in ("instagram.com", "instagr.am"):
        if not segs:
            raise InputParseError("Give an Instagram profile link or @handle, not the home page.")
        first = segs[0].lstrip("@")
        if first.lower() in _RESERVED_PATHS["instagram"] or len(segs) > 2:
            raise InputParseError("Give an Instagram profile link or @handle, not a single post link.")
        if not _HANDLE_IG_TT_RE.match(first):
            raise InputParseError("That does not look like an Instagram handle.")
        handle = first.lower()
        return ParsedSource(
            id=f"instagram:{handle}",
            kind="instagram",
            handle=handle,
            url=f"https://www.instagram.com/{handle}/",
        )

    if host == "tiktok.com":
        if not segs:
            raise InputParseError("Give a TikTok profile link or @handle, not the home page.")
        first = segs[0]
        if first.startswith("@"):
            raw_h = first[1:]
        else:
            if full_host in ("vm.tiktok.com", "vt.tiktok.com"):
                raise InputParseError("Give a TikTok profile link or @handle, not a single video link.")
            if first.lower() in _RESERVED_PATHS["tiktok"]:
                raise InputParseError("Give a TikTok profile link or @handle, not a single video link.")
            raw_h = first
        if len(segs) > 1 and segs[1].lower() == "video":
            raise InputParseError("Give a TikTok profile link or @handle, not a single video link.")
        if not _HANDLE_IG_TT_RE.match(raw_h):
            raise InputParseError("That does not look like a TikTok handle.")
        handle = raw_h.lower()
        return ParsedSource(
            id=f"tiktok:{handle}",
            kind="tiktok",
            handle=handle,
            url=f"https://www.tiktok.com/@{handle}",
        )

    if host in ("youtube.com", "youtu.be"):
        if host == "youtu.be" or not segs:
            raise InputParseError("Give a YouTube channel link or @handle, not a single video link.")
        first = segs[0]
        if first.startswith("@"):
            raw_h = first[1:]
            if not _HANDLE_YT_RE.match(raw_h):
                raise InputParseError("That does not look like a YouTube handle.")
            handle = raw_h.lower()
            return ParsedSource(
                id=f"youtube:{handle}",
                kind="youtube",
                handle=handle,
                url=f"https://www.youtube.com/@{handle}",
            )
        if first.lower() == "channel" and len(segs) >= 2 and _YT_CHANNEL_ID_RE.match(segs[1]):
            cid = segs[1]
            return ParsedSource(
                id=f"youtube:channel:{cid}",
                kind="youtube",
                channel_id=cid,
                url=f"https://www.youtube.com/channel/{cid}",
            )
        if first.lower() in ("c", "user") and len(segs) >= 2 and _HANDLE_YT_RE.match(segs[1]):
            raw_h = segs[1]
            key = raw_h.lower()
            return ParsedSource(
                id=f"youtube:{key}",
                kind="youtube",
                handle=key,
                url=f"https://www.youtube.com/{first.lower()}/{raw_h}",
            )
        if first.lower() in _RESERVED_PATHS["youtube"]:
            raise InputParseError("Give a YouTube channel link or @handle, not a video or search link.")
        if _HANDLE_YT_RE.match(first):
            handle = first.lower()
            return ParsedSource(
                id=f"youtube:{handle}",
                kind="youtube",
                handle=handle,
                url=f"https://www.youtube.com/@{handle}",
            )
        raise InputParseError("Give a YouTube channel link or @handle.")

    return None


def _refuse_page_name(platform: str, handle: str) -> None:
    """Instagram's own pages (explore, reels, ...) share the address space of profiles: such a name is no profile."""
    if platform == "instagram" and handle in _RESERVED_PATHS["instagram"]:
        raise InputParseError(f"@{handle} is a page of Instagram, not a profile. Check the handle.")


def parse_source_input(raw: str, *, platform_override: str | None = None) -> ParsedSource:
    """Classify user input as website, Instagram, TikTok, or YouTube (BC1)."""
    text = (raw or "").strip()
    if not text:
        raise InputParseError("Enter a website address or @handle.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise InputParseError("Enter one website address or @handle without spaces.")

    override = (platform_override or "").strip().lower() or None
    if override is not None and override not in SOCIAL_PLATFORMS:
        raise InputParseError("Platform must be instagram, tiktok, or youtube.")

    # Explicit scheme URL
    if "://" in text:
        try:
            parts = urlsplit(text)
        except ValueError as exc:
            raise InputParseError("That does not look like a valid web address.") from exc
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            raise InputParseError("Only http and https web addresses can be read.")
        _validate_url_parts(text)
        social = _extract_social_from_url(text)
        if social is not None:
            return social
        norm = _normalize_website_url(text)
        return ParsedSource(id=f"website:{norm}", kind="website", url=norm)

    # Reject non-http schemes like javascript:foo or file:foo or mailto:a@b
    if ":" in text and not text.startswith("@"):
        head = text.split(":", 1)[0].lower()
        if head.isalpha() and head not in ("http", "https"):
            raise InputParseError("Only http and https web addresses can be read.")

    # Bare @handle (BC1: read as Instagram by default, switchable with one click)
    if text.startswith("@"):
        raw_h = text.lstrip("@")
        platform = override or "instagram"
        if platform == "youtube":
            if not _HANDLE_YT_RE.match(raw_h):
                raise InputParseError("That does not look like a YouTube handle.")
            handle = raw_h.lower()
            return ParsedSource(
                id=f"youtube:{handle}",
                kind="youtube",
                handle=handle,
                url=f"https://www.youtube.com/@{handle}",
            )
        if not _HANDLE_IG_TT_RE.match(raw_h):
            raise InputParseError("A handle can use letters, digits, dots and underscores only.")
        handle = raw_h.lower()
        _refuse_page_name(platform, handle)
        url = f"https://www.instagram.com/{handle}/" if platform == "instagram" else f"https://www.tiktok.com/@{handle}"
        return ParsedSource(id=f"{platform}:{handle}", kind=platform, handle=handle, url=url)

    # Explicit platform override with a bare handle (without leading @)
    if override is not None and "/" not in text and "." not in text:
        if override == "youtube":
            if not _HANDLE_YT_RE.match(text):
                raise InputParseError("That does not look like a YouTube handle.")
            handle = text.lower()
            return ParsedSource(
                id=f"youtube:{handle}",
                kind="youtube",
                handle=handle,
                url=f"https://www.youtube.com/@{handle}",
            )
        if not _HANDLE_IG_TT_RE.match(text):
            raise InputParseError("A handle can use letters, digits, dots and underscores only.")
        handle = text.lower()
        _refuse_page_name(override, handle)
        url = f"https://www.instagram.com/{handle}/" if override == "instagram" else f"https://www.tiktok.com/@{handle}"
        return ParsedSource(id=f"{override}:{handle}", kind=override, handle=handle, url=url)

    # Domain or schemeless URL (e.g., example.com, instagram.com/baker)
    if "." in text:
        with_scheme = f"https://{text}"
        _validate_url_parts(with_scheme, require_dot=True)
        social = _extract_social_from_url(with_scheme)
        if social is not None:
            return social
        norm = _normalize_website_url(with_scheme)
        return ParsedSource(id=f"website:{norm}", kind="website", url=norm)

    raise InputParseError("Enter a website like example.com or a handle like @northstar.")


def _try_discovered_social(href: str, base_url: str) -> dict[str, str] | None:
    if not href:
        return None
    full = urljoin(base_url, href.strip())
    if not full.lower().startswith(("http://", "https://")):
        return None
    try:
        parsed = _extract_social_from_url(full)
    except InputParseError:
        return None
    if parsed is None:
        return None
    return {
        "id": parsed.id,
        "kind": parsed.kind,
        "handle": parsed.handle or parsed.channel_id or "",
        "url": parsed.url,
    }


class _PageExtractor(HTMLParser):
    # Prevent Python 3.12+ HTMLParser from putting <title> in RCDATA mode,
    # where an unclosed <title> would swallow <script>, </head>, and <body>.
    RCDATA_CONTENT_ELEMENTS = ("textarea",)
    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "iframe"})
    _CHROME_TAGS = frozenset({"nav", "footer"})
    _HEADING_TAGS = frozenset({"h1", "h2", "h3"})
    _BLOCK_TAGS = frozenset({
        "div", "p", "section", "article", "main", "header", "footer", "nav",
        "ul", "ol", "li", "table", "form", "h1", "h2", "h3", "h4", "h5", "h6",
        "body", "hr", "br",
    })

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self.headings: list[str] = []
        self.body_parts: list[str] = []
        self.hrefs: list[str] = []
        self.json_ld_blocks: list[str] = []
        self.canonical: str = ""

        self._in_title = False
        self._in_json_ld = False
        self._json_ld_buf: list[str] = []
        self._skip_depth = 0
        self._chrome_depth = 0
        self._heading_tag: str | None = None
        self._heading_buf: list[str] = []

    def _flush_heading(self) -> None:
        if self._heading_tag is not None:
            text = tidy_text("".join(self._heading_buf), 160)
            if text and text not in self.headings and len(self.headings) < 8:
                self.headings.append(text)
            self._heading_tag = None
            self._heading_buf = []

    def close(self) -> None:
        super().close()
        self._in_title = False
        self._flush_heading()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        # <title> cannot contain child tags; an unclosed <title> ends as soon as any new tag starts.
        if self._in_title:
            self._in_title = False
        if self._heading_tag is not None and t in self._BLOCK_TAGS:
            self._flush_heading()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if t == "script":
            stype = attr_map.get("type", "").lower()
            if "ld+json" in stype:
                self._in_json_ld = True
                self._json_ld_buf = []
            self._skip_depth += 1
            return

        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return

        if t in self._CHROME_TAGS:
            self._chrome_depth += 1

        if t == "title":
            self._in_title = True
        elif t == "meta":
            key = (attr_map.get("property") or attr_map.get("name") or attr_map.get("itemprop") or "").strip().lower()
            content = attr_map.get("content", "").strip()
            if key and content and key not in self.meta:
                self.meta[key] = content
        elif t == "link":
            rel = attr_map.get("rel", "").lower().split()
            href = attr_map.get("href", "").strip()
            if "canonical" in rel and href and not self.canonical:
                self.canonical = href
        elif t == "a":
            href = attr_map.get("href", "").strip()
            if href:
                self.hrefs.append(href)
        elif t in self._HEADING_TAGS and self._skip_depth == 0:
            self._heading_tag = t
            self._heading_buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("title", "head", "body", "html"):
            self._in_title = False
        if t == "script":
            if self._in_json_ld:
                self._in_json_ld = False
                joined = "".join(self._json_ld_buf).strip()
                if joined:
                    self.json_ld_blocks.append(joined)
                self._json_ld_buf = []
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if t in self._CHROME_TAGS and self._chrome_depth > 0:
            self._chrome_depth -= 1
        if t == self._heading_tag:
            self._flush_heading()

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            if sum(len(x) for x in self._json_ld_buf) < 64_000:
                self._json_ld_buf.append(data)
            return
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._heading_tag is not None:
            self._heading_buf.append(data)
        if self._chrome_depth == 0 and sum(len(x) for x in self.body_parts) < 8000:
            self.body_parts.append(data)


def _walk_json_ld(obj: Any, *, names: list[str], descs: list[str], same_as: list[str]) -> None:
    if isinstance(obj, list):
        for item in obj[:20]:
            _walk_json_ld(item, names=names, descs=descs, same_as=same_as)
        return
    if not isinstance(obj, dict):
        return
    if isinstance(obj.get("name"), str):
        names.append(obj["name"])
    if isinstance(obj.get("description"), str):
        descs.append(obj["description"])
    sa = obj.get("sameAs")
    if isinstance(sa, str):
        same_as.append(sa)
    elif isinstance(sa, list):
        for link in sa[:20]:
            if isinstance(link, str):
                same_as.append(link)
    if "@graph" in obj:
        _walk_json_ld(obj["@graph"], names=names, descs=descs, same_as=same_as)


def parse_website_html(url: str, html: str) -> dict[str, Any]:
    """Extract truthful website facts and offered social profile links (BC3, BC7)."""
    parser = _PageExtractor(url)
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # noqa: BLE001
        pass

    ld_names: list[str] = []
    ld_descs: list[str] = []
    ld_same_as: list[str] = []
    for block in parser.json_ld_blocks[:6]:
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        _walk_json_ld(data, names=ld_names, descs=ld_descs, same_as=ld_same_as)

    raw_title = tidy_text("".join(parser.title_parts), 140)
    og_site = tidy_text(parser.meta.get("og:site_name"), 120)
    og_title = tidy_text(parser.meta.get("og:title"), 140)
    ld_name = tidy_text(ld_names[0] if ld_names else "", 120)
    first_h1 = parser.headings[0] if parser.headings else ""

    name = og_site or ld_name or raw_title or og_title or first_h1
    description = tidy_text(
        parser.meta.get("description")
        or parser.meta.get("og:description")
        or (ld_descs[0] if ld_descs else ""),
        320,
    )
    excerpt = tidy_text(" ".join(parser.body_parts), 1400)
    headings = parser.headings[:8]

    # Pick a concise one-line summary from what was actually read.
    summary = description
    if not summary and raw_title and raw_title.lower() != name.lower():
        summary = raw_title
    if not summary and excerpt:
        first_sentence = re.split(r"(?<=[.!?])\s+", excerpt, maxsplit=1)[0]
        summary = tidy_text(first_sentence, 220)

    # Discover social profile links (BC3) without auto-reading them.
    discovered: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for href in [*parser.hrefs, *ld_same_as]:
        found = _try_discovered_social(href, url)
        if found is None or found["id"] in seen_ids:
            continue
        seen_ids.add(found["id"])
        discovered.append(found)
        if len(discovered) >= 6:
            break

    useful = bool(
        (name and len(name) >= 2)
        and (description or headings or len(excerpt) >= 20 or (raw_title and len(raw_title) >= 4))
    )

    return {
        "useful": useful,
        "name": name,
        "summary": summary,
        "headings": headings,
        "excerpt": excerpt,
        "discovered": discovered,
    }


def parse_youtube_channel_html(url: str, html: str, fallback_handle: str | None = None) -> dict[str, Any]:
    """Extract channel title, description, channel_id, and any fallback video titles from public YouTube HTML."""
    parser = _PageExtractor(url)
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # noqa: BLE001
        pass

    raw_title = tidy_text(parser.meta.get("og:title") or "".join(parser.title_parts), 120)
    if raw_title.lower().endswith(" - youtube"):
        raw_title = raw_title[:-10].strip()
    if raw_title.lower() == "youtube":
        raw_title = ""

    description = tidy_text(
        parser.meta.get("description") or parser.meta.get("og:description") or "",
        320,
    )
    if description.lower().startswith("share your videos with friends"):
        description = ""

    channel_id: str | None = None
    if parser.canonical:
        m_can = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", parser.canonical)
        if m_can:
            channel_id = m_can.group(1)
    if channel_id is None and parser.meta.get("identifier") and _YT_CHANNEL_ID_RE.match(parser.meta["identifier"]):
        channel_id = parser.meta["identifier"]
    if channel_id is None:
        m_any = _YT_CHANNEL_ID_IN_TEXT_RE.search(html or "")
        if m_any:
            channel_id = m_any.group(1) or m_any.group(2) or m_any.group(3)

    name = raw_title or (f"@{fallback_handle}" if fallback_handle else "")
    return {
        "name": name,
        "summary": description,
        "channel_id": channel_id,
    }


def parse_youtube_feed_xml(xml_text: str, *, limit: int = 12) -> tuple[str, list[dict[str, Any]]]:
    """Parse public YouTube Atom RSS feed for up to `limit` newest videos (no XXE, missing views stay None)."""
    text = (xml_text or "").strip()
    if not text or _DOCTYPE_RE.search(text):
        return "", []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return "", []

    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
        "media": "http://search.yahoo.com/mrss/",
    }

    feed_title = tidy_text(root.findtext("atom:title", default="", namespaces=ns), 120)
    posts: list[dict[str, Any]] = []

    for entry in root.findall("atom:entry", ns)[: max(1, limit)]:
        title = tidy_text(entry.findtext("atom:title", default="", namespaces=ns), 240)
        if not title:
            continue
        vid = tidy_text(entry.findtext("yt:videoId", default="", namespaces=ns), 40)
        published = tidy_text(entry.findtext("atom:published", default="", namespaces=ns), 40) or None
        link_el = entry.find("atom:link[@rel='alternate']", ns)
        link = link_el.attrib.get("href", "").strip() if link_el is not None else ""
        if not link and vid:
            link = f"https://www.youtube.com/watch?v={vid}"
        if link and not link.startswith("https://"):
            link = ""

        # BC7: missing views MUST stay None, never 0.
        views: int | None = None
        stats_el = entry.find("media:group/media:community/media:statistics", ns)
        if stats_el is not None:
            raw_v = stats_el.attrib.get("views")
            if raw_v is not None and raw_v.strip().isdigit():
                views = int(raw_v.strip())

        posts.append(
            {
                "id": vid or f"yt_{len(posts) + 1}",
                "url": link or None,
                "caption": title,
                "views": views,
                "published_at": published,
            }
        )

    return feed_title, posts
