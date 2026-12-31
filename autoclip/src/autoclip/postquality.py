"""Post quality loop (docs/POST_QUALITY.md, PQ1 to PQ13).

Reads each finished post's retention from our own Studio, scores it, learns which traits of a clip keep people watching,
and orders the next picks by that. It never drops, holds or delays a clip: every public function that the loop uses
for a choice falls back to the input when anything goes wrong.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import db, learn
from .config import iso, log_event

STAGE = "quality"
EARLY_H = (48.0, 168.0)  # first read window, end excluded (PQ1)
LATE_H = (168.0, 1440.0)  # second read window, end included
MAX_FAILS = 3
RETRY_H = 6.0
DAY_CAP = 40
PASS_CAP = 5  # browser reads in one stage pass, so a pass never holds the loop for long
MIN_POSTS = 8  # per value, for two values, before a choice leaves its default (PQ6)
FLOOR = 0.10
TRIAL_SHARE = 0.2  # of jobs that try the blurred layout while it is unproven (PQ13)
SHRINK = 5.0
RANK_WINDOW = timedelta(days=60)
RANK_MIN = 5
OUTLIER_MAX_FOLLOWERS = 10_000
OUTLIER_MIN_VIEWS = 1_000_000
TRAITS = ("hook_archetype", "caption_preset", "length_bucket", "layout", "title_kind")
LAYOUTS = ("split_screen", "blurred_background", "full_frame")
GOLDEN = 0.6180339887498949  # spreads a share evenly over successive jobs (PQ13)
_KNOWN = {"hook_archetype": learn.HOOK_ARCHETYPES, "caption_preset": learn.CAPTION_PRESETS,
          "length_bucket": learn.LENGTH_BUCKETS, "layout": LAYOUTS}
_OPEN_LOOP = re.compile(r"\b(until|then|but|why|how|before|instead)\b", re.I)


def enabled(cfg: Any) -> bool:
    try:
        return (cfg.settings.get("quality") or {}).get("enabled", True) is not False
    except AttributeError:
        return True


def _utc(dt: datetime | None) -> datetime:
    dt = dt or datetime.now(timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _log(cfg: Any, level: str, msg: str, **fields: Any) -> None:
    try:
        log_event(cfg, STAGE, level, msg, **fields)
    except Exception:  # noqa: BLE001  (logging never stops the loop)
        pass


def _number(value: Any, low: float = 0.0, high: float = math.inf) -> float | None:
    """A finite number inside [low, high], else None (PQ2: never 0 for "not there", never guessed)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) and low <= out <= high else None


# ---- reading ----------------------------------------------------------------------------------------------

