"""Read-only status from another computer and single-computer posting safety (AC6-AC9).

Reads secret-free `status.json` published by another PublikClip bot from either:
  - a git remote URL + branch (using the machine's own git login, no working tree touched)
  - a local or synced folder containing `status.json`

Maintains a persistent local cache so offline periods never blank the UI, enforces a
5-minute quiet refresh bound, flags snapshots older than 30 minutes as stale, and
prevents the same `(platform, handle)` from posting on two computers at once.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .config import Account, Config, iso, log_event

CONFIG_FILE = "other_computer.json"
CACHE_FILE = "other_computer_cache.json"
GIT_CACHE_DIR = "other-computer-git"

QUIET_REFRESH_SECONDS = 300  # 5 minutes (AC8)
STALE_THRESHOLD_MINUTES = 30  # show age when > 30 minutes (AC8)
MAX_STATUS_BYTES = 10 * 1024 * 1024
GIT_TIMEOUT_S = 25

_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,120}$")
_HANDLE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_IG_RESERVED = frozenset({
    "accounts", "explore", "reels", "reel", "direct", "stories", "p", "tv",
    "about", "legal", "developer", "privacy", "terms", "session", "challenge",
    "oauth", "api", "static", "web",
})
_YT_RESERVED = frozenset({"watch", "shorts", "channel", "feed", "results", "playlist", "live", "studio"})
_TT_RESERVED = frozenset({"login", "signup", "explore", "foryou", "following", "upload", "tiktokstudio", "messages", "tag", "music"})


def _clean_handle(raw: Any) -> str | None:
    s = str(raw or "").strip()
    if s.startswith("@"):
        s = s[1:].strip()
    if not s or not _HANDLE_RE.fullmatch(s):
        return None
    return s


def _norm_handle(raw: Any) -> str:
    h = _clean_handle(raw)
    return h.lower() if h else ""


def _clean_label(raw: Any, default: str = "Other computer") -> str:
    s = " ".join(str(raw or "").split()).strip()
    return s[:60] if s else default


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > MAX_STATUS_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def config_path(cfg: Config) -> Path:
    return cfg.home / CONFIG_FILE


def cache_path(cfg: Config) -> Path:
    return cfg.home / CACHE_FILE


def load_config(cfg: Config) -> dict[str, Any]:
    doc = _read_json_dict(config_path(cfg))
    if not doc:
        return {"source": None, "moved_here": [], "last_attempt_at": None}
    source = doc.get("source")
    if not isinstance(source, dict) or source.get("kind") not in ("git", "folder"):
        source = None
    moved = [m for m in (doc.get("moved_here") or []) if isinstance(m, dict)]
    return {
        "source": source,
        "moved_here": moved,
        "last_attempt_at": doc.get("last_attempt_at") if isinstance(doc.get("last_attempt_at"), str) else None,
    }


def save_config(cfg: Config, doc: dict[str, Any]) -> None:
    _atomic_write_json(config_path(cfg), doc)


def load_cache(cfg: Config) -> dict[str, Any] | None:
    doc = _read_json_dict(cache_path(cfg))
    if not doc or not isinstance(doc.get("status"), dict):
        return None
    return doc


def save_cache(cfg: Config, status: dict[str, Any], fetched_at: datetime) -> None:
    _atomic_write_json(
        cache_path(cfg),
        {
            "fetched_at": iso(fetched_at),
            "status": status,
        },
    )


def validate_source(
    *,
    kind: str,
    name: str,
    url: str | None = None,
    branch: str | None = None,
    path: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    k = str(kind or "").strip().lower()
    if k not in ("git", "folder"):
        return None, "Source kind must be git or folder."
    label = _clean_label(name, default="Other computer")
    if any(ord(c) < 32 for c in label):
        return None, "Computer name contains invalid characters."

    if k == "git":
        u = str(url or "").strip()
        if not u or len(u) > 500 or u.startswith("-") or any(c.isspace() or ord(c) < 32 for c in u):
            return None, "Enter a valid git remote URL."
        br = str(branch or "pc-status").strip() or "pc-status"
        if (
            not _BRANCH_RE.fullmatch(br)
            or br.startswith("-")
            or br.startswith("/")
            or br.endswith("/")
            or ".." in br
            or "//" in br
        ):
            return None, "Enter a valid git branch name."
        return {"kind": "git", "name": label, "url": u, "branch": br}, None

    raw_p = str(path or "").strip()
    if not raw_p or len(raw_p) > 500 or raw_p.startswith("-") or any(ord(c) < 32 for c in raw_p):
        return None, "Enter a valid folder path holding status.json."
    return {"kind": "folder", "name": label, "path": raw_p}, None


def _run_git(args: list[str], cwd: Path, timeout_s: int = GIT_TIMEOUT_S) -> tuple[int, str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "git timed out"
    except FileNotFoundError:
        return 127, "", "git is not installed on this computer"
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)


def _first_error_line(err: str, out: str, fallback: str) -> str:
    for blob in (err, out):
        for line in (blob or "").splitlines():
            clean = line.strip()
            if clean:
                return clean[:200]
    return fallback


def fetch_from_git(
    cfg: Config,
    url: str,
    branch: str,
    git_runner: Callable[[list[str], Path], tuple[int, str, str]] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Fetch status.json from `url` + `branch` into an isolated bare cache repo using the machine's git login."""
    run = git_runner or _run_git
    git_dir = cfg.home / GIT_CACHE_DIR
    git_dir.mkdir(parents=True, exist_ok=True)
    if not (git_dir / "HEAD").is_file():
        rc, out, err = run(["init", "--quiet", "--bare"], git_dir)
        if rc != 0:
            return None, _first_error_line(err, out, "Could not initialize git cache.")

    ref = f"refs/remotes/other/{branch}"
    rc, out, err = run(["fetch", "--quiet", "--depth=1", "--", url, f"+refs/heads/{branch}:{ref}"], git_dir)
    if rc != 0:
        return None, _first_error_line(err, out, f"Could not fetch branch {branch} from git remote.")

    rc, out, err = run(["show", f"{ref}:status.json"], git_dir)
    if rc != 0:
        return None, _first_error_line(err, out, f"Branch {branch} has no status.json.")
    if len(out.encode("utf-8", errors="ignore")) > MAX_STATUS_BYTES:
        return None, "status.json is too large."
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None, "status.json is not valid JSON."
    if not isinstance(data, dict):
        return None, "status.json must be a JSON object."
    return data, None


