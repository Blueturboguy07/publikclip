"""fetch stage (SPEC.md section 2): download a campaign's source footage.

`run(conn, cfg, campaign_id) -> list[Source]` downloads each URL in the campaign's
`source_footage_urls` into `$AUTOCLIP_HOME/sources/<campaign_id>/` with yt-dlp (Python
module) or a direct HTTP download for plain media links, copies local files, hashes every
file with sha256 and records it in the `sources` table. Footage whose hash is already in
`sources` (any campaign) is never recorded twice, and the duplicate file is removed.

Returns only the NEW Source records, so a re-run returns [] and is safe.
"""

from __future__ import annotations

import hashlib
import html as _html
import logging
import os
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import tempfile
import zipfile
import zlib
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import parse_qs, quote, unquote, urlparse, urlunparse

import httpx

from . import memberrules, requirements, rulelinks, sourceage
from .config import log_event
from .db import get_campaign, kv_get, kv_set, save_source
from .types import Source

log = logging.getLogger(__name__)

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".mpg", ".mpeg", ".ts"}
DIRECT_EXTS = VIDEO_EXTS
DOCUMENT_EXTS = {".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt"}
MAX_ITEMS_PER_URL = 3  # channel or playlist links: newest N videos only
MAX_FOLDER_ZIP_BYTES = 8 * 1024**3  # a Dropbox folder bigger than this is read from the start only, up to this much
BIG_FOLDER_ITEMS = 4  # and at most this many videos of it
MAX_FOLDER_ITEMS = 10  # Dropbox folder links: at most this many videos from the zip
MAX_MEMBER_BYTES = 4 * 1024**3
MIN_SOURCE_SECONDS = 8.0  # a downloaded video shorter than this (a logo sting, an end card) is not a source
SHORT_SKIP_MAX = 30  # Drive folder walk: at most this many short files dropped per linked folder
NOTION_TIMEOUT = 10.0  # seconds for one loadPageChunk call
NOTION_MAX_CHUNKS = 10
GDRIVE_MAX_DEPTH = 3  # subfolder levels below the linked Drive folder
GDRIVE_MAX_FOLDERS = 40  # folders listed per linked Drive folder, the linked folder included
UA = "Mozilla/5.0 (compatible; generic-http-client/1.0)"
DROPBOX_HOSTS = {"dropbox.com", "www.dropbox.com", "dl.dropboxusercontent.com"}
GOOGLE_HOSTS = {"drive.google.com", "docs.google.com", "drive.usercontent.google.com"}
NOTION_HOSTS = ("notion.com", "app.notion.com", "www.notion.so", "notion.so")  # plus any host ending .notion.site
NOTION_ENDPOINT = "https://app.notion.com/api/v3/loadPageChunk"
# Hosts that hold campaign footage (the same list the join step keeps links for, submit/contentrewards.py).
FOOTAGE_HOSTS = ("drive.google.com", "docs.google.com", "dropbox.com", "youtube.com", "youtu.be", "twitch.tv",
                 "mega.nz", "mediafire.com", "wetransfer.com", "we.tl", "vimeo.com", "onedrive.live.com", "1drv.ms",
                 "box.com", "frame.io", "f.io", "streamable.com", "kick.com", "footage.bloxclips.com")
BLOXCLIPS_HOST = "footage.bloxclips.com"  # a campaign's public footage page: /<slug>, its file list is JSON
BLOXCLIPS_FILES = "https://files.bloxclips.com"
BLOXCLIPS_MAX_FILES = 25
MAX_DOC_LINKS = 10  # Google Doc link lists: at most this many footage links are tried
# Hosts yt-dlp reads as video pages (a suffix match: www.youtube.com, m.twitch.tv, clips.twitch.tv ...).
VIDEO_SITE_HOSTS = (
    "youtube.com", "youtu.be", "youtube-nocookie.com", "twitch.tv", "vimeo.com", "tiktok.com", "instagram.com",
    "facebook.com", "fb.watch", "twitter.com", "x.com", "kick.com", "rumble.com", "streamable.com",
    "dailymotion.com", "bilibili.com", "loom.com", "medal.tv", "v.redd.it", "reddit.com", "odysee.com", "frame.io", "f.io",
)
LINK_KINDS = ("gdoc", "gdrive_file", "gdrive_folder", "dropbox", "video_site", "direct_file", "unknown")


def _default_http_client() -> httpx.Client:
    return httpx.Client(follow_redirects=True, timeout=60.0, headers={"User-Agent": UA})


# Every Dropbox request goes through a client from this factory (tests swap it for a MockTransport client).
HTTP_CLIENT_FACTORY: Callable[[], httpx.Client] = _default_http_client


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _is_direct(url: str) -> bool:
    try:
        return Path(urlparse(url).path).suffix.lower() in DIRECT_EXTS
    except ValueError:  # urlparse rejects things like "http://[bad"
        return False


def _download_direct(url: str, dest_dir: Path) -> list[Path]:
    name = Path(urlparse(url).path).name or "source.mp4"
    dest = dest_dir / name
    tmp = dest.with_suffix(dest.suffix + ".part")
    with httpx.stream("GET", url, follow_redirects=True, timeout=60.0, headers={"User-Agent": UA}) as r:
        r.raise_for_status()
        with open(tmp, "wb") as fh:
            for chunk in r.iter_bytes(1 << 20):
                fh.write(chunk)
    tmp.replace(dest)
    return [dest]


