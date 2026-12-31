"""track stage (SPEC section 6): public view counts, earnings.csv, weekly re-fit, kill rules.

Logged-out public counts only. Anything that needs a login is a TODO stub that logs
`needs_login` and leaves the metric unset (never guesses a number).
"""

from __future__ import annotations

import csv
import json
import random
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx

from . import approval_policy, db, payout
from .config import Config, iso, log_event
from .types import Campaign, ClipRecord

STAGE = "track"
CSV_COLUMNS = [
    "date", "marketplace", "campaign", "account", "post_url", "views",
    "cr_status", "cr_views", "views_to_min", "accrued_gross_usd", "accrued_net_usd",
    "paid_usd", "est_usd", "rejection_note",
]
FEE = 0.10  # Content Rewards creator fee on current CPM campaigns
V_PRIOR = 1500.0  # SPEC section 1 prior for expected views per clip
REFIT_EVERY_DAYS = 7
REFRESH_COOLDOWN_S = 300  # VW5: never read the same post more than once in 5 minutes
PAUSE_MIN_S = 1.0
PAUSE_MAX_S = 3.0
VIEWS_REFRESH_POST_PREFIX = "views_refresh:post:"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"

Fetcher = Callable[[str, str], "dict[str, Any] | None"]


# ---- parsers (pure) ---------------------------------------------------------------

def parse_youtube_views(html: str) -> int | None:
    m = re.search(r'"videoDetails":\{[^}]*?"viewCount":"(\d+)"', html) or \
        re.search(r'itemprop="interactionCount"\s+content="(\d+)"', html) or \
        re.search(r'"viewCount":"(\d+)"', html)
    return int(m.group(1)) if m else None


def parse_youtube_likes(html: str) -> int | None:
    if not html:
        return None
    m = (
        re.search(r'"likeCount":"?(\d+)"?', html)
        or re.search(r'"label":"([\d,]+)\s+likes"', html, re.I)
        or re.search(r'"factoidRenderer":\{"value":\{"simpleText":"([\d.,]+[KkMmBb]?)"\},"label":\{"simpleText":"Likes"\}', html)
    )
    if not m:
        return None
    return _human_int(m.group(1))


def parse_instagram(html: str) -> dict[str, int | None]:
    """Instagram logged out: view counts are usually absent. Try embedded JSON, then og:description."""
    out: dict[str, int | None] = {"views": None, "likes": None, "comments": None}
    for key in ("video_play_count", "play_count", "video_view_count", "ig_play_count"):
        m = re.search(rf'\\?"{key}\\?"\s*:\s*(\d+)', html)
        if m:
            out["views"] = int(m.group(1))
            break
    m = re.search(r'property="og:description"\s+content="([\d.,KkMm]+)\s+likes?,\s*([\d.,KkMm]+)\s+comments?', html)
    if m:
        out["likes"] = _human_int(m.group(1))
        out["comments"] = _human_int(m.group(2))
    else:
        m = re.search(r'([\d.,KkMm]+)\s*likes?</a>', html, re.I)
        if m:
            out["likes"] = _human_int(m.group(1))
    return out


def _int_val(v: Any) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    return _human_int(str(v))


def tiktok_video_id(url: str) -> str | None:
    """Extract the numeric TikTok video id from a /video/<id> URL, or None."""
    m = re.search(r"/video/(\d+)(?:[/?#]|$)", url or "")
    return m.group(1) if m else None


def parse_tiktok(html: str, video_id: str | None = None) -> dict[str, int | None]:
    """TK9: Read views, likes and comments ONLY from the hydration item whose id equals `video_id`.

    No matching item -> all None. Drops page-wide stat regexes and never takes the first item of
    ItemModule (which can belong to a recommended video). Visible-counter fallbacks stay only for
    likes and comments of a matched main video, never for views.
    """
    out: dict[str, int | None] = {"views": None, "likes": None, "comments": None}
    want_id = str(video_id or "").strip()
    if not html or not want_id:
        return out

    def _fill_from_stats(stats: Any) -> None:
        if not isinstance(stats, dict):
            return
        for field, keys in (
            ("views", ("playCount", "viewCount")),
            ("likes", ("diggCount", "likeCount")),
            ("comments", ("commentCount",)),
        ):
            if out[field] is not None:
                continue
            for k in keys:
                val = _int_val(stats.get(k))
                if val is not None:
                    out[field] = val
                    break

    matched = False
    for script_id in ("__UNIVERSAL_DATA_FOR_REHYDRATION__", "SIGI_STATE"):
        m = re.search(rf'<script[^>]*id="{script_id}"[^>]*>(.*?)</script>', html, re.S | re.I)
        if not m:
            continue
        try:
            data = json.loads(m.group(1))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        if script_id == "__UNIVERSAL_DATA_FOR_REHYDRATION__":
            scope = data.get("__DEFAULT_SCOPE__")
            detail = scope.get("webapp.video-detail") if isinstance(scope, dict) else None
            if isinstance(detail, dict):
                sc = detail.get("statusCode", detail.get("status_code"))
                if sc in (None, 0, "0"):
                    info = detail.get("itemInfo")
                    struct = info.get("itemStruct") if isinstance(info, dict) else None
                    if isinstance(struct, dict) and str(struct.get("id") or "").strip() == want_id:
                        matched = True
                        _fill_from_stats(struct.get("stats"))
                        _fill_from_stats(struct.get("statsV2"))

        if script_id == "SIGI_STATE":
            item_mod = data.get("ItemModule")
            if isinstance(item_mod, dict):
                item = item_mod.get(want_id)
                if isinstance(item, dict) and str(item.get("id") or want_id).strip() == want_id:
                    matched = True
                    _fill_from_stats(item.get("stats"))
                    _fill_from_stats(item.get("statsV2"))

    if not matched:
        return {"views": None, "likes": None, "comments": None}

    # Visible-counter fallbacks for the matched main video only: likes and comments only, never views.
    if out["likes"] is None or out["comments"] is None:
        m = re.search(
            r'(?:property="og:description"|name="description")\s+content="[^"]*?([\d.,KkMmBb]+)\s+likes?,\s*([\d.,KkMmBb]+)\s+comments?',
            html,
            re.I,
        )
        if m:
            if out["likes"] is None:
                out["likes"] = _human_int(m.group(1))
            if out["comments"] is None:
                out["comments"] = _human_int(m.group(2))

    for field, attr in (("likes", "like-count"), ("comments", "comment-count")):
        if out[field] is None:
            m = re.search(rf'data-e2e="{attr}"[^>]*>\s*([\d.,KkMmBb]+)\s*<', html, re.I)
            if m:
                out[field] = _human_int(m.group(1))

    return out


