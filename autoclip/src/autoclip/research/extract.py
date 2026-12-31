"""Public metadata reader: yt-dlp wrapped behind a small protocol (docs/RESEARCH.md 6.8, 11).

HC-4/HC-5: the options built here never hold cookies, credentials or a proxy, and error text is redacted."""

from __future__ import annotations

import os
import re
from typing import Any, Protocol

KINDS = ("private", "unavailable", "rate_limited", "login_wall", "network")
API_KEY_ENV = "AUTOCLIP_YOUTUBE_API_KEY"
# 5.2: the only yt-dlp fields that are ever stored.
ALLOW_LIST = ("id", "title", "webpage_url", "duration", "view_count", "like_count", "comment_count", "upload_date",
              "timestamp", "channel_id", "channel", "uploader", "uploader_id", "channel_follower_count", "availability",
              "live_status", "age_limit", "language", "chapters", "heatmap", "categories", "thumbnail", "description")
FORBIDDEN_OPTIONS = ("cookiefile", "cookiesfrombrowser", "username", "password", "proxy", "videopassword", "netrc",
                     "usenetrc", "twofactor")
_KEY_RE = re.compile(r"(key=)[^&\s'\"<>]+", re.I)


def redact(text: Any) -> str:
    """key=... query values and the literal API key never appear in logs or stored text: they become key=***."""
    s = str(text)
    s = _KEY_RE.sub(r"\1***", s)
    secret = os.environ.get(API_KEY_ENV, "")
    if secret:
        s = s.replace(secret, "***")
    return s


class ExtractorError(Exception):
    """An extractor call failed. kind: private | unavailable | rate_limited | login_wall | network."""

    def __init__(self, message: str = "", kind: str = "network") -> None:
        if not kind or (kind == "network" and message in KINDS):
            kind, message = (message or "network"), ""
        super().__init__(redact(message) if message else kind)
        self.kind = kind


class Extractor(Protocol):
    def flat(self, url: str, limit: int) -> list[dict]: ...
    def detail(self, url: str) -> dict: ...
    def search(self, query: str, limit: int) -> list[dict]: ...


def pick_allowed(d: dict[str, Any]) -> dict[str, Any]:
    """Only the allow-listed fields (description cut to 1000 chars); anything else is dropped before storing."""
    out = {k: d[k] for k in ALLOW_LIST if k in d and d[k] is not None}
    link = d.get("url")  # a flat entry's link is kept as webpage_url; the url key itself is never stored
    if "webpage_url" not in out and isinstance(link, str) and link.startswith("http"):
        out["webpage_url"] = link
    if isinstance(out.get("description"), str):
        out["description"] = out["description"][:1000]
    if isinstance(out.get("chapters"), list):
        out["chapters"] = [{k: c.get(k) for k in ("start_time", "end_time", "title") if isinstance(c, dict) and k in c}
                           for c in out["chapters"] if isinstance(c, dict)]
    if isinstance(out.get("heatmap"), list):
        out["heatmap"] = [{k: h.get(k) for k in ("start_time", "end_time", "value") if k in h}
                          for h in out["heatmap"] if isinstance(h, dict)]
    return out


def ydl_options(*, flat: bool = False, limit: int | None = None) -> dict[str, Any]:
    """The fixed yt-dlp options of 6.8. Flat reads add extract_flat and playlistend."""
    opts: dict[str, Any] = {
        "quiet": True, "no_warnings": True, "skip_download": True, "socket_timeout": 20, "retries": 2,
        "ignoreerrors": False,
    }
    if flat:
        opts["extract_flat"] = "in_playlist"
        if limit:
            opts["playlistend"] = int(limit)
    for k in FORBIDDEN_OPTIONS:
        assert k not in opts
    return opts


def classify_error(message: str) -> str:
    m = (message or "").lower()
    if "429" in m or "too many requests" in m or "not a bot" in m or "rate limit" in m or "http error 403" in m \
            or "403 forbidden" in m:
        return "rate_limited"
    if "private video" in m or "members-only" in m or "members only" in m or "join this channel" in m \
            or "premium" in m or "subscriber-only" in m or "sub-only" in m or "subscribers only" in m:
        return "private"
    if "login" in m or "log in" in m or "sign in" in m or "cookies" in m or "captcha" in m or "checkpoint" in m \
            or "age-gated" in m or "age restricted" in m:
        return "login_wall"
    if "unavailable" in m or "removed" in m or "deleted" in m or "does not exist" in m or "not found" in m \
            or "http error 404" in m or "terminated" in m or "no video" in m:
        return "unavailable"
    if "not currently live" in m or "is offline" in m or "is not live" in m:
        return "unavailable"
    return "network"


class YtDlpExtractor:
    """Default Extractor: yt_dlp.YoutubeDL with the fixed options, logged out, read only."""

    def _run(self, opts: dict[str, Any], target: str) -> dict[str, Any]:
        import yt_dlp  # lazy: tests run with a fake extractor and no network stack

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(target, download=False)
                if info is None:
                    raise ExtractorError("no data", "unavailable")
                return ydl.sanitize_info(info) if hasattr(ydl, "sanitize_info") else info
        except ExtractorError:
            raise
        except Exception as e:  # noqa: BLE001  (yt_dlp raises DownloadError, ExtractorError, URLError, ...)
            msg = redact(e)
            raise ExtractorError(msg, classify_error(msg)) from None

    @staticmethod
    def _entries(info: dict[str, Any], limit: int) -> list[dict]:
        out: list[dict] = []

        def walk(d: dict[str, Any]) -> None:
            for e in d.get("entries") or []:
                if not isinstance(e, dict):
                    continue
                if e.get("entries"):
                    walk(e)
                else:
                    out.append(e)

        walk(info)
        return out[: max(int(limit), 0)] if limit else out

    def flat(self, url: str, limit: int) -> list[dict]:
        info = self._run(ydl_options(flat=True, limit=limit), url)
        return self._entries(info, limit)

    def detail(self, url: str) -> dict:
        return self._run(ydl_options(), url)

    def search(self, query: str, limit: int) -> list[dict]:
        info = self._run(ydl_options(flat=True, limit=limit), f"ytsearch{int(limit)}:{query}")
        return self._entries(info, limit)


DefaultExtractor = YtDlpExtractor


def default_extractor() -> Extractor:
    return YtDlpExtractor()