def is_dropbox(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in DROPBOX_HOSTS


def is_dropbox_folder(url: str) -> bool:
    if not is_dropbox(url):
        return False
    path = urlparse(url).path
    return path.startswith("/scl/fo/") or path.startswith("/sh/")


def dropbox_download_url(url: str) -> str:
    """Same URL with dl=1 (other params and their order kept, fragment dropped)."""
    parts = urlparse(url)
    # a pasted link can carry a space inside its query ("?%20rlkey=..."), and then Dropbox shows a page, not the file
    pairs = [re.sub(r"^(?:%20|\+|\s)+", "", p) for p in parts.query.split("&")] if parts.query else []
    out: list[str] = []
    done = False
    for pair in pairs:
        if pair.split("=", 1)[0] == "dl":
            if not done:
                out.append("dl=1")
                done = True
            continue
        out.append(pair)
    if not done:
        out.append("dl=1")
    return urlunparse(parts._replace(query="&".join(out), fragment=""))


def _safe_name(raw: str) -> str:
    """Basename of `raw` (either separator style) with characters outside [A-Za-z0-9._ -] replaced by _."""
    base = re.split(r"[\\/]", raw)[-1]
    return re.sub(r"[^A-Za-z0-9._ -]", "_", base)


def _content_disposition_name(header: str | None) -> str | None:
    if not header:
        return None
    m = re.search(r"filename\*\s*=\s*([^;]*)", header, re.IGNORECASE)
    if m:
        val = m.group(1).strip().strip('"')
        enc, sep, rest = val.partition("''")
        if sep:
            try:
                return unquote(rest, encoding=enc or "utf-8", errors="replace")
            except LookupError:
                return unquote(rest, errors="replace")
        return unquote(val, errors="replace")
    m = re.search(r'filename\s*=\s*(?:"([^"]*)"|([^;]*))', header, re.IGNORECASE)
    if m:
        return (m.group(1) if m.group(1) is not None else m.group(2)).strip()
    return None


def _stream_to(r: httpx.Response, tmp: Path) -> None:
    try:
        with open(tmp, "wb") as fh:
            for chunk in r.iter_bytes(1 << 20):
                fh.write(chunk)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _download_dropbox_file(url: str, dest_dir: Path) -> list[Path]:
    dl_url = dropbox_download_url(url)
    with HTTP_CLIENT_FACTORY() as client:
        with client.stream("GET", dl_url) as r:
            r.raise_for_status()
            name = ""
            cd = _content_disposition_name(r.headers.get("content-disposition"))
            if cd:
                name = _safe_name(cd)
            if not name:
                name = _safe_name(unquote(urlparse(url).path.rstrip("/").split("/")[-1]))
            if not name:
                name = "dropbox_source.mp4"
            if Path(name).suffix.lower() not in VIDEO_EXTS:
                return []
            dest = dest_dir / name
            tmp = dest_dir / (name + ".part")
            _stream_to(r, tmp)
    tmp.replace(dest)
    return [dest]


_document: ContextVar[str] = ContextVar("fetch_document", default="")  # name of the document a footage link gave


def _zip_stream_videos(chunks: Iterator[bytes], dest_dir: Path, *, max_items: int, max_bytes: int) -> list[Path]:
    """Save the first videos of a zip while it arrives, then stop reading. For folders too big to download whole.

    Dropbox streams its zips: files are stored uncompressed and the size only follows after the data, in a descriptor
    (signature, CRC, sizes). A file counts only when that CRC and size fit what was read. `max_bytes` limits the whole
    read; a file cut off by it is dropped."""
    buf = bytearray()
    seen = 0

    def more() -> bool:
        nonlocal seen
        chunk = next(chunks, None) if seen < max_bytes else None
        if not chunk:
            return False
        seen += len(chunk)
        buf.extend(chunk)
        return True

    def need(n: int) -> bool:
        while len(buf) < n:
            if not more():
                return False
        return True

    out: list[Path] = []
    used: set[str] = set()
    while len(out) < max_items and need(30) and buf[:4] == b"PK\x03\x04":
        _ver, flags, method, _t, _d, _crc, csize, _usize, nlen, xlen = struct.unpack("<HHHHHIIIHH", bytes(buf[4:30]))
        if not need(30 + nlen + xlen):
            break
        raw = bytes(buf[30:30 + nlen]).decode("utf-8", "replace")
        del buf[:30 + nlen + xlen]
        described = bool(flags & 8)
        if method != 0 or (not described and csize == 0xFFFFFFFF):
            break  # compressed, or a layout this reader does not know: keep what is complete
        name = _safe_name(raw)
        keep = not raw.endswith("/") and Path(name).suffix.lower() in VIDEO_EXTS
        while name in used:
            name = f"{Path(name).stem}_2{Path(name).suffix}"
        part = dest_dir / (name + ".part")
        crc, size, done = 0, 0, False
        fh = open(part, "wb") if keep else None
        try:
            def take(n: int) -> None:
                nonlocal crc, size
                data = bytes(buf[:n])
                del buf[:n]
                crc, size = zlib.crc32(data, crc), size + n
                if fh is not None:
                    fh.write(data)

            if not described:
                while size < csize and (buf or more()):
                    take(min(len(buf), csize - size))
                done = size == csize
            else:
                start = 0
                while True:
                    at = buf.find(b"PK\x07\x08", start)
                    if at < 0:
                        if len(buf) > 32:
                            take(len(buf) - 32)
                        start = 0
                        if not more():
                            break
                        continue
                    if not need(at + 24):
                        if len(buf) < at + 16:
                            break
                    want = zlib.crc32(bytes(buf[:at]), crc)
                    got = struct.unpack("<I", bytes(buf[at + 4:at + 8]))[0]
                    long_size = struct.unpack("<Q", bytes(buf[at + 8:at + 16]))[0]
                    short_size = struct.unpack("<I", bytes(buf[at + 8:at + 12]))[0]
                    if got == want and size + at in (long_size, short_size):
                        take(at)
                        del buf[:24 if long_size == size else 16]
                        done = True
                        break
                    start = at + 4
        finally:
            if fh is not None:
                fh.close()
            if not done:
                part.unlink(missing_ok=True)
        if not done:
            break
        if keep:
            if 0 < size <= MAX_MEMBER_BYTES:
                used.add(name)
                part.replace(dest_dir / name)
                out.append(dest_dir / name)
            else:
                part.unlink(missing_ok=True)
    return out


def _content_length(r: httpx.Response) -> int:
    try:
        return int(r.headers.get("content-length") or 0)
    except ValueError:
        return 0


def _download_dropbox_folder(url: str, dest_dir: Path) -> list[Path]:
    dl_url = dropbox_download_url(url)
    fd, zpath = tempfile.mkstemp(suffix=".zip", prefix="dropbox_", dir=dest_dir)
    os.close(fd)
    zip_path = Path(zpath)
    try:
        with HTTP_CLIENT_FACTORY() as client:
            with client.stream("GET", dl_url) as r:
                r.raise_for_status()
                if _content_length(r) > MAX_FOLDER_ZIP_BYTES:
                    return _zip_stream_videos(r.iter_bytes(1 << 20), dest_dir, max_items=BIG_FOLDER_ITEMS,
                                              max_bytes=MAX_FOLDER_ZIP_BYTES)
                _stream_to(r, zip_path)
        if not zipfile.is_zipfile(zip_path):
            raise RuntimeError("dropbox folder download did not return a zip")
        out: list[Path] = []
        used: set[str] = set()
        with zipfile.ZipFile(zip_path) as zf:
            members = []
            for info in zf.infolist():
                if info.is_dir():
                    continue
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_IFMT(mode) and not stat.S_ISREG(mode):
                    continue  # symlinks and other special entries
                base = _safe_name(info.filename)
                if Path(base).suffix.lower() not in VIDEO_EXTS or info.file_size > MAX_MEMBER_BYTES:
                    continue
                members.append(info)
            members.sort(key=lambda i: i.filename)
            for info in members[:MAX_FOLDER_ITEMS]:
                name = _safe_name(info.filename)
                if name in used:
                    stem, ext = Path(name).stem, Path(name).suffix
                    n = 2
                    while f"{stem}_{n}{ext}" in used:
                        n += 1
                    name = f"{stem}_{n}{ext}"
                used.add(name)
                target = dest_dir / name
                if target.is_file() and target.stat().st_size == info.file_size:
                    out.append(target)
                    continue
                part = dest_dir / (name + ".part")
                try:
                    with zf.open(info) as src, open(part, "wb") as fh:
                        shutil.copyfileobj(src, fh, 1 << 20)
                except BaseException:
                    part.unlink(missing_ok=True)
                    raise
                part.replace(target)
                out.append(target)
        return out
    finally:
        zip_path.unlink(missing_ok=True)


def is_google(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in GOOGLE_HOSTS


def is_frameio(url: str) -> bool:
    try:
        host = (urlparse(str(url or "")).hostname or "").lower()
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in ("f.io", "frame.io", "app.frame.io"))


_GID = r"([A-Za-z0-9_-]+)"


def _google_parts(url: str) -> tuple[str, dict[str, list[str]]] | None:
    if not is_google(url):
        return None
    try:
        parts = urlparse(url)
    except ValueError:
        return None
    return parts.path, parse_qs(parts.query)


def gdrive_file_id(url: str) -> str | None:
    gp = _google_parts(url)
    if gp is None:
        return None
    path, query = gp
    m = re.match(rf"^/file(?:/u/\d+)?/d/{_GID}(?:/|$)", path)
    if m:
        return m.group(1)
    if path.rstrip("/") in ("/open", "/uc", "/download"):
        ids = [i for i in query.get("id", []) if re.fullmatch(_GID, i)]
        if ids:
            return ids[0]
    return None


def gdrive_folder_id(url: str) -> str | None:
    gp = _google_parts(url)
    if gp is None:
        return None
    m = re.match(rf"^/drive(?:/u/\d+)?(?:/mobile)?/folders/{_GID}(?:/|$)", gp[0])
    if m:
        return m.group(1)
    if gp[0].rstrip("/") == "/folderview":
        ids = [i for i in gp[1].get("id", []) if re.fullmatch(_GID, i)]
        if ids:
            return ids[0]
    return None


def gdoc_id(url: str) -> str | None:
    """Document id of any Google Doc link (/document/d/<id>/edit, /edit?tab=.., /view, /preview, /pub, /u/N/...).
    A published link (/document/d/e/<id>/pub) gives its publication id; see gdoc_is_published."""
    gp = _google_parts(url)
    if gp is None or (urlparse(url).hostname or "").lower() != "docs.google.com":
        return None
    path = gp[0]
    m = re.match(rf"^(?:/u/\d+)?/document(?:/u/\d+)?/d/e/{_GID}(?:/|$)", path)
    if m:
        return m.group(1)
    m = re.match(rf"^(?:/u/\d+)?/document(?:/u/\d+)?/d/{_GID}(?:/|$)", path)
    return m.group(1) if m else None


def gdoc_is_published(url: str) -> bool:
    """True for a "publish to the web" link (/document/d/e/<publication id>/pub)."""
    gp = _google_parts(url)
    if gp is None or gdoc_id(url) is None:
        return False
    return re.match(r"^(?:/u/\d+)?/document(?:/u/\d+)?/d/e/", gp[0]) is not None


def _google_not_footage(url: str) -> bool:
    """docs.google.com spreadsheets, forms and presentations never hold footage."""
    gp = _google_parts(url)
    if gp is None or (urlparse(url).hostname or "").lower() != "docs.google.com":
        return False
    return re.match(r"^/(?:spreadsheets|forms|presentation)(?:/|$)", gp[0]) is not None


def _is_html_response(r: httpx.Response) -> bool:
    return (r.headers.get("content-type") or "").strip().lower().startswith("text/html")


def _host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def classify(url: str) -> str:
    """What kind of footage link `url` is, decided before any downloader sees it. One of "gdoc", "gdrive_file",
    "gdrive_folder", "dropbox", "bloxclips", "video_site", "direct_file", "unknown". Every Google Doc shape (edit, edit?tab=..,
    view, preview, pub, with or without /u/N) is "gdoc" and never goes to yt-dlp; so is no Drive folder."""
    u = (url or "").strip()
    if not isinstance(url, str) or not re.match(r"^https?://", u, re.IGNORECASE):
        return "unknown"
    if is_google(u):
        if gdoc_id(u) is not None:
            return "gdoc"
        if gdrive_folder_id(u):
            return "gdrive_folder"
        if gdrive_file_id(u):
            return "gdrive_file"
        return "unknown"
    if is_dropbox(u):
        return "dropbox"
    if _is_direct(u):
        return "direct_file"
    host = _host_of(u)
    if host == BLOXCLIPS_HOST:
        return "bloxclips"
    if host and any(host == h or host.endswith("." + h) for h in VIDEO_SITE_HOSTS):
        return "video_site"
    return "unknown"


def _read_capped(r: httpx.Response, cap: int = 256 * 1024) -> str:
    """The start of a (small) HTML answer as text, without pulling a big body into memory."""
    buf = bytearray()
    for chunk in r.iter_bytes(1 << 16):
        buf.extend(chunk)
        if len(buf) >= cap:
            break
    return bytes(buf).decode("utf-8", errors="replace")


def _html_problem(body: str) -> str:
    """Why Google answered with a web page instead of a file (best effort)."""
    low = body.lower()
    if "quota" in low or "too many users have viewed or downloaded" in low:
        return "download quota exceeded, try again later"
    if ("sign in" in low or "servicelogin" in low or "request access" in low or "you need access" in low
            or "need permission" in low):
        return "sign-in or access required, the file is not shared with everyone who has the link"
    if "virus" in low:
        return "google returned a virus scan page instead of the file"
    return "google returned a web page instead of the file"


def _gdrive_direct(file_id: str, dest_dir: Path, used: set[str] | None = None) -> list[Path]:
    dl_url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    with HTTP_CLIENT_FACTORY() as client:
        with client.stream("GET", dl_url) as r:
            if r.status_code in (401, 403, 404):
                raise RuntimeError(f"google drive file {file_id} is not publicly downloadable "
                                   f"(HTTP {r.status_code}: not found, or not shared with everyone who has the link)")
            r.raise_for_status()
            if _is_html_response(r):
                raise RuntimeError(f"google drive file {file_id} is not publicly downloadable "
                                   f"({_html_problem(_read_capped(r))})")
            name = ""
            cd = _content_disposition_name(r.headers.get("content-disposition"))
            if cd:
                name = _safe_name(cd)
            if not name:
                name = f"gdrive_{file_id}.mp4"
            if Path(name).suffix.lower() not in VIDEO_EXTS:
                if used is None and Path(name).suffix.lower() in DOCUMENT_EXTS:
                    _document.set(name)
                return []
            if used is not None:
                if name in used:  # same name as an earlier item of this folder download
                    stem, ext = Path(name).stem, Path(name).suffix
                    n = 2
                    while f"{stem}_{n}{ext}" in used:
                        n += 1
                    name = f"{stem}_{n}{ext}"
                used.add(name)
            dest = dest_dir / name
            tmp = dest_dir / (name + ".part")
            try:
                _stream_to(r, tmp)
            except BaseException:
                if used is not None:
                    used.discard(name)
                raise
    tmp.replace(dest)
    return [dest]


def _download_gdrive_file(file_id: str, dest_dir: Path, used: set[str] | None = None,
                          ytdlp_fallback: bool = False, original_url: str | None = None) -> list[Path]:
    """Download one Drive file without yt-dlp. With `ytdlp_fallback` a failed direct download is retried through
    yt-dlp (newest version of the running environment) with the link the campaign gave (`original_url`); both
    errors are reported when that fails too."""
    try:
        return _gdrive_direct(file_id, dest_dir, used)
    except Exception as direct_err:  # noqa: BLE001
        if not ytdlp_fallback:
            raise
        try:
            return _download_ytdlp(original_url or f"https://drive.google.com/file/d/{file_id}/view", dest_dir, 1)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"{direct_err}; yt-dlp fallback failed: {e}") from e


