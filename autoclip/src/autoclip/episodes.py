"""Resolve full-episode links from campaign references and publisher metadata."""

from __future__ import annotations

import json
import math
import re
import subprocess
import sys
from pathlib import PurePosixPath
from urllib.parse import parse_qs, urlsplit

import httpx

from .research.allowed import classify, urls_in
from .types import Campaign

_YOUTUBE = {"youtu.be", "www.youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com"}
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
_EP_NUMBER = re.compile(r"\b(?:episode|ep)\s*(\d{1,6})\b", re.I)
_NOT_EPISODE = re.compile(r"\b(?:trailer|teaser|shorts?|highlight(?:s| reel)?|clip(?:s| compilation)?)\b", re.I)
_APPLE = "https://itunes.apple.com"


def _words(value: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", value.casefold().replace("’", "").replace("'", "")))


def _identity(title: str, show: str) -> tuple[str, str]:
    words = _words(title)
    name = _words(show).removesuffix(" podcast")
    title_part = words
    if name and re.search(rf"\b{re.escape(name)}\b", words):
        title_part = re.sub(rf"\b{re.escape(name)}\b(?: podcast)?", " ", words).strip()
    episode = _EP_NUMBER.search(words)
    if not episode and name:
        episode = re.search(rf"\b{re.escape(name)}(?: podcast)? (\d{{1,6}})$", words)
        if episode:
            title_part = re.sub(r"\b\d{1,6}$", "", title_part).strip()
    title_part = _EP_NUMBER.sub("", title_part)
    title_part = re.sub(r"\bfull episode\b", "", title_part)
    return " ".join(title_part.split()), episode[1] if episode else ""


def _same_episode(source_name: str, candidate: str, show: str) -> bool:
    title, number = _identity(source_name, show)
    other, other_number = _identity(candidate, show)
    # Different explicit episode numbers disqualify even an identical title.
    if number and other_number and int(number) != int(other_number):
        return False
    if title and other:
        # Windows filenames often replace apostrophes with underscores.
        return len(title.split()) >= 2 and title.replace(" ", "") == other.replace(" ", "")
    return bool(number and other_number and int(number) == int(other_number))


def _youtube_id(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.netloc.lower() not in _YOUTUBE:
        return ""
    if parts.netloc.lower().endswith("youtu.be"):
        value = parts.path.strip("/")
    elif parts.path == "/watch":
        value = parse_qs(parts.query).get("v", [""])[0]
    else:
        return ""
    return value if _VIDEO_ID.fullmatch(value) else ""


def _channel(value: str) -> str:
    return value.rstrip("/").rsplit("/", 1)[-1].lstrip("@").lower()


def _youtube_metadata(target: str) -> list[dict]:
    try:
        run = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--ignore-config", "--skip-download", "--no-playlist",
             "--socket-timeout", "6", "--retries", "0", "--extractor-retries", "0", "--dump-single-json",
             "--no-warnings", "--", target],
            capture_output=True, encoding="utf-8", errors="replace", timeout=22, check=True,
        )
        data = json.loads(run.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    return [x for x in (data.get("entries") or [data]) if isinstance(x, dict)] if isinstance(data, dict) else []


def _apple_rows(route: str, **params) -> list[dict]:
    try:
        response = httpx.get(_APPLE + route, params={**params, "country": "us"}, timeout=8)
        response.raise_for_status()
        result = response.json()
        return [r for r in result.get("results", []) if isinstance(r, dict)] if isinstance(result, dict) else []
    except (httpx.HTTPError, ValueError):
        return []


def _apple_episode(source_name: str, show: str, references: list[str], minimum_duration: float) -> str:
    show_key = _words(show).removesuffix(" podcast")
    if not show_key:
        return ""
    shows: set[int] = set()
    explicit: set[int] = set()
    for url in references:
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme != "https" or parts.netloc != "podcasts.apple.com":
            continue
        if (episode := parse_qs(parts.query).get("i", [""])[0]).isdigit():
            explicit.add(int(episode))
        if hit := re.search(r"/id(\d+)$", parts.path):
            shows.add(int(hit[1]))
    if not shows:
        shows = {r["collectionId"] for r in _apple_rows("/search", term=show, media="podcast", entity="podcast", limit=10)
                 if _words(str(r.get("collectionName", ""))).removesuffix(" podcast") == show_key
                 and type(r.get("collectionId")) is int}
        if len(shows) != 1:
            return ""
    found: set[str] = set()
    for show_id in sorted(shows)[:3]:
        rows = _apple_rows("/lookup", id=show_id, entity="podcastEpisode", limit=200)
        for row in rows:
            title = str(row.get("trackName") or "")
            duration = row.get("trackTimeMillis")
            url = str(row.get("trackViewUrl") or "")
            if (row.get("kind") == "podcast-episode" and _words(str(row.get("collectionName", ""))).removesuffix(" podcast") == show_key
                    and type(duration) is int and duration > 0 and duration >= 1000 * minimum_duration
                    and row.get("episodeType") in (None, "full") and not _NOT_EPISODE.search(title)
                    and _same_episode(source_name, title, show) and row.get("collectionId") == show_id
                    and (not explicit or row.get("trackId") in explicit)
                    and url.startswith("https://podcasts.apple.com/") and str(row.get("trackId")) in parse_qs(urlsplit(url).query).get("i", [])):
                found.add(url.split("&uo=", 1)[0])
    return next(iter(found)) if len(found) == 1 else ""


def resolve(source_path: str, origin: str, campaign: Campaign, show: str, rules_text: str = "",
            channels: list[str] | None = None, *, source_duration: float = 0.0,
            source_urls: list[str] | None = None) -> str:
    """One matched full episode or empty. Search metadata only, and only on known media services."""
    source_name = PurePosixPath(source_path.replace("\\", "/")).stem
    minimum_duration = 0.8 * source_duration if math.isfinite(source_duration) and source_duration > 0 else 0.0
    references = list(dict.fromkeys([origin, *(campaign.source_footage_urls or []), *(source_urls or []), *urls_in(rules_text)]))
    ids = list(dict.fromkeys(v for url in references if (v := _youtube_id(url))))
    allowed_channels = {_channel(str(c)) for c in channels or []}
    for url in references:
        entry = classify(url)
        if entry.platform == "youtube" and entry.kind == "channel":
            allowed_channels.update(_channel(value) for value in (entry.handle, entry.channel_id) if value)
    allowed_channels.discard("")
    origin_id = _youtube_id(origin)
    matches: set[str] = set()

    def find(rows: list[dict], reference: str = "") -> None:
        for row in rows:
            ident, duration = row.get("id"), row.get("duration")
            title = str(row.get("title") or "")
            if not isinstance(ident, str) or not _VIDEO_ID.fullmatch(ident) or type(duration) not in (float, int) or duration <= 0 or duration < minimum_duration:
                continue
            if not title or _NOT_EPISODE.search(title) or row.get("is_live") or row.get("availability") in ("private", "needs_auth", "subscriber_only"):
                continue
            names = {_channel(str(row.get(key) or ""))
                     for key in ("uploader_id", "channel_id", "channel_url")}
            if reference == ident or names & allowed_channels:
                downloaded_from_origin = (origin_id == ident and minimum_duration > 0
                                          and source_name in (ident, f"youtube_{ident}"))
                if downloaded_from_origin or _same_episode(source_name, title, show):
                    matches.add(f"https://www.youtube.com/watch?v={ident}")

    for ident in ids[:5]:
        find(_youtube_metadata(f"https://www.youtube.com/watch?v={ident}"), ident)
    if len(matches) == 1:
        return next(iter(matches))
    if matches:
        return ""
    apple = _apple_episode(source_name, show, references, minimum_duration)
    if apple:
        return apple
    title, number = _identity(source_name, show)
    if allowed_channels and show and (title or number):
        query = f"ytsearch4:{show} {title}" + (f" episode {number}" if number else "")
        find(_youtube_metadata(query))
    return next(iter(matches)) if len(matches) == 1 else ""