def _human_int(s: str) -> int | None:
    s = s.replace(",", "").strip()
    try:
        if s[-1] in "Kk":
            return int(float(s[:-1]) * 1_000)
        if s[-1] in "Mm":
            return int(float(s[:-1]) * 1_000_000)
        if s[-1] in "Bb":
            return int(float(s[:-1]) * 1_000_000_000)
        return int(float(s))
    except (ValueError, IndexError):
        return None


# ---- public fetch -----------------------------------------------------------------

_PLATFORM_LABELS = {"youtube": "YouTube", "instagram": "Instagram", "tiktok": "TikTok"}
_TIKTOK_OFFLINE_CODES = {10204, 10216, 10217, 10221, 10222}


def _tiktok_status_code(html: str) -> int | None:
    """The `statusCode` of `webapp.video-detail` in the page data of a TikTok video page, None when there is none."""
    m = re.search(r'<script[^>]*id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', html, re.S | re.I)
    if not m:
        return None
    try:
        detail = json.loads(m.group(1))["__DEFAULT_SCOPE__"]["webapp.video-detail"]
        return int(detail.get("statusCode", detail.get("status_code")))
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def _platform_label(platform: str) -> str:
    return _PLATFORM_LABELS.get((platform or "").strip().lower(), "The platform")


def _youtube_playability(html: str) -> dict[str, Any]:
    """The page's own `playabilityStatus` object, or {} when it has none that can be read."""
    m = re.search(r'"playabilityStatus"\s*:\s*(?=\{)', html or "")
    if not m:
        return {}
    try:
        value, _end = json.JSONDecoder().raw_decode(html, m.end())
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _youtube_words(playability: dict[str, Any]) -> str:
    """Why the video is gone, in YouTube's words: the reason and the subreason."""
    def text(node: Any) -> str:
        if isinstance(node, str):
            return node.strip()
        if isinstance(node, dict):
            if node.get("simpleText"):
                return str(node["simpleText"]).strip()
            return "".join(str(r.get("text") or "") for r in node.get("runs") or [] if isinstance(r, dict)).strip()
        return ""

    screen = playability.get("errorScreen")
    renderer = screen.get("playerErrorMessageRenderer") if isinstance(screen, dict) else None
    parts = [text(playability.get("reason")), text(renderer.get("subreason")) if isinstance(renderer, dict) else ""]
    return ". ".join(p.rstrip(".") for p in parts if p)[:200]


def detect_offline_or_block(
    platform: str,
    status_code: int | None,
    html: str,
    final_url: str = "",
) -> tuple[str | None, str | None]:
    """Classify a public page response as ('blocked', reason), ('offline', reason), or (None, None)."""
    plat = (platform or "").strip().lower()
    label = _platform_label(plat)
    playability = _youtube_playability(html) if plat == "youtube" else {}
    low = (html or "").lower()
    url_low = (final_url or "").lower()

    # Block signs come first so a refresh stops immediately (VW6).
    if status_code == 429:
        return "blocked", f"{label} asked to slow down"
    if "google.com/sorry" in url_low or "detected unusual traffic" in low:
        return "blocked", f"{label} asked to slow down"
    if "please wait a few minutes before you try again" in low or "/challenge/" in url_low or "checkpoint_required" in low:
        return "blocked", f"{label} asked to slow down"
    if re.search(r"/(?:captcha|sorry|challenge|checkpoint)(?:[/?#]|$)", url_low):
        return "blocked", f"{label} asked to slow down"
    if "captcha-verify" in low or "tt_verify" in low or "verify_check" in low or "too many requests" in low:
        return "blocked", f"{label} asked to slow down"
    if status_code in (403, 503) and any(k in low for k in ("captcha", "rate limit", "too many", "unusual traffic", "challenge")):
        return "blocked", f"{label} blocked public reading"

    # Offline / removed post detection (VW7).
    if status_code in (404, 410):
        return "offline", "Post was taken offline"
    if plat == "youtube":
        if playability.get("status") == "OK":
            return None, None  # the player plays it: words elsewhere on the page are not about this video
        if (
            '"playabilitystatus":{"status":"error"' in low
            or "this video isn't available anymore" in low
            or "this video has been removed" in low
            or "this video is private" in low
            or '"reason":"video unavailable"' in low
        ):
            return "offline", _youtube_words(playability) or "Post was taken offline"
    elif plat == "instagram":
        if "sorry, this page isn't available" in low or "sorry, this page isn&#39;t available" in low:
            return "offline", "Post was taken offline"
    elif plat == "tiktok":
        # TKO1: every TikTok page carries "Video currently unavailable" and "Couldn't find this account" in its
        # translation data, so the page's own status code decides and the words count only without one.
        code = _tiktok_status_code(html or "")
        if code is not None:
            return ("offline", "Post was taken offline") if code in _TIKTOK_OFFLINE_CODES else (None, None)
        if "video currently unavailable" in low or "couldn't find this account" in low:
            return "offline", "Post was taken offline"
    return None, None