_ANCHOR_RE = re.compile(r"<a\b[^>]*?\bhref\s*=\s*(?:\"([^\"]*)\"|'([^']*)')[^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL)
_TITLE_RE = re.compile(r"<div\b[^>]*\bclass\s*=\s*[\"'][^\"']*\bflip-entry-title\b[^\"']*[\"'][^>]*>(.*?)</div>",
                       re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]*>")
_FOLDER_NOT_PUBLIC = "drive folder is empty or not public (google drive folder listing empty or private)"


_campaign_title: ContextVar[str] = ContextVar("fetch_campaign_title", default="")  # set by run() for the Drive walk
_short_check: ContextVar[tuple[Callable[[Path, float], None], set[Path]] | None] = ContextVar(
    "fetch_short_check", default=None)  # set by run() so the Drive walk logs and counts dropped short files
_TITLE_TOKEN_RE = re.compile(r"\d+(?:\.\d+)+|[^\W_]+")  # a dotted number such as 1.3 is one token
_NON_FOOTAGE_FOLDER_WORDS = ("logo", "font", "color", "colour", "png", "screenshot", "minimap", "social", "example",
                             "thumbnail", "brand", "code", "banner")
_NON_FOOTAGE_LABEL_WORDS = ("example", "inspiration", "logo", "font", "brand kit", "brand asset", "promo code",
                            "end card", "thumbnail", "watermark", "overlay", "banner", "do not reupload",
                            "don't reupload")


def is_non_footage_label(text: str) -> bool:
    """True when the text around a link in a brief says it is not footage to clip (examples, logos, end cards ...)."""
    low = (text or "").lower().replace("\u2019", "'")
    return any(w in low for w in _NON_FOOTAGE_LABEL_WORDS)


def is_non_footage_folder(name: str) -> bool:
    """True for a Drive folder name that holds images, brand files or other people's clips, not footage."""
    low = (name or "").lower()
    return low.strip() in ("art", "assets") or any(w in low for w in _NON_FOOTAGE_FOLDER_WORDS)


def _title_tokens(text: str) -> set[str]:
    return {t for t in _TITLE_TOKEN_RE.findall((text or "").lower()) if len(t) >= 2}


def parse_gdrive_folder_entries(html: str) -> list[dict[str, str]]:
    """Every entry of an embeddedfolderview page, in listing order: {"id", "name", "kind"} with kind folder or file."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for m in _ANCHOR_RE.finditer(html if isinstance(html, str) else ""):
        href = _html.unescape(m.group(1) if m.group(1) is not None else m.group(2) or "")
        fm = re.search(rf"/drive/(?:u/\d+/)?folders/{_GID}", href)
        kind = "folder"
        if not fm:
            fm = re.search(rf"/file/(?:u/\d+/)?d/{_GID}", href)
            kind = "file"
        if not fm or fm.group(1) in seen:
            continue
        inner = m.group(3) or ""
        tm = _TITLE_RE.search(inner)
        name = _html.unescape(_TAG_RE.sub("", tm.group(1) if tm else inner)).strip()
        name = re.sub(r"\s+", " ", name)
        seen.add(fm.group(1))
        out.append({"id": fm.group(1), "name": name, "kind": kind})
    return out


def _list_gdrive_folder(folder_id: str, top: bool) -> list[dict[str, str]]:
    """Entries of one folder listing (embeddedfolderview, the page of a public folder; no yt-dlp: its GoogleDrive:Folder
    extractor feeds a failed API answer (the bool False) into a regex and dies with "expected string or bytes-like
    object, got 'bool'"). The linked folder raises when it cannot be read or is empty; a subfolder that cannot be
    read counts as empty."""
    try:
        with HTTP_CLIENT_FACTORY() as client:
            r = client.get(f"https://drive.google.com/embeddedfolderview?id={folder_id}")
            if r.status_code in (401, 403, 404) or _host_of(str(r.url)) == "accounts.google.com":
                raise RuntimeError(_FOLDER_NOT_PUBLIC)
            r.raise_for_status()
            entries = parse_gdrive_folder_entries(r.text)
    except Exception:  # noqa: BLE001
        if top:
            raise
        return []
    if top and not entries:
        raise RuntimeError(_FOLDER_NOT_PUBLIC)
    return entries


def _drop_if_short(path: Path, used: set[str] | None = None,
                   on_short: Callable[[Path, float], None] | None = None) -> bool:
    """Drop `path` when its duration is under MIN_SOURCE_SECONDS (a logo sting or end card, not footage)."""
    ctx = _short_check.get()
    cb = on_short or (ctx[0] if ctx is not None else None)
    seconds = video_seconds(path)
    if seconds is not None and seconds < MIN_SOURCE_SECONDS:
        path.unlink(missing_ok=True)
        if used is not None:
            used.discard(path.name)
        if cb is not None:
            cb(path, seconds)
        return True
    if ctx is not None:
        ctx[1].add(path)
    return False


def _download_gdrive_folder(folder_id: str, dest_dir: Path) -> list[Path]:
    """Download the video files of a Drive folder and of its footage subfolders (at most GDRIVE_MAX_DEPTH levels deep,
    GDRIVE_MAX_FOLDERS folders listed, MAX_FOLDER_ITEMS kept files, SHORT_SKIP_MAX short files dropped). Subfolders
    whose name shares a word with the campaign title go first; image, brand and example folders are skipped unless the
    level holds nothing else."""
    tokens = _title_tokens(_campaign_title.get())
    out: list[Path] = []
    used: set[str] = set()
    visited = {folder_id}
    n = {"listed": 0, "tried": 0, "failed": 0, "short": 0}
    first_error = ""

    def walk(fid: str, depth: int) -> None:
        nonlocal first_error
        entries = _list_gdrive_folder(fid, top=depth == 0)
        n["listed"] += 1
        videos = sorted((e for e in entries if e["kind"] == "file" and Path(e["name"]).suffix.lower() in VIDEO_EXTS),
                        key=lambda e: e["name"])
        for v in videos:
            if n["tried"] >= MAX_FOLDER_ITEMS or n["short"] >= SHORT_SKIP_MAX:
                return
            n["tried"] += 1
            try:
                got = _download_gdrive_file(v["id"], dest_dir, used)
            except Exception as e:  # noqa: BLE001  (one private or broken file must not lose the rest)
                n["failed"] += 1
                first_error = first_error or str(e)
                continue
            kept = [f for f in got if not _drop_if_short(f, used)]
            if got and not kept:
                n["tried"] -= 1
                n["short"] += 1
                if n["short"] >= SHORT_SKIP_MAX:
                    return
            out.extend(kept)
        if depth >= GDRIVE_MAX_DEPTH:
            return
        folders = [e for e in entries if e["kind"] == "folder"]
        if not all(e["kind"] == "folder" and is_non_footage_folder(e["name"]) for e in entries):
            folders = [e for e in folders if not is_non_footage_folder(e["name"])]
        first = [e for e in folders if tokens & _title_tokens(e["name"])]
        for e in first + [e for e in folders if e not in first]:
            if n["tried"] >= MAX_FOLDER_ITEMS or n["short"] >= SHORT_SKIP_MAX or n["listed"] >= GDRIVE_MAX_FOLDERS:
                return
            if e["id"] not in visited:
                visited.add(e["id"])
                walk(e["id"], depth + 1)

    walk(folder_id, 0)
    if n["tried"] and n["failed"] == n["tried"] and not n["short"]:
        raise RuntimeError(f"no file in the google drive folder could be downloaded: {first_error}")
    if not out:
        if n["short"]:
            raise RuntimeError("all files were shorter than 8 seconds")
        raise RuntimeError(f"drive folder has no video files ({n['listed'] - 1} subfolders searched)")
    return out


def _is_footage_host(url: str) -> bool:
    host = _host_of(url)
    return any(host == h or host.endswith("." + h) for h in FOOTAGE_HOSTS)


def is_notion(url: str) -> bool:
    host = _host_of(url) if isinstance(url, str) and re.match(r"^https?://", url.strip(), re.IGNORECASE) else ""
    return host in NOTION_HOSTS or host.endswith(".notion.site")


def _notion_post(url: str, body: dict[str, Any]) -> Any:
    """One plain POST: no cookies, no credentials, a short timeout."""
    with HTTP_CLIENT_FACTORY() as client:
        r = client.post(url, json=body, timeout=NOTION_TIMEOUT)
        r.raise_for_status()
        return r.json()


def expand_notion(url: str, post: Callable[[str, dict[str, Any]], Any] | None = None) -> list[dict[str, str]]:
    """Links of a public Notion page, in page order, as {"url", "label"} (label: the plain text of the whole block the
    link sits in). Reads the page through loadPageChunk, following its cursor for at most NOTION_MAX_CHUNKS chunks.
    Links back to Notion are left out and a URL is returned once. Never raises: an unreadable page gives [] (a call
    that fails after some chunks gives the links of those chunks)."""
    m = re.search(r"([0-9a-fA-F]{32})$", urlparse((url or "").strip()).path.rstrip("/")) if isinstance(url, str) else None
    if m is None:
        return []
    h = m.group(1).lower()
    page_id = f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
    post = post or _notion_post
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    cursor: Any = {"stack": []}
    for chunk in range(NOTION_MAX_CHUNKS):
        body = {"pageId": page_id, "limit": 100, "cursor": cursor, "chunkNumber": chunk, "verticalColumns": False}
        try:
            data = post(NOTION_ENDPOINT, body)
            blocks = data["recordMap"]["block"]
            items = list(blocks.values())
        except Exception:  # noqa: BLE001
            return out
        for item in items:
            try:
                value = item["value"]
                value = value["value"] if "value" in value else value
                title = value["properties"]["title"]
                label = "".join(seg[0] for seg in title)
                links = [a[1] for seg in title if len(seg) > 1 for a in seg[1] if a[0] == "a"]
            except Exception:  # noqa: BLE001  (a block without rich text)
                continue
            for link in links:
                if isinstance(link, str) and re.match(r"^https?://", link) and not is_notion(link) and link not in seen:
                    seen.add(link)
                    out.append({"url": link, "label": label})
        cursor = data.get("cursor")
        if not isinstance(cursor, dict) or not cursor.get("stack"):
            break
    return out


def notion_text(url: str, post: Callable[[str, dict[str, Any]], Any] | None = None) -> str:
    """The text of a public Notion page, one line per block in the order the page data lists them. "" when any part of
    the page cannot be read: half a rule page must never pass for the whole."""
    m = re.search(r"([0-9a-fA-F]{32})$", urlparse((url or "").strip()).path.rstrip("/"))
    if m is None:
        return ""
    h = m.group(1).lower()
    page_id = f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
    post = post or _notion_post
    lines: dict[str, str] = {}
    cursor: Any = {"stack": []}
    for chunk in range(NOTION_MAX_CHUNKS):
        body = {"pageId": page_id, "limit": 100, "cursor": cursor, "chunkNumber": chunk, "verticalColumns": False}
        try:
            data = post(NOTION_ENDPOINT, body)
            blocks = data["recordMap"]["block"]
        except Exception:  # noqa: BLE001
            return ""
        for key, item in blocks.items():
            try:
                value = item["value"]
                value = value["value"] if "value" in value else value
                line = "".join(seg[0] for seg in value["properties"]["title"]).strip()
            except Exception:  # noqa: BLE001  (a block without rich text)
                continue
            if line:
                lines[key] = line if line[-1] in ".!?:;" else line + "."
        cursor = data.get("cursor")
        if not isinstance(cursor, dict) or not cursor.get("stack"):
            return "\n".join(lines.values())
    return ""


# ---- Google Docs: links come from the HTML export (hyperlinks and plain text), not from the text export ------

_URL_RE = re.compile(r"https?://[^\s<>\"]+", re.IGNORECASE)
_HREF_ATTR_RE = re.compile(r"\bhref\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"(<(?:/?[A-Za-z][A-Za-z0-9]*(?=[\s/>])[^>]*|!--.*?--|![^>]*)>)", re.DOTALL)
_DROP_RE = re.compile(r"<(script|style)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_INLINE_TAGS = {"a", "span", "b", "i", "u", "em", "strong", "font", "sup", "sub", "s", "small", "mark", "code", "big"}
_TRAIL = ").,;\"'>]"


def _unwrap_google_redirect(url: str) -> str:
    """https://www.google.com/url?q=<real url>&sa=D... gives the real url (nested wrappers too)."""
    for _ in range(3):
        try:
            parts = urlparse(url)
        except ValueError:
            return url
        if (parts.hostname or "").lower() not in ("www.google.com", "google.com") or parts.path != "/url":
            return url
        q = parse_qs(parts.query)
        target = next((v for key in ("q", "url") for v in q.get(key, []) if re.match(r"^https?://", v, re.I)), None)
        if not target:
            return url
        url = target
    return url


def links_from_gdoc_html(html: str) -> list[str]:
    """Every link of a Google Doc (HTML export, mobilebasic or published page; plain text works too), in document
    order and without duplicates: each <a href> (google.com/url?q= redirects unwrapped, so a hyperlink whose text is
    not the URL still counts) and each plain-text http(s) URL. Not filtered: the caller decides which kinds it wants."""
    if not isinstance(html, str) or not html:
        return []
    html = _DROP_RE.sub(" ", html)
    out: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        link = _unwrap_google_redirect(_html.unescape(raw).strip())
        link = link.rstrip(_TRAIL)
        if re.match(r"^https?://\S", link, re.IGNORECASE) and link not in seen:
            seen.add(link)
            out.append(link)

    buf: list[str] = []

    def flush() -> None:
        if buf:
            for m in _URL_RE.findall(_html.unescape("".join(buf))):
                add(m)
            buf.clear()

    for i, tok in enumerate(_HTML_TAG_RE.split(html)):
        if i % 2 == 1:  # a tag (the split keeps them at the odd positions); "<https://x>" in plain text is text
            name = re.match(r"</?\s*([A-Za-z0-9]+)", tok)
            name = name.group(1).lower() if name else ""
            if name == "a" and not tok.startswith("</"):
                hm = _HREF_ATTR_RE.search(tok)
                if hm:
                    flush()
                    add(hm.group(1) if hm.group(1) is not None else hm.group(2) or "")
            if name not in _INLINE_TAGS:
                buf.append(" ")
        else:
            buf.append(tok)
    flush()
    return out


def _is_footage_link(link: str) -> bool:
    return classify(link) not in ("unknown", "gdoc")


def _gdoc_page_is_login(r: httpx.Response, body: str) -> bool:
    if _host_of(str(r.url)) == "accounts.google.com":
        return True
    head = body[:4000].lower()
    return bool(re.search(r"<title>\s*(sign[ -]?in|google accounts)", head)) or "accounts.google.com/servicelogin" in head


_GDOC_NOT_PUBLIC = "google doc is not public: ask the campaign owner or open it once in the browser"


def _gdoc_all_links(client: httpx.Client, doc_id: str, published: bool) -> list[str]:
    """All links of one Google Doc: the HTML export first (a published doc: its /pub page), the mobilebasic page when
    the export cannot be read. Raises when the doc is not public or cannot be read at all."""
    if published:
        urls = [f"https://docs.google.com/document/d/e/{doc_id}/pub"]
    else:
        urls = [f"https://docs.google.com/document/d/{doc_id}/export?format=html",
                f"https://docs.google.com/document/d/{doc_id}/mobilebasic"]
    links: list[str] = []
    not_public = False
    read_ok = False
    last_err = ""
    for u in urls:
        try:
            r = client.get(u)
        except httpx.HTTPError as e:
            last_err = f"google doc could not be read: {type(e).__name__}: {e}"
            continue
        if r.status_code in (401, 403, 404) or _host_of(str(r.url)) == "accounts.google.com":
            not_public = True
            break  # the other page of the same doc is just as private
        if not r.is_success:
            last_err = f"google doc could not be read: HTTP {r.status_code}"
            continue
        body = r.text
        if _gdoc_page_is_login(r, body):
            not_public = True
            break
        read_ok = True
        for link in links_from_gdoc_html(body):
            if link not in links:
                links.append(link)
        break  # read fine: the mobilebasic page is only for an export that could not be read
    if not read_ok:
        if not_public:
            raise RuntimeError(_GDOC_NOT_PUBLIC)
        raise RuntimeError(last_err or _GDOC_NOT_PUBLIC)
    return links


def _download_gdoc(doc_id: str, dest_dir: Path, max_items: int, published: bool = False) -> list[Path]:
    with HTTP_CLIENT_FACTORY() as client:
        links = _gdoc_all_links(client, doc_id, published)
        footage = [x for x in links if _is_footage_link(x)]
        seen_docs = {doc_id}
        total = len(links)
        for nested in [x for x in links if classify(x) == "gdoc"]:  # one level of nested docs, never deeper
            nid = gdoc_id(nested)
            if nid in seen_docs:
                continue
            seen_docs.add(nid)
            try:
                sub = _gdoc_all_links(client, nid, gdoc_is_published(nested))
            except Exception:  # noqa: BLE001  (a private nested doc must not lose the rest)
                continue
            total += len(sub)
            footage.extend(x for x in sub if _is_footage_link(x) and x not in footage)
    footage = footage[:MAX_DOC_LINKS]
    if not footage:
        raise RuntimeError(f"google doc has no footage links (found {total} links, none to video hosts)")
    out: list[Path] = []
    first_error = ""
    for link in footage:
        try:
            out.extend(default_downloader(link, dest_dir, max_items))
        except Exception as e:  # noqa: BLE001  (one dead link must not lose the rest)
            if not first_error:
                first_error = str(e)
    if not out and first_error:
        raise RuntimeError(f"no footage link in the google doc could be downloaded: {first_error}")
    return out


def _download_google(url: str, dest_dir: Path, max_items: int) -> list[Path]:
    kind = classify(url)
    if _google_not_footage(url):
        raise RuntimeError("google link is not footage (spreadsheet, form or presentation)")
    if kind == "gdrive_folder":
        return _download_gdrive_folder(gdrive_folder_id(url) or "", dest_dir)
    if kind == "gdoc":
        return _download_gdoc(gdoc_id(url) or "", dest_dir, max_items, gdoc_is_published(url))
    if kind == "gdrive_file":
        return _download_gdrive_file(gdrive_file_id(url) or "", dest_dir, ytdlp_fallback=True, original_url=url)
    raise RuntimeError(f"unsupported google link: {url}")


_YTDLP_LOGGED = False


def ytdlp_version() -> str:
    """Version of the yt-dlp module of the running Python environment (never a copy under the publikclip home)."""
    try:
        import yt_dlp.version as _v

        return str(_v.__version__)
    except Exception:  # noqa: BLE001
        return "unknown"


def _log_ytdlp_once(cfg: Any = None) -> None:
    """Log which yt-dlp is in use, once per process."""
    global _YTDLP_LOGGED
    if _YTDLP_LOGGED:
        return
    _YTDLP_LOGGED = True
    version = ytdlp_version()
    try:
        import yt_dlp

        where = str(Path(yt_dlp.__file__).parent)
    except Exception:  # noqa: BLE001
        where = ""
    log.info("yt-dlp %s (%s)", version, where)
    if cfg is not None:
        log_event(cfg, "fetch", "info", "yt-dlp version in use", version=version, location=where)


def _download_ytdlp(url: str, dest_dir: Path, max_items: int) -> list[Path]:
    # Never hand yt-dlp a link kind it cannot read: its GoogleDrive:Folder extractor dies with
    # "expected string or bytes-like object, got 'bool'" and a Google Doc is "Unsupported URL".
    if classify(url) in ("gdoc", "gdrive_folder"):
        raise RuntimeError(f"not a media link for yt-dlp ({classify(url)})")
    import yt_dlp  # lazy: keeps import cheap and lets tests run without the network stack

    _log_ytdlp_once()
    opts: dict[str, Any] = {
        "outtmpl": str(dest_dir / "%(extractor)s_%(id)s.%(ext)s"),
        "format": "bv*[height<=1080]+ba/b[height<=1080]/b",
        "merge_output_format": "mp4",
        "playlistend": max_items,
        "noplaylist": False,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": False,
        "retries": 3,
        "fragment_retries": 3,
        "restrictfilenames": True,
        "max_filesize": 4 * 1024**3,
        "js_runtimes": {"deno": {}, "node": {}},  # without one YouTube answers some downloads with 403
    }
    before = {p for p in dest_dir.iterdir()}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    # The files yt-dlp says it produced (an already downloaded file is skipped by yt-dlp and would be missing from a
    # directory diff, which made a re-run end with "fetched, sources 0"), plus anything new in the directory.
    paths = _ytdlp_paths(info)
    out = [p for p in paths if p.is_file() and p.suffix.lower() in VIDEO_EXTS]
    out += [p for p in sorted(dest_dir.iterdir()) if p not in before and p.suffix.lower() in VIDEO_EXTS and p not in out]
    return out


def _ytdlp_paths(info: Any) -> list[Path]:
    """File paths named in a yt-dlp info dict (a playlist's entries included); tolerant of missing or odd fields."""
    found: list[Path] = []

    def walk(d: Any, depth: int = 0) -> None:
        if not isinstance(d, dict) or depth > 4:
            return
        for rd in d.get("requested_downloads") or []:
            fp = rd.get("filepath") if isinstance(rd, dict) else None
            if isinstance(fp, str) and fp:
                found.append(Path(fp))
        fp = d.get("filepath")
        if isinstance(fp, str) and fp:
            found.append(Path(fp))
        for e in d.get("entries") or []:
            walk(e, depth + 1)

    walk(info)
    return list(dict.fromkeys(found))


def _copy_local(url: str, dest_dir: Path) -> list[Path]:
    p = Path(url.removeprefix("file://")).expanduser()
    if p.is_dir():
        files = [f for f in sorted(p.iterdir()) if f.suffix.lower() in VIDEO_EXTS]
    elif p.is_file():
        files = [p]
    else:
        return []
    out = []
    for f in files:
        d = dest_dir / f.name
        if not d.exists():
            shutil.copy2(f, d)
        out.append(d)
    return out



FRAMEIO_HOSTS = ("f.io", "frame.io", "app.frame.io", "next.frame.io")
_TRAILER_NAME_RE = re.compile(r"\b(trailer|teaser|promo|repost|example|vertical_ad)\b", re.I)


def is_frameio(url: str) -> bool:
    host = _host_of(url) if isinstance(url, str) else ""
    return any(host == h or host.endswith("." + h) for h in FRAMEIO_HOSTS)


def _extract_frameio_media_urls(body_text: str) -> list[tuple[str, str, float | None]]:
    """Extract `(download_url, filename, duration_s)` tuples from Frame.io share HTML/JSON."""
    import json as _json

    candidates: list[tuple[str, str, float | None]] = []
    seen_urls: set[str] = set()

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            dl = (
                obj.get("original")
                or obj.get("h264_1080_best")
                or obj.get("download_url")
                or obj.get("media_url")
                or ((obj.get("downloads") or {}).get("original") if isinstance(obj.get("downloads"), dict) else None)
            )
            if not dl and isinstance(obj.get("downloads"), dict):
                for k in ("original", "h264_1080_best", "h264_720", "h264_540"):
                    if isinstance(obj["downloads"].get(k), str) and obj["downloads"][k].startswith("https://"):
                        dl = obj["downloads"][k]
                        break
            if isinstance(dl, str) and dl.startswith("https://") and dl not in seen_urls:
                name = str(obj.get("name") or obj.get("filename") or "frameio_asset.mp4")
                dur_raw = obj.get("duration") or obj.get("duration_s")
                dur: float | None = None
                if dur_raw is not None:
                    try:
                        dur = float(dur_raw)
                    except (TypeError, ValueError):
                        dur = None
                seen_urls.add(dl)
                candidates.append((dl, name, dur))
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, list):
            for el in obj:
                _walk(el)

    try:
        parsed = _json.loads(body_text)
        _walk(parsed)
    except Exception:
        pass

    for m in re.finditer(r'<script[^>]+type="application/json"[^>]*>(.*?)</script>', body_text or "", re.S | re.I):
        try:
            _walk(_json.loads(_html.unescape(m.group(1))))
        except Exception:
            continue

    for um in re.finditer(r"https://[^\"'\s<>]+\.(?:mp4|mov)(?:\?[^\"'\s<>]*)?", body_text or "", re.I):
        u = _html.unescape(um.group(0))
        if u not in seen_urls:
            seen_urls.add(u)
            fname = Path(urlparse(u).path).name or "frameio_asset.mp4"
            candidates.append((u, fname, None))

    # Prioritize raw long-form footage (>= 60s and non-trailer filename) over short promo/trailers
    if len(candidates) > 1:
        long_raw = [
            c for c in candidates
            if not _TRAILER_NAME_RE.search(c[1]) and (c[2] is None or c[2] >= 60.0)
        ]
        if long_raw:
            candidates = long_raw + [c for c in candidates if c not in long_raw]
    return candidates


def _download_frameio(url: str, dest_dir: Path, max_items: int = MAX_ITEMS_PER_URL) -> list[Path]:
    """Download public Frame.io share footage (`f.io/...` or `app.frame.io/...`) via share JSON/HTML or yt-dlp."""
    out: list[Path] = []
    try:
        with HTTP_CLIENT_FACTORY() as client:
            r = client.get(url)
            r.raise_for_status()
            ctype = (r.headers.get("content-type") or "").lower()
            if any(v in ctype for v in ("video/", "application/octet-stream")):
                name = Path(urlparse(str(r.url)).path).name or "frameio_source.mp4"
                if Path(name).suffix.lower() not in VIDEO_EXTS:
                    name += ".mp4"
                dest = dest_dir / name
                dest.write_bytes(r.content)
                if not _drop_if_short(dest):
                    return [dest]
            media_items = _extract_frameio_media_urls(r.text)
            for dl_url, raw_name, _dur in media_items[:max_items]:
                safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("_") or "frameio_source.mp4"
                if Path(safe_name).suffix.lower() not in VIDEO_EXTS:
                    safe_name += ".mp4"
                dest = dest_dir / safe_name
                tmp = dest.with_suffix(dest.suffix + ".part")
                with client.stream("GET", dl_url) as sr:
                    sr.raise_for_status()
                    with open(tmp, "wb") as fh:
                        for chunk in sr.iter_bytes(1 << 20):
                            fh.write(chunk)
                tmp.replace(dest)
                if not _drop_if_short(dest):
                    out.append(dest)
        if out:
            # If multiple clips were downloaded and >=60s raw footage exists, drop <30s trailer stings
            if len(out) > 1:
                secs = {p: video_seconds(p) for p in out}
                has_long = any(s is not None and s >= 60.0 for s in secs.values())
                if has_long:
                    kept: list[Path] = []
                    for p in out:
                        s = secs[p]
                        if (s is not None and s < 30.0) or _TRAILER_NAME_RE.search(p.name):
                            p.unlink(missing_ok=True)
                        else:
                            kept.append(p)
                    if kept:
                        out = kept
            return out
    except Exception:
        pass
    return _download_ytdlp(url, dest_dir, max_items)


def _download_bloxclips(url: str, dest_dir: Path) -> list[Path]:
    """The videos of one public footage page (footage.bloxclips.com/<campaign>), read from the same JSON list the page
    shows. A file listed in two folders is taken once; the page's example videos and very short files are left out."""
    slug = re.sub(r"[^a-z0-9]+", "-", unquote(urlparse(url).path.strip("/").split("/")[0]).lower()).strip("-")
    if not slug:
        raise RuntimeError("footage page link names no campaign")
    out: list[Path] = []
    with HTTP_CLIENT_FACTORY() as client:
        r = client.get(f"{BLOXCLIPS_FILES}/camp/{slug}.json")
        r.raise_for_status()
        data = r.json()
        examples = {x.get("file") for x in data.get("refs") or [] if isinstance(x, dict)}
        seen: set[tuple[str, int]] = set()
        for f in data.get("files") or []:
            name, key, size = _safe_name(str(f.get("name") or "")), str(f.get("url") or ""), int(f.get("size") or 0)
            if (f.get("kind") != "video" or not key or f.get("id") in examples or (name, size) in seen
                    or size > MAX_MEMBER_BYTES or Path(name).suffix.lower() not in VIDEO_EXTS
                    or float(f.get("dur") or MIN_SOURCE_SECONDS) < MIN_SOURCE_SECONDS):
                continue
            seen.add((name, size))
            dest = dest_dir / f"bloxclips_{_safe_name(str(f.get('id') or ''))}_{name}"
            if not dest.exists():
                with client.stream("GET", f"{BLOXCLIPS_FILES}/{quote(key)}") as resp:
                    resp.raise_for_status()
                    tmp = dest.with_name(dest.name + ".part")
                    _stream_to(resp, tmp)
                tmp.replace(dest)
            out.append(dest)
            if len(out) >= BLOXCLIPS_MAX_FILES:
                break
    if not out:
        raise RuntimeError("the footage page lists no videos")
    return out


def default_downloader(url: str, dest_dir: Path, max_items: int = MAX_ITEMS_PER_URL) -> list[Path]:
    """Fetch one footage URL into dest_dir; return the media files that now exist for it. The link is classified
    first (classify); only video sites and unknown hosts reach yt-dlp."""
    if "://" not in url or url.startswith("file://"):
        return _copy_local(url, dest_dir)
    if is_google(url):
        return _download_google(url, dest_dir, max_items)
    kind = classify(url)
    if kind == "dropbox":
        if is_dropbox_folder(url):
            return _download_dropbox_folder(url, dest_dir)
        return _download_dropbox_file(url, dest_dir)
    if kind == "direct_file":
        return _download_direct(url, dest_dir)
    if kind == "bloxclips":
        return _download_bloxclips(url, dest_dir)
    if is_frameio(url):
        return _download_frameio(url, dest_dir, max_items)
    return _download_ytdlp(url, dest_dir, max_items)


def video_seconds(path: Path) -> float | None:
    """Length of a video file in seconds (ffprobe, which ships with ffmpeg); None when it cannot be read."""
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    try:
        cp = subprocess.run([exe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1",
                             str(path)], capture_output=True, text=True, timeout=30)
        sec = float(cp.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return sec if cp.returncode == 0 and sec >= 0 else None


def _research_jobs(conn: sqlite3.Connection, cfg: Any, campaign_id: str, url: str, preferred: list[Any],
                   allowed_cache: dict[str, Any]) -> list[tuple[str, str | None]]:
    """(url to download, suggestion id) for one campaign footage URL. A channel or playlist link downloads the
    researched videos that belong to it (docs/RESEARCH.md 7.1) instead of its newest few, after re-checking with
    AllowedSources that each video is still inside that link; any other link, or no researched video, keeps the plain
    behavior."""
    try:
        from . import research
        from .research.allowed import classify, resolve_allowed, resolve_entry
        from .research.extract import default_extractor
        from .research.models import VideoMeta
        from .research.rank import youtube_id

        entry = classify(url)
        if entry.kind in ("channel", "playlist") and preferred:
            mine = [r for r in preferred
                    if research.canonical_url(str(r.metrics.get("origin_entry") or "")) == research.canonical_url(entry.url)]
            if mine:
                ex = allowed_cache.setdefault("extractor", default_extractor())
                try:
                    resolve_entry(entry, ex)  # channel id or playlist members, read now
                except Exception:  # noqa: BLE001  (cannot confirm the link: fall back to the plain download)
                    mine = []
                ok = []
                for r in mine:
                    vid = str(r.metrics.get("video_id") or youtube_id(r.source_url) or "")
                    if entry.matches(VideoMeta(id=vid, url=r.source_url, channel_id=r.channel_id, channel=r.channel_name)):
                        ok.append(r)
                    else:
                        log_event(cfg, "fetch", "warn", "researched video is outside the allowed link, skipped",
                                  campaign_id=campaign_id, url=r.source_url)
                if ok:
                    return [(r.source_url, r.id) for r in ok]
        sid = None
        row = conn.execute("SELECT id FROM research_suggestions WHERE campaign_id=? AND kind='source' AND source_url=?",
                           (campaign_id, research.canonical_url(url))).fetchone()
        if row is not None:
            sid = row["id"]
        return [(url, sid)]
    except Exception:  # noqa: BLE001  (research is optional: never break the fetch)
        return [(url, None)]



def _viral_seed_jobs(
    cfg: Any,
    camp: Any,
    allowed_cache: dict[str, Any],
    seed_detail_fn: Callable[[str], Any] | None = None,
) -> list[tuple[str, str | None]]:
    """Priority viral seed URLs from `<cfg.data_dir>/viral_seeds.json`, strictly validated against `allowed.py`."""
    from .config import load_viral_seeds
    from .research.allowed import validate_seed_url
    from .research.extract import default_extractor

    urls = load_viral_seeds(cfg).urls_for(camp.id)
    if not urls:
        return []
    detail_cache = allowed_cache.setdefault("seed_details", {})

    def _detail(u: str) -> Any:
        if u in detail_cache:
            return detail_cache[u]
        fn = seed_detail_fn
        if fn is None:
            ex = allowed_cache.setdefault("extractor", default_extractor())
            fn = ex.detail
        res = fn(u)
        detail_cache[u] = res
        return res

    out: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for u in urls:
        ok, reason = validate_seed_url(camp, u, cfg=cfg, detail_fn=_detail)
        if not ok:
            log_event(cfg, "fetch", "warn", "viral seed rejected by allowed-source compliance",
                      campaign_id=camp.id, url=_no_query(u), reason=reason)
            continue
        if u not in seen:
            seen.add(u)
            out.append((u, None))
            log_event(cfg, "fetch", "info", "viral seed prioritized", campaign_id=camp.id, url=_no_query(u), reason=reason)
    return out


def run(
    conn: sqlite3.Connection,
    cfg: Any,
    campaign_id: str,
    downloader: Callable[[str, Path], list[Path]] | None = None,
    seed_detail_fn: Callable[[str], Any] | None = None,
) -> list[Source]:
    """Download footage for `campaign_id`; return newly recorded Source rows."""
    camp = get_campaign(conn, campaign_id)
    if camp is None:
        log_event(cfg, "fetch", "error", "unknown campaign", campaign_id=campaign_id)
        return []
    urls = list(camp.source_footage_urls or [])
    if not urls:
        log_event(cfg, "fetch", "warn", "campaign has no source footage urls (likely behind the join wall)",
                  campaign_id=campaign_id)
        return []
    dest = cfg.sources_dir / campaign_id
    dest.mkdir(parents=True, exist_ok=True)
    base_dl = downloader or default_downloader

    def dl(url: str, dest_dir: Path) -> list[Path]:
        token = _campaign_title.set(camp.title or "")  # the Drive walk tries subfolders named like the campaign first
        try:
            return base_dl(url, dest_dir)
        finally:
            _campaign_title.reset(token)

    new: list[Source] = []
    seen_paths: set[Path] = set()
    try:
        from . import research

        preferred = research.preferred_rows(conn, campaign_id, MAX_ITEMS_PER_URL)
    except Exception:  # noqa: BLE001
        research, preferred = None, []
    reasons: list[dict[str, str]] = []  # one entry per link that gave no new source: why (R5 warn event)

    def _why(u: str, reason: str) -> None:
        reasons.append({"kind": classify(u), "url": _no_query(u), "reason": reason[:300]})

    # A Notion brief is not footage itself: its footage links are fetched after the campaign's direct links.
    work = [u for u in urls if not is_notion(u)]
    for brief in [u for u in urls if is_notion(u)]:
        links = expand_notion(brief)
        if not links:
            _why(brief, "the notion brief gave no links")
        for item in links:
            if is_non_footage_label(item["label"]):
                log_event(cfg, "fetch", "info", "brief link skipped", campaign_id=campaign_id, url=item["url"],
                          label=item["label"])
            elif _is_footage_host(item["url"]) and item["url"] not in work:
                work.append(item["url"])
    allowed_cache: dict[str, Any] = {}
    seed_jobs = _viral_seed_jobs(cfg, camp, allowed_cache, seed_detail_fn=seed_detail_fn)
    seed_urls = {u for u, _ in seed_jobs}
    jobs: list[tuple[str, str | None]] = list(seed_jobs)
    for url in work:
        for job_url, sid in _research_jobs(conn, cfg, campaign_id, url, preferred, allowed_cache):
            if job_url not in seed_urls:
                jobs.append((job_url, sid))

    if any(classify(u) in ("video_site", "unknown", "gdrive_file") for u, _ in jobs):
        _log_ytdlp_once(cfg)
    rules = "\n".join((camp.brief_text or "", rulelinks.text(conn, camp), memberrules.text(conn, camp)))
    max_age = requirements.source_max_age_days(rules)
    for url, suggestion in jobs:
        if research is not None:
            try:
                research.assert_not_reference(conn, url)  # HC-1: a proof clip is never downloaded
            except research.ReferenceReupload as e:
                log_event(cfg, "fetch", "error", f"ReferenceReupload: {e}", campaign_id=campaign_id, url=url)
                _why(url, "reference clip, never downloaded")
                continue
        if max_age is not None and sourceage.video_id(url) and sourceage.verdict(conn, url, max_age, datetime.now(timezone.utc)) != "ok":
            _why(url, f"not confirmed as uploaded in the last {max_age} days, the campaign's limit")
            continue
        short = 0
        checked_ok: set[Path] = set()

        def _note_short(path: Path, seconds: float) -> None:
            nonlocal short
            log_event(cfg, "fetch", "info", "source too short", campaign_id=campaign_id, name=path.name,
                      seconds=round(seconds, 2))
            short += 1

        try:
            _document.set("")
            stoken = _short_check.set((_note_short, checked_ok))
            try:
                files = dl(url, dest)
            finally:
                _short_check.reset(stoken)
        except Exception as e:
            if short and str(e) == "all files were shorter than 8 seconds":
                files = []
            else:
                log_event(cfg, "fetch", "error", f"download failed: {e}", campaign_id=campaign_id, url=url)
                _why(url, f"download failed: {type(e).__name__}: {e}")
                continue
        if _document.get():  # very likely the campaign's rules, which nothing here can read
            kv_set(conn, f"{rulelinks.DOC_PREFIX}{campaign_id}", _no_query(url))
            log_event(cfg, "fetch", "warn", f"a footage link is a document ({_document.get()}): the campaign waits until "
                      "its rules are read", campaign_id=campaign_id, url=_no_query(url))
        got = 0
        dup = 0
        for f in files:
            f = Path(f)
            if f in seen_paths or not f.exists():
                continue
            seen_paths.add(f)
            if f not in checked_ok and _drop_if_short(f, on_short=_note_short):
                continue
            sha = sha256_file(f)
            row = conn.execute("SELECT campaign_id, path FROM sources WHERE sha256=?", (sha,)).fetchone()
            if row is not None and not _can_restore_source(conn, campaign_id, sha, row):
                if Path(row["path"]) != f and f.parent == dest:
                    f.unlink(missing_ok=True)  # same bytes already recorded elsewhere
                if research is not None and row["campaign_id"] == campaign_id:
                    try:
                        if research.origin_url(conn, sha) is None:
                            research.record_origin(conn, sha, campaign_id, research.canonical_url(url), suggestion)
                    except Exception:  # noqa: BLE001
                        pass
                log_event(cfg, "fetch", "info", "duplicate footage skipped", campaign_id=campaign_id,
                          sha256=sha, first_campaign=row["campaign_id"])
                dup += 1
                continue
            src = Source(campaign_id=campaign_id, path=str(f), sha256=sha)
            save_source(conn, src)
            if research is not None:
                try:
                    research.record_origin(conn, sha, campaign_id, research.canonical_url(url), suggestion)
                except Exception:  # noqa: BLE001
                    pass
            new.append(src)
            got += 1
            log_event(cfg, "fetch", "info", "source recorded", campaign_id=campaign_id, path=str(f), sha256=sha,
                      origin_url=_no_query(url))
        if not got:
            _why(url, "all files were already recorded as sources (duplicates)" if dup
                 else "all files were shorter than 8 seconds" if short
                 else "the link gave no video files")
    if not new:
        log_event(cfg, "fetch", "warn", "fetch produced no sources", campaign_id=campaign_id,
                  kinds=sorted({classify(u) for u in urls}), links=reasons)
    return new


def _can_restore_source(conn: sqlite3.Connection, campaign_id: str, sha: str, row: sqlite3.Row) -> bool:
    if row["campaign_id"] != campaign_id or (row["path"] and Path(row["path"]).exists()):
        return False
    if conn.execute("SELECT 1 FROM clips WHERE source_sha256=? LIMIT 1", (sha,)).fetchone():
        return False
    return all(kv_get(conn, f"{prefix}:{sha}") is None for prefix in ("clipped", "nospeech", "noclip"))


def _no_query(url: str) -> str:
    """The link without query string or fragment (tokens stay out of the warn event)."""
    try:
        p = urlparse(url)
        return urlunparse(p._replace(query="", fragment="")) if p.scheme else url.split("?", 1)[0]
    except ValueError:
        return url.split("?", 1)[0]
