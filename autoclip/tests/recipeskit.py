"""Shared helpers for independent viral recipe tests (docs/INVARIANTS.md VR1 to VR17).

Written strictly from VR1 to VR17 and the AST-extracted public signatures of
autoclip.recipes. Fakes only external boundaries (network extractor, media
download/ffprobe/captions, model replies, virtual clock).
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote_plus, urlparse

from conftest import make_campaign

UTC = timezone.utc
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def vid_id(seed: str) -> str:
    """Deterministic 11-char YouTube-like video id."""
    raw = hashlib.sha1(seed.encode("utf-8")).hexdigest()
    chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
    return "".join(chars[int(raw[i : i + 2], 16) % len(chars)] for i in range(0, 22, 2))


def chan_id(seed: str) -> str:
    raw = hashlib.sha1(seed.encode("utf-8")).hexdigest()
    return "UC" + raw[:22]


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def shorts_url(video_id: str) -> str:
    return f"https://www.youtube.com/shorts/{video_id}"


def channel_shorts_tab(handle_or_id: str) -> str:
    if handle_or_id.startswith("UC"):
        return f"https://www.youtube.com/channel/{handle_or_id}/shorts"
    handle = handle_or_id if handle_or_id.startswith("@") else f"@{handle_or_id}"
    return f"https://www.youtube.com/{handle}/shorts"


def uploads_playlist_url(channel_id: str) -> str:
    from autoclip import recipes

    return recipes.uploads_url(channel_id)


def make_video_entry(
    video_id: str,
    *,
    channel_id: str,
    channel_name: str,
    handle: str = "",
    title: str = "Everyday clip",
    views: int | None = 2000,
    duration_s: float = 35.0,
    age_days: float | None = 3.0,
    now: datetime = NOW,
    description: str = "",
    url: str | None = None,
    thumbnail: str | None = None,
    language: str = "en",
    availability: str = "public",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a realistic yt-dlp shaped metadata dict."""
    published = None if age_days is None else now - timedelta(days=age_days)
    d: dict[str, Any] = {
        "id": video_id,
        "title": title,
        "webpage_url": url or watch_url(video_id),
        "duration": duration_s,
        "view_count": views,
        "like_count": None if views is None else max(0, views // 20),
        "comment_count": None if views is None else max(0, views // 150),
        "upload_date": None if published is None else published.strftime("%Y%m%d"),
        "timestamp": None if published is None else int(published.timestamp()),
        "channel_id": channel_id,
        "channel": channel_name,
        "uploader": channel_name,
        "uploader_id": handle or f"@{channel_name.lower().replace(' ', '')}",
        "channel_url": f"https://www.youtube.com/channel/{channel_id}",
        "availability": availability,
        "live_status": "not_live",
        "age_limit": 0,
        "language": language,
        "thumbnail": thumbnail or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        "description": description,
    }
    if extra:
        d.update(extra)
    return d


def valid_measured(
    *,
    duration_s: float = 32.0,
    cuts_per_10s: float = 3.5,
    first_cut_s: float = 1.4,
    silence_ratio: float = 0.08,
    loudness_lufs: float = -13.5,
    hook_words: str = "Wait until the third round",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    d: dict[str, Any] = {
        "duration_seconds": duration_s,
        "duration_s": duration_s,
        "is_vertical": True,
        "has_audio": True,
        "cut_times": [first_cut_s, first_cut_s + 2.8, first_cut_s + 5.7],
        "cut_count": max(1, int(round(cuts_per_10s * duration_s / 10.0))),
        "cuts_per_10s": cuts_per_10s,
        "cuts_in_first_3s": 2,
        "avg_shot_seconds": round(10.0 / max(cuts_per_10s, 0.1), 2),
        "first_cut_s": first_cut_s,
        "loudness_lufs": loudness_lufs,
        "lra_lu": 6.2,
        "silence_ratio": silence_ratio,
        "hook_words": hook_words,
    }
    if extra:
        d.update(extra)
    return d


def valid_opinion(
    *,
    first_second: str = "Speaker leans in with raised eyebrows",
    on_screen_hook: str = "Nobody expected this twist",
    hook_type: str = "curiosity_gap",
    moment_kind: str = "reveal",
    caption_style: str = "word_by_word",
    zooms: str = "punch_in",
    inserts: list[str] | None = None,
    sound: str = "speech",
    why: str = "Starts directly on the surprise with brisk cuts.",
    betting: bool = False,
) -> dict[str, Any]:
    return {
        "first_second": first_second,
        "on_screen_hook": on_screen_hook,
        "hook_type": hook_type,
        "moment_kind": moment_kind,
        "caption_style": caption_style,
        "zooms": zooms,
        "inserts": list(inserts) if inserts is not None else ["b_roll"],
        "sound": sound,
        "why": why,
        "betting": betting,
    }


def tiny_jpeg() -> bytes:
    """Minimal JPEG-header byte sequence for faked contact sheets."""
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


class VirtualClock:
    """Deterministic monotonic clock and no-op sleep."""

    def __init__(self, start: float = 100.0) -> None:
        self.t = float(start)
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float = 0.0) -> None:
        s = max(0.0, float(seconds or 0.0))
        self.sleeps.append(s)
        self.t += s

    def advance(self, seconds: float) -> None:
        self.t += float(seconds)


@dataclass
class FakeChannel:
    channel_id: str
    handle: str
    name: str
    shorts: list[dict[str, Any]] = field(default_factory=list)
    uploads: list[dict[str, Any]] = field(default_factory=list)
    videos: list[dict[str, Any]] = field(default_factory=list)


class FakeRecipeExtractor:
    """Implements research.extract.Extractor for YouTube channels, shorts tabs,
    uploads playlists, search pages, and video detail lookups.
    """

    def __init__(self) -> None:
        self.channels: dict[str, FakeChannel] = {}
        self.handle_to_cid: dict[str, str] = {}
        self.videos: dict[str, dict[str, Any]] = {}
        self.url_to_vid: dict[str, str] = {}
        self.search_hits: dict[str, list[dict[str, Any]]] = {}
        self.errors_by_url: dict[str, Exception] = {}
        self.errors_by_substring: list[tuple[str, Exception]] = []
        self.calls: list[tuple[str, str, int | None]] = []
        self.on_call: Callable[[str, str], None] | None = None

    def add_channel(
        self,
        channel_id: str,
        *,
        handle: str,
        name: str,
        shorts: list[dict[str, Any]] | None = None,
        uploads: list[dict[str, Any]] | None = None,
        videos: list[dict[str, Any]] | None = None,
    ) -> FakeChannel:
        h = handle if handle.startswith("@") else f"@{handle}"
        ch = FakeChannel(
            channel_id=channel_id,
            handle=h,
            name=name,
            shorts=list(shorts or []),
            uploads=list(uploads or []),
            videos=list(videos or []),
        )
        self.channels[channel_id] = ch
        self.handle_to_cid[h.lower()] = channel_id
        for bucket in (ch.shorts, ch.uploads, ch.videos):
            for entry in bucket:
                self.register_video(entry)
        return ch

    def register_video(self, entry: dict[str, Any]) -> None:
        vid = str(entry["id"])
        # Preserve fuller detail if already registered with extra fields
        existing = self.videos.get(vid)
        if existing is None or len(entry) >= len(existing):
            self.videos[vid] = dict(entry)
        for u in (
            entry.get("webpage_url"),
            watch_url(vid),
            shorts_url(vid),
            f"https://youtu.be/{vid}",
        ):
            if u:
                self.url_to_vid[u] = vid

    def add_search_results(self, query_substr: str, entries: list[dict[str, Any]]) -> None:
        self.search_hits[query_substr.lower()] = list(entries)
        for e in entries:
            self.register_video(e)

    def fail_for(self, url_or_substr: str, exc: Exception, *, exact: bool = False) -> None:
        if exact:
            self.errors_by_url[url_or_substr] = exc
        else:
            self.errors_by_substring.append((url_or_substr.lower(), exc))

    def _maybe_fail(self, target: str) -> None:
        if target in self.errors_by_url:
            raise self.errors_by_url[target]
        low = target.lower()
        for sub, exc in self.errors_by_substring:
            if sub in low:
                raise exc

    def _resolve_channel(self, url: str) -> FakeChannel | None:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        # Uploads playlist: list=UU...
        lst = (qs.get("list") or [""])[0]
        if lst.startswith("UU") and len(lst) > 2:
            cid = "UC" + lst[2:]
            if cid in self.channels:
                return self.channels[cid]
        m = re.search(r"/channel/(UC[A-Za-z0-9_-]+)", parsed.path)
        if m and m.group(1) in self.channels:
            return self.channels[m.group(1)]
        m = re.search(r"/(@[^/?#]+)", parsed.path)
        if m:
            cid = self.handle_to_cid.get(m.group(1).lower())
            if cid:
                return self.channels[cid]
        return None

    def _resolve_vid(self, url: str) -> str | None:
        if url in self.url_to_vid:
            return self.url_to_vid[url]
        m = re.search(r"(?:[?&]v=|youtu\.be/|/shorts/)([A-Za-z0-9_-]{6,})", url)
        if m:
            return m.group(1)
        return None

    def flat(self, url: str, limit: int) -> list[dict]:
        self.calls.append(("flat", url, limit))
        if self.on_call:
            self.on_call("flat", url)
        self._maybe_fail(url)
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)

        # YouTube search results URL
        if "/results" in parsed.path and "search_query" in qs:
            q = unquote_plus(qs["search_query"][0]).lower()
            hits: list[dict[str, Any]] = []
            for key, entries in self.search_hits.items():
                if key in q or q in key:
                    hits.extend(entries)
            return [dict(e) for e in hits[:limit]]

        ch = self._resolve_channel(url)
        if ch is not None:
            lst = (qs.get("list") or [""])[0]
            if lst.startswith("UU"):
                return [dict(e) for e in ch.uploads[:limit]]
            if parsed.path.rstrip("/").endswith("/shorts"):
                return [dict(e) for e in ch.shorts[:limit]]
            if parsed.path.rstrip("/").endswith("/videos"):
                return [dict(e) for e in (ch.videos or ch.uploads)[:limit]]
            return [dict(e) for e in (ch.shorts or ch.uploads)[:limit]]

        return []

    def detail(self, url: str) -> dict:
        self.calls.append(("detail", url, None))
        if self.on_call:
            self.on_call("detail", url)
        self._maybe_fail(url)
        vid = self._resolve_vid(url)
        if vid and vid in self.videos:
            return dict(self.videos[vid])
        from autoclip.research.extract import ExtractorError

        raise ExtractorError(f"Video unavailable: {url}", kind="unavailable")

    def search(self, query: str, limit: int) -> list[dict]:
        self.calls.append(("search", query, limit))
        if self.on_call:
            self.on_call("search", query)
        self._maybe_fail(query)
        q = query.lower()
        hits: list[dict[str, Any]] = []
        for key, entries in self.search_hits.items():
            if key in q or q in key:
                hits.extend(entries)
        return [dict(e) for e in hits[:limit]]


class FakeMedia:
    """Implements the media interface expected by recipes.run(media=...)."""

    def __init__(self) -> None:
        self.words_by_url: dict[str, list[tuple[str, float]]] = {}
        self.measure_by_url: dict[str, tuple[dict[str, Any], bytes | None]] = {}
        self.errors_words: dict[str, Exception] = {}
        self.errors_measure: dict[str, Exception] = {}
        self.default_measured: dict[str, Any] = valid_measured()
        self.default_jpeg: bytes | None = tiny_jpeg()
        self.words_calls: list[str] = []
        self.measure_calls: list[str] = []
        self.on_measure: Callable[[str], None] | None = None

    def set_words(self, url_or_vid: str, words: list[tuple[str, float]]) -> None:
        self.words_by_url[url_or_vid] = list(words)

    def set_measured(self, url_or_vid: str, signals: dict[str, Any], jpeg: bytes | None = None) -> None:
        self.measure_by_url[url_or_vid] = (dict(signals), self.default_jpeg if jpeg is None else jpeg)

    def _lookup(self, mapping: dict[str, Any], url: str) -> Any:
        if url in mapping:
            return mapping[url]
        for k, v in mapping.items():
            if k in url:
                return v
        return None

    def words(self, url: str) -> list[tuple[str, float]]:
        self.words_calls.append(url)
        err = self._lookup(self.errors_words, url)
        if err is not None:
            raise err
        found = self._lookup(self.words_by_url, url)
        return list(found) if found is not None else []

    def measure(self, url: str) -> tuple[dict[str, Any], bytes | None]:
        self.measure_calls.append(url)
        if self.on_measure:
            self.on_measure(url)
        err = self._lookup(self.errors_measure, url)
        if err is not None:
            raise err
        found = self._lookup(self.measure_by_url, url)
        if found is not None:
            return (dict(found[0]), found[1])
        return (dict(self.default_measured), self.default_jpeg)


class FakeModel:
    """Implements callable(prompt, schema, jpeg) -> (answer, meta)."""

    def __init__(
        self,
        *,
        default_answer: dict[str, Any] | None = None,
        model_name: str = "fake-vision-v1",
        cost_usd: float | None = 0.0025,
    ) -> None:
        self.default_answer = default_answer or valid_opinion()
        self.model_name = model_name
        self.cost_usd = cost_usd
        self.calls: list[dict[str, Any]] = []
        self.responses_by_substr: list[tuple[str, dict[str, Any] | Exception]] = []
        self.queue: list[dict[str, Any] | Exception] = []
        self.fail_all: Exception | None = None
        self.on_call: Callable[[str], None] | None = None

    def respond_when(self, prompt_substr: str, answer_or_exc: dict[str, Any] | Exception) -> None:
        self.responses_by_substr.append((prompt_substr.lower(), answer_or_exc))

    def __call__(self, prompt: str, schema: dict, jpeg: bytes | None) -> tuple[dict, dict]:
        self.calls.append({"prompt": prompt, "schema": schema, "jpeg": jpeg})
        if self.on_call:
            self.on_call(prompt)
        if self.fail_all is not None:
            raise self.fail_all
        if self.queue:
            nxt = self.queue.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return dict(nxt), {"model": self.model_name, "cost_usd": self.cost_usd}
        low = prompt.lower()
        for sub, ans in self.responses_by_substr:
            if sub in low:
                if isinstance(ans, Exception):
                    raise ans
                return dict(ans), {"model": self.model_name, "cost_usd": self.cost_usd}
        return dict(self.default_answer), {"model": self.model_name, "cost_usd": self.cost_usd}


def build_realistic_channel(
    ext: FakeRecipeExtractor,
    *,
    key: str,
    name: str,
    usual_view_list: list[int | None],
    breakout_specs: list[dict[str, Any]],
    extra_non_shorts: list[dict[str, Any]] | None = None,
    now: datetime = NOW,
) -> tuple[FakeChannel, list[dict[str, Any]]]:
    """Populate a channel with ordinary shorts, breakout shorts, and optional non-shorts.

    Shorts appear on both the Shorts tab and the uploads playlist (with view counts on
    the uploads playlist per VR2). Returns (channel, breakout_entries).
    """
    cid = chan_id(key)
    handle = f"@{key}"
    shorts_tab: list[dict[str, Any]] = []
    uploads_tab: list[dict[str, Any]] = []
    breakouts: list[dict[str, Any]] = []

    for idx, v in enumerate(usual_view_list):
        vid = vid_id(f"{key}-ordinary-{idx}")
        entry = make_video_entry(
            vid,
            channel_id=cid,
            channel_name=name,
            handle=handle,
            title=f"{name} everyday moment {idx}",
            views=v,
            duration_s=38.0 + (idx % 10),
            age_days=20.0 + idx,
            now=now,
        )
        shorts_tab.append(dict(entry, view_count=None))
        uploads_tab.append(entry)

    for idx, spec in enumerate(breakout_specs):
        vid = spec.get("id") or vid_id(f"{key}-breakout-{idx}")
        entry = make_video_entry(
            vid,
            channel_id=cid,
            channel_name=name,
            handle=handle,
            title=spec.get("title", f"{name} viral highlight {idx}"),
            views=spec.get("views", 50_000),
            duration_s=spec.get("duration_s", 32.0),
            age_days=spec.get("age_days", 2.0),
            now=now,
            description=spec.get("description", ""),
            url=spec.get("url"),
            language=spec.get("language", "en"),
        )
        if spec.get("on_shorts_tab", True):
            shorts_tab.append(dict(entry, view_count=None))
        uploads_tab.append(entry)
        breakouts.append(entry)

    videos_tab: list[dict[str, Any]] = []
    for idx, spec in enumerate(extra_non_shorts or []):
        vid = spec.get("id") or vid_id(f"{key}-long-{idx}")
        entry = make_video_entry(
            vid,
            channel_id=cid,
            channel_name=name,
            handle=handle,
            title=spec.get("title", f"{name} full episode {idx}"),
            views=spec.get("views", 120_000),
            duration_s=spec.get("duration_s", 2400.0),
            age_days=spec.get("age_days", 5.0),
            now=now,
            description=spec.get("description", ""),
        )
        uploads_tab.append(entry)
        videos_tab.append(entry)

    ch = ext.add_channel(cid, handle=handle, name=name, shorts=shorts_tab, uploads=uploads_tab, videos=videos_tab)
    return ch, breakouts


def set_recipe_settings(env, recipe_settings: dict[str, Any]) -> None:
    """Configure cfg.settings['recipes'] cleanly on an Env fixture."""
    if not isinstance(env.cfg.settings, dict):
        env.cfg.settings = {}
    env.cfg.settings["recipes"] = dict(recipe_settings)


def save_live_campaign(
    env,
    cid: str = "camp-1",
    *,
    title: str = "Founder Podcast Clips",
    source: str = "contentrewards",
    status: str = "open",
    now: datetime = NOW,
    **over: Any,
):
    from autoclip import db

    c = make_campaign(
        id=cid,
        source=source,
        title=title,
        url=over.pop("url", f"https://www.contentrewards.com/c/{cid}"),
        ends_at=over.pop("ends_at", iso(now + timedelta(days=30))),
        platforms=over.pop("platforms", ["instagram", "youtube"]),
        cpm_by_platform=over.pop("cpm_by_platform", {"instagram": 3.0, "youtube": 2.0}),
        status=status,
        **over,
    )
    db.save_campaign(env.conn, c, status=status)
    env.conn.commit()
    return c


def seed_recipe_ref(
    conn,
    *,
    ref_id: str,
    subject: str,
    campaign_id: str | None = None,
    url: str | None = None,
    platform: str = "youtube",
    account: str = "Podcast Clips Daily",
    account_url: str = "https://www.youtube.com/@podcastclipsdaily",
    title: str = "Wait for the twist at the end",
    thumbnail_url: str = "https://i.ytimg.com/vi/abc12345678/hqdefault.jpg",
    views: int | None = 60_000,
    published_at: str | None = None,
    duration_s: float | None = None,
    usual_views: float | None = 5_000.0,
    usual_n: int = 8,
    ratio: float | None = 12.0,
    read_at: str | None = None,
    found_by: str = "creator",
    measured: dict[str, Any] | None = None,
    opinion: dict[str, Any] | None = None,
    opinion_model: str | None = "fake-vision-v1",
    analysed_at: str | None = None,
    match_video: str | None = None,
    match_start_s: float | None = None,
    match_end_s: float | None = None,
    match_share: float | None = None,
    screened: int | None = 1,
    about: int | None = 1,
) -> dict[str, Any]:
    """Insert a recipe_refs row directly via public store.ensure + SQL."""
    from autoclip.recipes import store

    store.ensure(conn)
    row = {
        "id": ref_id,
        "subject": subject,
        "campaign_id": campaign_id,
        "url": url or watch_url(vid_id(ref_id)),
        "platform": platform,
        "account": account,
        "account_url": account_url,
        "title": title,
        "thumbnail_url": thumbnail_url,
        "views": views,
        "published_at": published_at if published_at is not None else iso(NOW - timedelta(days=2)),
        "duration_s": (
            duration_s
            if duration_s is not None
            else float((measured or {}).get("duration_s", (measured or {}).get("duration_seconds", 34.0)))
        ),
        "usual_views": usual_views,
        "usual_n": usual_n,
        "ratio": ratio,
        "read_at": read_at or iso(NOW),
        "found_by": found_by,
        "measured_json": json.dumps(measured if measured is not None else valid_measured()),
        "opinion_json": None if opinion is None and opinion_model is None else json.dumps(
            opinion if opinion is not None else valid_opinion()
        ),
        "opinion_model": opinion_model,
        "analysed_at": analysed_at or (iso(NOW) if opinion_model is not None else None),
        "match_video": match_video,
        "match_start_s": match_start_s,
        "match_end_s": match_end_s,
        "match_share": match_share,
        "screened": screened,
        "about": about,
    }
    cols = list(row.keys())
    placeholders = ",".join("?" for _ in cols)
    conn.execute(
        f"INSERT OR REPLACE INTO recipe_refs({','.join(cols)}) VALUES ({placeholders})",
        tuple(row[c] for c in cols),
    )
    conn.commit()
    return row


def make_caption_words(text: str, *, start_s: float = 0.0, step_s: float = 0.35) -> list[tuple[str, float]]:
    words = text.split()
    return [(w, round(start_s + i * step_s, 3)) for i, w in enumerate(words)]
