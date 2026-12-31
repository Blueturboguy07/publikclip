"""Pure ranking, moments and id helpers (docs/RESEARCH.md 6.4, 6.6, 6.7, 6.10). No I/O, no clock."""

from __future__ import annotations

import hashlib
import math
import re
import statistics
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .moments import chapter_moments, fmt_ts, heatmap_moments  # noqa: F401  (public names of rank.py per the contract)
from .params import EPS, params as _params
from .models import ScoreParts

__all__ = ["baseline_vph", "recent_vph", "source_score", "reference_score", "fmt_ts", "heatmap_moments",
           "chapter_moments", "canonical_url", "suggestion_id", "youtube_id", "host_of"]


# ---- baseline and momentum ----------------------------------------------------------------------------------

def baseline_vph(items: list[tuple[int, float]], *, floor: float = 2.0, n_max: int = 20,
                 age_range_h: tuple[float, float] = (72.0, 2160.0)) -> tuple[float, int]:
    """items are (views, age_h). Median lifetime views per hour of the n_max newest videos whose age is inside
    age_range_h (both ends inclusive), never below `floor`. Returns (baseline vph, n used). No items: (floor, 0)."""
    lo, hi = float(age_range_h[0]), float(age_range_h[1])
    ok = [(float(a), float(v)) for v, a in items if v is not None and a is not None and lo - EPS <= float(a) <= hi + EPS]
    ok.sort(key=lambda t: t[0])  # newest (smallest age) first
    ok = ok[: max(int(n_max), 0)]
    if not ok:
        return float(floor), 0
    rates = [v / max(a, 2.0) for a, v in ok]
    return max(float(statistics.median(rates)), float(floor)), len(ok)


def recent_vph(views_now: int, observed_at: datetime, snapshots: list[tuple[datetime, int]],
               window_h: tuple[float, float] = (6.0, 72.0)) -> float | None:
    """(views_now - views_then) / hours_between, using the most recent snapshot that is window_h[0] to window_h[1] hours
    older than observed_at (both ends inclusive). None when there is none."""
    best: tuple[datetime, int] | None = None
    for ts, views in snapshots:
        hours = (observed_at - ts).total_seconds() / 3600.0
        if window_h[0] - EPS <= hours <= window_h[1] + EPS and (best is None or ts > best[0]):
            best = (ts, views)
    if best is None:
        return None
    hours = (observed_at - best[0]).total_seconds() / 3600.0
    if hours <= 0:
        return None
    return (float(views_now) - float(best[1])) / hours


# ---- scoring ---------------------------------------------------------------------------------------------------

def heatmap_peak_stats(heatmap: list[dict[str, Any]] | None, threshold: float = 0.5) -> tuple[int, float]:
    """Count distinct YouTube most-replayed heatmap peaks (value >= threshold) and max peak intensity."""
    if not heatmap:
        return 0, 0.0
    peaks = 0
    max_val = 0.0
    in_peak = False
    prev_end: float | None = None
    for pt in heatmap:
        if not isinstance(pt, dict):
            continue
        try:
            val = float(pt.get("value", 0.0))
        except (TypeError, ValueError):
            continue
        start_t = pt.get("start_time")
        end_t = pt.get("end_time")
        if val >= threshold:
            gap_split = (
                in_peak
                and prev_end is not None
                and start_t is not None
                and (float(start_t) - prev_end) > 30.0
            )
            if not in_peak or gap_split:
                peaks += 1
                in_peak = True
            if val > max_val:
                max_val = val
            if end_t is not None:
                try:
                    prev_end = float(end_t)
                except (TypeError, ValueError):
                    pass
        else:
            in_peak = False
            prev_end = None
    return peaks, round(min(max_val, 1.0), 4)


