"""The fields of status.json that only the desktop app reads (AD1 to AD18 in docs/INVARIANTS.md).

Additive: nothing here changes a field the status already has, but for clips.ready and clips.unpostable (AD17). All reads run on an in-memory copy of the database, so
the real one is never written (the pacing code stores its random draws, and it must store them in the copy). A value
that is not known is None, never 0. Nothing here raises: what cannot be read is None.

Read only check on any computer: python -m autoclip.appdata --db COPY_OF_state.db [--home DIR_WITH_accounts.yaml]
"""

from __future__ import annotations

import argparse
import hashlib
import dataclasses
import json
import math
import re
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from . import db, payout, unpaid
from .config import Config, iso, load, log_event

MAX_BYTES = 1_000_000
HISTORY_CAPS = (200, 48, 24, 12, 6, 2, 0)  # points per post, tried in this order until the file fits
MAX_REFERENCES = 100
MAX_CHANGES = 50
MAX_STORED = 200
STATE_ORDER = ("ready", "held", "blocked")
# the bot's reason codes in the words a person reads; the first that starts the reason wins
PLAIN = (("rules link not read", "The campaign's rules sit on a linked page that has not been read."),
         ("member rules not read", "The campaign's member rules have not been read."),
         ("required sound", "The campaign needs a sound that the bot cannot add."),
         ("not allowed", "This kind of campaign is never worked."),
         ("owner only", "This campaign needs your decision first."))
MARKET_STATUSES = ("pending", "approved", "rejected", "missing_on_cr")
PAYOUT_DONE = ("complete", "completed", "paid")
SYNC_KEYS = {"contentrewards": "cr_sync:last_at", "clipster": "sync_clipster:last_synced_at",
             "vyro": "sync_vyro:last_synced_at"}
CAMPAIGN_HOSTS = ("contentrewards.com", "clipster.com", "vyro.com")
VIDEO_HOSTS = ("youtube.com", "youtu.be", "instagram.com", "tiktok.com", "x.com", "twitter.com")
PICTURE_HOSTS = ("ytimg.com", "ggpht.com", "cdninstagram.com", "fbcdn.net", "tiktokcdn.com", "tiktokcdn-us.com")

_SECRET_NAME = re.compile(r"(?i)token|key|sig|signature|code|access_token|session|sessionid|sid|csrf\w*|fb_dtsg|lsd"
                          r"|password|passwd|secret|auth\w*|cookie|email")
_HOME_PATH = re.compile(r"""(?i)(?:\b[a-z]:)?[\\/]+(?:users|home)[\\/]+[^\\/"'<>|:]+""")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+(?:@|%40)[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_HANDLE = re.compile(r"[A-Za-z0-9._-]{1,60}")


# ---- values --------------------------------------------------------------------------------------------------

def _text(v: Any, limit: int = 200) -> str:
    """Free text as the status shows it (redacted), with home folders cut and nothing that cannot be encoded."""
    from .remote import _clean

    s = _clean(v, 4000).encode("utf-8", "replace").decode("utf-8")
    return _HOME_PATH.sub("<home>", s)[:limit]


def _ref_text(v: Any) -> str:
    from .remote import _ref

    if not v:
        return ""
    return _HOME_PATH.sub("<home>", _ref(v))[:200]


def app_need(conn: sqlite3.Connection, camp: Any, platform: str, said: int | None = None) -> int | None:
    """AD20: `payout.need`, also counting the smallest payment the campaign page stated at its last reading when the
    stored campaign has none, and then `said`, what the marketplace said a submitted post needs. Only the status shows
    it: nothing the bot decides reads it."""
    from . import campaignstatus

    stated = campaignstatus.stated_min_payout(conn, camp.id)
    if stated:
        factors = dict(camp.score_factors or {})
        inputs = dict(factors.get("inputs") or {})
        inputs["min_payout_usd_by_platform"] = {**stated, **(inputs.get("min_payout_usd_by_platform") or {})}
        camp = dataclasses.replace(camp, score_factors={**factors, "inputs": inputs})
    need = payout.need(camp, platform)
    inputs = (camp.score_factors or {}).get("inputs") or {}
    least = {str(k).strip().lower() for k in inputs.get("min_payout_usd_by_platform") or {}}
    if said is not None and str(platform or "").strip().lower() not in least:
        return max(said, need or 0)
    return need


def _post_need(d: _Data, camp: Any, pid: int, platform: Any) -> int | None:
    p = str(platform or "").strip().lower()
    return app_need(d.conn, camp, p, d.need_of_post.get(pid, d.need_of.get((str(camp.id), p))))


def _opt(v: Any, limit: int = 200) -> str | None:
    return _text(v, limit) or None if v is not None else None


def _num(v: Any) -> float | None:
    """A finite number at or above 0, else None."""
    if v is None or isinstance(v, (bool, bytes)):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) and f >= 0 else None


def _int(v: Any) -> int | None:
    f = _num(v)
    return int(f) if f is not None and f == int(f) else None


def _money_of(v: Any) -> float | None:
    f = _num(v)
    return None if f is None else round(f, 2)


def _time(v: Any) -> str | None:
    """ISO 8601 in UTC, else None. A time without a zone is taken as UTC."""
    from .remote import _parse_time

    try:
        t = _parse_time(v)
        return None if t is None else iso(t)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def url_of(v: Any, hosts: tuple[str, ...]) -> str | None:
    """An https address on one of `hosts`, without user, port or fragment. None when it carries anything secret looking.
    Campaign ids and picture names are long, so this does not go through the long token rule of the redaction."""
    if not isinstance(v, str) or not v or len(v) > 600 or any(c <= " " or c in "<>\"\\" or c > "~" for c in v):
        return None
    try:
        u = urlsplit(v)
        host = (u.hostname or "").lower()
        if u.scheme.lower() != "https" or u.username or u.password or u.port not in (None, 443):
            return None
        if not any(host == h or host.endswith("." + h) for h in hosts):
            return None
        if any(_SECRET_NAME.fullmatch(k) for k, _ in parse_qsl(u.query, keep_blank_values=True)):
            return None
    except ValueError:
        return None
    out = urlunsplit(("https", host, u.path, u.query, ""))
    return None if _EMAIL.search(out) or _HOME_PATH.search(u.query) else out


def campaign_key(campaign_id: Any) -> str | None:
    """AD6: a public id of a campaign that never changes."""
    if not isinstance(campaign_id, str) or not campaign_id:
        return None
    return "c_" + hashlib.sha256(campaign_id.encode("utf-8", "replace")).hexdigest()[:16]


def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
    try:
        return fn()
    except Exception:  # noqa: BLE001  (a broken row or an old database: the field is unknown)
        return default


# ---- the database copy ---------------------------------------------------------------------------------------

def snapshot(conn: sqlite3.Connection, *, timeout_s: float | None = None) -> sqlite3.Connection:
    snap = sqlite3.connect(":memory:")
    try:
        if timeout_s is not None:
            deadline = time.monotonic() + max(0.1, float(timeout_s))

            def _progress(_status: int, _remaining: int, _total: int) -> None:
                if time.monotonic() >= deadline:
                    raise sqlite3.OperationalError("database is locked")

            conn.backup(snap, pages=128, progress=_progress, sleep=0.05)
        else:
            conn.backup(snap)
    except BaseException:
        snap.close()
        raise
    snap.row_factory = sqlite3.Row
    snap.text_factory = lambda b: b.decode("utf-8", "replace")  # one bad byte must not lose a whole table
    return snap


