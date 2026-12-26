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

from . import db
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
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"

Fetcher = Callable[[str, str], "dict[str, Any] | None"]


# ---- parsers (pure) ---------------------------------------------------------------

def parse_youtube_views(html: str) -> int | None:
    m = re.search(r'"videoDetails":\{[^}]*?"viewCount":"(\d+)"', html) or \
        re.search(r'itemprop="interactionCount"\s+content="(\d+)"', html) or \
        re.search(r'"viewCount":"(\d+)"', html)
    return int(m.group(1)) if m else None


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

def fetch_public_metrics(platform: str, url: str) -> dict[str, Any] | None:
    """Return {views, likes, comments, source} from a logged-out view, or None."""
    html = ""
    try:
        with httpx.Client(follow_redirects=True, timeout=20, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}) as cl:
            r = cl.get(url)
            html = r.text if r.status_code == 200 else ""
            if platform == "instagram":
                direct = parse_instagram(html) if html else {"views": None}
                if direct["views"] is None:
                    embed_url = url.split("?", 1)[0].rstrip("/") + "/embed/captioned/"
                    er = cl.get(embed_url, headers={"Accept": "text/html,application/xhtml+xml", "Sec-Fetch-Dest": "iframe", "Sec-Fetch-Mode": "navigate"})
                    if er.status_code == 200:
                        embed = parse_instagram(er.text)
                        if embed["views"] is not None:
                            return {**embed, "source": "public_embed"}
    except httpx.HTTPError:
        html = ""
    if platform == "youtube":
        v = parse_youtube_views(html) if html else None
        if v is not None:
            return {"views": v, "likes": None, "comments": None, "source": "public_html"}
    elif platform == "instagram" and html:
        d = parse_instagram(html)
        if d["views"] is not None:
            return {**d, "source": "public_html"}
    elif platform == "tiktok" and html:
        vid = tiktok_video_id(url)
        d = parse_tiktok(html, video_id=vid)
        if d["views"] is not None:
            return {**d, "source": "public_html"}
    # Fallback: yt-dlp metadata (works for YouTube; Instagram usually needs cookies).
    try:
        from yt_dlp import YoutubeDL

        with YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}) as ydl:
            info = ydl.extract_info(url, download=False)
        if info and info.get("view_count") is not None:
            return {"views": int(info["view_count"]), "likes": info.get("like_count"),
                    "comments": info.get("comment_count"), "source": "yt_dlp"}
    except Exception:
        pass
    # TODO(login): Instagram Reel play counts need a logged-in session (Insights). Read them through the
    # account's patchright profile once the post lane exposes a read-only helper. Until then: no metric.
    return None


# ---- run ------------------------------------------------------------------------

def run(conn: sqlite3.Connection, cfg: Config, fetcher: Fetcher | None = None, sleep: bool = True) -> dict[str, Any]:
    """One track pass. `fetcher(platform, url)` is injectable for tests."""
    fetch = fetcher or fetch_public_metrics
    stats = {"posts_checked": 0, "metrics": 0, "no_metric": 0, "unknown_resolved": 0}

    rows = conn.execute(
        "SELECT id, platform, post_url, status FROM posts WHERE post_url IS NOT NULL AND post_url != '' "
        "AND status IN ('published','unknown')").fetchall()
    for r in rows:
        stats["posts_checked"] += 1
        m = fetch(r["platform"], r["post_url"])
        if r["status"] == "unknown":
            # A post whose outcome was unknown is resolved by reading the public page, never by re-uploading.
            if m is not None:
                conn.execute("UPDATE posts SET status='published', verified_public=1 WHERE id=?", (r["id"],))
                stats["unknown_resolved"] += 1
                log_event(cfg, STAGE, "info", "unknown post confirmed public", post_id=r["id"])
        if m is None or m.get("views") is None:
            stats["no_metric"] += 1
            log_event(cfg, STAGE, "info", "needs_login_or_unavailable", post_id=r["id"], platform=r["platform"])
        else:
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
    """Submission status, payout status and marketplace balance.

    TODO(login): marketplaces show these only to the logged-in owner. If the submit lane exposes
    `autoclip.submit.refresh_status(conn, cfg)` we call it; otherwise payouts are recorded with
    `autoclip payout <submission_id> <usd>` (or record_payout below).
    """
    try:
        import importlib

        mod = importlib.import_module("autoclip.submit")
        fn = getattr(mod, "refresh_status", None)
        if fn is None:
            log_event(cfg, STAGE, "info", "marketplace refresh not implemented (TODO login)")
            return
        fn(conn, cfg)
        sync_fn = getattr(mod, "sync_contentrewards", None)
        if sync_fn is not None:
            sync_fn(conn, cfg, force=False)
    except ImportError:
        log_event(cfg, STAGE, "warn", "submit lane missing, marketplace refresh skipped")
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "error", "marketplace refresh failed", error=repr(e))