def viral_shorts_bonus(matches: int, max_ref_views: int = 0, params: dict | None = None) -> float:
    """Bounded ranking bonus when viral Shorts benchmarks match a source video."""
    n = max(int(matches or 0), 0)
    if n <= 0:
        return 0.0
    p = params if params and "viral_shorts_match_bonus_max" in params else _params(None, params)
    cap = float(p.get("viral_shorts_match_bonus_max", 8.0))
    view_term = math.log10(max(int(max_ref_views or 0), 1000) / 1000.0) if int(max_ref_views or 0) >= 10000 else 0.0
    return round(min(cap, n * 2.5 + view_term), 4)


def source_score(*, views: int, age_h: float, baseline: float, baseline_n: int, duration_s: float,
                 recent_vph: float | None = None, params: dict | None = None,
                 like_count: int | None = None, like_ratio: float | None = None,
                 heatmap_peaks: int = 0, heatmap_max_intensity: float = 0.0,
                 viral_shorts_matches: int = 0, viral_shorts_max_views: int = 0) -> ScoreParts | None:
    """Dual-track source score: max(recent_velocity_score, evergreen_iconic_score) boosted by like_ratio,
    heatmap_peak_bonus, and viral_shorts_match_bonus. None when the candidate fails min_source_views,
    min_source_duration_s, or fails both min_ratio and evergreen_min_views."""
    p = params if params and "min_ratio" in params and "recency_free_h" in params else _params(None, params)
    if duration_s is None or float(duration_s) + EPS < float(p["min_source_duration_s"]):
        return None
    if views is None or int(views) < int(p["min_source_views"]):
        return None
    views_i = int(views)
    age = max(float(age_h), float(p["age_floor_h"]))
    vph = float(views_i) / age
    base = max(float(baseline), 1e-9)
    ratio = vph / base
    eg_min_views = int(p.get("evergreen_min_views", 100000))
    is_velocity = ratio + EPS >= float(p["min_ratio"])
    is_evergreen = views_i >= eg_min_views
    if not is_velocity and not is_evergreen:
        return None

    vel = math.log2(1.0 + ratio)
    free = float(p["recency_free_h"])
    recency_w = 1.0 if age <= free else 0.5 ** ((age - free) / float(p["recency_half_life_h"]))
    length_w = 1.0 if float(duration_s) >= float(p["length_full_s"]) else float(p["mid_length_w"])
    momentum = None
    if recent_vph is not None and vph > 0:
        momentum = float(recent_vph) / vph
    rising_w = float(p["rising_weight"]) if momentum is not None and momentum + EPS >= float(p["rising_min_momentum"]) else 1.0
    conf_w = 1.0 if int(baseline_n) >= int(p["baseline_min_n"]) else float(p["low_conf_weight"])

    recent_velocity_score = (10.0 * vel * recency_w * length_w * rising_w * conf_w) if is_velocity else 0.0

    evergreen_iconic_score = 0.0
    if is_evergreen:
        age_d = age / 24.0
        eg_free_d = float(p.get("evergreen_free_days", 180))
        eg_hl_d = max(float(p.get("evergreen_half_life_days", 3650)), 1.0)
        eg_floor = float(p.get("evergreen_floor_w", 0.75))
        eg_scale = float(p.get("evergreen_scale", 6.0))
        eg_recency_w = 1.0 if age_d <= eg_free_d else max(eg_floor, 0.5 ** ((age_d - eg_free_d) / eg_hl_d))
        evergreen_iconic_score = eg_scale * math.log2(float(views_i) / 50000.0 + 1.0) * eg_recency_w * length_w

    lr: float | None = None
    if like_ratio is not None:
        lr = max(float(like_ratio), 0.0)
    elif like_count is not None and views_i > 0:
        lr = max(float(like_count) / float(views_i), 0.0)
    like_base = float(p.get("like_ratio_baseline", 0.04))
    like_cap = float(p.get("like_ratio_bonus_max", 8.0))
    like_bonus = min(max(lr - like_base, 0.0) * 100.0, like_cap) if lr is not None else 0.0

    hm_peaks_i = max(int(heatmap_peaks or 0), 0)
    hm_max_f = max(float(heatmap_max_intensity or 0.0), 0.0)
    hm_cap = float(p.get("heatmap_peak_bonus_max", 6.0))
    hm_bonus = min(hm_cap, hm_peaks_i * 1.5 + hm_max_f * 2.5) if hm_peaks_i > 0 else 0.0

    vs_matches_i = max(int(viral_shorts_matches or 0), 0)
    vs_bonus = viral_shorts_bonus(vs_matches_i, viral_shorts_max_views, p)

    base_score = max(recent_velocity_score, evergreen_iconic_score)
    score = round(base_score + like_bonus + hm_bonus + vs_bonus, 2)
    return ScoreParts(
        score=score, vel=vel, recency_w=recency_w, length_w=length_w, rising_w=rising_w, conf_w=conf_w,
        ratio=ratio, vph=vph, baseline=float(baseline), baseline_n=int(baseline_n), momentum=momentum,
        recent_velocity_score=round(recent_velocity_score, 4),
        evergreen_iconic_score=round(evergreen_iconic_score, 4),
        like_ratio=round(lr, 4) if lr is not None else None,
        like_ratio_bonus=round(like_bonus, 4),
        heatmap_peaks=hm_peaks_i,
        heatmap_max_intensity=round(hm_max_f, 4),
        heatmap_peak_bonus=round(hm_bonus, 4),
        viral_shorts_matches=vs_matches_i,
        viral_shorts_match_bonus=round(vs_bonus, 4),
    )