def _published(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """P: our published posts that are not warm-up posts."""
    return conn.execute("SELECT p.id, p.clip_id, p.account_id, p.platform, p.post_url, p.post_id, p.posted_at "
                        f"FROM posts p WHERE p.status='published' AND {db.NOT_WARMUP}").fetchall()


def _window(age_h: float) -> int | None:
    if EARLY_H[0] <= age_h < EARLY_H[1]:
        return 1
    if LATE_H[0] <= age_h <= LATE_H[1]:
        return 2
    return None


def due_reads(conn: sqlite3.Connection, cfg: Any, now: datetime) -> list[int]:
    """Post ids due for a Studio read, newest first, within what is left of the day's cap (PQ1)."""
    if not enabled(cfg):
        return []
    now = _utc(now)
    tries: dict[int, list[sqlite3.Row]] = {}
    used_today = 0
    for r in conn.execute("SELECT post_id, read_at, age_h, error FROM post_quality"):
        tries.setdefault(r["post_id"], []).append(r)
        at = db._event_time(r["read_at"])
        if at is not None and timedelta(0) <= now - at < timedelta(hours=24):
            used_today += 1
    from .track import post_refresh_meta

    marks = post_refresh_meta(conn)
    due: list[tuple[datetime, int]] = []
    for p in _published(conn):
        posted = db._event_time(p["posted_at"])
        if marks.get(p["id"], {}).get("offline") is True:  # gone: Studio only shows an error page for it
            continue
        if p["platform"] != "youtube" or posted is None:
            continue
        window = _window((now - posted).total_seconds() / 3600.0)
        if window is None:
            continue
        mine = [r for r in tries.get(p["id"], []) if r["age_h"] is not None and _window(r["age_h"]) == window]
        if any(r["error"] is None for r in mine) or len(mine) >= MAX_FAILS:
            continue
        last = max((t for t in (db._event_time(r["read_at"]) for r in mine) if t is not None), default=None)
        if last is not None and now - last < timedelta(hours=RETRY_H):
            continue
        due.append((posted, p["id"]))
    due.sort(reverse=True)
    return [pid for _posted, pid in due[: max(DAY_CAP - used_today, 0)]]


def _curve(raw: Any) -> list[tuple[float, float]]:
    """A retention curve as (second, percent) pairs in time order; accepts pairs or {"second","pct"} rows."""
    out: list[tuple[float, float]] = []
    for point in raw if isinstance(raw, (list, tuple)) else []:
        if isinstance(point, Mapping):
            second, pct = point.get("second"), point.get("pct")
        elif isinstance(point, (list, tuple)) and len(point) == 2:
            second, pct = point
        else:
            continue
        second, pct = _number(second), _number(pct, 0.0, 1000.0)
        if second is not None and pct is not None:
            out.append((second, pct))
    return sorted(out)


def record_read(conn: sqlite3.Connection, post_id: int, reading: dict, now: datetime) -> None:
    """Store one read, good or failed. A reading that holds no number at all counts as a failed try."""
    now = _utc(now)
    row = conn.execute("SELECT posted_at, clip_id FROM posts WHERE id=?", (post_id,)).fetchone()
    posted = db._event_time(row["posted_at"]) if row else None
    age_h = (now - posted).total_seconds() / 3600.0 if posted else None
    shown = _number(reading.get("shown"))
    views = _number(reading.get("views"))
    watched = _number(reading.get("avg_view_s"))
    viewed = reading.get("avg_viewed_pct")
    if viewed is None and watched is not None and row and row["clip_id"]:  # Studio does not give it (PQ2)
        clip = db.get_clip(conn, row["clip_id"])
        length = _number(clip.duration_s) if clip else None
        viewed = 100.0 * watched / length if length else None
    values = (None if shown is None else int(shown), _number(reading.get("stayed_pct"), 0.0, 100.0),
              watched, _number(viewed, 0.0, 1000.0), None if views is None else int(views))
    curve = _curve(reading.get("curve"))
    error = reading.get("error")
    # views alone say something only when they are too few to judge retention (PQ1)
    if not error and all(v is None for v in values[:4]) and not curve and (values[4] is None or values[4] >= 100):
        error = "no retention numbers on the page"
    conn.execute("INSERT OR REPLACE INTO post_quality(post_id, read_at, age_h, shown, stayed_pct, avg_view_s, "
                 "avg_viewed_pct, views, curve_json, source, error) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (post_id, iso(now), age_h, *values, json.dumps(curve) if curve else None,
                  str(reading.get("source") or "studio"), str(error)[:300] if error else None))
    conn.commit()


def parse_studio_texts(reach: str, engagement: str) -> dict[str, Any]:
    """What the page text alone gives, for when Studio's answers could not be read: stayed to watch and the average view
    duration. Studio shows neither "Shown in feed" nor "Average percentage viewed" on these tabs."""
    from . import appeal

    eng = appeal.parse_yt_studio_engagement(engagement)
    return {"shown": None, "stayed_pct": eng.get("stayed_to_watch_pct"), "avg_view_s": eng.get("avg_view_duration_s"),
            "avg_viewed_pct": None, "curve": None, "source": "studio"}


def _find(node: Any, key: str) -> Iterable[Any]:
    """Every value stored under `key`, anywhere in a JSON tree, in page order."""
    if isinstance(node, Mapping):
        for name, value in node.items():
            if name == key:
                yield value
            yield from _find(value, key)
    elif isinstance(node, list):
        for value in node:
            yield from _find(value, key)


def _big_number(card: Mapping) -> str | None:
    for metric in _find(card, "simpleMetricViewModel"):
        for content in _find(metric.get("value") if isinstance(metric, Mapping) else None, "content"):
            return str(content)
    return None


def _views_card(card: Mapping) -> dict:
    from . import appeal

    views = appeal._parse_compact_number(_big_number(card))
    return {} if views is None else {"views": int(round(views))}


def _duration_card(card: Mapping) -> dict:
    from . import appeal

    seconds = appeal._parse_mmss(_big_number(card))
    return {} if seconds is None else {"avg_view_s": seconds}