def fetch_public_metrics_detailed(platform: str, url: str) -> dict[str, Any]:
    """Logged-out read-only public metric fetch returning {status, views, likes, comments, source, reason}.
    status is one of: 'ok', 'offline', 'blocked', 'unavailable'. Never signs in and never writes on platforms."""
    plat = (platform or "").strip().lower()
    html = ""
    status_code: int | None = None
    final_url = ""
    net_error = False
    try:
        with httpx.Client(follow_redirects=True, timeout=20, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}) as cl:
            r = cl.get(url)
            status_code = r.status_code
            final_url = str(r.url)
            body = r.text or ""
            kind, reason = detect_offline_or_block(plat, status_code, body, final_url)
            if kind is not None:
                return {"status": kind, "views": None, "likes": None, "comments": None, "source": "public_html", "reason": reason}
            html = body if status_code == 200 else ""
            if plat == "instagram":
                direct = parse_instagram(html) if html else {"views": None}
                if direct["views"] is None:
                    embed_url = url.split("?", 1)[0].rstrip("/") + "/embed/captioned/"
                    er = cl.get(embed_url, headers={"Accept": "text/html,application/xhtml+xml", "Sec-Fetch-Dest": "iframe", "Sec-Fetch-Mode": "navigate"})
                    ekind, ereason = detect_offline_or_block(plat, er.status_code, er.text or "", str(er.url))
                    if ekind == "blocked":
                        return {"status": "blocked", "views": None, "likes": None, "comments": None, "source": "public_embed", "reason": ereason}
                    if ekind == "offline" and status_code in (404, 410):
                        return {"status": "offline", "views": None, "likes": None, "comments": None, "source": "public_embed", "reason": ereason}
                    if er.status_code == 200:
                        embed = parse_instagram(er.text)
                        if embed["views"] is not None:
                            return {"status": "ok", **embed, "source": "public_embed", "reason": None}
    except httpx.HTTPError:
        net_error = True
        html = ""

    if plat == "youtube" and html:
        v = parse_youtube_views(html)
        if v is not None:
            return {"status": "ok", "views": v, "likes": parse_youtube_likes(html), "comments": None, "source": "public_html", "reason": None}
    elif plat == "instagram" and html:
        d = parse_instagram(html)
        if d["views"] is not None:
            return {"status": "ok", **d, "source": "public_html", "reason": None}
    elif plat == "tiktok" and html:
        vid = tiktok_video_id(url)
        d = parse_tiktok(html, video_id=vid)
        if d["views"] is not None:
            return {"status": "ok", **d, "source": "public_html", "reason": None}

    if not net_error:
        # Fallback: logged-out yt-dlp metadata (works for YouTube; Instagram usually needs login).
        try:
            from yt_dlp import YoutubeDL

            with YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}) as ydl:
                info = ydl.extract_info(url, download=False)
            if info and info.get("view_count") is not None:
                return {
                    "status": "ok",
                    "views": int(info["view_count"]),
                    "likes": info.get("like_count"),
                    "comments": info.get("comment_count"),
                    "source": "yt_dlp",
                    "reason": None,
                }
        except Exception as e:
            msg = str(e).lower()
            if any(k in msg for k in ("429", "too many requests", "not a bot", "rate limit", "captcha")):
                return {"status": "blocked", "views": None, "likes": None, "comments": None, "source": "yt_dlp", "reason": f"{_platform_label(plat)} asked to slow down"}
            if any(k in msg for k in ("video unavailable", "private video", "has been removed", "http error 404", "does not exist")):
                return {"status": "offline", "views": None, "likes": None, "comments": None, "source": "yt_dlp", "reason": "Post was taken offline"}

    if net_error:
        return {"status": "unavailable", "views": None, "likes": None, "comments": None, "source": "public_html", "reason": f"Could not reach {_platform_label(plat)}"}
    if plat == "instagram":
        return {"status": "unavailable", "views": None, "likes": None, "comments": None, "source": "public_html", "reason": "Instagram public page did not show views"}
    return {"status": "unavailable", "views": None, "likes": None, "comments": None, "source": "public_html", "reason": "Could not read public view count"}


