"""Moments: replay peaks, chapters and reference timestamps (docs/RESEARCH.md 6.6)."""

from __future__ import annotations

import math
import re
from typing import Any

from .models import Moment

MAX_MOMENTS = 5
HEAT_MIN = 0.6


def fmt_ts(seconds: float) -> str:
    """715 -> 11:55, 3725 -> 1:02:05. Under an hour there is no hour part."""
    s = max(int(seconds or 0), 0)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def merge_moments(moments: list[Moment], limit: int = MAX_MOMENTS) -> list[Moment]:
    """Merge overlaps (union range, larger weight; the origin and note of the heavier one), then keep at most `limit`
    ordered by weight descending then start ascending."""
    items = sorted((m for m in moments if m.end_s > m.start_s), key=lambda m: (m.start_s, m.end_s))
    merged: list[Moment] = []
    for m in items:
        if merged and m.start_s < merged[-1].end_s:
            last = merged[-1]
            heavy = m if m.weight > last.weight else last
            merged[-1] = Moment(last.start_s, max(last.end_s, m.end_s), heavy.weight, heavy.origin, heavy.note)
        else:
            merged.append(Moment(m.start_s, m.end_s, m.weight, m.origin, m.note))
    merged.sort(key=lambda m: (-m.weight, m.start_s))
    return merged[: max(int(limit), 0)]


def heatmap_moments(heatmap: list[dict], duration_s: float) -> list[Moment]:
    """YouTube "most replayed" segments with value >= 0.6, consecutive ones merged into regions, each widened by 5 s
    both sides (at least 20 s long, inside [0, duration])."""
    segs: list[tuple[float, float, float]] = []
    for h in heatmap or []:
        if not isinstance(h, dict):
            continue
        a, b, v = _num(h.get("start_time")), _num(h.get("end_time")), _num(h.get("value"))
        if a is None or b is None or v is None or b <= a:
            continue
        segs.append((a, b, v))
    segs.sort()
    regions: list[list[float]] = []
    for a, b, v in segs:
        if v < HEAT_MIN - 1e-9:
            continue
        if regions and a <= regions[-1][1] + 1e-6:
            regions[-1][1] = max(regions[-1][1], b)
            regions[-1][2] = max(regions[-1][2], v)
        else:
            regions.append([a, b, v])
    dur = float(duration_s or 0.0)
    out: list[Moment] = []
    for a, b, v in regions:
        start = max(0.0, a - 5.0)
        end = max(b + 5.0, start + 20.0)
        if dur > 0:
            end = min(dur, end)
        s_i, e_i = int(math.floor(start)), int(math.ceil(end))
        if dur > 0:
            e_i = min(e_i, int(dur))
        if e_i > s_i:
            out.append(Moment(s_i, e_i, round(v, 4), "heatmap", ""))
    return merge_moments(out)


def chapter_moments(chapters: list[dict], duration_s: float) -> list[Moment]:
    """Only with at least 3 chapters: each chapter of at most 180 s becomes {start, min(end, start + 90), 0.4}."""
    chs = [c for c in (chapters or []) if isinstance(c, dict) and _num(c.get("start_time")) is not None]
    if len(chs) < 3:
        return []
    chs.sort(key=lambda c: float(c["start_time"]))
    dur = float(duration_s or 0.0)
    out: list[Moment] = []
    for i, c in enumerate(chs):
        start = float(c["start_time"])
        end = _num(c.get("end_time"))
        if end is None:
            end = float(chs[i + 1]["start_time"]) if i + 1 < len(chs) else dur
        if end is None or end <= start:
            continue
        if end - start > 180.0:
            continue
        end = min(end, start + 90.0)
        if dur > 0:
            end = min(end, dur)
        s_i, e_i = int(math.floor(start)), int(math.ceil(end))
        if dur > 0:
            e_i = min(e_i, int(dur))
        if e_i > s_i:
            out.append(Moment(s_i, e_i, 0.4, "chapter", str(c.get("title") or "")[:60]))
    return merge_moments(out)


_HMS = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2}):(\d{2})(?![\d:])")
_MS = re.compile(r"(?<![\d:])(\d{1,3}):(\d{2})(?![\d:])")
_T_PARAM = re.compile(r"[?&#](?:t|start)=(?:(\d+)h)?(?:(\d+)m)?(\d+)?s?", re.I)


def timestamps_into(text: str, video_id: str, source_duration_s: float) -> list[int]:
    """Seconds inside the source that a reference clip's title or description points at: h:mm:ss, mm:ss, or a t=
    value in a link to this video. Values beyond the source duration are dropped."""
    found: list[int] = []
    text = text or ""
    for m in _HMS.finditer(text):
        found.append(int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]))
    stripped = _HMS.sub(" ", text)
    for m in _MS.finditer(stripped):
        if int(m[2]) < 60:
            found.append(int(m[1]) * 60 + int(m[2]))
    if video_id:
        for link in re.finditer(r"https?://\S+", text):
            url = link.group(0)
            if video_id not in url:
                continue
            for m in _T_PARAM.finditer(url):
                if m[1] is None and m[2] is None and m[3] is None:
                    continue
                found.append(int(m[1] or 0) * 3600 + int(m[2] or 0) * 60 + int(m[3] or 0))
    dur = float(source_duration_s or 0.0)
    return [t for t in dict.fromkeys(found) if t >= 0 and (dur <= 0 or t <= dur)]


def reference_moment(title: str, description: str, video_id: str, source_duration_s: float,
                     reference_duration_s: float) -> Moment | None:
    """{t - 5, t + reference_duration + 5, 0.9, 'reference', title cut to 60} for the first timestamp into the source."""
    ts = timestamps_into(f"{title}\n{description}", video_id, source_duration_s)
    if not ts:
        return None
    t = ts[0]
    start = max(0, t - 5)
    end = int(t + float(reference_duration_s or 0) + 5)
    dur = float(source_duration_s or 0.0)
    if dur > 0:
        end = min(end, int(dur))
    if end <= start:
        return None
    return Moment(start, end, 0.9, "reference", (title or "")[:60])


def combine(*groups: list[Moment]) -> list[Moment]:
    out: list[Moment] = []
    for g in groups:
        out.extend(g)
    return merge_moments(out)
