"""A second implementation of PQ3 to PQ10, written from the formulas of docs/POST_QUALITY.md. Plain data in, numbers out.

A post is a dict: account, platform, age_h, status, warmup, views [(hours after posting, views)], reads
[(hours before NOW, reading)], hook, caption, duration, title, layout.
"""
from __future__ import annotations

import math
import re
from statistics import median

HOOKS = ("curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock")
CAPTIONS = ("classic", "beast", "hormozi", "minimal", "karaoke-pop")
BUCKETS = ("15-25", "25-45", "45-75")
LAYOUTS = ("split_screen", "blurred_background", "full_frame")
TRAITS = ("hook_archetype", "caption_preset", "length_bucket", "layout", "title_kind")


# ---- PQ3 ---------------------------------------------------------------------------------------------------------
def drop_second(curve):
    pts = sorted((float(a), float(b)) for a, b in curve or [])
    if len(pts) < 2 or pts[-1][0] == pts[0][0]:
        return None

    def at(t):
        for (a, x), (b, y) in zip(pts, pts[1:]):
            if a <= t <= b:
                return x + (y - x) * (t - a) / (b - a)
        raise AssertionError(t)

    g = 3 * (pts[0][1] - pts[-1][1]) / (pts[-1][0] - pts[0][0])
    falls = [(at(t) - at(t + 3), t) for t in range(3, int(pts[-1][0]) + 1) if t >= pts[0][0] and t + 3 <= pts[-1][0]]
    falls = [(f, t) for f, t in falls if f >= 15 - 1e-9 and f >= 2 * g - 1e-9]
    if not falls:
        return None
    steepest = max(f for f, _t in falls)
    return max(t for f, t in falls if f >= steepest - 1e-9)


def diagnose(r):
    """(code, second)."""
    shown, views = r.get("shown"), r.get("views")
    stayed, viewed = r.get("stayed_pct"), r.get("avg_viewed_pct")
    if shown is not None and shown < 100:
        return "not_enough_data", None
    if shown is None and views is not None and views < 100:
        return "not_enough_data", None
    if stayed is None and viewed is None:
        return "not_enough_data", None
    if stayed is not None and stayed < 70:
        return "hook", None
    t = drop_second(r.get("curve"))
    if t is not None:
        return "drop", t
    if viewed is not None and viewed < 70:
        return "pacing", None
    return "good", None


# ---- which posts, which reading, q -------------------------------------------------------------------------------
def in_p(p):
    return p["status"] == "published" and not p["warmup"]


def stored(reading, duration):
    """The row record_read keeps: average viewed worked out when the page does not give it."""
    out = dict(reading)
    if out.get("avg_viewed_pct") is None and out.get("avg_view_s") is not None and duration:
        value = 100.0 * out["avg_view_s"] / duration
        out["avg_viewed_pct"] = value if value <= 1000 else None
    return out


def succeeded(r):
    if r.get("error"):
        return False
    if any(r.get(k) is not None for k in ("shown", "stayed_pct", "avg_view_s", "avg_viewed_pct")) or r.get("curve"):
        return True
    return r.get("views") is not None and r["views"] < 100


def latest_read(p):
    good = [(-ago, stored(r, p["duration"])) for ago, r in p["reads"] if succeeded(stored(r, p["duration"]))]
    return max(good, key=lambda g: g[0])[1] if good else None


def latest_views(p):
    return max(p["views"])[1] if p["views"] else None


def quality(posts, i):
    p = posts[i]
    if not in_p(p) or p["age_h"] < 48:
        return None
    parts = []
    read = latest_read(p)
    if read and diagnose(read)[0] != "not_enough_data":
        if read.get("stayed_pct") is not None:
            parts.append((0.5, min(1.0, read["stayed_pct"] / 70)))
        if read.get("avg_viewed_pct") is not None:
            parts.append((0.3, min(1.0, read["avg_viewed_pct"] / 100)))
    mine = latest_views(p)
    others = [latest_views(o) for j, o in enumerate(posts)
              if j != i and in_p(o) and o["account"] == p["account"] and o["views"] and o["age_h"] <= 60 * 24]
    if mine is not None and len(others) >= 5:
        parts.append((0.2, (sum(v < mine for v in others) + 0.5 * sum(v == mine for v in others)) / len(others)))
    return sum(w * x for w, x in parts) / sum(w for w, _x in parts) if parts else None