def record_payout(conn: sqlite3.Connection, submission_id: str, paid_usd: float, status: str | None = None) -> bool:
    cur = conn.execute("UPDATE submissions SET paid_usd=?, status=COALESCE(?, status) WHERE id=?",
                       (float(paid_usd), status, submission_id))
    conn.commit()
    return cur.rowcount > 0


# ---- earnings.csv ----------------------------------------------------------------

def latest_views(conn: sqlite3.Connection) -> dict[int, tuple[int, str]]:
    out: dict[int, tuple[int, str]] = {}
    for r in conn.execute("SELECT post_id, views, ts FROM metrics ORDER BY ts"):
        if r["views"] is not None:
            out[r["post_id"]] = (int(r["views"]), r["ts"])
    return out


def _campaign_fee(c: Campaign) -> float:
    sf = getattr(c, "score_factors", None)
    inputs = sf.get("inputs") if isinstance(sf, dict) else None
    raw = inputs.get("fee") if isinstance(inputs, dict) else None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and 0 <= raw < 1:
        return float(raw)
    return FEE


def estimate_usd(c: Campaign | None, platform: str, views: int) -> float:
    if not c:
        return 0.0
    plat = (platform or "").strip().lower()
    rates = {str(k).strip().lower(): float(v) for k, v in (getattr(c, "platform_rates_usd", None) or {}).items() if v is not None}
    if plat and plat in rates and rates[plat] <= 0.0:
        return 0.0
    cpm_map = {str(k).strip().lower(): float(v) for k, v in (c.cpm_by_platform or {}).items() if v is not None}
    if plat and plat in cpm_map:
        cpm = cpm_map[plat]
    elif plat and plat in rates:
        cpm = rates[plat]
    else:
        cpm = max(cpm_map.values()) if cpm_map else (max(rates.values()) if rates else 0.0)
    if cpm <= 0.0 or views < (c.min_views or 0):
        return 0.0
    est = views / 1000.0 * float(cpm) * (1 - _campaign_fee(c))
    if c.max_payout_per_clip:
        est = min(est, float(c.max_payout_per_clip))
    return round(est, 2)


def write_earnings_csv(conn: sqlite3.Connection, cfg: Config) -> int:
    """Rewrite logs/earnings.csv: one latest-snapshot row per post that has a submission."""
    views = latest_views(conn)
    rows = conn.execute(
        """SELECT p.id pid, p.account_id, p.platform, p.post_url,
                  s.campaign_id, s.status sstatus, s.paid_usd,
                  s.cr_status, s.cr_views, s.views_to_min,
                  s.accrued_gross_usd, s.accrued_net_usd, s.rejection_note,
                  c.source marketplace, c.json cjson
           FROM posts p JOIN submissions s ON s.post_id = p.id
           LEFT JOIN campaigns c ON c.id = s.campaign_id
           WHERE p.post_url IS NOT NULL ORDER BY p.id""").fetchall()
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.logs_dir / "earnings.csv"
    tmp = path.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_COLUMNS)
        for r in rows:
            v, ts = views.get(r["pid"], (0, iso()))
            camp = Campaign.from_json(r["cjson"]) if r["cjson"] else None
            cr_status = str(r["cr_status"] or "").strip()
            cr_views = r["cr_views"]
            eff_views = int(cr_views) if (v == 0 and cr_views is not None) else int(v)
            if r["sstatus"] == "rejected" or cr_status in ("rejected", "missing_on_cr"):
                est = 0.0
            else:
                est = estimate_usd(camp, r["platform"], eff_views)
            w.writerow([
                ts[:10],
                r["marketplace"] or "",
                r["campaign_id"],
                r["account_id"],
                r["post_url"],
                v,
                cr_status,
                "" if cr_views is None else int(cr_views),
                "" if r["views_to_min"] is None else int(r["views_to_min"]),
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