def _engaged_card(card: Mapping) -> dict:
    """The bar has no labels: its segments stand in the order of the two metrics under it."""
    names = [next((str(c).strip().lower() for c in _find(m.get("subtitle"), "content")), "")
             for m in _find(card, "simpleMetricViewModel") if isinstance(m, Mapping)]
    bar = next((s for s in _find(card, "segments") if isinstance(s, list)), [])
    if "stayed to watch" in names and len(bar) == len(names):
        segment = bar[names.index("stayed to watch")]
        share = _number(segment.get("percentage"), 0.0, 1.0) if isinstance(segment, Mapping) else None
        if share is not None:
            return {"stayed_pct": round(100.0 * share, 2)}
    return {}


def _retention_card(card: Mapping) -> dict:
    for chart in _find(card, "lineChartViewModel"):
        series = chart.get("series") if isinstance(chart, Mapping) else None
        if series and isinstance(series[0], Mapping):
            points = [[_number(p.get("domain")), _number(p.get("measure"), 0.0, 1000.0)]
                      for p in series[0].get("dataPoints") or [] if isinstance(p, Mapping)]
            curve = [p for p in points if None not in p]
            if curve:
                return {"curve": curve}
    return {}


# one reader per card title; a new number from Studio is one more line here
_CARDS: dict[str, Callable[[Mapping], dict]] = {
    "views": _views_card,
    "average view duration": _duration_card,
    "how viewers engaged": _engaged_card,
    "audience retention": _retention_card,
}


def parse_studio_browse(bodies: Iterable[Any]) -> dict[str, Any]:
    """The numbers in Studio's own `youtubei/v1/browse` answers for one video. Only what is there is returned; a later
    answer wins. Cards are found by their title, never by their place on the page."""
    out: dict[str, Any] = {}
    for body in bodies:
        for card in _find(body, "cardViewModel"):
            title = next((h.get("content") for h in _find(card, "headline") if isinstance(h, Mapping)), None)
            reader = _CARDS.get(str(title or "").strip().lower())
            if reader:
                out.update(reader(card))
    return out


def _studio_reader(cfg: Any) -> Callable[[str, str], dict]:
    """The default reader: our own signed-in Studio pages of one video, never a public watch page."""
    def read(account_id: str, post_url: str) -> dict:
        from . import appealread as A
        from .post import browser as B

        acct = A._find_account(cfg, account_id)
        video = A._extract_yt_video_id(None, post_url)
        if acct is None or not video:
            raise A.AppealReadError("no_video", f"account {account_id}, url {post_url!r}")
        evidence = cfg.evidence_dir / "quality"
        with B.browser_locks(cfg.home, account_id, wait_seconds=A.BRIEF_LOCK_WAIT_S):
            with B.open_profile(acct.profile_dir, proxy=getattr(acct, "proxy", None),
                                cfg=A._BriefLockCfg(cfg, A.BRIEF_LOCK_WAIT_S)) as (_ctx, page):
                A._verify_youtube_studio_channel(page, getattr(acct, "channel_id", None), evidence)
                texts: dict[str, str] = {}
                answers: list[Any] = []
                bodies: list[Any] = []
                page.on("response", lambda r: answers.append(r) if "/youtubei/v1/browse" in r.url else None)
                for key, slug, _label, markers in A.YT_ANALYTICS_TABS:
                    if key not in ("reach", "engagement"):
                        continue
                    page.goto(A._yt_analytics_url(video, slug), wait_until="domcontentloaded", timeout=45_000)
                    B.pause(2.0, 3.2)
                    B.ensure_clear(page, "youtube", evidence, f"quality-{video}-{key}")
                    A._click_since_published_if_needed(page)
                    texts[key] = A._wait_for_tab_text(page, markers, timeout_s=14.0)
                    if A.yt.PERMISSION_DENIED_RE.search(texts[key]):
                        raise A.AppealReadError("wrong_channel", "permission denied")
                    B.pause(1.0, 2.0)  # the charts answer after the text
                    while answers:
                        try:
                            bodies.append(answers.pop(0).json())
                        except Exception:  # noqa: BLE001  (not JSON, or gone: the page text still counts)
                            pass
        return {**parse_studio_texts(texts.get("reach", ""), texts.get("engagement", "")), **parse_studio_browse(bodies)}

    return read