def source_reject_reason(*, views: int | None, age_h: float, baseline: float, duration_s: float | None,
                         params: dict | None = None) -> str | None:
    """The drop code source_score's None stands for: too_short, below_min_views, below_min_ratio, or None."""
    p = params if params and "min_ratio" in params else _params(None, params)
    if duration_s is None or float(duration_s) + EPS < float(p["min_source_duration_s"]):
        return "too_short"
    if views is None or int(views) < int(p["min_source_views"]):
        return "below_min_views"
    if int(views) >= int(p.get("evergreen_min_views", 100000)):
        return None
    age = max(float(age_h), float(p["age_floor_h"]))
    if (float(views) / age) / max(float(baseline), 1e-9) + EPS < float(p["min_ratio"]):
        return "below_min_ratio"
    return None


def reference_score(*, views: int, followers: int | None, age_days: float, duration_s: float,
                    params: dict | None = None) -> ScoreParts | None:
    """kind reference viral benchmark score. Studies BOTH breakout small accounts AND high-view fan-clipper
    channels (100K-2M+ views) with no <10k follower ceiling by default (explicit ref_max_followers > 0 still honored)."""
    p = params if params and "ref_min_perf" in params else _params(None, params)

    def rej(code: str, perf: float | None = None) -> ScoreParts:
        return ScoreParts(score=0.0, reject=code, perf=perf, ratio=perf or 0.0)

    max_followers = p.get("ref_max_followers")
    if max_followers is not None and int(max_followers) > 0 and followers is not None and int(followers) >= int(max_followers):
        return rej("too_big")
    if views is None or int(views) < int(p["ref_min_views"]):
        return rej("low_views")
    views_i = int(views)
    viral_views = int(p.get("ref_viral_views", 100000))
    is_viral_hit = views_i >= viral_views

    perf: float | None = None
    if followers is not None and int(followers) >= 1:
        perf = float(views_i) / max(int(followers), int(p["ref_follower_floor"]))
        if perf + EPS < float(p["ref_min_perf"]) and not is_viral_hit:
            return rej("low_perf", perf)
    elif not is_viral_hit:
        return rej("followers_unknown")

    if duration_s is not None and float(duration_s) > float(p["ref_max_duration_s"]) + EPS:
        return rej("too_long", perf)
    if float(age_days) > float(p["ref_max_age_d"]) + EPS:
        return rej("too_old", perf)
    free = float(p["ref_free_days"])
    recency_w = 1.0 if age_days <= free else 0.5 ** ((float(age_days) - free) / float(p["ref_half_life_d"]))
    perf_vel = math.log2(1.0 + perf) if perf is not None else 0.0
    viral_vel = math.log2(1.0 + float(views_i) / 10000.0) if is_viral_hit else 0.0
    vel = max(perf_vel, viral_vel)
    score = round(10.0 * vel * recency_w, 2)
    return ScoreParts(score=score, vel=vel, recency_w=recency_w, ratio=perf or 0.0, perf=perf)