def readable(
    conn: sqlite3.Connection,
    errors: list[str] | None = None,
    *,
    timeout_s: float | None = None,
) -> sqlite3.Connection:
    """AD26: an in-memory copy of the database for building the status, without what cannot be read, so that one
    broken row never takes a field with it. The database itself is not touched. What was left out is said in `errors`
    (AD27): one entry per table, with up to 5 row ids and never the broken value."""
    snap = snapshot(conn, timeout_s=timeout_s)
    try:
        for table, what, drop in (("metrics", "rows left out", _drop_metrics), ("campaigns", "rows left out", _drop_campaigns),
                                  ("submissions", "paid_usd values blanked", _blank_paid)):
            ids = _safe(lambda: drop(snap))  # a table that is missing has nothing to drop
            if ids and errors is not None:
                errors.append(f"unreadable data: {table}: {len(ids)} {what} (ids: {', '.join(ids[:5])})")
        snap.commit()  # an open write would make the next backup of this copy wait for ever
    except BaseException:
        snap.close()
        raise
    return snap


def _finite_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _row_name(value: Any, rowid: int) -> str:
    """A row's id as the status shows ids (AD19), the rowid when the id is no usable text."""
    from .remote import _id

    if isinstance(value, str) and value.strip():
        return _id(value)
    return str(rowid)


def _drop_metrics(snap: sqlite3.Connection) -> list[str]:
    bad = [r["n"] for r in snap.execute("SELECT rowid n, ts, views FROM metrics ORDER BY rowid")
           if _time(r["ts"]) is None
           or (r["views"] is not None
               and not (isinstance(r["views"], int) and not isinstance(r["views"], bool) and r["views"] >= 0))]
    snap.executemany("DELETE FROM metrics WHERE rowid=?", [(n,) for n in bad])
    return [str(n) for n in bad]


def _usable_campaign(row: sqlite3.Row) -> bool:
    try:
        c = db.load_campaign(row)
        required_texts = (c.id, c.source, c.url, c.title, c.kind, c.brief_text, c.status)
        optional_texts = (c.ends_at, c.fetched_at)
        str_lists = (c.platforms, c.source_footage_urls, c.required_tags, c.required_mentions)
        required_nums = (c.score,)
        optional_nums = (c.min_views, c.min_followers, c.max_payout_per_clip, c.budget_total,
                         c.budget_spent, c.payout_delay_days, c.min_length_s, c.max_length_s)
        rate_maps = (c.cpm_by_platform, c.platform_rates_usd)
        return (all(isinstance(v, str) for v in required_texts)
                and all(v is None or isinstance(v, str) for v in optional_texts)
                and all(isinstance(xs, list) and all(isinstance(v, str) for v in xs) for xs in str_lists)
                and isinstance(c.score_factors, (dict, type(None)))
                and all(_finite_number(v) for v in required_nums)
                and all(v is None or _finite_number(v) for v in optional_nums)
                and all(m is None or (isinstance(m, dict)
                                      and all(isinstance(k, str) and _finite_number(v)
                                              for k, v in m.items()))
                        for m in rate_maps))
    except Exception:  # noqa: BLE001  (whatever is wrong with it, the row cannot be read)
        return False


def _drop_campaigns(snap: sqlite3.Connection) -> list[str]:
    bad = [(r["n"], r["id"]) for r in snap.execute("SELECT rowid n, * FROM campaigns ORDER BY rowid")
           if not _usable_campaign(r)]
    snap.executemany("DELETE FROM campaigns WHERE rowid=?", [(n,) for n, _ in bad])
    return [_row_name(i, n) for n, i in bad]


def _blank_paid(snap: sqlite3.Connection) -> list[str]:
    """A paid amount that is no amount counts as no payment. The rest of the submission stays."""
    bad = [(r["n"], r["id"]) for r in snap.execute("SELECT rowid n, id, paid_usd FROM submissions ORDER BY rowid")
           if r["paid_usd"] is not None and not (_finite_number(r["paid_usd"]) and r["paid_usd"] >= 0)]
    snap.executemany("UPDATE submissions SET paid_usd=NULL WHERE rowid=?", [(n,) for n, _ in bad])
    return [_row_name(i, n) for n, i in bad]


class _Data:
    """The tables, each read once. A table that cannot be read is None."""

    def __init__(self, snap: sqlite3.Connection) -> None:
        self.conn = snap
        rows = lambda q: _safe(lambda: [dict(r) for r in snap.execute(q)])  # noqa: E731
        self.posts = rows("SELECT * FROM posts")
        self.clips = self._by(rows("SELECT * FROM clips"), "id")
        self.campaigns = self._by(rows("SELECT * FROM campaigns"), "id")
        self.submissions = rows("SELECT * FROM submissions ORDER BY id")
        self.warmups = self._by(rows("SELECT * FROM warmups"), "clip_id")
        self.metrics = self._metrics(rows("SELECT post_id, ts, views FROM metrics"))
        self.sub_by_post: dict[int, dict[str, Any]] | None = None
        if self.submissions is not None:
            self.sub_by_post = {}
            for s in self.submissions:
                pid = _int(s.get("post_id"))
                if pid is not None:
                    self.sub_by_post.setdefault(pid, s)
        self._camp: dict[str, Any] = {}
        self.need_of_post: dict[int, int] = {}  # post id -> views the marketplace said that post needs
        self.need_of: dict[tuple[str, str], int] = {}  # (campaign id, platform) -> the smallest of those
        platform_of = {_int(p.get("id")): str(p.get("platform") or "").strip().lower() for p in self.posts or []}
        for s in self.submissions or []:
            pid, seen, left = _int(s.get("post_id")), _int(s.get("cr_views")), _int(s.get("views_to_min"))
            if pid not in platform_of or seen is None or left is None or seen < 0 or left <= 0:
                continue
            self.need_of_post[pid] = seen + left
            key = (str(s.get("campaign_id") or ""), platform_of[pid])
            self.need_of[key] = min(self.need_of.get(key, seen + left), seen + left)

    @staticmethod
    def _by(rows: list[dict[str, Any]] | None, key: str) -> dict[Any, dict[str, Any]] | None:
        return None if rows is None else {r.get(key): r for r in rows}

    @staticmethod
    def _metrics(rows: list[dict[str, Any]] | None) -> dict[int, list[tuple[str, int]]] | None:
        """post id -> (time, views), oldest first. A row without a usable time or count is left out."""
        if rows is None:
            return None
        out: dict[int, list[tuple[str, int]]] = {}
        for r in rows:
            pid, at, views = _int(r.get("post_id")), _time(r.get("ts")), _int(r.get("views"))
            if pid is not None and at is not None and views is not None:
                out.setdefault(pid, []).append((at, views))
        for v in out.values():
            v.sort(key=lambda p: p[0])
        return out

    def campaign(self, cid: Any) -> Any:
        if not cid or self.campaigns is None:
            return None
        if cid not in self._camp:
            row = self.campaigns.get(cid)
            self._camp[cid] = _safe(lambda: db.load_campaign(row)) if row else None
        return self._camp[cid]