def fetch_from_folder(folder_path: str) -> tuple[dict[str, Any] | None, str | None]:
    """Read status.json from a synced folder (or direct status.json path)."""
    p = Path(folder_path).expanduser()
    target = p if (p.is_file() and p.suffix.lower() == ".json") else (p / "status.json")
    if not target.is_file():
        return None, "status.json was not found in that folder."
    try:
        if target.stat().st_size > MAX_STATUS_BYTES:
            return None, "status.json is too large."
        data = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None, "status.json is not valid JSON."
    except OSError as e:
        return None, f"Could not read status.json: {e}"
    if not isinstance(data, dict):
        return None, "status.json must be a JSON object."
    return data, None


def _handle_from_url(platform: str, url: Any) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    u = url.strip()
    m_at = re.search(r"/@([A-Za-z0-9._-]{1,64})(?:[/?#]|$)", u)
    if m_at:
        cand = _clean_handle(m_at.group(1))
        if cand:
            low = cand.lower()
            if platform == "youtube" and low not in _YT_RESERVED:
                return cand
            if platform == "tiktok" and low not in _TT_RESERVED:
                return cand
            if platform not in ("youtube", "tiktok"):
                return cand
    if platform == "instagram":
        try:
            parsed = urlparse(u)
            if "instagram.com" in (parsed.netloc or "").lower():
                parts = [seg for seg in (parsed.path or "").split("/") if seg]
                if parts and parts[0].lower() not in _IG_RESERVED:
                    return _clean_handle(parts[0])
        except Exception:  # noqa: BLE001
            pass
    return None