# ---- urls and ids -------------------------------------------------------------------------------------------------

_YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_TRACKING = re.compile(r"^(utm_.*|si|feature|fbclid|gclid|igshid|igsh|mc_cid|mc_eid|ref_src|_ga|pp)$", re.I)
YT_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")


def host_of(url: str) -> str:
    """Registered domain of a URL (youtu.be and m.youtube.com both give youtube.com). ytsearch queries are youtube.com."""
    u = (url or "").strip()
    if u.lower().startswith("ytsearch"):
        return "youtube.com"
    if "://" not in u:
        u = "https://" + u
    h = (urlparse(u).hostname or "").lower()
    if h.endswith("youtu.be") or h.endswith("youtube.com") or h.endswith("youtube-nocookie.com"):
        return "youtube.com"
    parts = h.split(".")
    if len(parts) <= 2:
        return h
    if len(parts[-1]) == 2 and parts[-2] in ("co", "com", "org", "net", "ac", "gov") and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def youtube_id(url: str) -> str | None:
    """The 11 character video id of any YouTube video URL form (watch, youtu.be, shorts, embed, live, m., music.)."""
    u = (url or "").strip()
    if "://" not in u:
        u = "https://" + u
    try:
        pr = urlparse(u)
    except ValueError:
        return None
    h = (pr.hostname or "").lower()
    if not (h.endswith("youtube.com") or h.endswith("youtu.be") or h.endswith("youtube-nocookie.com")):
        return None
    if h.endswith("youtu.be"):
        cand = pr.path.strip("/").split("/")[0]
        return cand if _YT_ID.match(cand or "") else None
    segs = [s for s in pr.path.split("/") if s]
    if segs and segs[0] in ("shorts", "embed", "live", "v", "e") and len(segs) > 1:
        return segs[1] if _YT_ID.match(segs[1]) else None
    if segs and segs[0] == "watch" or not segs:
        v = dict(parse_qsl(pr.query)).get("v", "")
        return v if _YT_ID.match(v) else None
    return None


def canonical_url(url: str) -> str:
    """One spelling per video: every YouTube form becomes https://www.youtube.com/watch?v=<id>, Twitch videos
    https://www.twitch.tv/videos/<id>; any other URL keeps its path with a lowercased scheme and host and loses its
    fragment and tracking parameters."""
    u = (url or "").strip()
    if not u:
        return u
    yid = youtube_id(u)
    if yid:
        return f"https://www.youtube.com/watch?v={yid}"
    raw = u if "://" in u else "https://" + u
    try:
        pr = urlparse(raw)
    except ValueError:
        return u
    host = (pr.hostname or "").lower()
    if host == "twitch.tv" or host.endswith(".twitch.tv") or host == "kick.com" or host.endswith(".kick.com"):
        from .. import vod

        ref = vod.parse_url(raw)
        if ref is not None:
            return ref.canonical_url
    q = [(k, v) for k, v in parse_qsl(pr.query, keep_blank_values=True) if not _TRACKING.match(k)]
    netloc = host + (f":{pr.port}" if pr.port else "")
    return urlunparse((pr.scheme.lower() or "https", netloc, pr.path, pr.params, urlencode(q), ""))


def suggestion_id(campaign_id: str, kind: str, url: str) -> str:
    """sha1(campaign_id|kind|canonical_url) first 12 hex chars."""
    return hashlib.sha1(f"{campaign_id}|{kind}|{canonical_url(url)}".encode("utf-8")).hexdigest()[:12]


def as_float(v: Any) -> float | None:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None