def fetch_public_metrics(platform: str, url: str) -> dict[str, Any] | None:
    """Return {views, likes, comments, source} from a logged-out view, or None."""
    res = fetch_public_metrics_detailed(platform, url)
    if res.get("status") != "ok" or res.get("views") is None:
        return None
    return {
        "views": int(res["views"]),
        "likes": res.get("likes"),
        "comments": res.get("comments"),
        "source": res.get("source") or "public_html",
    }


def _parse_iso(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        return _aware(dt)
    except ValueError:
        return None


def post_refresh_meta(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    """Read per-post refresh status records (offline, error, read_at, gone_since, gone_reason) stored in kv."""
    out: dict[int, dict[str, Any]] = {}
    try:
        rows = conn.execute(
            "SELECT key, value FROM kv WHERE key LIKE ?",
            (f"{VIEWS_REFRESH_POST_PREFIX}%",),
        ).fetchall()
    except sqlite3.Error:
        return out
    for r in rows:
        k = str(r["key"] or "")
        if not k.startswith(VIEWS_REFRESH_POST_PREFIX):
            continue
        try:
            pid = int(k[len(VIEWS_REFRESH_POST_PREFIX):])
            val = json.loads(r["value"] or "{}")
        except (ValueError, TypeError):
            continue
        if isinstance(val, dict):
            out[pid] = val
    return out


def save_post_refresh_meta(
    conn: sqlite3.Connection,
    post_id: int,
    *,
    offline: bool,
    error: str | None,
    read_at: str,
    gone_reason: str | None = None,
) -> None:
    """`gone_reason` is given only by a reading that says the post is gone. The first such time is kept for as long
    as the post stays offline, whatever later readings say (CR10)."""
    key = f"{VIEWS_REFRESH_POST_PREFIX}{int(post_id)}"
    record: dict[str, Any] = {"offline": bool(offline), "error": error, "read_at": read_at}
    if offline:
        try:
            old = json.loads(db.kv_get(conn, key) or "{}")
        except ValueError:
            old = {}
        since = old.get("gone_since") or (read_at if gone_reason else None)
        if since:
            record["gone_since"] = since
            record["gone_reason"] = gone_reason or old.get("gone_reason")
    db.kv_set(conn, key, json.dumps(record, ensure_ascii=False))


def refresh_views(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    account: str | None = None,
    now: Callable[[], datetime] | None = None,
    fetcher: Callable[[str, str], dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cooldown_s: float = REFRESH_COOLDOWN_S,
) -> dict[str, Any]:
    """Read-only public view count refresh across online posts (VW5, VW6, VW7).
    Reuses track's public fetcher and 1-3s pauses, skips any post read within `cooldown_s` (default 300s),
    and stops immediately at the first sign of a block. No sign-in, no post, nothing written on platforms."""
    clock = now or (lambda: datetime.now(timezone.utc))
    fetch = fetcher or fetch_public_metrics_detailed
    sleeper = sleep_fn or time.sleep

    if account:
        rows = conn.execute(
            "SELECT id, account_id, platform, post_url, status FROM posts "
            "WHERE post_url IS NOT NULL AND TRIM(post_url) != '' AND account_id = ? "
            "ORDER BY COALESCE(posted_at, '') DESC, id DESC",
            (account,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, account_id, platform, post_url, status FROM posts "
            "WHERE post_url IS NOT NULL AND TRIM(post_url) != '' "
            "ORDER BY COALESCE(posted_at, '') DESC, id DESC"
        ).fetchall()

    latest_metric: dict[int, tuple[int | None, int | None, str | None]] = {}
    for m in conn.execute("SELECT post_id, ts, views, likes FROM metrics ORDER BY ts ASC"):
        pid = int(m["post_id"])
        latest_metric[pid] = (m["views"], m["likes"], m["ts"])
    meta_map = post_refresh_meta(conn)

    state: dict[str, Any] = {
        "running": True,
        "account": account or None,
        "started_at": iso(clock()),
        "updated_at": iso(clock()),
        "finished_at": None,
        "total": len(rows),
        "checked": 0,
        "updated": 0,
        "skipped_fresh": 0,
        "failed": 0,
        "offline": 0,
        "stopped_reason": None,
        "message": None,
        "results": {},
    }
    if on_progress:
        on_progress(dict(state, results=dict(state["results"])))

    fetched_any = False
    for r in rows:
        pid = int(r["id"])
        plat = str(r["platform"] or "").strip().lower()
        url = str(r["post_url"] or "").strip()
        cur_now = _aware(clock())
        cur_iso = iso(cur_now)

        prev_v, prev_likes, prev_ts = latest_metric.get(pid, (None, None, None))
        old_meta = meta_map.get(pid) or {}
        old_offline = bool(old_meta.get("offline")) or str(r["status"] or "").lower() in ("removed", "deleted", "offline")
        old_err = old_meta.get("error")
        last_candidates = [_parse_iso(prev_ts), _parse_iso(old_meta.get("read_at"))]
        valid_last = [t for t in last_candidates if t is not None]
        last_dt = max(valid_last) if valid_last else None

        if last_dt is not None and (cur_now - last_dt).total_seconds() < float(cooldown_s):
            state["skipped_fresh"] += 1
            state["checked"] += 1
            state["updated_at"] = cur_iso
            state["results"][str(pid)] = {
                "status": "fresh",
                "views": prev_v,
                "likes": prev_likes,
                "read_at": iso(last_dt),
                "offline": old_offline,
                "error": old_err,
            }
            if on_progress:
                on_progress(dict(state, results=dict(state["results"])))
            continue

        if fetched_any:
            sleeper(random.uniform(PAUSE_MIN_S, PAUSE_MAX_S))
        fetched_any = True

        res = fetch(plat, url) or {"status": "unavailable", "views": None, "likes": None, "comments": None, "reason": "Could not read view count"}
        kind = str(res.get("status") or ("ok" if res.get("views") is not None else "unavailable"))
        read_now = iso(_aware(clock()))

        if kind == "ok" and res.get("views") is not None:
            new_views = int(res["views"])
            new_likes = int(res["likes"]) if res.get("likes") is not None else None
            new_comments = int(res["comments"]) if res.get("comments") is not None else None
            conn.execute(
                "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES(?,?,?,?,?,?)",
                (pid, read_now, new_views, new_likes, new_comments, str(res.get("source") or "public_refresh")),
            )
            _confirm_public(conn, pid, r["status"])
            save_post_refresh_meta(conn, pid, offline=False, error=None, read_at=read_now)
            conn.commit()
            delta = (new_views - prev_v) if prev_v is not None else None
            state["updated"] += 1
            state["checked"] += 1
            state["updated_at"] = read_now
            state["results"][str(pid)] = {
                "status": "ok",
                "views": new_views,
                "prev_views": prev_v,
                "views_delta": delta,
                "likes": new_likes,
                "comments": new_comments,
                "read_at": read_now,
                "offline": False,
                "error": None,
            }
        elif kind == "offline":
            reason = str(res.get("reason") or "Post was taken offline")
            save_post_refresh_meta(conn, pid, offline=True, error=reason, read_at=read_now, gone_reason=reason)
            conn.commit()
            state["offline"] += 1
            state["checked"] += 1
            state["updated_at"] = read_now
            state["results"][str(pid)] = {
                "status": "offline",
                "views": prev_v,
                "likes": prev_likes,
                "read_at": read_now,
                "offline": True,
                "error": reason,
            }
        elif kind == "blocked":
            reason = str(res.get("reason") or f"{_platform_label(plat)} asked to slow down")
            save_post_refresh_meta(conn, pid, offline=old_offline, error=reason, read_at=read_now)
            conn.commit()
            state["failed"] += 1
            state["checked"] += 1
            state["updated_at"] = read_now
            state["stopped_reason"] = "blocked"
            state["message"] = f"Stopped early: {reason}. Try again later."
            state["results"][str(pid)] = {
                "status": "blocked",
                "views": prev_v,
                "likes": prev_likes,
                "read_at": read_now,
                "offline": old_offline,
                "error": reason,
            }
            if on_progress:
                on_progress(dict(state, results=dict(state["results"])))
            log_event(cfg, STAGE, "warn", "views refresh stopped on block", post_id=pid, platform=plat, reason=reason)
            break
        else:
            reason = str(res.get("reason") or "Could not read view count")
            save_post_refresh_meta(conn, pid, offline=old_offline, error=reason, read_at=read_now)
            conn.commit()
            state["failed"] += 1
            state["checked"] += 1
            state["updated_at"] = read_now
            state["results"][str(pid)] = {
                "status": "failed",
                "views": prev_v,
                "likes": prev_likes,
                "read_at": read_now,
                "offline": old_offline,
                "error": reason,
            }

        if on_progress:
            on_progress(dict(state, results=dict(state["results"])))

    done_iso = iso(_aware(clock()))
    state["running"] = False
    state["updated_at"] = done_iso
    state["finished_at"] = done_iso
    if on_progress:
        on_progress(dict(state, results=dict(state["results"])))
    log_event(
        cfg,
        STAGE,
        "info",
        "views refresh done",
        total=state["total"],
        checked=state["checked"],
        updated=state["updated"],
        skipped_fresh=state["skipped_fresh"],
        failed=state["failed"],
        offline=state["offline"],
        stopped_reason=state["stopped_reason"],
    )
    return state


# ---- run ------------------------------------------------------------------------

def _confirm_public(conn: sqlite3.Connection, post_id: int, status: str) -> None:
    if status == "unknown":
        conn.execute("UPDATE posts SET status='published', verified_public=1 WHERE id=?", (post_id,))
    elif status == "published":
        conn.execute(
            "UPDATE posts SET verified_public=1 WHERE id=? AND status='published' AND verified_public=0 "
            "AND EXISTS (SELECT 1 FROM clips cl JOIN campaigns c ON c.id=cl.campaign_id "
            "WHERE cl.id=posts.clip_id AND c.source IN ('promotefun','tryshoot','clipping'))", (post_id,),
        )


def run(conn: sqlite3.Connection, cfg: Config, fetcher: Fetcher | None = None, sleep: bool = True) -> dict[str, Any]:
    """One track pass. `fetcher(platform, url)` is injectable for tests."""
    fetch = fetcher or fetch_public_metrics_detailed
    stats = {"posts_checked": 0, "metrics": 0, "no_metric": 0, "unknown_resolved": 0}

    rows = conn.execute(
        "SELECT id, platform, post_url, status FROM posts WHERE post_url IS NOT NULL AND post_url != '' "
        "AND status IN ('published','unknown')").fetchall()
    for r in rows:
        stats["posts_checked"] += 1
        m = fetch(r["platform"], r["post_url"])
        said = str(m.get("status") or "ok") if m is not None else ""
        if said == "offline":
            reason = str(m.get("reason") or "Post was taken offline")
            save_post_refresh_meta(conn, r["id"], offline=True, error=reason, read_at=iso(), gone_reason=reason)
            log_event(cfg, STAGE, "warn", "post is gone", post_id=r["id"], platform=r["platform"], reason=reason)
        if said != "ok":
            m = None  # blocked, unavailable and gone give no count; blocked and unavailable change no mark
        elif m.get("views") is not None and (post_refresh_meta(conn).get(r["id"]) or {}).get("offline"):
            save_post_refresh_meta(conn, r["id"], offline=False, error=None, read_at=iso())
        if r["status"] == "unknown":
            # A post whose outcome was unknown is resolved by reading the public page, never by re-uploading.
            if m is not None:
                _confirm_public(conn, r["id"], r["status"])
                stats["unknown_resolved"] += 1
                log_event(cfg, STAGE, "info", "unknown post confirmed public", post_id=r["id"])
        if m is None or m.get("views") is None:
            stats["no_metric"] += 1
            log_event(cfg, STAGE, "info", "needs_login_or_unavailable", post_id=r["id"], platform=r["platform"])
        else:
            if r["status"] == "published":
                _confirm_public(conn, r["id"], r["status"])
            conn.execute("INSERT INTO metrics(post_id,ts,views,likes,comments,source) VALUES(?,?,?,?,?,?)",
                         (r["id"], iso(), int(m["views"]), m.get("likes"), m.get("comments"), m.get("source", "public")))
            stats["metrics"] += 1
        conn.commit()
        if sleep and fetcher is None:
            time.sleep(random.uniform(1.0, 3.0))

    _refresh_marketplace(conn, cfg)
    stats["rows_csv"] = write_earnings_csv(conn, cfg)
    stats["killed"] = apply_kill_rules(conn, cfg)
    last = db.kv_time(conn, "last:refit")
    if last is None or datetime.now(timezone.utc) - _aware(last) >= timedelta(days=REFIT_EVERY_DAYS):
        stats["refit"] = refit(conn, cfg)
        db.kv_set(conn, "last:refit", iso())
    log_event(cfg, STAGE, "info", "track pass done", **{k: v for k, v in stats.items() if not isinstance(v, dict)})
    return stats


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _refresh_marketplace(conn: sqlite3.Connection, cfg: Config) -> None:
    """Submission status, payout status and marketplace balance across enabled sources.

    Each source runs in its own try/except so failure of one source never blocks the others.
    Vyro sync is intentionally left off here because Vyro's terms ban automated logged-in reading.
    """
    if getattr(cfg, "paused", False):
        log_event(cfg, STAGE, "info", "marketplace refresh skipped: PAUSE file present")
        return
    try:
        import importlib

        mod = importlib.import_module("autoclip.submit")
    except ImportError:
        log_event(cfg, STAGE, "warn", "submit lane missing, marketplace refresh skipped")
        return

    from .submit import session_keepalive

    now = datetime.now(timezone.utc)
    block_hours = float(getattr(cfg, "block_hours", 48.0) or 48.0)

    fn = getattr(mod, "refresh_status", None)
    if fn is not None:
        try:
            fn(conn, cfg)
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "error", "marketplace refresh_status failed", error=repr(e))

    sync_cr_fn = getattr(mod, "sync_contentrewards", None)
    if sync_cr_fn is not None:
        cr_stopped = db.blocked_until(conn, "marketplace:contentrewards", block_hours, now=now) is not None
        cr_cool = session_keepalive.needs_login_cooldown_remaining(conn, "contentrewards", now=now) > 0.0
        if not cr_stopped and not cr_cool:
            try:
                sync_cr_fn(conn, cfg, force=False)
            except Exception as e:  # noqa: BLE001
                log_event(cfg, STAGE, "error", "contentrewards sync failed", error=repr(e))

    sync_cl_attr = getattr(mod, "sync_clipster", None)
    if sync_cl_attr is None:
        try:
            sync_cl_attr = importlib.import_module("autoclip.submit.sync_clipster")
        except ImportError:
            sync_cl_attr = None
    sync_cl_fn = sync_cl_attr if callable(sync_cl_attr) else getattr(sync_cl_attr, "sync_clipster", None)
    if sync_cl_fn is not None:
        try:
            sync_cl_fn(conn, cfg, force=False)
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "error", "clipster sync failed", error=repr(e))


def record_payout(conn: sqlite3.Connection, submission_id: str, paid_usd: float, status: str | None = None) -> bool:
    cur = conn.execute("UPDATE submissions SET paid_usd=?, status=COALESCE(?, status) WHERE id=?",
                       (float(paid_usd), status, submission_id))
    conn.commit()
    return cur.rowcount > 0


# ---- earnings.csv ----------------------------------------------------------------

def latest_views(conn: sqlite3.Connection) -> dict[int, tuple[int, str]]:
    out: dict[int, tuple[int, str]] = {}
    for r in conn.execute("SELECT post_id, views, ts FROM metrics ORDER BY ts, rowid"):
        if r["views"] is not None:
            out[r["post_id"]] = (int(r["views"]), r["ts"])
    return out


def latest_metrics(conn: sqlite3.Connection) -> dict[int, tuple[int, int | None, int | None, str]]:
    """post_id -> (views, likes, comments, ts) from the latest views-bearing metric snapshot."""
    cols = {str(c["name"]) for c in conn.execute("PRAGMA table_info(metrics)").fetchall()}
    l_sel = "likes" if "likes" in cols else "NULL AS likes"
    c_sel = "comments" if "comments" in cols else "NULL AS comments"
    out: dict[int, tuple[int, int | None, int | None, str]] = {}
    for r in conn.execute(f"SELECT post_id, views, {l_sel}, {c_sel}, ts FROM metrics ORDER BY ts, rowid"):
        if r["views"] is None:
            continue
        lk = int(r["likes"]) if r["likes"] is not None and int(r["likes"]) >= 0 else None
        cm = int(r["comments"]) if r["comments"] is not None and int(r["comments"]) >= 0 else None
        out[int(r["post_id"])] = (int(r["views"]), lk, cm, str(r["ts"] or ""))
    return out


def _campaign_fee(c: Campaign) -> float:
    return payout.campaign_fee(c)


def estimate_usd(
    c: Campaign | None,
    platform: str,
    views: int,
    *,
    conn: sqlite3.Connection | None = None,
    need: int | None = None,
    said: int | None = None,
    likes: int | None = None,
    comments: int | None = None,
    engagement_status: str | None = None,
    min_engagement_pct: float | None = None,
) -> float:
    res = payout.payable_usd(
        c,
        platform,
        views,
        conn=conn,
        need=need,
        said=said,
        require_known_need=False,
        likes=likes,
        comments=comments,
        engagement_status=engagement_status,
        min_engagement_pct=min_engagement_pct,
    )
    return float(res) if res is not None else 0.0


def write_earnings_csv(conn: sqlite3.Connection, cfg: Config) -> int:
    """Rewrite logs/earnings.csv for submitted posts and published posts awaiting hand-in."""
    metrics_map = latest_metrics(conn)
    need_of_post, need_of = payout.said_need_maps(conn)
    rows = conn.execute(
        """SELECT p.id pid, p.account_id, p.platform, p.post_url, s.id sid,
                  CASE WHEN s.id IS NULL THEN cl.campaign_id ELSE s.campaign_id END campaign_id, s.status sstatus, s.paid_usd,
                  s.cr_status, s.cr_views, s.views_to_min,
                  s.accrued_gross_usd, s.accrued_net_usd, s.rejection_note,
                  c.source marketplace, c.json cjson
           FROM posts p LEFT JOIN submissions s ON s.post_id = p.id
           LEFT JOIN clips cl ON cl.id = p.clip_id
           LEFT JOIN campaigns c ON c.id = CASE WHEN s.id IS NULL THEN cl.campaign_id ELSE s.campaign_id END
           WHERE p.post_url IS NOT NULL AND (s.id IS NOT NULL OR
             (p.status='published' AND c.source IN ('promotefun','tryshoot'))) ORDER BY p.id""").fetchall()
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.logs_dir / "earnings.csv"
    tmp = path.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_COLUMNS)
        for r in rows:
            v, lk, cm, ts = metrics_map.get(int(r["pid"]), (0, None, None, iso()))
            camp = Campaign.from_json(r["cjson"]) if r["cjson"] else None
            if r["sid"] is None and not approval_policy.pasted_campaign(camp):
                continue
            cr_status = "needs hand-in" if r["sid"] is None else str(r["cr_status"] or "").strip()
            cr_views = r["cr_views"]
            eff_views = int(cr_views) if (v == 0 and cr_views is not None) else int(v)
            plat = str(r["platform"] or "").strip().lower()
            said = payout.submission_threshold(r["views_to_min"])
            if said is None:
                said = need_of_post.get(int(r["pid"]), need_of.get((str(r["campaign_id"] or ""), plat)))
            if r["sstatus"] == "rejected" or cr_status in ("rejected", "missing_on_cr"):
                est = 0.0
            else:
                est = estimate_usd(camp, plat, eff_views, conn=conn, said=said, likes=lk, comments=cm)
            threshold = payout.submission_threshold(r["views_to_min"])
            w.writerow([
                ts[:10],
                r["marketplace"] or "",
                r["campaign_id"],
                r["account_id"],
                r["post_url"],
                v,
                cr_status,
                "" if cr_views is None else int(cr_views),
                "" if threshold is None else threshold,
                f"{float(r['accrued_gross_usd'] or 0.0):.2f}",
                f"{float(r['accrued_net_usd'] or 0.0):.2f}",
                f"{float(r['paid_usd'] or 0.0):.2f}",
                f"{est:.2f}",
                str(r["rejection_note"] or ""),
            ])
    tmp.replace(path)
    return len(rows)


# ---- kill rules and weekly re-fit ------------------------------------------------------

def apply_kill_rules(conn: sqlite3.Connection, cfg: Config) -> dict[str, list[str]]:
    killed: dict[str, list[str]] = {"campaigns": [], "niche_change": []}
    for r in conn.execute("SELECT campaign_id, COUNT(*) n FROM submissions WHERE status='rejected' "
                          "GROUP BY campaign_id HAVING n >= 3"):
        cur = conn.execute("UPDATE campaigns SET status='done' WHERE id=? AND status!='done'", (r["campaign_id"],))
        if cur.rowcount:
            killed["campaigns"].append(r["campaign_id"])
            log_event(cfg, STAGE, "warn", "campaign set to done after 3 rejections", campaign_id=r["campaign_id"])
    conn.commit()
    views = latest_views(conn)
    for a in cfg.accounts:
        pids = [r["id"] for r in conn.execute(
            f"SELECT p.id FROM posts p WHERE p.account_id=? AND p.status='published' AND {db.NOT_WARMUP} ORDER BY p.id", (a.id,))]
        if len(pids) < 15:
            continue
        vs = [views[p][0] for p in pids if p in views]
        if len(vs) < 15 or sum(vs) / len(vs) >= 300:
            continue
        recent = conn.execute(
            "SELECT 1 FROM account_events WHERE account_id=? AND kind='niche_change' AND ts > ?",
            (a.id, iso(datetime.now(timezone.utc) - timedelta(days=14)))).fetchone()
        if not recent:
            db.record_event(conn, a.id, "niche_change", f"mean views {sum(vs)/len(vs):.0f} over {len(vs)} posts")
            killed["niche_change"].append(a.id)
            log_event(cfg, STAGE, "warn", "account needs niche change", account_id=a.id)
    return killed


def _bucket(d: float) -> str:
    return "15-25" if d < 25 else "25-45" if d < 45 else "45-75"


def refit(conn: sqlite3.Connection, cfg: Config) -> dict[str, Any]:
    """Weekly re-fit of expected views V (shrunk toward the prior) and style winners."""
    views = latest_views(conn)
    now = datetime.now(timezone.utc)
    by_plat: dict[str, list[int]] = defaultdict(list)
    by_acct: dict[tuple[str, str], list[int]] = defaultdict(list)
    by_bucket: dict[str, list[int]] = defaultdict(list)
    by_card: dict[str, list[int]] = defaultdict(list)
    by_caption: dict[str, list[int]] = defaultdict(list)
    n_clips = 0
    for r in conn.execute("SELECT p.id, p.platform, p.account_id, p.posted_at, c.json cj FROM posts p "
                          f"LEFT JOIN clips c ON c.id = p.clip_id WHERE p.status='published' AND {db.NOT_WARMUP}"):
        if r["id"] not in views:
            continue
        try:  # only posts at least 24 h old have settled counts
            if now - _aware(datetime.fromisoformat(r["posted_at"])) < timedelta(hours=24):
                continue
        except (TypeError, ValueError):
            pass
        v = views[r["id"]][0]
        by_plat[r["platform"]].append(v)
        by_acct[(r["platform"], r["account_id"])].append(v)
        if r["cj"]:
            clip = ClipRecord.from_json(r["cj"])
            n_clips += 1
            by_bucket[_bucket(clip.duration_s)].append(v)
            if clip.card_style:
                by_card[clip.card_style].append(v)
            if clip.caption_preset:
                by_caption[clip.caption_preset].append(v)
    out: dict[str, Any] = {"n_posts": sum(len(v) for v in by_plat.values())}

    def shrunk(xs: list[int], prior: float, k: int = 5) -> float:
        return (sum(xs) + k * prior) / (len(xs) + k)

    for plat, xs in by_plat.items():
        db.kv_set(conn, f"V:{plat}", f"{shrunk(xs, V_PRIOR):.1f}")
        out[f"V:{plat}"] = round(shrunk(xs, V_PRIOR), 1)
    for (plat, acct), xs in by_acct.items():
        base = float(db.kv_get(conn, f"V:{plat}", str(V_PRIOR)) or V_PRIOR)
        db.kv_set(conn, f"V:{plat}:{acct}", f"{shrunk(xs, base):.1f}")
    for name, groups in (("best_length_bucket", by_bucket), ("best_card_style", by_card), ("best_caption_preset", by_caption)):
        scored = {k: sum(v) / len(v) for k, v in groups.items() if len(v) >= 3}
        if scored:
            win = max(scored, key=scored.get)  # type: ignore[arg-type]
            db.kv_set(conn, name, win)
            out[name] = win
    if n_clips >= 50:
        # TODO: re-fit pre-publish score weights; needs per-component sub-scores, which ClipRecord does not carry.
        log_event(cfg, STAGE, "info", "50+ clips tracked; score-weight re-fit is a TODO (no sub-scores in contract)")
    log_event(cfg, STAGE, "info", "weekly refit", **out)
    return out


def expected_views(conn: sqlite3.Connection, platform: str, account_id: str | None = None) -> float:
    """Fitted V for the scorer (SPEC section 1); falls back to the 1,500 prior."""
    for key in ((f"V:{platform}:{account_id}",) if account_id else ()) + (f"V:{platform}",):
        v = db.kv_get(conn, key)
        if v:
            try:
                return float(v)
            except ValueError:
                pass
    return V_PRIOR