REACH_STATES = ("likely_shadowbanned", "low", "ok", "unknown")


def _reach(raw: Any) -> dict[str, Any] | None:
    """The account's reach as the other computer judged it (RT rules), cut down to the fields the app shows."""
    if not isinstance(raw, dict) or raw.get("state") not in REACH_STATES:
        return None

    def count(v: Any) -> int | float | None:
        ok = isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and 0 <= v < 1e15
        return v if ok else None

    tips = raw.get("suggestions")
    views = raw.get("views")
    return {
        "state": raw["state"],
        "median": count(raw.get("median")),
        "sampled": int(count(raw.get("sampled")) or 0),
        "views": [v for v in views if count(v) is not None][:50] if isinstance(views, list) else [],
        "reason": str(raw.get("reason") or "")[:300],
        "suggestions": [
            {"code": str(t["code"])[:40], "text": str(t["text"])[:300]}
            for t in (tips if isinstance(tips, list) else [])[:6]
            if isinstance(t, dict) and t.get("code") and t.get("text")
        ],
    }


def normalize_status(raw: dict[str, Any], computer_name: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Normalize old or new status.json into (accounts, posts) with backward compatibility (AC6, AC7)."""
    raw_accounts = raw.get("accounts") if isinstance(raw.get("accounts"), list) else []
    raw_plan = raw.get("post_plan") if isinstance(raw.get("post_plan"), list) else []
    raw_today = raw.get("posts_today") if isinstance(raw.get("posts_today"), dict) else {}
    raw_blocks = raw.get("blocks") if isinstance(raw.get("blocks"), list) else []
    raw_posts_full = raw.get("posts") if isinstance(raw.get("posts"), list) and raw.get("posts") else None
    raw_recent = raw.get("recent_posts") if isinstance(raw.get("recent_posts"), list) else []
    source_posts = raw_posts_full if raw_posts_full is not None else raw_recent

    acct_by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def _register(aid: Any) -> str | None:
        s = str(aid or "").strip()
        if not s:
            return None
        if s not in order:
            order.append(s)
        return s

    for item in raw_accounts:
        if isinstance(item, dict):
            aid = _register(item.get("account") or item.get("id"))
            if aid:
                acct_by_id[aid] = item

    plan_by_id: dict[str, dict[str, Any]] = {}
    for item in raw_plan:
        if isinstance(item, dict):
            aid = _register(item.get("account"))
            if aid:
                plan_by_id[aid] = item

    for aid in sorted(raw_today.keys()):
        _register(aid)

    posts_by_id: dict[str, list[dict[str, Any]]] = {}
    for item in source_posts:
        if isinstance(item, dict):
            aid = _register(item.get("account"))
            if aid:
                posts_by_id.setdefault(aid, []).append(item)

    blocks_by_id: dict[str, dict[str, Any]] = {}
    for item in raw_blocks:
        if isinstance(item, dict):
            aid = str(item.get("account") or "").strip()
            if aid and aid not in blocks_by_id:
                blocks_by_id[aid] = item

    paused_global = bool(raw.get("paused"))
    loop_info = raw.get("loop") if isinstance(raw.get("loop"), dict) else {}
    loop_alive = loop_info.get("alive") if isinstance(loop_info.get("alive"), bool) else None

    accounts_out: list[dict[str, Any]] = []
    handle_by_id: dict[str, str | None] = {}

    for aid in order:
        a_doc = acct_by_id.get(aid) or {}
        p_doc = plan_by_id.get(aid) or {}
        my_posts = posts_by_id.get(aid) or []
        blk = blocks_by_id.get(aid)

        platform = str(
            a_doc.get("platform")
            or p_doc.get("platform")
            or next((str(p.get("platform") or "") for p in my_posts if p.get("platform")), "")
        ).strip().lower()

        handle = (
            _clean_handle(a_doc.get("handle"))
            or _clean_handle(p_doc.get("handle"))
            or _handle_from_url(platform, a_doc.get("url"))
            or _handle_from_url(platform, a_doc.get("account_url"))
            or next((h for p in my_posts for h in (_handle_from_url(platform, p.get(k)) for k in ("account_url", "url")) if h), None)
        )
        handle_by_id[aid] = handle

        explicit_inactive = (
            a_doc.get("active") is False
            or a_doc.get("posting") is False
            or p_doc.get("active") is False
            or str(p_doc.get("reason") or "").strip().lower() in ("inactive", "posting off")
        )
        active_on_remote = not explicit_inactive

        state = "connected"
        state_why: str | None = None
        if blk is not None:
            kind = str(blk.get("kind") or blk.get("reason") or "").lower()
            if any(w in kind for w in ("login", "sign", "auth")):
                state = "sign_in_again"
                state_why = f"Needs sign-in on {computer_name}."
            else:
                state = "blocked"
                state_why = str(blk.get("detail") or blk.get("kind") or f"Blocked on {computer_name}.")[:160]
        elif explicit_inactive:
            state = "paused"
            state_why = str(p_doc.get("reason") or f"Paused on {computer_name}.")[:160]
        elif paused_global:
            state = "paused"
            state_why = f"Paused on {computer_name}."
        elif loop_alive is False:
            state = "paused"
            state_why = f"Bot stopped on {computer_name}."

        posts_today: int | None
        if aid in raw_today and isinstance(raw_today[aid], (int, float)):
            posts_today = int(raw_today[aid])
        elif isinstance(raw.get("posts_today"), dict):
            posts_today = 0
        else:
            posts_today = None

        posted_times = [
            str(p.get("posted_at"))
            for p in my_posts
            if isinstance(p.get("posted_at"), str) and p.get("posted_at")
        ]
        last_post_at = max(posted_times) if posted_times else None

        views: int | None = None
        if isinstance(a_doc.get("views"), (int, float)):
            views = int(a_doc["views"])
        else:
            read_views = [int(p["views"]) for p in my_posts if isinstance(p.get("views"), (int, float))]
            if read_views:
                views = sum(read_views)

        posts_count = int(a_doc["posts"]) if isinstance(a_doc.get("posts"), (int, float)) else len(my_posts)

        accounts_out.append({
            "id": aid,
            "platform": platform or "youtube",
            "handle": handle,
            "display_name": f"@{handle}" if handle else aid,
            "computer": computer_name,
            "state": state,
            "state_why": state_why,
            "active_on_remote": active_on_remote,
            "posts_today": posts_today,
            "last_post_at": last_post_at,
            "views": views,
            "posts_count": posts_count,
            "url": a_doc.get("url") if isinstance(a_doc.get("url"), str) else None,
            "read_only": True,
            "reach": _reach(a_doc.get("reach")),
        })

    posts_out: list[dict[str, Any]] = []
    safe_post_keys = (
        "id", "account", "platform", "campaign", "campaign_key", "status", "url", "posted_at",
        "views", "views_at", "est_usd", "paid_usd", "min_views", "need", "error",
        "submission", "submission_ref", "title", "clip_id", "warmup", "market_status",
        "payout_status", "rejection_note", "unpaid", "tried_at", "est_payable_usd", "net_usd",
        "post_url", "prev_views", "views_delta", "likes", "comments", "engagement_pct",
        "engagement_likes_only", "min_engagement_pct", "min_engagement_source",
        "engagement_status", "offline", "read_at", "read_error", "earned_usd",
    )
    for item in source_posts:
        if not isinstance(item, dict):
            continue
        p_out = {k: item[k] for k in safe_post_keys if k in item}
        aid = str(item.get("account") or "").strip()
        if aid and handle_by_id.get(aid):
            p_out["handle"] = handle_by_id[aid]
        p_out["computer"] = computer_name
        p_out["read_only"] = True
        posts_out.append(p_out)

    return accounts_out, posts_out


def _age_minutes(status_time: str | None, fetched_at: str | None, now: datetime) -> int | None:
    dt = _parse_iso(status_time) or _parse_iso(fetched_at)
    if dt is None:
        return None
    delta = (now - dt).total_seconds()
    return max(0, int(delta // 60))


_TOTAL_KEYS = {
    "earnings": ("paid_usd", "est_usd", "views", "views_with_warmups", "posts", "tracked"),
    "money": (
        "approved_net_usd", "approved_posts", "approved_posts_read",
        "pending_net_usd", "pending_posts", "pending_posts_read",
    ),
}
_TOTAL_TIMES = {"earnings": "last_tracked", "money": "synced_at"}


def _totals(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """The other bot's own view and money sums, numbers and read times only. None when it sent none."""
    out: dict[str, Any] = {}
    for part, keys in _TOTAL_KEYS.items():
        doc = raw.get(part) if isinstance(raw, dict) else None
        if not isinstance(doc, dict):
            continue
        row: dict[str, Any] = {}
        for key in keys:
            val = doc.get(key)
            ok = isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val >= 0
            row[key] = val if ok else None
        when = doc.get(_TOTAL_TIMES[part])
        row[_TOTAL_TIMES[part]] = when if isinstance(when, str) and _parse_iso(when) else None
        out[part] = row
    return out or None


def _build_response(
    cfg_doc: dict[str, Any],
    cache_doc: dict[str, Any] | None,
    *,
    now: datetime,
    offline: bool,
    refresh_error: str | None,
    refreshed: bool,
) -> dict[str, Any]:
    source = cfg_doc.get("source")
    if not source:
        return {
            "ok": True,
            "configured": False,
            "source": None,
            "computer": None,
            "status_time": None,
            "fetched_at": None,
            "age_minutes": None,
            "stale": False,
            "offline": False,
            "refreshed": False,
            "refresh_error": None,
            "accounts": [],
            "posts": [],
            "totals": None,
        }

    computer = _clean_label(source.get("name"), default="Other computer")
    raw = cache_doc.get("status") if isinstance(cache_doc, dict) and isinstance(cache_doc.get("status"), dict) else None
    fetched_at = cache_doc.get("fetched_at") if isinstance(cache_doc, dict) else None
    status_time = raw.get("time") if isinstance(raw, dict) and isinstance(raw.get("time"), str) else None
    age_min = _age_minutes(status_time, fetched_at, now)
    stale = age_min is not None and age_min > STALE_THRESHOLD_MINUTES

    if raw is not None:
        accounts, posts = normalize_status(raw, computer)
    else:
        accounts, posts = [], []

    return {
        "ok": True,
        "configured": True,
        "source": source,
        "computer": computer,
        "status_time": status_time,
        "fetched_at": fetched_at,
        "age_minutes": age_min,
        "stale": stale,
        "offline": offline,
        "refreshed": refreshed,
        "refresh_error": refresh_error,
        "accounts": accounts,
        "posts": posts,
        "totals": _totals(raw),
    }


def _fetch_source(
    cfg: Config,
    source: dict[str, Any],
    git_runner: Callable[[list[str], Path], tuple[int, str, str]] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if source.get("kind") == "git":
        return fetch_from_git(cfg, str(source["url"]), str(source.get("branch") or "pc-status"), git_runner=git_runner)
    if source.get("kind") == "folder":
        return fetch_from_folder(str(source["path"]))
    return None, "Unknown other-computer source kind."


def verb_other_computer_status(
    cfg: Config,
    *,
    refresh: bool = False,
    now: datetime | None = None,
    git_runner: Callable[[list[str], Path], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Read accounts and posts from the configured other computer (AC6, AC7, AC8).

    Quiet refresh (refresh=False) fetches at most once every 5 minutes; manual refresh
    (refresh=True) fetches immediately. Offline failures always keep the last cached copy.
    """
    ts = now or datetime.now(timezone.utc)
    cfg_doc = load_config(cfg)
    source = cfg_doc.get("source")
    cache_doc = load_cache(cfg)

    if not source:
        return _build_response(cfg_doc, None, now=ts, offline=False, refresh_error=None, refreshed=False)

    last_attempt = _parse_iso(cfg_doc.get("last_attempt_at"))
    should_fetch = bool(refresh) or cache_doc is None or (
        last_attempt is None or (ts - last_attempt).total_seconds() >= QUIET_REFRESH_SECONDS
    )

    if not should_fetch:
        return _build_response(cfg_doc, cache_doc, now=ts, offline=False, refresh_error=None, refreshed=False)

    cfg_doc["last_attempt_at"] = iso(ts)
    try:
        save_config(cfg, cfg_doc)
    except Exception:  # noqa: BLE001
        pass

    data, err = _fetch_source(cfg, source, git_runner=git_runner)
    if data is not None:
        save_cache(cfg, data, ts)
        cache_doc = {"fetched_at": iso(ts), "status": data}
        return _build_response(cfg_doc, cache_doc, now=ts, offline=False, refresh_error=None, refreshed=True)

    # AC8: never blank cached data on offline / fetch failure.
    log_event(cfg, "other_computer", "warn", f"refresh failed: {err or 'unknown error'}"[:200])
    return _build_response(cfg_doc, cache_doc, now=ts, offline=True, refresh_error=err or "Could not reach other computer.", refreshed=False)


def verb_other_computer_set(
    cfg: Config,
    *,
    kind: str,
    name: str,
    url: str | None = None,
    branch: str | None = None,
    path: str | None = None,
    now: datetime | None = None,
    git_runner: Callable[[list[str], Path], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Configure the other-computer source once and perform an initial fetch (AC6)."""
    source, err = validate_source(kind=kind, name=name, url=url, branch=branch, path=path)
    if source is None:
        return {"ok": False, "code": "bad_args", "error": err or "Invalid source."}

    ts = now or datetime.now(timezone.utc)
    cfg_doc = load_config(cfg)
    prev_source = cfg_doc.get("source")
    source_changed = prev_source != source
    cfg_doc["source"] = source
    cfg_doc["last_attempt_at"] = iso(ts)
    save_config(cfg, cfg_doc)

    # If pointing at a different source, fetch fresh before reusing old cache.
    if source_changed and cache_path(cfg).is_file():
        try:
            cache_path(cfg).unlink()
        except OSError:
            pass

    data, fetch_err = _fetch_source(cfg, source, git_runner=git_runner)
    cache_doc = load_cache(cfg)
    if data is not None:
        save_cache(cfg, data, ts)
        cache_doc = {"fetched_at": iso(ts), "status": data}
        log_event(cfg, "other_computer", "info", "other-computer source configured", kind=source["kind"], computer=source["name"])
        return _build_response(cfg_doc, cache_doc, now=ts, offline=False, refresh_error=None, refreshed=True)

    log_event(cfg, "other_computer", "warn", f"other-computer source saved, initial read failed: {fetch_err}"[:200])
    return _build_response(
        cfg_doc,
        cache_doc,
        now=ts,
        offline=True,
        refresh_error=fetch_err or "Could not read status.json yet.",
        refreshed=False,
    )


def verb_other_computer_clear(cfg: Config) -> dict[str, Any]:
    """Remove the configured other-computer source and its local cache."""
    cfg_doc = load_config(cfg)
    cfg_doc["source"] = None
    cfg_doc["last_attempt_at"] = None
    save_config(cfg, cfg_doc)
    if cache_path(cfg).is_file():
        try:
            cache_path(cfg).unlink()
        except OSError:
            pass
    log_event(cfg, "other_computer", "info", "other-computer source cleared")
    return _build_response(cfg_doc, None, now=datetime.now(timezone.utc), offline=False, refresh_error=None, refreshed=False)


def _moved_here_time(cfg_doc: dict[str, Any], platform: str, norm_handle: str) -> datetime | None:
    plat = platform.lower()
    latest: datetime | None = None
    for entry in cfg_doc.get("moved_here") or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("platform") or "").lower() == plat and _norm_handle(entry.get("handle")) == norm_handle:
            dt = _parse_iso(entry.get("moved_at"))
            if dt is not None and (latest is None or dt > latest):
                latest = dt
    return latest


def conflict_for_account(
    cfg: Config,
    acct: Account,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Return a conflict dict if `(acct.platform, acct.handle)` is active on the other computer (AC9).

    Pure local read (never does network I/O). Stale remote status still counts as active
    until the user explicitly moves the account here (`other-computer-move-here`).
    """
    norm_h = _norm_handle(acct.handle)
    if not norm_h:
        return None
    cfg_doc = load_config(cfg)
    source = cfg_doc.get("source")
    if not source:
        return None
    cache_doc = load_cache(cfg)
    if not cache_doc:
        return None
    raw = cache_doc.get("status")
    if not isinstance(raw, dict):
        return None

    computer = _clean_label(source.get("name"), default="Other computer")
    remote_accounts, _ = normalize_status(raw, computer)
    plat = (acct.platform or "").lower()

    match = next(
        (
            ra for ra in remote_accounts
            if ra.get("active_on_remote")
            and str(ra.get("platform") or "").lower() == plat
            and _norm_handle(ra.get("handle")) == norm_h
        ),
        None,
    )
    if match is None:
        return None

    status_time_str = raw.get("time") if isinstance(raw.get("time"), str) else None
    fetched_at_str = cache_doc.get("fetched_at") if isinstance(cache_doc.get("fetched_at"), str) else None
    t_status = _parse_iso(status_time_str) or _parse_iso(fetched_at_str)
    t_move = _moved_here_time(cfg_doc, plat, norm_h)

    if t_move is not None and (t_status is None or t_status <= t_move):
        return None

    ts = now or datetime.now(timezone.utc)
    age_min = _age_minutes(status_time_str, fetched_at_str, ts)
    stale = age_min is not None and age_min > STALE_THRESHOLD_MINUTES
    reason = f"Active on {computer}. Move this account here before turning posting on."
    return {
        "computer": computer,
        "stale": stale,
        "age_minutes": age_min,
        "status_time": status_time_str,
        "reason": reason,
    }


def verb_other_computer_move_here(
    cfg: Config,
    *,
    account_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Explicitly mark a local account as moved from the other computer so posting can be enabled here (AC9)."""
    acct = cfg.account(account_id)
    if acct is None:
        return {"ok": False, "code": "no_such_account", "error": f"Unknown account: {account_id}."}
    norm_h = _norm_handle(acct.handle)
    if not norm_h:
        return {"ok": False, "code": "no_handle", "error": "This account has no verified username yet."}

    ts = now or datetime.now(timezone.utc)
    cache_doc = load_cache(cfg)
    t_status: datetime | None = None
    if cache_doc and isinstance(cache_doc.get("status"), dict):
        raw = cache_doc["status"]
        t_status = _parse_iso(raw.get("time")) or _parse_iso(cache_doc.get("fetched_at"))
    move_ts = max(ts, t_status) if t_status is not None else ts

    cfg_doc = load_config(cfg)
    plat = acct.platform.lower()
    kept = [
        m for m in (cfg_doc.get("moved_here") or [])
        if not (isinstance(m, dict) and str(m.get("platform") or "").lower() == plat and _norm_handle(m.get("handle")) == norm_h)
    ]
    kept.append({
        "platform": plat,
        "handle": norm_h,
        "moved_at": iso(move_ts),
    })
    cfg_doc["moved_here"] = kept
    save_config(cfg, cfg_doc)
    log_event(cfg, "other_computer", "info", "account moved to this computer", account_id=acct.id, platform=plat, handle=norm_h)
    return {
        "ok": True,
        "account_id": acct.id,
        "platform": plat,
        "handle": _clean_handle(acct.handle),
        "moved_at": iso(move_ts),
    }