# ---- traits, PQ9 -------------------------------------------------------------------------------------------------
def title_kind(title):
    text = (title or "").strip()
    if not text:
        return None
    if text.endswith("?"):
        return "question"
    words = set(re.findall(r"[a-z]+", text.lower()))
    if text.endswith("...") or words & {"until", "then", "but", "why", "how", "before", "instead"}:
        return "open_loop"
    return "statement"


def traits(p):
    d = p["duration"]
    return {"hook_archetype": p["hook"] if p["hook"] in HOOKS else None,
            "caption_preset": p["caption"] if p["caption"] in CAPTIONS else None,
            "length_bucket": None if not d else "15-25" if d < 25 else "25-45" if d < 45 else "45-75",
            "layout": p["layout"] if p["layout"] in LAYOUTS else None,
            "title_kind": title_kind(p["title"])}


def groups(posts, trait, keep):
    out = {}
    for i, p in enumerate(posts):
        q = quality(posts, i)
        value = traits(p)[trait]
        if q is not None and value is not None and keep(p):
            out.setdefault(value, []).append(q)
    return out


# ---- PQ6 ---------------------------------------------------------------------------------------------------------
def shares(by_value, values):
    if sum(len(q) >= 8 for q in by_value.values()) < 2:
        return None
    values = set(values) | set(by_value)
    every = [q for qs in by_value.values() for q in qs]
    m = math.fsum(every) / len(every)
    w = {v: ((math.fsum(by_value.get(v, [])) + 5 * m) / (len(by_value.get(v, [])) + 5)) ** 4 for v in values}
    total = math.fsum(w.values())
    n = len(values)
    floor = min(0.10, 1 / (2 * n))
    if total == 0:
        return {v: 1 / n for v in values}
    return {v: floor + (1 - n * floor) * w[v] / total for v in values}


# ---- PQ7 ---------------------------------------------------------------------------------------------------------
def predictions(posts, account, platform, clips):
    """The predicted quality of each clip (a dict of traits) for one account."""
    own = [q for i, p in enumerate(posts)
           if p["account"] == account and p["platform"] == platform and (q := quality(posts, i)) is not None]
    m = sum(own) / len(own) if own else 0.5
    learned = {t: groups(posts, t, lambda p: p["platform"] == platform) for t in TRAITS}
    out = []
    for clip in clips:
        found = [(sum(learned[t].get(v, [])) + 5 * m) / (len(learned[t].get(v, [])) + 5)
                 for t, v in traits(clip).items() if v is not None]
        out.append(sum(found) / len(found) if found else m)
    return out


# ---- PQ10 --------------------------------------------------------------------------------------------------------
def account_summary(posts, account):
    """For posts given as (post id, post). `recent` is newest post first."""
    plain = [p for _pid, p in posts]
    read = [(p["age_h"], pid, latest_read(p)) for pid, p in posts
            if p["account"] == account and in_p(p) and latest_read(p)]
    read.sort(key=lambda r: r[0])
    codes, recent = {}, []
    for _age, pid, r in read:
        code, second = diagnose(r)
        codes[code] = codes.get(code, 0) + 1
        recent.append((pid, code, second))

    def middle(key):
        known = [r[key] for _a, _p, r in read if r.get(key) is not None]
        return median(known) if known else None

    proven = {(t, v): (len(q), sum(q) / len(q)) for t in TRAITS
              for v, q in groups(plain, t, lambda p: p["account"] == account).items() if len(q) >= 8}
    return {"posts_read": len(read), "median_stayed_pct": middle("stayed_pct"),
            "median_avg_viewed_pct": middle("avg_viewed_pct"), "diagnoses": codes, "recent": recent[:10],
            "proven": proven}