def _is_deferral(error: Exception) -> bool:
    """A busy browser or a deferred read is not a failed try."""
    return type(error).__name__ in ("LockBusy", "ProfileBusy", "AppealReadDeferred")


def run(conn: sqlite3.Connection, cfg: Any, now: datetime, reader: Callable[[str, str], dict] | None = None) -> dict:
    """One stage pass: read what is due. Learning is worked out from the stored reads whenever a choice is made."""
    out: dict[str, Any] = {"due": 0, "read": 0, "failed": 0, "deferred": 0}
    if not enabled(cfg):
        return {**out, "disabled": True}
    try:
        backfill_layouts(conn, cfg)
    except Exception as e:  # noqa: BLE001  (PQ11)
        _log(cfg, "warn", "layout backfill failed", error=repr(e))
    try:
        from . import appealread

        now = _utc(now)
        ids = due_reads(conn, cfg, now)
        out["due"] = len(ids)
        limit = PASS_CAP if reader is None else len(ids)
        read = reader or _studio_reader(cfg)
        for pid in ids:
            if out["read"] + out["failed"] >= limit:
                break
            post = conn.execute("SELECT account_id, post_url, post_id FROM posts WHERE id=?", (pid,)).fetchone()
            if appealread.post_due_within(conn, cfg, post["account_id"], now)[0]:
                out["deferred"] += 1
                continue
            url = post["post_url"] or f"https://www.youtube.com/shorts/{post['post_id'] or ''}"
            try:
                reading = dict(read(post["account_id"], url))
            except Exception as e:  # noqa: BLE001
                if _is_deferral(e):
                    out["deferred"] += 1
                    continue
                reading = {"error": f"{type(e).__name__}: {e}"}
                _log(cfg, "warn", "quality read failed", post_id=pid, error=repr(e))
            record_read(conn, pid, reading, now)
            ok = conn.execute("SELECT error FROM post_quality WHERE post_id=? AND read_at=?", (pid, iso(now))).fetchone()
            out["failed" if ok["error"] else "read"] += 1
    except Exception as e:  # noqa: BLE001  (PQ11)
        _log(cfg, "error", "quality pass failed", error=repr(e))
        out["error"] = repr(e)
    return out


# ---- scoring ----------------------------------------------------------------------------------------------

def _latest_read(conn: sqlite3.Connection, post_id: int | None = None) -> dict[int, dict[str, Any]]:
    """post id -> the known numbers of its latest good read (PQ4)."""
    where, args = (" AND post_id=?", (post_id,)) if post_id is not None else ("", ())
    out: dict[int, dict[str, Any]] = {}
    for r in conn.execute(f"SELECT * FROM post_quality WHERE error IS NULL{where} ORDER BY read_at", args):
        out[r["post_id"]] = {key: r[key] for key in r.keys() if r[key] is not None}
    return out


def _views(conn: sqlite3.Connection) -> dict[int, int]:
    out: dict[int, int] = {}
    for r in conn.execute("SELECT post_id, views FROM metrics WHERE views IS NOT NULL ORDER BY ts, rowid"):
        out[r["post_id"]] = r["views"]
    return out


def _scores(conn: sqlite3.Connection, now: datetime) -> dict[int, dict[str, Any]]:
    """Every post of P with its account, platform, clip and quality q (PQ4; None when nothing is known)."""
    now = _utc(now)
    views, reads = _views(conn), _latest_read(conn)
    posts = {p["id"]: {"account_id": p["account_id"], "platform": p["platform"], "clip_id": p["clip_id"],
                       "posted": db._event_time(p["posted_at"]), "views": views.get(p["id"]), "q": None}
             for p in _published(conn)}
    recent: dict[str, list[tuple[int, int]]] = {}
    for pid, p in posts.items():
        if p["views"] is not None and p["posted"] is not None and timedelta(0) <= now - p["posted"] <= RANK_WINDOW:
            recent.setdefault(p["account_id"], []).append((pid, p["views"]))
    for pid, p in posts.items():
        if p["posted"] is None or now - p["posted"] < timedelta(hours=EARLY_H[0]):
            continue
        read = reads.get(pid, {})
        parts: list[tuple[float, float]] = []
        if diagnose(read, 0)["code"] == "not_enough_data":  # too few views to judge retention (PQ4)
            read = {}
        if read.get("stayed_pct") is not None:
            parts.append((0.5, min(1.0, read["stayed_pct"] / 70.0)))
        if read.get("avg_viewed_pct") is not None:
            parts.append((0.3, min(1.0, read["avg_viewed_pct"] / 100.0)))
        others = [v for other, v in recent.get(p["account_id"], []) if other != pid]
        if p["views"] is not None and len(others) >= RANK_MIN:
            below = sum(1.0 if v < p["views"] else 0.5 if v == p["views"] else 0.0 for v in others)
            parts.append((0.2, below / len(others)))
        if parts:
            p["q"] = sum(w * x for w, x in parts) / sum(w for w, _x in parts)
    return posts