def read_by_marketplace(s: dict[str, Any]) -> bool:
    """AD2: the sync has written this submission row at least once. The money columns default to 0, so 0 alone says
    nothing."""
    return (s.get("cr_views") is not None or s.get("views_to_min") is not None or s.get("rejection_note") is not None
            or bool(s.get("payout_status")) or (_num(s.get("accrued_net_usd")) or 0) > 0
            or (_num(s.get("paid_usd")) or 0) > 0)


def _state(s: dict[str, Any], key: str) -> str:
    return str(s.get(key) or "").strip().lower()


def _marketplace_of(d: _Data, s: dict[str, Any]) -> str:
    row = (d.campaigns or {}).get(s.get("campaign_id")) or {}
    return re.sub(r"[^a-z0-9]", "", str(row.get("source") or "").lower()) or "contentrewards"


def money(d: _Data) -> dict[str, Any]:
    """AD3, AD4."""
    out: dict[str, Any] = {"approved_net_usd": None, "approved_posts": None, "approved_posts_read": None,
                           "pending_net_usd": None, "pending_posts": None, "pending_posts_read": None,
                           "synced_at": None}
    if d.submissions is None:
        return out
    times = {m: _safe(lambda k=k: _time(db.kv_get(d.conn, k))) for m, k in SYNC_KEYS.items()}
    sets = {"approved": [s for s in d.submissions
                         if _state(s, "cr_status") == "approved" and _state(s, "payout_status") not in PAYOUT_DONE],
            "pending": [s for s in d.submissions if _state(s, "cr_status") == "pending"]}
    covered = {name: [s for s in rows if read_by_marketplace(s) and _num(s.get("accrued_net_usd")) is not None]
               for name, rows in sets.items()}
    markets = {_marketplace_of(d, s) for rows in covered.values() for s in rows}
    if markets:
        if all(times.get(m) for m in markets):
            out["synced_at"] = min(times[m] for m in markets)
    else:
        out["synced_at"] = max((t for t in times.values() if t), default=None)
    for name, rows in sets.items():
        out[f"{name}_posts"] = len(rows)
        out[f"{name}_posts_read"] = len(covered[name])
        if covered[name]:
            out[f"{name}_net_usd"] = round(sum(_num(s.get("accrued_net_usd")) for s in covered[name]), 2)
        elif not rows and out["synced_at"]:
            out[f"{name}_net_usd"] = 0.0
    return out


# ---- posts ---------------------------------------------------------------------------------------------------

def _latest(d: _Data, pid: int) -> tuple[str | None, int | None]:
    points = (d.metrics or {}).get(pid)
    return points[-1] if points else (None, None)


def _estimate(d: _Data, p: dict[str, Any], pid: int, cid: Any) -> tuple[float | None, float | None]:
    """(est_usd as the live field computes it, AD8 est_payable_usd). None when unknown."""
    from . import track

    if d.sub_by_post is None:
        return None, None
    views = _latest(d, pid)[1]
    s = d.sub_by_post.get(pid)
    if s is None and cid == unpaid.CAMPAIGN_ID:
        return (None if views is None else 0.0), 0.0  # AD21: no campaign pays for it, even without views
    if views is None:
        return None, None
    camp = d.campaign((s or {}).get("campaign_id") or cid)
    need = _safe(lambda: _post_need(d, camp, pid, p.get("platform"))) if camp else None
    if s is None or s.get("status") is None or _state(s, "status") == "rejected" or _state(s, "cr_status") in ("rejected", "missing_on_cr"):
        est: float | None = 0.0
    else:
        camp = d.campaign(s.get("campaign_id"))
        est = _safe(lambda: _money_of(track.estimate_usd(camp, p.get("platform"), views))) if camp else None
    if need is None:
        return est, None
    if views < need or _safe(lambda: payout.country_rate(camp, p.get("platform")) == 0, False):
        return est, 0.0
    return est, est


def safe_job_dir(cfg: Config, job_id: str | None) -> Path | None:
    """Resolve `<publikclip_home>/jobs/<job_id>` strictly inside the jobs root, rejecting traversal."""
    jid = str(job_id or "").strip()
    if not jid or "/" in jid or "\\" in jid or ".." in jid or "\x00" in jid:
        return None
    from .config import resolve_publikclip_home

    jobs_root = resolve_publikclip_home(cfg) / "jobs"
    try:
        root_res = jobs_root.resolve()
        cand = (jobs_root / jid).resolve()
    except (OSError, RuntimeError):
        return None
    if cand.parent != root_res:
        return None
    return cand


def job_source_present(job_dir: Path) -> bool:
    """True when `job_dir` exists and `ingest.json`'s `media_path` points to an existing file on disk."""
    if not job_dir.is_dir():
        return False
    from .janitor import job_ingest_media_path

    mp = job_ingest_media_path(job_dir)
    if mp is None:
        return False
    try:
        return mp.is_file()
    except OSError:
        return False


def clip_job_availability(cfg: Config, clip: dict[str, Any] | None) -> tuple[str | None, int | None, bool, str | None]:
    """Return `(job_id, clip_index, available, error_code)` for a clip row (read-only).

    Old rows without `job_id` return `(None, None, False, "no_job")`.
    Rows with `job_id` whose job folder or `ingest.json` source video is missing return
    `(job_id, clip_index, False, "job_gone")`.
    """
    jid, cidx = _clip_job(clip)
    if not jid or cidx is None:
        return None, None, False, "no_job"
    jdir = safe_job_dir(cfg, jid)
    if jdir is None or not job_source_present(jdir):
        return jid, cidx, False, "job_gone"
    return jid, cidx, True, None


def _clip_job(clip: dict[str, Any] | None) -> tuple[str | None, int | None]:
    """(job_id, clip_index) from clips columns or json when both are valid, else (None, None)."""
    if not clip:
        return None, None
    jid = clip.get("job_id")
    idx = clip.get("clip_index")
    if jid in (None, "") or idx is None:
        meta = _safe(lambda: json.loads(clip.get("json") or "{}"), {})
        if isinstance(meta, dict):
            if jid in (None, ""):
                jid = meta.get("job_id")
            if idx is None:
                idx = meta.get("clip_index")
    clean_jid = _opt(jid, 120)
    clean_idx = _int(idx)
    if clean_jid is None or clean_idx is None or clean_idx < 0:
        return None, None
    return clean_jid, clean_idx


def _title(d: _Data, clip_id: Any) -> str | None:
    from . import exactcaption

    exact = _safe(lambda: exactcaption.get(d.conn, clip_id)) if clip_id else None
    if exact and exact[1]:
        return _opt(exact[1], 150)
    row = (d.clips or {}).get(clip_id) or {}
    j = _safe(lambda: json.loads(row.get("json") or "{}"), {})
    j = j if isinstance(j, dict) else {}
    return _opt(j.get("title") or j.get("caption_text") or None, 150)


