"""Discovery for one campaign: source videos, reference ("proof") clips, moments, reasons (docs/RESEARCH.md 6.3 to 6.9, 8.1).

Reads through ResearchClient only. Never downloads media, never writes outside the research tables (done by the caller)."""

from __future__ import annotations

import re
import statistics
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..scout.scoring import detect_language
from . import moments as mo
from . import rank, store
from .allowed import AllowedEntry, AllowedSources
from .client import Fetched, ResearchClient, Skipped
from .extract import ExtractorError
from .meta import platform_of, to_meta
from .models import Moment, ScoreParts, Suggestion, VideoMeta

NOT_PUBLIC = ("private", "needs_auth", "premium_only", "subscriber_only", "unlisted")
STOPWORDS = frozenset(
    "a an the and or but of to in on at for with from by is are was were be been it its this that these those i you he she "
    "we they my your our their me him her us them as so if not no do does did how what when where who why will just "
    "full episode video clip clips short shorts official new best top part vs".split())
_WORDS = re.compile(r"[a-z0-9']+")


class CampaignStop(Exception):
    """Stop work on this campaign. reason: request_budget | rate_limited."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Ctx:
    conn: Any
    cfg: Any
    client: ResearchClient
    p: dict[str, Any]
    now: datetime
    campaign: Any
    allowed: AllowedSources
    stats: dict[str, Any]  # run wide counters: dropped, dropped_ref, ...
    stale_h: dict[str, float] = field(default_factory=dict)  # video id -> hours old of the data it was built from
    data_ok: bool = False
    stopped: str | None = None

    def drop(self, reason: str) -> None:
        d = self.stats.setdefault("dropped", {})
        d[reason] = d.get(reason, 0) + 1

    def drop_ref(self, reason: str) -> None:
        d = self.stats.setdefault("dropped_ref", {})
        d[reason] = d.get(reason, 0) + 1


@dataclass
class Candidate:
    meta: VideoMeta
    parts: ScoreParts
    entry: AllowedEntry
    recent_hours: float | None
    recent_vph_v: float | None
    moments: list[Moment]
    stale_h: float | None
    age_h: float
    suggestion: Suggestion | None = None


@dataclass
class ScanItem:
    meta: VideoMeta
    raw: dict[str, Any]
    stale_h: float | None = None
    detailed: bool = False
    entry: AllowedEntry | None = None
    priority: bool = False


@dataclass
class SourceScan:
    items: dict[str, ScanItem] = field(default_factory=dict)  # video id -> item (flat or detail data)
    candidates: list[Candidate] = field(default_factory=list)
    creators: list[tuple[str, str, str]] = field(default_factory=list)  # (display name, handle, channel_id)


def _words(text: str) -> set[str]:
    return {w for w in _WORDS.findall((text or "").lower()) if w not in STOPWORDS and len(w) > 1}


def jaccard(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def age_text(age_h: float) -> str:
    return f"{round(age_h)} hours ago" if age_h < 48 else f"{round(age_h / 24)} days ago"


def source_reason(c: Candidate, stale_h: float | None) -> str:
    pt = c.parts
    if pt.evergreen_iconic_score > pt.recent_velocity_score and (c.meta.view_count or 0) > 0:
        text = (f"{int(c.meta.view_count or 0):,} views evergreen hit "
                f"({round(pt.vph or 0)} views an hour, posted {age_text(c.age_h)}).")
    else:
        text = f"{round(pt.vph)} views an hour, {pt.ratio:.1f}x this channel's usual pace, posted {age_text(c.age_h)}."
        if pt.rising_w > 1.0 and c.recent_vph_v is not None:
            text += f" Rising now: {round(c.recent_vph_v)} views an hour over the last {round(c.recent_hours or 0)} hours."
        if pt.conf_w < 1.0:
            text += " Few past videos to compare with, so treat this as a guess."
    first_heat = next((m for m in c.moments if m.origin == "heatmap"), None)
    if first_heat is not None:
        text += f" Replay peaks at {mo.fmt_ts(first_heat.start_s)}."
    if pt.viral_shorts_matches > 0:
        text += f" Matched by {pt.viral_shorts_matches} viral short benchmark(s)."
    if stale_h is not None:
        text += f" (data {round(stale_h)} hours old)"
    return text


def reference_reason(followers: int, views: int, creator: str, perf: float, stale_h: float | None) -> str:
    if followers and followers > 0:
        text = (f"A {followers:,}-follower account got {views:,} views on a short about {creator}, {round(perf)}x its "
                f"follower count. Study the hook and the moment, do not copy it.")
    else:
        text = (f"A viral short got {views:,} views about {creator}. "
                f"Study the hook and the moment, do not copy it.")
    if stale_h is not None:
        text += f" (data {round(stale_h)} hours old)"
    return text


# ---- guarded reads --------------------------------------------------------------------------------------------------

def _read(ctx: Ctx, fn, *args) -> Fetched | None:
    """One client read. None when the data is unavailable (private, gone, network, offline, per campaign budget).
    Raises CampaignStop when the run must stop working on this campaign (request budget, cooldown)."""
    try:
        f = fn(*args)
        ctx.data_ok = True
        return f
    except Skipped as s:
        if s.reason in ("request_budget", "rate_limited"):
            ctx.stopped = s.reason
            raise CampaignStop(s.reason) from None
        if s.reason == "campaign_budget":
            ctx.stopped = ctx.stopped or "campaign_budget"
            raise CampaignStop("campaign_budget") from None
        ctx.drop("offline_miss")
        return None
    except ExtractorError as e:
        if e.kind in ("rate_limited", "login_wall"):
            ctx.drop("login_wall" if e.kind == "login_wall" else "rate_limited")
        return None
    except Exception as e:  # noqa: BLE001  (a bad payload from one request must not stop the run)
        ctx.client.log("warn", f"research read failed: {type(e).__name__}")
        return None


def _stale_note(ctx: Ctx, vid: str, f: Fetched) -> None:
    if f.stale_h is not None:
        ctx.stale_h[vid] = max(ctx.stale_h.get(vid, 0.0), f.stale_h)


# ---- sources ------------------------------------------------------------------------------------------------------

def _cheap_drop(ctx: Ctx, m: VideoMeta, raw: dict[str, Any], seen: set[str]) -> str | None:
    if m.availability in NOT_PUBLIC or m.title.strip().lower() in ("[private video]", "[deleted video]"):
        return "private"
    if m.live_status in ("is_live", "is_upcoming"):
        return "live"
    if raw.get("duration") is not None and m.duration_s < float(ctx.p["min_source_duration_s"]) - 1e-9:
        return "too_short"
    if m.url in seen:
        return "seen"
    return None


def _playlist_url_of(raw: dict[str, Any]) -> str | None:
    """Resolve a YouTube playlist URL from a /playlists flat stub."""
    if not isinstance(raw, dict):
        return None
    for key in ("url", "webpage_url"):
        u = str(raw.get(key) or "").strip()
        if u.startswith("http") and "list=" in u:
            return u
    pid = str(raw.get("id") or "").strip()
    if pid and (str(raw.get("_type") or "").lower() == "playlist" or pid.startswith(("PL", "OL", "UU", "RD", "FL"))):
        return f"https://www.youtube.com/playlist?list={pid}"
    return None


def _scan_entry(ctx: Ctx, entry: AllowedEntry, scan: SourceScan) -> list[ScanItem]:
    """Flat read of one allowed entry. For YouTube channels, scans recent uploads (/videos), streams (/streams),
    Most Popular all-time hits (/videos?view=0&sort=p, top 25), and featured playlists (/playlists, top 10 series)."""
    n = int(ctx.p["channel_scan_n"])
    popular_n = int(ctx.p.get("channel_popular_n", 25))
    playlists_n = int(ctx.p.get("channel_playlists_n", 10))
    playlist_vids_n = int(ctx.p.get("channel_playlist_videos_n", 6))
    if entry.kind == "video":
        d = {"id": entry.video_id, "url": entry.url, "webpage_url": entry.url}
        m = to_meta(d, ctx.now)
        item = ScanItem(m, d, None, False, entry)
        scan.items.setdefault(m.id, item)
        return [item]
    tabs: list[tuple[str | None, int, bool]]
    if entry.kind == "playlist":
        tabs = [(None, n, False)]
    elif entry.platform == "youtube":
        tabs = [
            ("videos", n, False),
            ("streams", n, False),
            ("videos?view=0&sort=p", popular_n, True),
            ("playlists", playlists_n, True),
        ]
    elif entry.platform in ("twitch", "kick"):
        tabs = [
            ("videos", n, False),
            ("clips", min(n, 10), False),
        ]
    else:
        tabs = [(None, n, False)]
    out: list[ScanItem] = []
    got_any = False

    def _add_video_stubs(rows: list[Any], observed_at, stale_h: float | None, *, priority: bool = False) -> None:
        for raw in rows or []:
            if not isinstance(raw, dict):
                continue
            m = to_meta(raw, observed_at)
            if not m.id:
                continue
            if m.id in scan.items:
                continue
            item = ScanItem(m, raw, stale_h, False, entry, priority=priority)
            scan.items[m.id] = item
            if stale_h is not None:
                ctx.stale_h[m.id] = max(ctx.stale_h.get(m.id, 0.0), stale_h)
            out.append(item)

    for i, (tab, tab_limit, is_priority) in enumerate(tabs):
        if tab_limit <= 0:
            continue
        url = entry.url if tab is None else entry.tab_url(tab)
        try:
            f = _read(ctx, ctx.client.flat, url, tab_limit)
        except CampaignStop:
            if not got_any:
                raise
            break
        if f is None:
            if i == 0:
                ctx.stats["entry_unavailable"] = ctx.stats.get("entry_unavailable", 0) + 1
                entry.unavailable = True
                return out
            continue
        got_any = True
        if tab == "playlists":
            seen_pl: set[str] = set()
            for raw in (f.data or [])[:playlists_n]:
                pl_url = _playlist_url_of(raw)
                if not pl_url or pl_url in seen_pl:
                    continue
                seen_pl.add(pl_url)
                try:
                    pf = _read(ctx, ctx.client.flat, pl_url, playlist_vids_n)
                except CampaignStop:
                    break
                if pf is None:
                    continue
                _add_video_stubs(pf.data or [], pf.observed_at, pf.stale_h, priority=True)
            continue
        _add_video_stubs(f.data or [], f.observed_at, f.stale_h, priority=is_priority)
    if entry.kind == "playlist":
        entry.ids = {it.meta.id for it in out}
    if entry.kind == "channel" and out:
        # the identity of the entry is what its own tab shows: the most common channel id (and the display name)
        ids = Counter(it.meta.channel_id for it in out if it.meta.channel_id)
        if not entry.channel_id and ids:
            entry.channel_id = ids.most_common(1)[0][0]
        names = Counter(it.meta.channel for it in out if it.meta.channel)
        if names and not entry.creator_name:
            entry.creator_name = names.most_common(1)[0][0]
    return out


def _unavailable(ctx: Ctx, entry: AllowedEntry) -> None:
    if not entry.unavailable:
        entry.unavailable = True
        ctx.stats["entry_unavailable"] = ctx.stats.get("entry_unavailable", 0) + 1


def _belongs(ctx: Ctx, entry: AllowedEntry, m: VideoMeta) -> bool:
    if ctx.allowed.contains(m):
        return True
    if entry.kind == "channel" and not entry.channel_id and not m.channel_id and not m.handle:
        return True  # the channel's own tab listed it and no identity data exists on either side
    if entry.kind == "channel" and entry.handle and m.handle == "" and m.channel_id == "" and m.channel == "":
        return True
    return False


def discover_sources(ctx: Ctx) -> SourceScan:
    p = ctx.p
    scan = SourceScan()
    seen = {s.source_url for s in store.query(ctx.conn, campaign_id=ctx.campaign.id, kind="source",
                                              statuses=("used", "dismissed"))}
    for entry in list(ctx.allowed.usable):
        try:
            stubs = _scan_entry(ctx, entry, scan)
        except CampaignStop:
            break
        if entry.unavailable or not stubs:
            continue
        # baseline set: every video of this scan with views and an age (candidates are excluded one by one below)
        remaining: list[ScanItem] = []
        for it in stubs:
            reason = _cheap_drop(ctx, it.meta, it.raw, seen) if entry.kind != "video" else None
            if reason:
                ctx.drop(reason)
                continue
            remaining.append(it)
        flat_views = [it.meta.view_count for it in stubs if it.meta.view_count is not None]
        med = statistics.median(flat_views) if flat_views else None
        pick: list[ScanItem] = []
        priority_extra = 0
        for i, it in enumerate(remaining):
            extra = med is not None and it.meta.view_count is not None and it.meta.view_count >= 2 * med
            if i < int(p["detail_top_k"]) or extra:
                pick.append(it)
            elif it.priority and priority_extra < int(p["detail_top_k"]):
                pick.append(it)
                priority_extra += 1
        details: list[tuple[ScanItem, Fetched]] = []
        try:
            for it in pick:
                f = _read(ctx, ctx.client.detail, it.meta.url)
                if f is None:
                    ctx.drop("private")
                    if entry.kind == "video":
                        _unavailable(ctx, entry)
                    continue
                details.append((it, f))
        except CampaignStop:
            pass
        ctx.client.api_enrich([f.data for _it, f in details if isinstance(f.data, dict)])
        detailed: list[ScanItem] = []
        for it, f in details:
            if entry.kind == "video" and (str((f.data or {}).get("availability") or "public") in NOT_PUBLIC or
                                          str((f.data or {}).get("title") or "").strip().lower() in ("[private video]", "[deleted video]")):
                _unavailable(ctx, entry)
                continue
            m = to_meta({**it.raw, **(f.data or {})}, f.observed_at)
            if not m.id:
                m.id = it.meta.id
            it2 = ScanItem(m, {**it.raw, **(f.data or {})}, f.stale_h, True, entry)
            scan.items[m.id] = it2
            _stale_note(ctx, m.id, f)
            detailed.append(it2)
        # learn the entry identity from details too (video entries and channels without ids in the flat read)
        if entry.kind == "video" and detailed:
            d0 = detailed[0].meta
            scan.creators.append((d0.channel, d0.handle, d0.channel_id))
        elif entry.kind == "channel":
            scan.creators.append((entry.creator_name, entry.handle, entry.channel_id))
            if not entry.channel_id:
                ids = Counter(it.meta.channel_id for it in detailed if it.meta.channel_id)
                if ids:
                    entry.channel_id = ids.most_common(1)[0][0]
        # baseline items from everything in this entry's scan that has views and an age
        pool: list[tuple[str, int, float]] = []
        for it in [i for i in scan.items.values() if i.entry is entry]:
            m = it.meta
            if m.view_count is None or m.upload_ts is None or m.observed_at is None:
                continue
            pool.append((m.id, m.view_count, (m.observed_at - m.upload_ts).total_seconds() / 3600.0))
        for it in detailed:
            m = it.meta
            if m.view_count is None:
                ctx.drop("no_views")
                continue
            snaps = store.snapshots_for(ctx.conn, m.url)
            if m.observed_at is not None:
                store.add_snapshot(ctx.conn, m.url, m.observed_at, m.view_count)
            if m.upload_ts is None:
                ctx.drop("no_upload_time")
                continue
            if m.age_limit >= 18:
                ctx.drop("age_restricted")
                continue
            if m.availability in NOT_PUBLIC:
                ctx.drop("private")
                continue
            if m.live_status in ("is_live", "is_upcoming"):
                ctx.drop("live")
                continue
            if _language_gate(m):
                ctx.drop("language_gate")
                continue
            if m.duration_s and m.duration_s < float(p["min_source_duration_s"]) - 1e-9:
                ctx.drop("too_short")
                continue
            if not _belongs(ctx, entry, m):
                ctx.drop("outside_allowed")
                continue
            obs = m.observed_at or ctx.now
            age_h = (obs - m.upload_ts).total_seconds() / 3600.0
            base_items = [(v, a) for vid, v, a in pool if vid != m.id]
            baseline, n = rank.baseline_vph(base_items, floor=float(p["baseline_floor_vph"]), n_max=int(p["baseline_n"]),
                                            age_range_h=(float(p["baseline_age_h"][0]), float(p["baseline_age_h"][1])))
            rv = rank.recent_vph(m.view_count, obs, snaps, (float(p["rising_window_h"][0]), float(p["rising_window_h"][1])))
            hm_peaks, hm_max = rank.heatmap_peak_stats(m.heatmap)
            parts = rank.source_score(views=m.view_count, age_h=age_h, baseline=baseline, baseline_n=n,
                                      duration_s=m.duration_s, recent_vph=rv, params=p,
                                      like_count=m.like_count, heatmap_peaks=hm_peaks,
                                      heatmap_max_intensity=hm_max)
            if parts is None:
                ctx.drop(rank.source_reject_reason(views=m.view_count, age_h=age_h, baseline=baseline,
                                                   duration_s=m.duration_s, params=p) or "below_min_ratio")
                continue
            hours = None
            if rv is not None:
                prior = [s for s in snaps if 6.0 - 1e-9 <= (obs - s[0]).total_seconds() / 3600.0 <= 72.0 + 1e-9]
                if prior:
                    hours = (obs - max(prior)[0]).total_seconds() / 3600.0
            moms = mo.combine(mo.heatmap_moments(m.heatmap, m.duration_s), mo.chapter_moments(m.chapters, m.duration_s))
            scan.candidates.append(Candidate(m, parts, entry, hours, rv, moms, it.stale_h, max(age_h, float(p["age_floor_h"]))))
    return scan


def _language_gate(m: VideoMeta) -> bool:
    if m.language:
        return not m.language.lower().startswith("en")
    return detect_language(f"{m.title} {m.description[:1000]}") is not None


def top_sources(cands: list[Candidate], limit: int) -> list[Candidate]:
    def key(c: Candidate):
        ts = c.meta.upload_ts.timestamp() if c.meta.upload_ts else 0.0
        return (-c.parts.score, -(c.meta.view_count or 0), -ts, c.meta.url)

    best: dict[str, Candidate] = {}
    for c in cands:
        cur = best.get(c.meta.url)
        if cur is None or key(c) < key(cur):
            best[c.meta.url] = c
    return sorted(best.values(), key=key)[: max(int(limit), 0)]


def candidate_metrics(c: Candidate, requires_join: bool, observed: datetime) -> dict[str, Any]:
    pt, m = c.parts, c.meta
    r4 = lambda v: None if v is None else round(float(v), 4)  # noqa: E731
    return {
        "video_id": m.id, "views": m.view_count, "age_h": r4(c.age_h), "vph": r4(pt.vph), "baseline_vph": r4(pt.baseline),
        "baseline_n": pt.baseline_n, "ratio": r4(pt.ratio), "duration_s": m.duration_s, "momentum": r4(pt.momentum),
        "recent_vph": r4(c.recent_vph_v), "recent_hours": r4(c.recent_hours),
        "like_count": m.like_count, "like_ratio": r4(pt.like_ratio),
        "heatmap_peaks": pt.heatmap_peaks, "heatmap_max_intensity": r4(pt.heatmap_max_intensity),
        "viral_shorts_matches": pt.viral_shorts_matches,
        "score_parts": {"vel": r4(pt.vel), "recency_w": r4(pt.recency_w), "length_w": r4(pt.length_w),
                        "rising_w": r4(pt.rising_w), "conf_w": r4(pt.conf_w),
                        "recent_velocity_score": r4(pt.recent_velocity_score),
                        "evergreen_iconic_score": r4(pt.evergreen_iconic_score),
                        "like_ratio_bonus": r4(pt.like_ratio_bonus),
                        "heatmap_peak_bonus": r4(pt.heatmap_peak_bonus),
                        "viral_shorts_match_bonus": r4(pt.viral_shorts_match_bonus)},
        "upload_ts": m.upload_ts.astimezone().astimezone(m.upload_ts.tzinfo).isoformat(timespec="seconds") if m.upload_ts else None,
        "observed_at": (m.observed_at or observed).isoformat(timespec="seconds"),
        "requires_join": bool(requires_join), "origin_entry": c.entry.url,
    }


# ---- references ---------------------------------------------------------------------------------------------------

def ref_queries(ctx: Ctx, creator_name: str, top: list[Candidate]) -> list[str]:
    """Build creator + video-title Shorts benchmark queries without slicing away video-title queries."""
    limit = max(int(ctx.p["ref_queries"]), 0)
    if limit <= 0:
        return []
    name = creator_name.strip()
    creator_qs: list[str] = []
    for suffix in ("clip", "highlights", "shorts"):
        q = f"{name} {suffix}".lower().strip()
        if q and q not in creator_qs:
            creator_qs.append(q)
    title_qs: list[str] = []
    for c in top[:3]:
        t = (c.meta.title or "").strip()
        if not t:
            continue
        q = (f'"{t}" shorts' if "shorts" not in t.lower() else f'"{t}"').lower().strip()
        if q and q not in title_qs and q not in creator_qs:
            title_qs.append(q)
    if not title_qs or len(creator_qs) + len(title_qs) <= limit:
        return (creator_qs + title_qs)[:limit]
    if limit == 1:
        return creator_qs[:1] or title_qs[:1]
    # Reserve slots for both creator queries and video-title Shorts queries so titles are never sliced away.
    title_slots = min(len(title_qs), max(1, limit // 2))
    creator_slots = min(len(creator_qs), limit - title_slots)
    out = creator_qs[:creator_slots] + title_qs[:title_slots]
    if len(out) < limit:
        for q in creator_qs[creator_slots:] + title_qs[title_slots:]:
            if q not in out:
                out.append(q)
            if len(out) >= limit:
                break
    return out[:limit]


def _whole_word(needle: str, text: str) -> bool:
    needle = (needle or "").strip().lstrip("@")
    if not needle:
        return False
    return re.search(r"(?<![\w])@?" + re.escape(needle) + r"(?![\w])", text or "", re.I) is not None


@dataclass
class RefCandidate:
    meta: VideoMeta
    parts: ScoreParts
    age_d: float
    match: str
    related: str | None
    creator: str
    stale_h: float | None
    moment: Moment | None = None


def discover_references(ctx: Ctx, scan: SourceScan, top: list[Candidate]) -> list[RefCandidate]:
    p = ctx.p
    creators = [(n, h, c) for n, h, c in scan.creators if n or h]
    if not creators:
        return []
    own = set()
    for a in getattr(ctx.cfg, "accounts", []) or []:
        for v in (getattr(a, "handle", ""), getattr(a, "id", "")):
            if v:
                own.add(str(v).lstrip("@").lower())
    creator_channel_ids = {c for _n, _h, c in creators if c} | {i.meta.channel_id for i in scan.items.values() if i.meta.channel_id and i.entry is not None and i.entry.kind != "playlist"}
    creator_handles = {h for _n, h, _c in creators if h}
    known: list[tuple[VideoMeta, bool]] = [(i.meta, True) for i in scan.items.values()]
    top_urls = {c.meta.url for c in top}
    name0 = next((n for n, _h, _c in creators if n), creators[0][1])

    raws: list[tuple[dict[str, Any], Fetched]] = []
    try:
        for q in ref_queries(ctx, name0, top):
            f = _read(ctx, ctx.client.search, q, int(p["ref_per_query"]))
            if f is None:
                continue
            raws.extend((d, f) for d in (f.data or []))
        for url in p.get("watch_accounts") or []:
            f = _read(ctx, ctx.client.flat, str(url), int(p["ref_per_query"]))
            if f is None:
                continue
            raws.extend((d, f) for d in (f.data or []))
    except CampaignStop:
        pass

    out: dict[str, RefCandidate] = {}
    handled: set[str] = set()
    try:
        for raw, fetched in raws:
            m0 = to_meta(raw, fetched.observed_at)
            if not m0.id or m0.id in handled:
                continue
            handled.add(m0.id)
            rc = _evaluate_reference(ctx, m0, raw, fetched, creators, creator_channel_ids, creator_handles, own, known, top_urls)
            if rc is not None:
                out[rc.meta.url] = rc
    except CampaignStop:
        pass
    refs = sorted(out.values(), key=lambda r: (-r.parts.score, -(r.parts.perf or 0), -(r.meta.upload_ts.timestamp() if r.meta.upload_ts else 0), r.meta.url))
    return refs[: int(p["per_campaign_refs"])]


def _evaluate_reference(ctx: Ctx, m0: VideoMeta, raw: dict[str, Any], fetched: Fetched, creators, creator_channel_ids: set[str],
                        creator_handles: set[str], own: set[str], known: list[tuple[VideoMeta, bool]],
                        top_urls: set[str]) -> RefCandidate | None:
    p = ctx.p

    def rejected(code: str) -> None:
        ctx.drop_ref(code)
        return None

    # cheap checks that the search stub already decides
    max_followers = p.get("ref_max_followers")
    if max_followers is not None and int(max_followers) > 0 and m0.followers is not None and m0.followers >= int(max_followers):
        return rejected("too_big")
    if m0.view_count is not None and m0.view_count < int(p["ref_min_views"]):
        return rejected("low_views")
    if raw.get("duration") is not None and m0.duration_s > float(p["ref_max_duration_s"]) + 1e-9:
        return rejected("too_long")
    if m0.channel_id and m0.channel_id in creator_channel_ids or (m0.handle and m0.handle in creator_handles):
        return rejected("creators_own")
    title_names = [x for n, h, _c in creators for x in (n, h) if x]
    title_match = any(_whole_word(x, m0.title) for x in title_names)
    need_detail = m0.followers is None or m0.upload_ts is None or m0.view_count is None or \
        (not title_match and not m0.description)
    m = m0
    stale = fetched.stale_h
    if need_detail:
        f = _read(ctx, ctx.client.detail, m0.url)
        if f is None:
            viral_views = int(p.get("ref_viral_views", 100000))
            if m0.upload_ts is None:
                return rejected("no_upload_time")
            if m0.followers is None and (m0.view_count or 0) < viral_views:
                return rejected("followers_unknown")
        else:
            ctx.client.api_enrich([f.data] if isinstance(f.data, dict) else [])
            merged = {**raw, **(f.data or {})}
            m = to_meta(merged, f.observed_at)
            if not m.id:
                m.id = m0.id
            stale = f.stale_h if f.stale_h is not None else stale
    if m.upload_ts is None:
        return rejected("no_upload_time")
    obs = m.observed_at or ctx.now
    age_d = max((obs - m.upload_ts).total_seconds() / 86400.0, 0.0)
    parts = rank.reference_score(views=m.view_count if m.view_count is not None else 0, followers=m.followers,
                                 age_days=age_d, duration_s=m.duration_s, params=p)
    if parts.reject:
        return rejected(parts.reject)
    if (m.channel_id and m.channel_id in creator_channel_ids) or (m.handle and m.handle in creator_handles) or \
            any(k.id == m.id for k, _ in known):
        return rejected("creators_own")
    if m.handle in own or m.channel.lower() in own or (m.channel_id and m.channel_id.lower() in own):
        return rejected("own_account")
    text_desc = m.description
    match: str | None = None
    if any(_whole_word(x, m.title) or _whole_word(x, text_desc) for x in title_names):
        match = "title"
    related: str | None = None
    for k, _is in known:
        if k.id and (k.id in text_desc or (k.url and k.url in text_desc)):
            related = related or k.url
            match = match or "description_link"
    best_j = 0.0
    for k, _is in known:
        j = jaccard(m.title, k.title)
        if j >= 0.5 and j > best_j:
            best_j = j
            if related is None:
                related = k.url
            match = match or "title_overlap"
    if match is None:
        return rejected("not_same_creator")
    if m.age_limit >= 18:
        return rejected("age_restricted")
    if m.availability in NOT_PUBLIC:
        return rejected("private")
    if m.live_status in ("is_live", "is_upcoming"):
        return rejected("live")
    if _language_gate(m):
        return rejected("language_gate")
    creator = creators[0][0] or creators[0][1]
    for n, h, _c in creators:
        if n and (_whole_word(n, m.title) or _whole_word(n, text_desc)) or h and (_whole_word(h, m.title) or _whole_word(h, text_desc)):
            creator = n or h
            break
    rc = RefCandidate(m, parts, age_d, match, related, creator, stale)
    if related:
        src = next((k for k, _ in known if k.url == related), None)
        if src is not None:
            rc.moment = mo.reference_moment(m.title, text_desc, src.id, src.duration_s, m.duration_s)
    if m.observed_at is not None and m.view_count is not None:
        store.add_snapshot(ctx.conn, m.url, m.observed_at, m.view_count)
    return rc


def reference_metrics(r: RefCandidate, observed: datetime) -> dict[str, Any]:
    m = r.meta
    return {"video_id": m.id, "views": m.view_count, "followers": m.followers, "perf": round(r.parts.perf or 0.0, 4),
            "age_d": round(r.age_d, 4), "duration_s": m.duration_s, "creator": r.creator,
            "upload_ts": m.upload_ts.isoformat(timespec="seconds") if m.upload_ts else None,
            "observed_at": (m.observed_at or observed).isoformat(timespec="seconds"), "match": r.match,
            "recency_w": round(r.parts.recency_w, 4)}


_CLIP_TITLE_FILLER = frozenset({"shorts", "short", "clip", "clips", "moment", "moments", "best", "funny", "funniest", "highlights", "highlight", "edit", "edits", "viral"})


def _short_matches_source(ref: RefCandidate, cand: Candidate) -> bool:
    if ref.related == cand.meta.url:
        return True
    if jaccard(ref.meta.title, cand.meta.title) >= 0.35:
        return True
    src_w = _words(cand.meta.title) - _CLIP_TITLE_FILLER
    ref_w = _words(ref.meta.title) - _CLIP_TITLE_FILLER
    if not src_w or not ref_w:
        return False
    shared = src_w & ref_w
    return len(shared) >= 2 and (len(shared) / len(src_w)) >= 0.4


def apply_viral_shorts_bonus(candidates: list[Candidate], refs: list[RefCandidate], p: dict[str, Any]) -> None:
    """Boost source candidates matched by viral Shorts benchmarks and update their score breakdown."""
    if not candidates or not refs:
        return
    for c in candidates:
        matched_views: list[int] = []
        for r in refs:
            if _short_matches_source(r, c):
                matched_views.append(int(r.meta.view_count or 0))
        if not matched_views:
            continue
        bonus = rank.viral_shorts_bonus(len(matched_views), max(matched_views), p)
        if bonus <= 0:
            continue
        prev_bonus = float(c.parts.viral_shorts_match_bonus or 0.0)
        c.parts.viral_shorts_matches = len(matched_views)
        c.parts.viral_shorts_match_bonus = round(bonus, 4)
        c.parts.score = round(c.parts.score - prev_bonus + bonus, 2)