def quality(conn: sqlite3.Connection, post_id: int, now: datetime) -> float | None:
    post = _scores(conn, now).get(post_id)
    return None if post is None else post["q"]


def diagnose(reading: dict, duration_s: float) -> dict:
    """What held this post back, first match wins (PQ3)."""
    def answer(code: str, text: str, second: float | None = None) -> dict:
        return {"code": code, "second": second, "text": text}

    shown = _number(reading.get("shown"))
    stayed = _number(reading.get("stayed_pct"), 0.0, 100.0)
    viewed = _number(reading.get("avg_viewed_pct"), 0.0, 1000.0)
    if shown is not None and shown < 100:
        return answer("not_enough_data", f"Not enough data: shown in the feed only {shown:g} times.")
    views = _number(reading.get("views"))
    if shown is None and views is not None and views < 100:
        return answer("not_enough_data", f"Not enough data: only {views:g} views.")
    if stayed is None and viewed is None:
        return answer("not_enough_data",
                      "Not enough data: 0 of the 2 retention numbers (stayed to watch, percentage viewed) were read.")
    if stayed is not None and stayed < 70:
        return answer("hook", f"Weak hook: only {stayed:g}% stayed to watch, below 70%.")
    steepest = _steepest_drop(_curve(reading.get("curve")))
    if steepest is not None:
        second, fall = steepest
        length = f" of this {duration_s:g} second clip" if duration_s else ""
        return answer("drop", f"Viewers left at second {second:g}{length}: retention fell {fall:.0f} points within "
                              "3 seconds.", second)
    if viewed is not None and viewed < 70:
        return answer("pacing", f"Slow pacing: viewers watched {viewed:g}% of the clip on average, below 70%.")
    if viewed is None:
        return answer("good", f"Held attention: {stayed:g}% stayed to watch.")
    return answer("good", f"Held attention: viewers watched {viewed:g}% of the clip on average.")


def _steepest_drop(points: list[tuple[float, float]]) -> tuple[int, float] | None:
    """(start second, fall) of the steepest fall from a whole second t >= 3 to t+3, the curve read as straight lines
    between its samples; the latest start on a tie. A fall counts only from 15 points and twice the clip's own average
    fall over 3 seconds, since every short clip falls steadily."""
    def at(second: float) -> float:
        for (s0, v0), (s1, v1) in zip(points, points[1:]):
            if s0 <= second <= s1:
                return v0 if s1 == s0 else v0 + (v1 - v0) * (second - s0) / (s1 - s0)
        return points[-1][1]

    best: tuple[int, float] | None = None
    if not points:
        return None
    span = points[-1][0] - points[0][0]
    needed = max(15.0, 2 * 3 * (points[0][1] - points[-1][1]) / span if span > 0 else 0.0)
    for start in range(max(3, math.ceil(points[0][0])), math.floor(points[-1][0]) - 2):
        fall = at(start) - at(start + 3)
        if fall >= needed - 1e-9 and (best is None or fall >= best[1] - 1e-9):
            best = (start, max(fall, best[1]) if best else fall)
    return best


# ---- traits -----------------------------------------------------------------------------------------------

def title_kind(title: Any) -> str | None:
    text = str(title or "").strip()
    if not text:
        return None
    if text.endswith("?"):
        return "question"
    if text.endswith("...") or _OPEN_LOOP.search(text):
        return "open_loop"
    return "statement"