def post_extras(d: _Data, p: dict[str, Any]) -> dict[str, Any]:
    """AD5 to AD8: what recent_posts[] and posts[] both gain."""
    pid = _int(p.get("id"))
    clip_id = p.get("clip_id")
    s = (d.sub_by_post or {}).get(pid)
    warm = None if d.warmups is None else clip_id in d.warmups
    cid = ((d.clips or {}).get(clip_id) or {}).get("campaign_id")
    cid_sub = (s or {}).get("campaign_id")
    camp = d.campaign(cid_sub or cid)
    status = _state(s, "cr_status") if s else ""
    approved = status == "approved" and read_by_marketplace(s)
    return {
        "net_usd": _money_of(s.get("accrued_net_usd")) if approved else None,
        "market_status": status if status in MARKET_STATUSES else None,
        "rejection_note": _opt(s.get("rejection_note") or None, 300) if s else None,
        "warmup": warm,
        "need": _safe(lambda: _post_need(d, camp, pid, p.get("platform"))) if camp else None,
        "unpaid": None if d.clips is None else cid == unpaid.CAMPAIGN_ID,
        "campaign_key": None if cid == unpaid.CAMPAIGN_ID else campaign_key(cid_sub or cid),
        "est_payable_usd": _safe(lambda: _estimate(d, p, pid, cid)[1]),
    }


_STAMP = re.compile(r"-(\d{8}-\d{6})$")
_PERSON_CODES = ("login_required", "security_check", "action_blocked")


def failure_code(error: Any) -> str:
    """AD24."""
    e = str(error or "").lower()
    for words, code in ((("captcha", "challenge", "checkpoint"), "security_check"), (("login", "sign in"), "login_required"),
                        (("action_block", "action block"), "action_blocked"), (("copyright",), "copyright"),
                        (("in_progress", "orphaned"), "interrupted"), (("sqlite", "database is locked"), "bot_fault"),
                        (("step failed", "timeouterror", "assertionerror", "locator"), "page_step_failed")):
        if any(w in e for w in words):
            return code
    return "other"


def _tried_at(p: dict[str, Any]) -> str | None:
    """When the attempt began: its posted_at, else the stamp in the name of its evidence folder (the PC's local time)."""
    if p.get("posted_at"):
        return _time(p["posted_at"])
    m = _STAMP.search(str(p.get("evidence_dir") or ""))
    if not m:
        return None
    return _safe(lambda: iso(datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").astimezone(timezone.utc)))


def failure(d: _Data, p: dict[str, Any]) -> dict[str, Any]:
    """AD24."""
    status = str(p.get("status") or "")
    if status not in ("failed_safe", "failed", "lost"):
        return {"tried_at": _tried_at(p), "failure_code": None, "needs_you": False}
    code, at, pid = failure_code(p.get("error")), _tried_at(p), _int(p.get("id")) or 0
    needs = code in _PERSON_CODES
    if needs:
        later = any(q.get("account_id") == p.get("account_id") and q.get("status") == "published"
                    and (_int(q.get("id")) or 0) > pid for q in d.posts or [])
        resumed = _safe(lambda: [_time(r[0]) for r in d.conn.execute(
            "SELECT ts FROM account_events WHERE account_id=? AND kind='resumed'", (p.get("account_id"),))], [])
        needs = not later and not any(t and at and t > at for t in resumed)
    return {"tried_at": at, "failure_code": code, "needs_you": needs}


def needs_you(d: _Data) -> list[dict[str, Any]] | None:
    """AD24: one entry per account and code still waiting for a person, from the newest such post."""
    if d.posts is None:
        return None
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for p in sorted(d.posts, key=lambda q: _int(q.get("id")) or 0):
        f = _safe(lambda: failure(d, p))
        if f and f["needs_you"]:
            account = _text(p.get("account_id"), 80)
            out[(account, f["failure_code"])] = {"account": account, "platform": _text(p.get("platform"), 40),
                                                 "code": f["failure_code"], "since": f["tried_at"], "post_id": _int(p.get("id"))}
    return [out[k] for k in sorted(out)]


def post_record(d: _Data, p: dict[str, Any]) -> dict[str, Any]:
    """One entry of posts[]: every key of recent_posts[] plus the clip."""
    pid = _int(p.get("id"))
    clip_id = p.get("clip_id")
    clip = (d.clips or {}).get(clip_id) or {}
    s = (d.sub_by_post or {}).get(pid)
    warm = (d.warmups or {}).get(clip_id)
    camp = d.campaign(clip.get("campaign_id"))
    at, views = _latest(d, pid)
    paid = _money_of(s.get("paid_usd")) if s and read_by_marketplace(s) else None
    if d.sub_by_post is None:
        submission = None
    elif s is not None and s.get("status"):
        submission = _text(s.get("status"), 40)
    else:
        submission = None if d.warmups is None else "not needed" if warm else "none"
    title = f"warm-up: {warm.get('person')}" if warm else (camp.title if camp else None)
    market = s if s and read_by_marketplace(s) else {}
    return {
        **failure(d, p),
        "id": pid,
        "account": _text(p.get("account_id"), 80),
        "platform": _text(p.get("platform"), 40),
        "campaign": None if title is None else _text(title, 120),
        "status": _text(p.get("status"), 40),
        "url": _text(p.get("post_url"), 300),
        "posted_at": _text(p.get("posted_at"), 40),
        "error": _text(p.get("error"), 200),
        "submission": submission,
        "submission_ref": None if d.sub_by_post is None else _ref_text((s or {}).get("marketplace_ref")),
        "min_views": (_int(camp.min_views) or None) if camp else None,
        "views": views,
        "views_at": at,
        "est_usd": _safe(lambda: _estimate(d, p, pid, clip.get("campaign_id"))[0]),
        "paid_usd": paid,
        **post_extras(d, p),
        "clip_id": _opt(clip_id or None, 80),
        "job_id": _clip_job(clip)[0],
        "clip_index": _clip_job(clip)[1],
        "title": _safe(lambda: _title(d, clip_id)),
        "thumb_url": None,  # AD9: the bot stores no picture address
        "market_views": _int(market.get("cr_views")),
        "payout_status": _opt(_state(s, "payout_status") or None, 40) if s else None,
        "history": [{"at": t, "views": v} for t, v in (d.metrics or {}).get(pid, [])] or None,
    }


def posts(d: _Data) -> list[dict[str, Any]] | None:
    """Every post, in the order of recent_posts (newest first, rows without a time last)."""
    if d.posts is None:
        return None
    rows = sorted(d.posts, key=lambda p: _int(p.get("id")) or 0, reverse=True)
    rows.sort(key=lambda p: str(p.get("posted_at") or ""), reverse=True)
    out = []
    for p in rows:
        if _int(p.get("id")) is None:
            continue
        rec = _safe(lambda: post_record(d, p))
        if rec is not None:
            out.append(rec)
    return out


def payable_totals(d: _Data) -> dict[str, Any]:
    """AD8 over the posts `earnings` covers: a post url, no warm-ups."""
    if d.posts is None or d.warmups is None or d.sub_by_post is None or d.metrics is None:
        return {"est_payable_usd": None, "est_payable_posts": None}
    values = []
    for p in d.posts:
        if p.get("post_url") and p.get("clip_id") not in d.warmups and _int(p.get("id")) is not None:
            cid = ((d.clips or {}).get(p.get("clip_id")) or {}).get("campaign_id")
            v = _safe(lambda: _estimate(d, p, _int(p.get("id")), cid)[1])
            if v is not None:
                values.append(v)
    return {"est_payable_usd": round(sum(values), 2) if values else None, "est_payable_posts": len(values)}


# ---- accounts ------------------------------------------------------------------------------------------------

def account_url(platform: str, handle: str | None, channel_id: str | None) -> str | None:
    if platform == "youtube":
        if handle:
            return f"https://www.youtube.com/@{handle}"
        ok = channel_id and re.fullmatch(r"UC[A-Za-z0-9_-]{22}", channel_id)
        return f"https://www.youtube.com/channel/{channel_id}" if ok else None
    if not handle:
        return None
    if platform == "instagram":
        return f"https://www.instagram.com/{handle}/"
    return f"https://www.tiktok.com/@{handle}" if platform == "tiktok" else None


def accounts(d: _Data, cfg: Config) -> list[dict[str, Any]] | None:
    """AD10: the configured accounts, then every other account that has a post."""
    if d.posts is None:
        return None
    by_id: dict[str, list[dict[str, Any]]] = {}
    for p in d.posts:
        if p.get("account_id"):
            by_id.setdefault(str(p["account_id"]), [])
            if p.get("post_url"):
                by_id[str(p["account_id"])].append(p)
    conf = {a.id: a for a in cfg.accounts}
    out = []
    for aid in [*conf, *sorted(set(by_id) - set(conf))]:
        a, mine = conf.get(aid), by_id.get(aid, [])
        platform = str((a.platform if a else mine[0].get("platform") if mine else "") or "").strip().lower()
        raw = str(a.handle if a else "").strip().lstrip("@")
        handle = raw if _HANDLE.fullmatch(raw) else None
        read = None if d.metrics is None else [x for x in (_latest(d, _int(p.get("id"))) for p in mine) if x[1] is not None]
        out.append({"account": _text(aid, 80), "platform": _text(platform, 40) or None, "handle": handle,
                    "url": account_url(platform, handle, getattr(a, "channel_id", None)),
                    "posts": len(mine),
                    "views": sum(v for _, v in read) if read else None,
                    "views_read": None if read is None else len(read),
                    "views_at": max((t for t, _ in read), default=None) if read else None})
    return out


# ---- when an account may post next ---------------------------------------------------------------------------

def next_slot_at(snap: sqlite3.Connection, cfg: Config, account: Any, now: datetime) -> str | None:
    """AD11. The earliest time the stored pacing rules allow a post. `snap` must be a throw-away copy: the pacing code
    stores what it draws."""
    from .post import pacing

    if cfg.paused or not account.active or not getattr(account, "posting", True):
        return None
    if db.account_wrong_account(snap, account.id):
        return None
    if snap.execute("SELECT 1 FROM posts WHERE account_id=? AND status='unknown' LIMIT 1", (account.id,)).fetchone():
        return None
    draws = "SELECT COUNT(*) FROM kv WHERE key LIKE 'pacing:%'"
    stored = snap.execute(draws).fetchone()[0]
    slot, _why = pacing.explain_next_slot(snap, cfg, account.id, now)
    if slot is None or snap.execute(draws).fetchone()[0] != stored:
        return None  # it rests on a random draw the bot has not made yet: every look would name another time
    tz = pacing.zone(cfg)
    at = slot.astimezone(timezone.utc)
    for key in ("cooldown", "retry_after"):
        t = db.kv_time(snap, f"{key}:{account.id}")
        if t is not None:
            at = max(at, t if t.tzinfo else t.replace(tzinfo=timezone.utc))
    local = at.astimezone(tz).replace(tzinfo=None)
    for d in (local.date(), local.date() - timedelta(days=1)):
        if not any(ws <= local <= we for ws, we in pacing._day_windows(account, d)):
            continue
        sched = pacing.schedule_start(account) is not None
        raw = db.kv_get(snap, f"pacing:plan:{account.id}:{d.isoformat()}" + (":schedule" if sched else ""))
        if raw:
            plan = [datetime.fromisoformat(x) for x in json.loads(raw)["slots"]]
            done = len(pacing._done_on(snap, account, d, tz))
            if done >= len(plan):
                return None  # that day is used up and the next one is not drawn yet
            at = max(at, pacing._from_naive(plan[done], tz).astimezone(timezone.utc))
        elif at <= now and (account.created_at is not None or sched):
            return None  # the day's plan, which may hold the next post back, is not drawn yet
        break
    return iso(at)


# ---- campaigns, research -------------------------------------------------------------------------------------

def market_id(c: Any) -> str | None:
    """The marketplace's own id of a campaign: the stored id without the prefix the bot puts before it."""
    source = re.sub(r"[^a-z0-9]", "", str(c.source or "").lower())
    own = str(c.id or "")
    if source in ("clipster", "vyro") and own.startswith(f"{source}-"):
        own = own[len(source) + 1:]
    return own if re.fullmatch(r"[A-Za-z0-9._-]{1,80}", own) else None


def pause_of(c: Any, snap: sqlite3.Connection, now: datetime) -> tuple[bool | None, str | None]:
    """(paused, why). None when nothing was read that could say: another marketplace, or no reading and no flag."""
    from . import campaignstatus, loop

    if re.sub(r"[^a-z0-9]", "", str(c.source or "").lower()) != "contentrewards":
        return None, None
    flag = db.paused_flag(snap, c.id, now) if c.status == "joined" else None
    if campaignstatus.latest(snap, c.id) is None and flag is None:
        return None, None
    why = loop.campaign_paused(snap, c, now)
    return (False, None) if why is None else (True, _text(why, 150) or "paused")


def campaign_extras(c: Any, snap: sqlite3.Connection, now: datetime, said: dict[tuple[str, str], int] | None = None) -> dict[str, Any]:
    """AD12."""
    from .types import LIVE_CAMPAIGN_STATUSES

    paused, why = _safe(lambda: pause_of(c, snap, now), (None, None))
    gates = _safe(lambda: c.score_factors.get("gate_reasons")) if c.status == "gated" else None
    return {
        "paused": paused,
        "paused_why": why,
        "closed": _safe(lambda: c.status != "gated" and c.status not in LIVE_CAMPAIGN_STATUSES),
        "gated_why": _text(", ".join(str(g) for g in gates), 300) if isinstance(gates, list) and gates else None,
        "market_id": _safe(lambda: market_id(c)),
        "need": _safe(lambda: {_text(str(k).lower(), 20): app_need(snap, c, str(k).lower(), (said or {}).get((str(c.id), str(k).lower()))) for k in c.platforms or []}),
        "budget_read_at": _time(getattr(c, "fetched_at", None)),
        "key": _safe(lambda: campaign_key(c.id)),
        "url": _safe(lambda: url_of(c.url, CAMPAIGN_HOSTS)),
        "budget_total": _money_of(getattr(c, "budget_total", None)),
        "budget_spent": _money_of(getattr(c, "budget_spent", None)),
        "ends_at": _time(getattr(c, "ends_at", None)),
    }


def _plain(v: Any, depth: int = 0) -> Any:
    """JSON from the database with every text cleaned, secret looking names dropped and no number JSON cannot hold."""
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v if math.isfinite(v) else None
    if isinstance(v, str):
        return _text(v, 200)
    if depth >= 2:
        return None
    if isinstance(v, dict):
        return {_text(k, 40): _plain(x, depth + 1) for k, x in list(v.items())[:30] if not _SECRET_NAME.fullmatch(str(k))}
    return [_plain(x, depth + 1) for x in v[:20]] if isinstance(v, list) else None


def _signed(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _reference(r: dict[str, Any]) -> dict[str, Any] | None:
    url = url_of(r.get("source_url"), VIDEO_HOSTS)
    if url is None:
        return None
    metrics = _safe(lambda: _plain(json.loads(r.get("metrics_json") or "null")))
    return {"url": url, "title": _opt(r.get("title") or None, 150), "channel": _opt(r.get("channel_name") or None, 100), "platform": _opt(r.get("platform") or None, 20),
            "thumbnail": url_of(r.get("thumbnail"), PICTURE_HOSTS), "score": _signed(r.get("score")),
            "reason": _opt(r.get("reason") or None, 300), "metrics": metrics if isinstance(metrics, dict) else None,
            "status": _opt(r.get("status") or None, 20),
            "stale": None if _int(r.get("stale")) is None else bool(_int(r.get("stale"))),
            "created_at": _time(r.get("created_at"))}


def _rows(snap: sqlite3.Connection, query: str, make: Callable[[dict[str, Any]], Any], limit: int) -> list[Any] | None:
    found = _safe(lambda: [dict(r) for r in snap.execute(query)])
    if found is None:
        return None
    out = []
    for r in found:
        item = _safe(lambda: make(r))
        if item is not None:
            out.append(item)
        if len(out) >= limit:
            break
    return out


_ARMS = ("campaign_group", "length_bucket", "hook_archetype", "caption_preset", "hour_block")


def _arm_views(snap: sqlite3.Connection) -> dict[tuple[str, str], int]:
    """AD13: (dimension, arm) -> the mean latest views of the posts the bot's learning holds for it."""
    views = dict(snap.execute("SELECT post_id, views FROM metrics WHERE views IS NOT NULL ORDER BY ts, rowid").fetchall())
    seen: dict[tuple[str, str], list[int]] = {}
    for r in snap.execute(f"SELECT post_id, {', '.join(_ARMS)} FROM learn_obs").fetchall():
        for dim in _ARMS:
            if r[dim] and _int(views.get(r["post_id"])) is not None:
                seen.setdefault((dim, str(r[dim])), []).append(_int(views[r["post_id"]]))
    return {k: round(sum(v) / len(v)) for k, v in seen.items()}


def research(snap: sqlite3.Connection) -> dict[str, Any]:
    """AD13."""
    views = _safe(lambda: _arm_views(snap), {})
    learned = _rows(snap, "SELECT * FROM learn_arms ORDER BY dimension, arm", lambda r: {
        "dimension": _text(r["dimension"], 40), "arm": _text(r["arm"], 80), "n": _int(r["n"]),
        "views_mean": views.get((str(r["dimension"]), str(r["arm"]))),
        "value_mean_usd": _signed(r["value_mean_usd"]), "share": _signed(r["share"]),
        "updated_at": _time(r["updated_at"])}, 200)
    if learned:
        learned.sort(key=lambda r: (r["dimension"], r["views_mean"] is None, -(r["views_mean"] or 0), r["arm"]))
    return {
        "measure": "views_mean",
        "references": _rows(snap, "SELECT * FROM research_suggestions WHERE kind='reference' "
                                  "ORDER BY created_at DESC, score DESC, id", _reference, MAX_REFERENCES),
        "learned": learned,
        "changes": _rows(snap, "SELECT * FROM learn_changes ORDER BY ts DESC, id DESC", lambda r: {
            "ts": _time(r["ts"]), "dimension": _text(r["dimension"], 40), "line": _text(r["line"], 300),
            "n_obs": _int(r["n_obs"])}, MAX_CHANGES),
    }


# ---- clips that are made and not posted ------------------------------------------------------------------------

def _plain_reason(reason: str) -> str:
    from . import requirements

    for start, words in PLAIN:
        if reason.startswith(start):
            return words
    if reason.startswith("requirements: "):
        return _text(" ".join(requirements.describe(c.strip()) for c in reason[14:].split(",")), 200)
    return _text(reason, 200)


def _clip_state(d: _Data, clip: dict[str, Any], camp: Any, warm: Any, now: datetime, ours: set[str]) -> tuple[str, str | None] | None:
    """(state, why) of AD15, None for a clip that is not listed."""
    from . import loop
    from .types import LIVE_CAMPAIGN_STATUSES

    cid = clip.get("id")
    status = clip.get("status")
    held = db.kv_get(d.conn, f"{db.CLIP_HOLD_PREFIX}{cid}") if status == "excluded" else None
    if status in ("excluded", "failed"):
        if not (clip.get("path") and Path(str(clip["path"])).is_file()):
            return None  # its file is gone: not a stored clip any more
        if held is not None:
            reason = _safe(lambda: json.loads(held).get("reason"))
            return "held", "Held by hand" + (f": {_text(reason, 180)}" if reason else ".")
        if status == "failed":
            return "blocked", "Posting it failed."
        reason = db.kv_get(d.conn, f"exclude_reason:{cid}") or _safe(lambda: json.loads(clip["json"]).get("exclude_reason"))
        return "blocked", _plain_reason(str(reason)) if reason else None
    if status != "ready":
        return None
    if warm:
        why = db.kv_get(d.conn, f"warmup:hold:{warm.get('account_id')}")
        return ("held", f"Warm-ups of this account are held: {_text(why, 150)}") if why else ("ready", None)
    if camp is None:
        return "blocked", "Its campaign is not known."
    if camp.status not in LIVE_CAMPAIGN_STATUSES:
        return "blocked", f"The campaign is {_text(camp.status, 20)}."
    reason = loop.campaign_block(d.conn, camp, now)
    if reason:
        return "blocked", _plain_reason(reason)
    if loop.campaign_paused(d.conn, camp, now) is not None:
        return "blocked", "The campaign is paused or out of budget."
    takes = {str(p).strip().lower() for p in camp.platforms or []}
    if takes and not takes & ours:
        return "blocked", f"We have no account on a platform this campaign takes ({_text(', '.join(sorted(takes)), 80)})."
    return "ready", None


_HOLD_CODES = (("released for", "waits_for_slot"), ("waiting for the campaign", "waits_for_campaign"),
               ("not checked", "waits_for_check"), ("waiting for the last check", "waits_for_check"),
               ("rule:", "campaign_rule"), ("decision", "held_by_decision"), ("kept for", "waits_for_slot"))
_BLOCK_CODES = (("Posting it failed", "post_failed"), ("Its campaign is not known", "campaign_unknown"),
                ("The campaign is paused", "campaign_paused"), ("The campaign is ", "campaign_closed"),
                ("We have no account", "no_account"))


def why_code(status: Any, state: str, why: str | None) -> str | None:
    """AD23."""
    if state == "ready":
        return None
    if state == "held":
        if str(why or "").startswith("Warm-ups"):
            return "warmups_held"
        low = str(why or "").lower()
        return next((code for words, code in _HOLD_CODES if words in low), "held")
    known = next((code for words, code in _BLOCK_CODES if str(why or "").startswith(words)), None)
    return known or ("rejected_by_check" if status == "excluded" else "campaign_blocked")


def stored_clips(d: _Data, cfg: Config, plan: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]] | None:
    """AD15. `plan` is status["post_plan"]: it says which account a ready clip goes to next."""
    from .loop import CLIP_BLOCKING_STATUSES

    if d.clips is None or d.posts is None:
        return None
    gone = {p.get("clip_id") for p in d.posts if p.get("status") in CLIP_BLOCKING_STATUSES}
    next_of = {e.get("clip"): e.get("account") for e in plan if e.get("clip")}
    platform_of = {a.id: a.platform for a in cfg.accounts}
    ours = {str(a.platform).strip().lower() for a in cfg.active_accounts()}
    out = []
    for cid, clip in d.clips.items():
        if cid in gone:
            continue

        def record() -> dict[str, Any] | None:
            warm = (d.warmups or {}).get(cid)
            camp = d.campaign(clip.get("campaign_id"))
            state = _clip_state(d, clip, camp, warm, now, ours)
            if state is None:
                return None
            account = (warm or {}).get("account_id") or next_of.get(cid)
            meta = _safe(lambda: json.loads(clip.get("json") or "{}"), {})
            platform = platform_of.get(account) or (meta.get("best_platform") if isinstance(meta, dict) else None)
            title = f"warm-up: {warm.get('person')}" if warm else (camp.title if camp else None)
            job_id, clip_index, job_avail, _job_err = clip_job_availability(cfg, clip)
            return {"clip_id": _opt(cid, 80), "title": _title(d, cid), "account": _opt(account, 80),
                    "platform": _opt(platform or None, 40), "campaign": _opt(title, 120),
                    "campaign_key": campaign_key(clip.get("campaign_id")) if camp else None, "state": state[0],
                    "warmup": None if d.warmups is None else cid in d.warmups,
                    "why": state[1], "why_code": why_code(clip.get("status"), state[0], state[1]),
                    "held_at": _time(_safe(lambda: json.loads(db.kv_get(d.conn, f"{db.CLIP_HOLD_PREFIX}{cid}"))["ts"])), "made_at": _time(clip.get("created_at")), "job_id": job_id, "clip_index": clip_index,
                    "editable": bool(job_avail and (clip.get("status") == "ready" or (clip.get("status") == "excluded" and db.kv_get(d.conn, f"{db.CLIP_HOLD_PREFIX}{cid}") is not None))),
                    "thumb_url": None}

        rec = _safe(record)
        if rec is not None:
            out.append(rec)
    out.sort(key=lambda r: (r["made_at"] or "", r["clip_id"] or ""), reverse=True)
    out.sort(key=lambda r: STATE_ORDER.index(r["state"]))
    return out


# ---- stops ---------------------------------------------------------------------------------------------------

def mute_extras(e: dict[str, Any], now: datetime, snap: sqlite3.Connection) -> dict[str, Any]:
    """AD16. A fault is recorded with the time it happened; only a person dates a stop ahead. With the hand stop rule
    (HM1, selfheal.hand_stop) in the code such a stop ends at that time; without it the bot's own rules apply to it."""
    from . import selfheal
    from .remote import AUTO_UNMUTE_AFTER_H

    at = _time(e.get("muted_at"))
    ahead = None if at is None else datetime.fromisoformat(at) > now + timedelta(hours=1)
    rule = getattr(selfheal, "hand_stop", None)  # writes its mark into the throw-away copy only
    on_purpose = bool(rule(snap, e.get("sig"), e.get("muted_at"), now)) if rule and at else ahead
    status = e.get("status")
    until_at = None
    if rule and on_purpose:
        until, until_at = "its end time comes, or someone lifts it by hand", at
    elif status == "needs_owner" and e.get("auto_unmute"):
        until = "someone lifts it by hand, or a day has passed since the last automatic tries"
    elif status == "needs_owner":
        until = "new bot code is installed, or at the latest at its end time"
        if at:
            until_at = iso(datetime.fromisoformat(at) + timedelta(hours=AUTO_UNMUTE_AFTER_H))
        else:
            until = "new bot code is installed, or a few hours have passed"
    else:
        until = {"muted": "the fault is repaired", "fixing": "the repair that is being made is installed",
                 "ready": "the repair is installed", "promoted": "the repair is installed",
                 "fix_failed": "another repair attempt works"}.get(str(status))
    return {"on_purpose": on_purpose, "until": until, "until_at": until_at}


# ---- size ----------------------------------------------------------------------------------------------------

def encode(status: dict[str, Any]) -> str:
    """The text that is published."""
    return json.dumps(status, separators=(",", ":"), sort_keys=True, default=str) + "\n"


def _thin(points: list[dict[str, Any]], cap: int) -> list[dict[str, Any]] | None:
    """AD14: at most `cap` points, the first and the last always kept. Points inside a flat stretch go first."""
    if cap <= 0:
        return None
    kept = [p for i, p in enumerate(points)
            if i in (0, len(points) - 1) or not points[i - 1]["views"] == p["views"] == points[i + 1]["views"]]
    if len(kept) <= cap:
        return kept
    if cap == 1:
        return kept[-1:]
    step = (len(kept) - 1) / (cap - 1)
    return [kept[round(i * step)] for i in range(cap)]


def fit(status: dict[str, Any], limit: int = MAX_BYTES) -> None:
    """Thin posts[].history, then drop the oldest posts[], until the published text is at most `limit` bytes."""
    rows = status.get("posts")
    if rows is None:
        return
    status["posts_omitted"] = 0
    camps = status.get("campaigns") or []
    full = [r.get("history") for r in rows]
    for cap in HISTORY_CAPS:
        for r, h in zip(rows, full):
            r["history"] = _thin(h, cap) if h else None
        if len(encode(status).encode()) <= limit:
            return
    for i in range(len(camps) - 1, -1, -1):  # AD14: campaigns we neither joined nor posted on go before any post
        if len(encode(status).encode()) <= limit:
            return
        if camps[i].get("status") != "joined" and not camps[i].get("posts"):
            del camps[i]
    total = len(rows)
    while rows and (size := len(encode(status).encode())) > limit:
        each = max(1, len(encode({"posts": rows}).encode()) // len(rows))
        del rows[-max(1, min(len(rows), (size - limit) // each)):]
        status["posts_omitted"] = total - len(rows)


# ---- totals that must agree -----------------------------------------------------------------------------------

def ready_count(status: dict[str, Any], stored: list[dict[str, Any]]) -> None:
    """AD17: clips.ready is what stored_clips calls ready, so the two never disagree."""
    clips = status.get("clips")
    if not clips or "ready" not in clips:
        return
    ready = sum(1 for r in stored if r["state"] == "ready")
    clips["ready"] = ready
    clips["unpostable"] = max(0, int((clips.get("by_status") or {}).get("ready", 0)) - ready)


def views_total(accounts_: list[dict[str, Any]] | None) -> int | None:
    """AD18: the sum of accounts[].views."""
    read = [a["views"] for a in accounts_ or [] if a["views"] is not None]
    return sum(read) if read else None


# ---- all of it -----------------------------------------------------------------------------------------------

def add(status: dict[str, Any], conn: sqlite3.Connection, cfg: Config, now: datetime, chosen: list[Any]) -> None:
    """AD1: put the app's fields into `status`. Adds keys only. `chosen` are the campaigns behind status["campaigns"],
    in the same order. Never raises."""
    snap = None
    try:
        try:
            snap = readable(conn)
            use = snap
        except Exception:  # noqa: BLE001  (AD27: without a copy, read from the database itself)
            conn.execute("SELECT 1").fetchone()  # AD1: an unusable connection still yields null fields
            use = conn
        d = _Data(use)
        failed: list[str] = []

        def part(name: str, fn: Callable[[], Any]) -> Any:
            try:
                return fn()
            except Exception as e:  # noqa: BLE001
                failed.append(f"{name}: {type(e).__name__}")
                return None

        status["money"] = part("money", lambda: money(d))
        status["posts"] = part("posts", lambda: posts(d))
        status["accounts"] = part("accounts", lambda: accounts(d, cfg))
        status["needs_you"] = part("needs_you", lambda: needs_you(d))
        status["research"] = part("research", lambda: research(use))
        status["stored_clips"] = part("stored_clips", lambda: stored_clips(d, cfg, status.get("post_plan") or [], now))
        if status["stored_clips"] is not None:
            part("clips", lambda: ready_count(status, status["stored_clips"]))  # before the list is cut
            status["stored_clips_omitted"] = max(0, len(status["stored_clips"]) - MAX_STORED)
            del status["stored_clips"][MAX_STORED:]
        for e in status.get("muted") or []:
            for k, v in (part("muted", lambda: mute_extras(e, now, use)) or {}).items():
                e.setdefault(k, v)

        by_id = {_int(p.get("id")): p for p in d.posts or []}
        for e in status.get("recent_posts") or []:
            extras = part("recent_posts", lambda: post_extras(d, by_id[e["id"]])) if e.get("id") in by_id else None
            for k, v in (extras or dict.fromkeys(("net_usd", "market_status", "rejection_note", "warmup", "need",
                                                  "campaign_key", "est_payable_usd"))).items():
                e.setdefault(k, v)
        if status.get("earnings"):
            for k, v in (part("earnings", lambda: payable_totals(d)) or {}).items():
                status["earnings"].setdefault(k, v)
            status["earnings"].setdefault("views_with_warmups", part("earnings", lambda: views_total(status["accounts"])))
        for e, c in zip(status.get("campaigns") or [], chosen):
            for k, v in (part("campaigns", lambda: campaign_extras(c, use, now, d.need_of)) or {}).items():
                e.setdefault(k, v)
            if e.get("paused") and "ready" in e:
                e["ready"] = 0  # AD17: nothing of a paused campaign goes out
        conf = {_text(a.id, 80): a for a in cfg.accounts}
        for e in status.get("post_plan") or []:
            clip = e.get("clip") if e.get("action") == "would_post" else None
            e.setdefault("clip_title", part("clip_title", lambda: _title(d, clip)) if clip else None)
            a = conf.get(e.get("account"))  # last: the pacing code writes into the copy
            at = part("next_slot_at", lambda: next_slot_at(snap, cfg, a, now)) if (a and snap is not None) else None
            if at is not None and e.get("action") != "would_post" and at <= iso(now):
                at = None  # nothing will be posted now, so "now" is not a coming time
            e.setdefault("next_slot_at", at)
        fit(status)
        if failed:
            log_event(cfg, "remote", "warn", "app data incomplete", parts=", ".join(sorted(set(failed))))
    except Exception as e:  # noqa: BLE001  (the status goes out without the app's fields)
        _safe(lambda: log_event(cfg, "remote", "warn", "app data failed", error=type(e).__name__))
        for key in ("money", "posts", "accounts", "needs_you", "research", "stored_clips"):
            status.setdefault(key, None)
    finally:
        if snap is not None:
            snap.close()


def preview(db_path: Path, home: Path | None = None, now: datetime | None = None) -> dict[str, Any]:
    """The database part of the status, from `db_path` opened read only. Writes no file of the bot."""
    from . import remote

    now = now or datetime.now(timezone.utc)
    cfg = load(home)
    t_s = 5.0
    src = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=t_s, isolation_level=None)
    src.row_factory = sqlite3.Row
    conn = src
    errors: list[str] = []
    chosen: list[Any] = []

    def guard(label: str, fn: Callable[[], Any], default: Any) -> Any:
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{label}: {type(e).__name__}: {_text(e)}")
            return default

    try:
        # A database locked by another program fails here after t_s; the read transaction keeps the copy from waiting for ever.
        src.execute("PRAGMA query_only=ON")
        try:
            src.execute("BEGIN")
            src.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError:
            pass  # not a database: every part below says so in `errors`
        conn = guard("status copy", lambda: readable(src, errors, timeout_s=t_s), src)  # AD26, AD27
        if conn is not src:
            src.close()
        with tempfile.TemporaryDirectory(prefix="autoclip-appdata-") as td:
            paused = cfg.paused  # from the real home, before it is swapped
            cfg.home = Path(td)  # any log line of the read only run lands here
            if paused:
                (cfg.home / "PAUSE").write_text("", encoding="utf-8")
            status: dict[str, Any] = {
                "schema": 1, "time": iso(now), "paused": paused,
                "posts_today": guard("posts today", lambda: remote._posts_today(conn, cfg, now), None),
                "clips": guard("clip counts", lambda: remote._clip_counts(conn, now), {}),
                "post_plan": guard("post plan", lambda: remote._post_plan(conn, cfg, now), []),
                "campaigns": guard("campaigns", lambda: remote._campaigns(conn, now, chosen), []),
                "sources": guard("sources", lambda: remote._sources(conn), {}),
                "recent_posts": guard("recent posts", lambda: remote._recent_posts(conn), []),
                "earnings": guard("earnings", lambda: remote._earnings(conn), {}),
                "blocks": guard("blocks", lambda: remote._blocks(conn, cfg, now), None),
                "muted": guard("muted lanes", lambda: remote._muted(conn, set()), None),
            }
            add(status, conn, cfg, now, chosen)
            status["errors"] = errors
            log = cfg.logs_dir / "remote.jsonl"
            if log.exists():
                print(log.read_text(encoding="utf-8"), file=sys.stderr)
        return status
    finally:
        conn.close()
        if conn is not src:
            src.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="print the database part of status.json, writing nothing")
    ap.add_argument("--db", required=True, help="state.db or a copy of it, opened read only")
    ap.add_argument("--home", help="folder with accounts.yaml (default: AUTOCLIP_HOME or ~/.autoclip), only read")
    a = ap.parse_args(argv)
    started = time.perf_counter()
    status = preview(Path(a.db), Path(a.home) if a.home else None)
    took = time.perf_counter() - started
    sys.stdout.write(encode(status))
    print(f"{len(encode(status).encode())} bytes, built in {took:.2f} s, {len(status.get('posts') or [])} posts, "
          f"{len(status['errors'])} section errors", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