def recorded_layout(entry: Mapping) -> str | None:
    """The layout the engine wrote for a clip (its clip entry or evidence file), as a trait value; None when the engine
    said nothing that settles it (PQ12). A finished edit keeps the framing of its source, which nothing records."""
    if not isinstance(entry, Mapping) or entry.get("finished_edit") is True:
        return None
    if entry.get("layout") not in ("full", "tall", "bands"):
        return None
    share = entry.get("whole_share")
    share = _number(share, 0.0, 1.0) if isinstance(share, (int, float)) else None  # a string is not a measurement
    # anything but a mostly whole-width picture is cropped to the subject, the band layouts too
    return "blurred_background" if share is not None and share > 0.5 else "full_frame"


def backfill_layouts(conn: sqlite3.Connection, cfg: Any) -> int:
    """Give clips made earlier the layout their evidence file still holds (PQ12): the one beside the video, else the
    copy kept for a post. Returns how many were filled."""
    rows = conn.execute(
        "SELECT c.id, c.path, p.id AS pid FROM clips c LEFT JOIN posts p ON p.clip_id=c.id "
        "WHERE CASE WHEN json_valid(c.json) THEN COALESCE(json_extract(c.json,'$.layout'),'')='' ELSE 0 END").fetchall()
    filled: set[str] = set()
    for row in rows:
        if row["id"] in filled:
            continue
        files = [Path(str(row["path"])).with_suffix(".evidence.json")] if row["path"] else []
        if row["pid"] is not None:
            files.append(cfg.evidence_dir / f"{row['pid']}.json")
        for file in files:
            try:
                layout = recorded_layout(json.loads(file.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
            if layout:
                conn.execute("UPDATE clips SET json=json_set(json,'$.layout',?) WHERE id=?", (layout, row["id"]))
                filled.add(row["id"])
                break
    conn.commit()
    return len(filled)


def traits(clip: Any) -> dict:
    """The traits the clip's own metadata records; an unknown one is None, never a default (PQ5)."""
    if isinstance(clip, Mapping):
        meta, evidence = clip, clip.get("evidence") or {}
    else:
        from . import loop

        meta = vars(clip) if hasattr(clip, "__dict__") else {
            k: getattr(clip, k, None) for k in ("hook_archetype", "caption_preset", "duration_s", "title",
                                                "layout", "path")}
        evidence = loop._stored_evidence(clip) if meta.get("path") else {}

    def pick(name: str, *keys: str) -> str | None:
        for source in (meta, evidence):
            for key in keys:
                value = source.get(key)
                if isinstance(value, str) and value.strip():
                    value = value.strip().lower()
                    return value if name not in _KNOWN or value in _KNOWN[name] else None
        return None

    layout = str(meta.get("layout") or "") or recorded_layout(evidence)
    duration = _number(meta.get("duration_s") or meta.get("duration"))
    return {"hook_archetype": pick("hook_archetype", "hook_archetype"),
            "caption_preset": pick("caption_preset", "caption_preset"),
            "length_bucket": learn.length_bucket_of(duration) if duration else None,
            "layout": layout if layout in LAYOUTS else None,
            "title_kind": title_kind(meta.get("title"))}


def _trait_rows(conn: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    """Every post of P that has a q, with the traits of its clip."""
    cache: dict[str, dict] = {}
    rows = []
    for post in _scores(conn, now).values():
        if post["q"] is None:
            continue
        cid = post["clip_id"]
        if cid not in cache:
            clip = db.get_clip(conn, cid) if cid else None
            cache[cid] = traits(clip) if clip else dict.fromkeys(TRAITS)
        rows.append({**post, "traits": cache[cid]})
    return rows


def _by_value(rows: Iterable[dict], trait: str) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for r in rows:
        if r["traits"][trait] is not None:
            out.setdefault(r["traits"][trait], []).append(r["q"])
    return out


def _proven(groups: Mapping[str, list[float]]) -> bool:
    return sum(1 for q in groups.values() if len(q) >= MIN_POSTS) >= 2


def shares(groups: Mapping[str, list[float]], values: Iterable[str]) -> dict[str, float] | None:
    """The share of each value (PQ6): None until two values are proven; then every value keeps at least the floor and
    the rest goes to the values with the higher mean quality."""
    if not _proven(groups):
        return None
    values = sorted(set(values) | set(groups))
    floor = min(FLOOR, 1.0 / (2 * len(values)))
    every = [q for qs in groups.values() for q in qs]
    mean = sum(every) / len(every)
    weight = {v: ((sum(groups.get(v, [])) + SHRINK * mean) / (len(groups.get(v, [])) + SHRINK)) ** 4 for v in values}
    total = sum(weight.values())
    if total <= 0:
        return {v: 1.0 / len(values) for v in values}
    return {v: floor + (1.0 - floor * len(values)) * weight[v] / total for v in values}


def _pool(mix: Mapping[str, float]) -> list[str] | None:
    """The shortest pool, from 12 slots up, in which every value still holds at least the floor and every value has its
    share to within one slot (largest remainder, in smooth round robin order). A value stands next to itself only when
    it needs more than half of the slots."""
    floor, names = min(FLOOR, 1.0 / (2 * len(mix))), sorted(mix)
    for size in range(12, 241):
        slots = {v: math.floor(mix[v] * size + 1e-9) for v in names}
        for v in sorted(names, key=lambda v: (slots[v] - mix[v] * size, v))[: size - sum(slots.values())]:
            slots[v] += 1
        if min(slots.values()) >= floor * size - 1e-9:
            current, pool = dict.fromkeys(names, 0), []
            for _ in range(size):
                for v in names:
                    current[v] += slots[v]
                pool.append(max(names, key=lambda v: (current[v], v)))
                current[pool[-1]] -= size
            if learn._has_cyclic_repeat(pool) and 2 * max(slots.values()) <= size:
                pool = learn._interleave(slots, size)
            return pool
    return None


def option_mix(conn: sqlite3.Connection, cfg: Any, platform: str, now: datetime) -> tuple[dict, bool]:
    """(clip options the quality data of this platform has earned, whether quality has taken over its traits: a post
    was read or a trait is proven). Then quality, not dollars or views, teaches the traits (PQ5, PQ6)."""
    if not enabled(cfg):
        return {}, False
    platform = str(platform or "youtube").lower()
    read = conn.execute("SELECT 1 FROM post_quality q JOIN posts p ON p.id=q.post_id WHERE q.error IS NULL "
                        "AND p.platform=? LIMIT 1", (platform,)).fetchone() is not None
    rows = [r for r in _trait_rows(conn, now) if r["platform"] == platform]
    out: dict[str, Any] = {}
    lengths = shares(_by_value(rows, "length_bucket"), learn.LENGTH_BUCKETS)
    if lengths:
        out["bucket_weights"] = {k: v * learn.BUCKET_TOTAL for k, v in lengths.items()}
    for trait, key, values in (("hook_archetype", "hook_archetypes", learn.HOOK_ARCHETYPES),
                               ("caption_preset", "caption_presets", learn.CAPTION_PRESETS)):
        mix = shares(_by_value(rows, trait), values)
        pool = _pool(mix) if mix else None
        if pool:
            out[key] = pool
    wish, proven = _layout_wish(conn, _by_value(rows, "layout"))
    live = read or bool(out) or (wish is not None and proven)  # a trial wish alone takes nothing over
    if wish:
        out["layout_wish"] = wish
    return out, live


def _layout_wish(conn: sqlite3.Connection, groups: Mapping[str, list[float]]) -> tuple[str | None, bool]:
    """(the engine wish of the next clip job, whether its share is learned) (PQ13). Until both layouts are proven, one
    job in five tries the whole width over blur while that layout has too few posts, or it could never be learned."""
    mix = shares({v: q for v, q in groups.items() if v != "split_screen"}, ("blurred_background", "full_frame"))
    if mix:
        share = mix["blurred_background"]
    elif len(groups.get("blurred_background", [])) < MIN_POSTS:
        share = TRIAL_SHARE
    else:
        return None, False
    jobs = conn.execute("SELECT COUNT(DISTINCT NULLIF(job_id,'')) FROM clips").fetchone()[0]
    return ("blurred_background" if (jobs * GOLDEN) % 1.0 < share else None), bool(mix)


def choose(conn: sqlite3.Connection, cfg: Any, account_id: str, clips: list, now: datetime) -> list:
    """The same clips, best predicted quality first; ties and values never tried keep the given order (PQ7)."""
    given = list(clips)
    try:
        if not enabled(cfg) or len(given) < 2:
            return given
        account = cfg.account(account_id)
        rows = _trait_rows(conn, now)
        platform = account.platform if account else next(
            (r["platform"] for r in rows if r["account_id"] == account_id), "youtube")
        rows = [r for r in rows if r["platform"] == platform]
        own = [r["q"] for r in rows if r["account_id"] == account_id]
        mean = sum(own) / len(own) if own else 0.5
        learned = {}
        for trait in TRAITS:
            groups = _by_value(rows, trait)
            if groups:  # few posts are held back by the shrinking, not by PQ6, which is about changing the mix
                learned[trait] = {v: (sum(q) + SHRINK * mean) / (len(q) + SHRINK) for v, q in groups.items()}
        if not learned:
            return given

        def predicted(clip: Any) -> float:
            known = traits(clip)
            found = [learned.get(t, {}).get(value, mean) for t, value in known.items() if value is not None]
            return sum(found) / len(found) if found else mean

        scored = [(predicted(c), i) for i, c in enumerate(given)]
        return [given[i] for _p, i in sorted(scored, key=lambda s: (-round(s[0], 9), s[1]))]
    except Exception as e:  # noqa: BLE001  (PQ11)
        _log(cfg, "warn", "quality choice failed", error=repr(e))
        return given


# ---- references -------------------------------------------------------------------------------------------

def _metrics_of(reference: Any) -> Mapping[str, Any]:
    if isinstance(reference, Mapping):
        nested = reference.get("metrics")
        if nested is None and reference.get("metrics_json"):
            nested = json.loads(reference["metrics_json"])
        return nested if isinstance(nested, Mapping) else reference
    return getattr(reference, "metrics", None) or {}


def is_outlier(reference: Any) -> bool:
    try:
        m = _metrics_of(reference)
        followers, views = _number(m.get("followers")), _number(m.get("views"))
    except (ValueError, AttributeError):
        return False
    return followers is not None and views is not None and followers <= OUTLIER_MAX_FOLLOWERS \
        and views >= OUTLIER_MIN_VIEWS


def outliers(references: Iterable[Any]) -> list:
    """Only the references that are outliers (PQ8), most views first."""
    return sorted((r for r in references if is_outlier(r)), key=lambda r: -float(_metrics_of(r)["views"]))


# ---- status -----------------------------------------------------------------------------------------------

def summary(conn: sqlite3.Connection, cfg: Any, now: datetime) -> dict:
    """What status.json shows under `quality` (PQ10)."""
    if not enabled(cfg):
        return {"accounts": {}}
    now = _utc(now)
    reads = _latest_read(conn)
    rows = _trait_rows(conn, now)
    posts = {p["id"]: p for p in _published(conn)}
    listed = {a.id for a in cfg.accounts or [] if a.active and a.platform == "youtube"}
    accounts: dict[str, Any] = {}
    for account_id in sorted(listed | {posts[pid]["account_id"] for pid in reads if pid in posts}):
        mine = sorted((pid for pid in reads if pid in posts and posts[pid]["account_id"] == account_id),
                      key=lambda pid: (str(posts[pid]["posted_at"]), pid), reverse=True)
        codes: dict[str, int] = {}
        recent = []
        for pid in mine:
            clip = db.get_clip(conn, posts[pid]["clip_id"]) if posts[pid]["clip_id"] else None
            read = dict(reads[pid], curve=json.loads(reads[pid].get("curve_json") or "null"))
            found = diagnose(read, clip.duration_s if clip else 0.0)
            codes[found["code"]] = codes.get(found["code"], 0) + 1
            recent.append({"post_id": pid, **found})
        proven = []
        for trait in TRAITS:
            for value, qs in _by_value([r for r in rows if r["account_id"] == account_id], trait).items():
                if len(qs) >= MIN_POSTS:
                    proven.append({"trait": trait, "value": value, "posts": len(qs), "quality": sum(qs) / len(qs)})
        accounts[account_id] = {
            "posts_read": len(mine),
            "median_stayed_pct": _median(reads[pid].get("stayed_pct") for pid in mine),
            "median_avg_viewed_pct": _median(reads[pid].get("avg_viewed_pct") for pid in mine),
            "diagnoses": codes,
            "best": max(proven, key=lambda v: v["quality"]) if proven else None,
            "weakest": min(proven, key=lambda v: v["quality"]) if proven else None,
            "recent": recent[:10],
            "note": "" if proven else f"not enough data: {len(mine)} posts read, no trait value has {MIN_POSTS} yet"}
    return {"accounts": accounts}


def _median(values: Iterable[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    return statistics.median(known) if known else None
