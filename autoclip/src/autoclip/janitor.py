"""Storage janitor: delete what the loop has finished with, keep heavy data on the data drive.

`sweep` is the one entry point (loop, `autoclip clean`). It reads the database to decide what is spent and
deletes only inside the allowed roots (see `allowed_roots`). It never raises, is idempotent, and a file that
cannot be deleted right now (PermissionError, a Windows file in use) is reported in `errors` and retried by the
next sweep.

`free_gb` and `disk_ok` are the disk guard the loop uses to pause downloads and clipping when space runs low.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import db
from .config import Config, iso, log_event

DISK_LOW_KEY = "disk:low"
HYSTERESIS_GB = 2.0  # once low, free space must reach min_free_gb + this before work resumes
NOCLIP_KEEP_DAYS = 14
HOLD_KEEP_H = 72
ACTIVE_UNKNOWN_MTIME_MIN = 60.0  # fail-closed window when ps/PowerShell fails or times out
ACTIVE_MARKER_MAX_AGE_H = 6.0    # leftover *.tmp/*.lock/*.cmd crash markers expire after 6h
POST_GRACE_H = 1.0               # keep spent job until newest file >= 1h old AND >= 1h after post
_REFUSED: set[str] = set()


# ---- tunables ------------------------------------------------------------------------------------

def _num(cfg: Config, name: str, default: float) -> float:
    """Tunable `name`: the Config attribute, or settings[name] when the attribute still has its default."""
    v = getattr(cfg, name, default)
    s = (getattr(cfg, "settings", None) or {}).get(name)
    if s is not None and v == default:
        v = s
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _explicit_publikclip_home(cfg: Config) -> Path | None:
    v: Any = getattr(cfg, "publikclip_home", None)
    if not v:
        v = (getattr(cfg, "settings", None) or {}).get("publikclip_home")
    if not v:
        v = os.environ.get("PUBLIKCLIP_HOME")
    if not v:
        return None
    return Path(os.path.expandvars(str(v))).expanduser()


def _publikclip_home(cfg: Config) -> Path:
    explicit = _explicit_publikclip_home(cfg)
    if explicit is not None:
        return explicit
    return Path.home() / ".publikclip"


def _keep_editable(cfg: Config) -> bool:
    v: Any = getattr(cfg, "keep_editable", True)
    settings = getattr(cfg, "settings", None) or {}
    clips_cfg = settings.get("clips") if isinstance(settings.get("clips"), dict) else {}
    raw = clips_cfg.get("keep_editable") if "keep_editable" in clips_cfg else settings.get("keep_editable")
    if raw is not None and v is True:
        v = raw
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("0", "false", "no", "off")


def _editable_max_gb(cfg: Config) -> float:
    v: Any = getattr(cfg, "editable_max_gb", 20.0)
    settings = getattr(cfg, "settings", None) or {}
    clips_cfg = settings.get("clips") if isinstance(settings.get("clips"), dict) else {}
    raw = clips_cfg.get("editable_max_gb") if "editable_max_gb" in clips_cfg else settings.get("editable_max_gb")
    if raw is not None and v == 20.0:
        v = raw
    try:
        val = float(v)
        return val if val >= 0.0 else 20.0
    except (TypeError, ValueError):
        return 20.0


def job_ingest_media_path(job_dir: Path) -> Path | None:
    """Return the source media_path recorded in `<job_dir>/ingest.json`, or None if missing/unreadable."""
    ing = job_dir / "ingest.json"
    try:
        raw = json.loads(ing.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
    mp = data.get("media_path")
    if not isinstance(mp, str) or not mp.strip():
        return None
    return Path(mp.strip())


_ACTIVE_EXACT_NAMES = frozenset({".editing", ".rendering", "edit.lock", "render.lock"})
_ACTIVE_SUFFIXES = (".tmp", ".lock", ".part", ".rendering")


def _list_active_cmdlines() -> list[str] | None:
    """Return command lines of other live worker processes, or None when unknown (failed or timed out)."""
    skip_pids = {os.getpid()}
    try:
        skip_pids.add(os.getppid())
    except OSError:
        pass
    try:
        if os.name == "nt":
            cp = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 '[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId) $($_.CommandLine)" }'],
                capture_output=True, encoding="utf-8", errors="replace", timeout=3, check=False,
            )
        else:
            cp = subprocess.run(
                ["ps", "-ax", "-o", "pid=,args="],
                capture_output=True, encoding="utf-8", errors="replace", timeout=3, check=False,
            )
        if cp.returncode != 0:
            return None
        out: list[str] = []
        for line in (cp.stdout or "").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2:
                continue
            try:
                if int(parts[0]) in skip_pids:
                    continue
            except ValueError:
                continue
            cmd = parts[1].strip()
            low = cmd.lower()
            # Never match wrapper shells or test runners as active media renders.
            if low.startswith(("bash -c", "/bin/bash -c", "sh -c", "/bin/sh -c", "zsh -c", "/bin/zsh -c")):
                continue
            if "pytest" in low:
                continue
            out.append(cmd)
        return out
    except Exception:  # noqa: BLE001
        return None


def job_is_active(
    job_dir: Path,
    cmdlines: list[str] | None = None,
    *,
    now: datetime | None = None,
) -> bool:
    """True when a job folder is being rendered or edited right now and must never be deleted.

    Marker files count only if modified within ACTIVE_MARKER_MAX_AGE_H (6 hours), so crash
    leftovers do not pin a job forever. When cmdlines is None (process list failed or timed out),
    fails closed: any job whose newest file changed within ACTIVE_UNKNOWN_MTIME_MIN (60 minutes)
    is treated as active.
    """
    now_ts = _now(now).timestamp()
    marker_max_age_s = ACTIVE_MARKER_MAX_AGE_H * 3600.0
    try:
        for base in (job_dir, job_dir / "clips"):
            if not base.is_dir():
                continue
            for entry in base.iterdir():
                low = entry.name.lower()
                is_marker = (
                    low in _ACTIVE_EXACT_NAMES
                    or low.endswith(_ACTIVE_SUFFIXES)
                    or (base.name == "clips" and low.endswith(".cmd"))
                )
                if not is_marker:
                    continue
                try:
                    st = os.lstat(entry)
                except FileNotFoundError:
                    continue
                except OSError:
                    return True
                if (now_ts - st.st_mtime) < marker_max_age_s:
                    return True
    except OSError:
        return True  # cannot inspect safely: treat as active rather than deleting in use

    if cmdlines is None:
        newest = _newest_mtime(job_dir)
        return newest > 0.0 and (now_ts - newest) < ACTIVE_UNKNOWN_MTIME_MIN * 60.0

    if cmdlines:
        jid = job_dir.name
        dir_str = os.path.normcase(str(_resolve(job_dir)))
        sep_hits = (
            os.path.normcase(f"jobs/{jid}"),
            os.path.normcase(f"jobs\\{jid}"),
        )
        for cmd in cmdlines:
            low = os.path.normcase(cmd)
            if dir_str in low or any(h in low for h in sep_hits):
                return True
            if ("publikclip" in low or "ffmpeg" in low) and jid and f" {jid}" in low:
                return True
    return False


OWNER_FILE = "autoclip-home.txt"  # in PUBLIKCLIP_HOME: the AUTOCLIP_HOME whose janitor may delete job folders there


def _saved_env(name: str) -> str | None:
    """The value of an environment variable in the Windows settings of this user or PC: what every shell inherits."""
    try:
        import winreg
    except ImportError:
        return None
    for root, sub in ((winreg.HKEY_CURRENT_USER, "Environment"),
                      (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
        try:
            with winreg.OpenKey(root, sub) as k:
                return str(winreg.QueryValueEx(k, name)[0])
        except OSError:
            continue
    return None


def _same_path(a: Any, b: Any) -> bool:
    norm = lambda p: os.path.normcase(str(_resolve(Path(os.path.expandvars(str(p))).expanduser())))  # noqa: E731
    return norm(a) == norm(b)


def foreign_jobs_reason(cfg: Config, pk: Path, claim: bool = False) -> str | None:
    """Why this run may not delete job folders under `pk`, or None. In order:
    1. OWNER_FILE names the AUTOCLIP_HOME it belongs to: only that home may delete, whatever the variables say.
    2. No owner yet, and `pk` is the PC's saved PUBLIKCLIP_HOME while this run's home is not the saved AUTOCLIP_HOME: a
       scratch run or a test that replaced one variable and inherited the other. Refused.
    3. Otherwise the two were given together. With `claim` this home becomes the owner; when that cannot be written,
       nothing is deleted."""
    if not (pk / "jobs").is_dir():
        return None
    owner = pk / OWNER_FILE
    try:
        named = owner.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        named = ""
    except (OSError, ValueError) as e:
        return f"{owner} cannot be read: {type(e).__name__}"
    if named:
        return None if _same_path(named, cfg.home) else f"{pk} belongs to {named}, not to {cfg.home}"
    saved_pk, saved_home = _saved_env("PUBLIKCLIP_HOME"), _saved_env("AUTOCLIP_HOME")
    if saved_pk and _same_path(saved_pk, pk) and not _same_path(saved_home or Path.home() / ".autoclip", cfg.home):
        return f"{pk} is this PC's own PUBLIKCLIP_HOME, but {cfg.home} is not its AUTOCLIP_HOME"
    if claim:
        try:
            with open(owner, "x", encoding="utf-8") as f:  # never replaces an owner written meanwhile
                f.write(str(_resolve(cfg.home)))
        except OSError as e:
            return f"{owner} cannot be written: {type(e).__name__}"
    return None


def _data_dir(cfg: Config) -> Path:
    return Path(getattr(cfg, "data_dir", None) or cfg.home)


def _now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now if now.tzinfo else now.astimezone()


# ---- safety: allowed roots -----------------------------------------------------------------------

def _resolve(p: Path) -> Path:
    try:
        return p.resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(p))


def allowed_roots(cfg: Config) -> list[Path]:
    """Resolved directories janitor may delete inside (never the roots themselves)."""
    data = _data_dir(cfg)
    roots = [cfg.home / "sources", cfg.home / "clips", cfg.home / "clip_jobs",
             data / "sources", data / "clips", data / "clip_jobs"]
    pk = _publikclip_home(cfg)
    if pk is not None and foreign_jobs_reason(cfg, pk) is None:
        roots.append(pk / "jobs")
    out: list[Path] = []
    for r in roots:
        rr = _resolve(r)
        if rr not in out:
            out.append(rr)
    return out


def _inside(path: Path, roots: list[Path]) -> bool:
    """True when `path`, after resolving (symlinks followed), lies strictly inside one of the roots."""
    rp = _resolve(path)
    return any(root in rp.parents for root in roots)


# ---- results -------------------------------------------------------------------------------------

class _Result:
    def __init__(self) -> None:
        self.deleted: list[str] = []
        self.freed = 0
        self.errors: list[str] = []

    def as_dict(self) -> dict[str, Any]:
        return {"deleted": self.deleted, "freed_bytes": self.freed, "errors": self.errors}


def _dir_size(p: Path) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(p):
            for f in files:
                try:
                    total += os.lstat(os.path.join(root, f)).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _delete_file(path_str: str, roots: list[Path], res: _Result, dry_run: bool) -> bool:
    """Delete one file. True when it is gone afterwards (or already was), False when skipped or failed."""
    if not path_str:
        return True
    p = Path(path_str)
    if not _inside(p, roots):
        res.errors.append(f"refused, outside the allowed roots: {path_str}")
        return False
    try:
        entry = p.lstat()
        if stat.S_ISDIR(entry.st_mode):
            res.errors.append(f"not a file: {path_str}")
            return False
        if not dry_run:
            p.unlink()
        res.deleted.append(str(p))
        res.freed += entry.st_size
        return True
    except FileNotFoundError:
        return True
    except OSError as e:  # PermissionError, a Windows file in use: retried next sweep
        res.errors.append(f"could not delete {path_str}: {e!r}")
        return False


def _delete_tree(path: Path, roots: list[Path], res: _Result, dry_run: bool) -> bool:
    if not _inside(path, roots):
        res.errors.append(f"refused, outside the allowed roots: {path}")
        return False
    try:
        if not os.path.lexists(path):
            return True
        if path.is_symlink() or not path.is_dir():
            return _delete_file(str(path), roots, res, dry_run)
        size = _dir_size(path)
        if not dry_run:
            failed: list[str] = []
            _rmtree(path, failed)
            if failed or path.exists():
                res.errors.append(f"could not delete {path}: {failed[0] if failed else 'still present'}")
                return False
        res.deleted.append(str(path))
        res.freed += size
        return True
    except OSError as e:
        res.errors.append(f"could not delete {path}: {e!r}")
        return False


def _rmtree(path: Path, failed: list[str]) -> None:
    """Remove a tree bottom up, collecting failures (Windows keeps files in use locked) instead of stopping."""
    for root, dirs, files in os.walk(path, topdown=False):
        for f in files:
            fp = os.path.join(root, f)
            try:
                os.unlink(fp)
            except FileNotFoundError:
                pass
            except OSError as e:
                try:  # a read-only file on Windows: clear the flag and retry once
                    os.chmod(fp, 0o666)
                    os.unlink(fp)
                except OSError:
                    failed.append(f"{fp}: {e!r}")
        for d in dirs:
            dp = os.path.join(root, d)
            try:
                if os.path.islink(dp):
                    os.unlink(dp)
                else:
                    os.rmdir(dp)
            except FileNotFoundError:
                pass
            except OSError as e:
                failed.append(f"{dp}: {e!r}")
    try:
        os.rmdir(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        failed.append(f"{path}: {e!r}")


# ---- rules ---------------------------------------------------------------------------------------

def _parse_time(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _clip_files(clip_path: str) -> list[str]:
    if not clip_path:
        return []
    from .post.cover import cover_path_for

    return [clip_path, str(Path(clip_path).with_suffix(".evidence.json")), str(cover_path_for(clip_path))]


def _noclip_spent(conn: sqlite3.Connection, sha: str, now: datetime, dry_run: bool) -> bool:
    """True once a noclip source's retry is used or its verdict is at least 14 days old."""
    raw = db.kv_get(conn, f"noclip_meta:{sha}")
    meta: dict[str, Any] | None = None
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                meta = parsed
        except ValueError:
            pass
    if meta is None:
        if not dry_run:
            db.kv_set(conn, f"noclip_meta:{sha}",
                      json.dumps({"counts": {}, "engine_head": "", "retries": 0, "ts": iso(now)}, sort_keys=True))
        return False
    try:
        retries = int(meta.get("retries", 0) or 0)
    except (TypeError, ValueError):
        retries = 0
    if retries >= 1:
        return True
    ts = _parse_time(meta.get("ts"))
    if ts is None:
        if not dry_run:
            db.kv_set(conn, f"noclip_meta:{sha}",
                      json.dumps({**meta, "retries": 0, "ts": iso(now)}, sort_keys=True))
        return False
    return now - ts >= timedelta(days=NOCLIP_KEEP_DAYS)


def _rule_sources(conn: sqlite3.Connection, cfg: Config, now: datetime, roots: list[Path], res: _Result,
                  dry_run: bool, protected_shas: set[str] | None = None,
                  protected_paths: set[str] | None = None) -> None:
    """Rules a and c: spent source footage, then its clip work dir.

    When `clips.keep_editable` is enabled, any source still needed by a surviving kept editable job
    (matched by `source_sha256` or resolved `ingest.json` `media_path`) is preserved.
    """
    prot_shas = protected_shas or set()
    prot_paths = protected_paths or set()
    done_campaigns = {r["id"] for r in conn.execute("SELECT id FROM campaigns WHERE status='done'").fetchall()}
    clipped = {r["s"] for r in conn.execute("SELECT DISTINCT source_sha256 s FROM clips").fetchall()}
    data = _data_dir(cfg)
    for row in conn.execute("SELECT sha256, campaign_id, path FROM sources").fetchall():
        sha = row["sha256"] or ""
        path_str = row["path"] or ""
        if sha and sha in prot_shas:
            continue
        if path_str and os.path.normcase(str(_resolve(Path(path_str)))) in prot_paths:
            continue
        spent = (sha in clipped or db.kv_get(conn, f"nospeech:{sha}") is not None
                 or row["campaign_id"] in done_campaigns
                 or (db.kv_get(conn, f"noclip:{sha}") is not None and _noclip_spent(conn, sha, now, dry_run)))
        if not spent:
            continue
        gone = _delete_file(path_str, roots, res, dry_run)
        if not gone or len(sha) < 1:
            continue
        for jobs in dict.fromkeys([data / "clip_jobs", cfg.home / "clip_jobs"]):
            _delete_tree(jobs / sha[:16], roots, res, dry_run)


def _hold_live(conn: sqlite3.Connection, clip_id: str, created_at: Any, now: datetime) -> bool:
    """True while clip_hold:<id> exists and its ts (or clip created_at if ts is unreadable) is within HOLD_KEEP_H."""
    kv_row = conn.execute("SELECT value FROM kv WHERE key=?", (f"{db.CLIP_HOLD_PREFIX}{clip_id}",)).fetchone()
    if kv_row is None:
        return False
    ts: datetime | None = None
    try:
        parsed = json.loads(kv_row["value"])
        if isinstance(parsed, dict) and isinstance(parsed.get("ts"), str):
            ts = _parse_time(parsed.get("ts"))
    except (TypeError, ValueError):
        pass
    if ts is None:
        ts = _parse_time(created_at)
    if ts is None:
        return True
    return now - ts < timedelta(hours=HOLD_KEEP_H)


def _rule_clips(conn: sqlite3.Connection, cfg: Config, now: datetime, roots: list[Path], res: _Result,
                dry_run: bool) -> None:
    """Rule b: clip files (and their evidence sidecars) that nothing needs any more."""
    keep_for = timedelta(hours=_num(cfg, "clip_retention_h", 6.0))
    done_campaigns = {r["id"] for r in conn.execute("SELECT id FROM campaigns WHERE status='done'").fetchall()}
    for row in conn.execute("SELECT id, campaign_id, path, status, created_at FROM clips").fetchall():
        status = row["status"]
        if status == "excluded":
            if _hold_live(conn, row["id"], row["created_at"], now):
                continue
        elif status == "failed":
            pass
        elif status == "posted":
            times = [_parse_time(r["posted_at"]) for r in conn.execute(
                "SELECT posted_at FROM posts WHERE clip_id=? AND status='published'", (row["id"],)).fetchall()]
            times = [t for t in times if t is not None]
            if not times or now - max(times) <= keep_for:
                continue
        elif status == "ready" and row["campaign_id"] in done_campaigns:
            pass
        else:
            continue  # ready in a live campaign, posting, or anything unknown: never deleted
        for f in _clip_files(row["path"] or ""):
            _delete_file(f, roots, res, dry_run)


def _newest_mtime(p: Path) -> float:
    newest = 0.0
    try:
        newest = os.lstat(p).st_mtime
    except OSError:
        pass
    for root, dirs, files in os.walk(p):
        for name in [*dirs, *files]:
            try:
                newest = max(newest, os.lstat(os.path.join(root, name)).st_mtime)
            except OSError:
                pass
    return newest


def _row_job_id(row: sqlite3.Row) -> str | None:
    try:
        jid = row["job_id"]
    except (IndexError, KeyError):
        jid = None
    if jid:
        s = str(jid).strip()
        if s:
            return s
    raw = row["json"] if "json" in row.keys() else None
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("job_id"):
                s = str(parsed["job_id"]).strip()
                if s:
                    return s
        except ValueError:
            pass
    return None


def _clip_is_editable_row(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    done_campaigns: set[str],
    published_clips: set[str],
    now: datetime,
) -> bool:
    """True when a clip row is not posted, dropped, failed, or expired."""
    cid = str(row["id"] or "")
    if cid in published_clips:
        return False
    status = str(row["status"] or "")
    camp_id = str(row["campaign_id"] or "")
    if camp_id and camp_id in done_campaigns:
        return False
    if status in ("ready", "posting"):
        return True
    if status == "excluded":
        return _hold_live(conn, cid, row["created_at"], now)
    return False


def _safe_free_gb(cfg: Config) -> float | None:
    try:
        return free_gb(cfg)
    except OSError:
        return None


def _file_size(p: Path) -> int:
    try:
        return os.lstat(p).st_size if p.is_file() else 0
    except OSError:
        return 0


def _rule_publikclip_jobs(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime,
    roots: list[Path],
    res: _Result,
    dry_run: bool,
) -> tuple[set[str], set[str], set[str]]:
    """Rule d + editable-job lifecycle + bot job ownership (AB13-AB15, AB20).

    Only job folders created by this bot (recorded in `bot_jobs` when the pipeline prints its `job`
    event, or referenced by a row in `clips`) are ever deleted, counted in `editable_max_gb`, or have
    their source videos evicted. User-made Studio jobs and old unrecorded leftovers are left untouched.
    Applies to both explicitly configured PUBLIKCLIP_HOME and the default `~/.publikclip/jobs`,
    always gated by `foreign_jobs_reason`.
    """
    explicit_pk = _explicit_publikclip_home(cfg)
    pk = explicit_pk if explicit_pk is not None else (Path.home() / ".publikclip")
    jobs = pk / "jobs"
    if not jobs.is_dir():
        return set(), set(), set()

    done_campaigns = {r["id"] for r in conn.execute("SELECT id FROM campaigns WHERE status='done'").fetchall()}
    published_clips: set[str] = set()
    published_times_by_clip: dict[str, list[datetime]] = {}
    for prow in conn.execute("SELECT clip_id, posted_at FROM posts WHERE status='published'").fetchall():
        cid = str(prow["clip_id"] or "")
        if not cid:
            continue
        published_clips.add(cid)
        pt = _parse_time(prow["posted_at"])
        if pt is not None:
            published_times_by_clip.setdefault(cid, []).append(pt)

    bot_recorded = db.bot_job_ids(conn)
    all_tracked: set[str] = set()
    tracked_rows_by_job: dict[str, list[sqlite3.Row]] = {}
    editable_by_job: dict[str, list[sqlite3.Row]] = {}
    for crow in conn.execute(
        "SELECT id, campaign_id, source_sha256, path, status, created_at, job_id, json FROM clips"
    ).fetchall():
        jid = _row_job_id(crow)
        if not jid:
            continue
        all_tracked.add(jid)
        tracked_rows_by_job.setdefault(jid, []).append(crow)
        if _clip_is_editable_row(conn, crow, done_campaigns, published_clips, now):
            editable_by_job.setdefault(jid, []).append(crow)

    owned_jobs = bot_recorded | all_tracked

    try:
        children = sorted(c for c in jobs.iterdir() if c.is_dir() and not c.is_symlink())
    except OSError:
        return set(), set(), set()

    owned_children = [c for c in children if c.name in owned_jobs]

    # When falling back to default ~/.publikclip with no bot-owned folders present, check for an
    # existing foreign owner without claiming OWNER_FILE for an empty/unrelated run.
    if explicit_pk is None and not owned_children:
        if why := foreign_jobs_reason(cfg, pk, claim=False):
            if str(pk) not in _REFUSED:
                _REFUSED.add(str(pk))
                log_event(cfg, "janitor", "warn", "job folders left alone", why=why)
        return set(), set(), set()

    if why := foreign_jobs_reason(cfg, pk, claim=not dry_run):
        if str(pk) not in _REFUSED:  # once per process: a scratch run is meant to be refused
            _REFUSED.add(str(pk))
            log_event(cfg, "janitor", "warn", "job folders left alone", why=why)
        return set(), set(), set()

    if not owned_children:
        return set(), set(), set()

    def _job_post_grace_active(jid: str, mtime: float) -> bool:
        """Keep a spent job folder until its newest file is >= 1h old AND >= 1h after the latest post."""
        grace_s = POST_GRACE_H * 3600.0
        if mtime > 0.0 and (now.timestamp() - mtime) < grace_s:
            return True
        post_times: list[datetime] = []
        for r in tracked_rows_by_job.get(jid) or []:
            post_times.extend(published_times_by_clip.get(str(r["id"] or ""), []))
        if post_times and (now - max(post_times)) < timedelta(hours=POST_GRACE_H):
            return True
        return False

    keep_ed = _keep_editable(cfg)
    cutoff = now.timestamp() - _num(cfg, "job_retention_h", 24.0) * 3600
    cmdlines = _list_active_cmdlines()

    if not keep_ed:
        for child in owned_children:
            if job_is_active(child, cmdlines, now=now):
                continue
            mtime = _newest_mtime(child)
            if mtime < cutoff and not _job_post_grace_active(child.name, mtime):
                _delete_tree(child, roots, res, dry_run)
        return set(), set(), set()

    source_path_by_sha: dict[str, Path] = {}
    for srow in conn.execute("SELECT sha256, path FROM sources").fetchall():
        if srow["sha256"] and srow["path"]:
            source_path_by_sha[str(srow["sha256"])] = Path(str(srow["path"]))

    def _collect_sources(child: Path, rows: list[sqlite3.Row] | None) -> tuple[set[str], set[Path]]:
        shas = {str(r["source_sha256"] or "") for r in (rows or []) if r["source_sha256"]}
        src_paths: set[Path] = {source_path_by_sha[s] for s in shas if s in source_path_by_sha}
        mp = job_ingest_media_path(child)
        if mp is not None:
            src_paths.add(mp)
        return shas, src_paths

    kept_active: list[dict[str, Any]] = []
    evictable: list[dict[str, Any]] = []
    extra_prot_shas: set[str] = set()
    extra_prot_paths: set[str] = set()

    for child in owned_children:
        jid = child.name
        is_active = job_is_active(child, cmdlines, now=now)
        rows = editable_by_job.get(jid)

        if is_active:
            if rows:
                shas, src_paths = _collect_sources(child, rows)
                kept_active.append({
                    "job_id": jid, "dir": child, "job_bytes": _dir_size(child),
                    "shas": shas, "src_paths": src_paths,
                })
            else:
                shas, src_paths = _collect_sources(child, tracked_rows_by_job.get(jid))
                extra_prot_shas.update(shas)
                for sp in src_paths:
                    extra_prot_paths.add(os.path.normcase(str(_resolve(sp))))
            continue  # active job is never deleted

        if rows:
            shas, src_paths = _collect_sources(child, rows)
            created_ts = []
            for r in rows:
                t = _parse_time(r["created_at"])
                if t is not None:
                    created_ts.append(t.timestamp())
            mtime = _newest_mtime(child)
            age_key = (min(created_ts) if created_ts else mtime, mtime, jid)
            evictable.append({
                "job_id": jid, "dir": child, "job_bytes": _dir_size(child),
                "shas": shas, "src_paths": src_paths, "age_key": age_key,
            })
        elif jid in all_tracked:
            mtime = _newest_mtime(child)
            if _job_post_grace_active(jid, mtime):
                shas, src_paths = _collect_sources(child, tracked_rows_by_job.get(jid))
                extra_prot_shas.update(shas)
                for sp in src_paths:
                    extra_prot_paths.add(os.path.normcase(str(_resolve(sp))))
            else:
                _delete_tree(child, roots, res, dry_run)
        else:
            # Bot-owned job with no clip rows (e.g. failed run): wait job_retention_h for debugging.
            if _newest_mtime(child) < cutoff:
                _delete_tree(child, roots, res, dry_run)

    evictable.sort(key=lambda item: item["age_key"])

    def _source_sizes(items: list[dict[str, Any]]) -> dict[str, tuple[Path, int]]:
        out: dict[str, tuple[Path, int]] = {}
        for it in items:
            for sp in it["src_paths"]:
                key = os.path.normcase(str(_resolve(sp)))
                if key not in out and sp.is_file():
                    out[key] = (sp, _file_size(sp))
        return out

    def _total_editable_bytes(items: list[dict[str, Any]]) -> int:
        jb = sum(it["job_bytes"] for it in items)
        sb = sum(sz for _p, sz in _source_sizes(items).values())
        return jb + sb

    cap_bytes = max(0.0, _editable_max_gb(cfg)) * 1e9
    min_free = _num(cfg, "min_free_gb", 15.0)
    initial_free = _safe_free_gb(cfg)
    freed_here = 0
    evicted_paths: set[str] = set()

    surviving_evictable = list(evictable)
    idx = 0
    while idx < len(surviving_evictable):
        current_items = kept_active + surviving_evictable[idx:]
        total_bytes = _total_editable_bytes(current_items)
        over_cap = total_bytes > cap_bytes

        below_floor = False
        if initial_free is not None:
            if dry_run:
                eff_free = initial_free + (freed_here / 1e9)
            else:
                live_free = _safe_free_gb(cfg)
                if live_free is None:
                    eff_free = initial_free + (freed_here / 1e9)
                elif freed_here > 0 and live_free == initial_free:
                    eff_free = initial_free + (freed_here / 1e9)
                else:
                    eff_free = live_free
            below_floor = eff_free < min_free

        if not over_cap and not below_floor:
            break

        victim = surviving_evictable[idx]
        idx += 1
        gone = _delete_tree(victim["dir"], roots, res, dry_run)
        if not gone:
            # Windows file in use: keep it accounted for and try the next oldest job.
            kept_active.append(victim)
            continue
        freed_here += victim["job_bytes"]

        # If no remaining surviving job still needs victim's source file(s), delete them now too.
        remaining_items = kept_active + surviving_evictable[idx:]
        still_used_keys = set(extra_prot_paths) | {
            os.path.normcase(str(_resolve(sp)))
            for it in remaining_items for sp in it["src_paths"]
        }
        still_used_shas = set(extra_prot_shas) | {s for it in remaining_items for s in it["shas"]}
        for sp in victim["src_paths"]:
            key = os.path.normcase(str(_resolve(sp)))
            if key in still_used_keys:
                continue
            if _inside(sp, roots) and sp.is_file():
                sz = _file_size(sp)
                if _delete_file(str(sp), roots, res, dry_run):
                    freed_here += sz
                    evicted_paths.add(key)
        # Also remove work dirs for exclusively-used shas when source is gone
        data = _data_dir(cfg)
        for sha in victim["shas"]:
            if sha and sha not in still_used_shas:
                for jobs_root in dict.fromkeys([data / "clip_jobs", cfg.home / "clip_jobs"]):
                    _delete_tree(jobs_root / sha[:16], roots, res, dry_run)

    final_kept = kept_active + surviving_evictable[idx:]
    prot_shas: set[str] = set(extra_prot_shas)
    prot_paths: set[str] = set(extra_prot_paths)
    for it in final_kept:
        prot_shas.update(it["shas"])
        for sp in it["src_paths"]:
            prot_paths.add(os.path.normcase(str(_resolve(sp))))
    return prot_shas, prot_paths, evicted_paths


def _rule_rotate_logs(cfg: Config, dry_run: bool, res: _Result) -> None:
    """Rule e: logs/*.jsonl above log_max_mb becomes <name>.jsonl.1 (an older .1 is replaced). Not counted as deleted."""
    limit = _num(cfg, "log_max_mb", 50.0) * 1024 * 1024
    try:
        logs = sorted(cfg.logs_dir.glob("*.jsonl"))
    except OSError:
        return
    for f in logs:
        try:
            if f.stat().st_size <= limit:
                continue
            if not dry_run:
                os.replace(f, f.with_name(f.name + ".1"))
        except OSError as e:  # the loop holds the log open on Windows: retried next sweep
            res.errors.append(f"could not rotate {f}: {e!r}")


def _rule_empty_dirs(cfg: Config, dry_run: bool, res: _Result) -> None:
    """Rule f: empty campaign subfolders under sources_dir and clips_dir (the roots stay)."""
    for base in dict.fromkeys([cfg.sources_dir, cfg.clips_dir, cfg.home / "sources", cfg.home / "clips"]):
        try:
            if not base.is_dir():
                continue
            kids = [c for c in base.iterdir() if c.is_dir() and not c.is_symlink()]
        except OSError:
            continue
        for d in kids:
            try:
                if any(True for _ in d.iterdir()):
                    continue
                if not dry_run:
                    d.rmdir()
            except OSError:
                pass  # not empty any more, or locked: leave it


def sweep(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None, dry_run: bool = False) -> dict:
    """Delete finished data. Returns {"deleted": [paths], "freed_bytes": int, "errors": [str]}. Never raises.
    With dry_run nothing is touched and `deleted` lists what would be."""
    res = _Result()
    try:
        from .appbridge import retry_profile_deletions

        now = _now(now)
        roots = allowed_roots(cfg)
        protected: list[tuple[set[str], set[str], set[str]]] = [(set(), set(), set())]

        def _step_jobs() -> None:
            protected[0] = _rule_publikclip_jobs(conn, cfg, now, roots, res, dry_run)

        steps = (
            _step_jobs,
            lambda: None if dry_run else retry_profile_deletions(cfg),
            lambda: _rule_sources(conn, cfg, now, roots, res, dry_run,
                                  protected_shas=protected[0][0],
                                  protected_paths=protected[0][1] | protected[0][2]),
            lambda: _rule_clips(conn, cfg, now, roots, res, dry_run),
            lambda: _rule_rotate_logs(cfg, dry_run, res),
            lambda: _rule_empty_dirs(cfg, dry_run, res),
        )
        for step in steps:
            try:
                step()
            except Exception as e:  # noqa: BLE001  (one rule failing never stops the others)
                res.errors.append(f"janitor step failed: {e!r}")
    except Exception as e:  # noqa: BLE001
        res.errors.append(f"janitor failed: {e!r}")
    return res.as_dict()


# ---- disk guard ----------------------------------------------------------------------------------

def _existing_parent(p: Path) -> Path:
    q = p
    for _ in range(64):
        if q.exists():
            return q
        if q.parent == q:
            break
        q = q.parent
    return q


def free_gb(cfg: Config) -> float:
    """Free space in GB (1e9 bytes) on the drive that holds data_dir."""
    return shutil.disk_usage(str(_existing_parent(_data_dir(cfg)))).free / 1e9


def drive_name(cfg: Config) -> str:
    """The drive of data_dir for messages: `D:` on Windows, the mount-ish top folder elsewhere."""
    p = _data_dir(cfg)
    return p.drive or str(p.anchor or p)


def disk_ok(conn: sqlite3.Connection, cfg: Config) -> bool:
    """False when free space is below min_free_gb. Once low it stays False until min_free_gb + 2 GB is free."""
    try:
        free = free_gb(cfg)
    except OSError:
        return True  # cannot tell: never block the loop on a failed probe
    need = _num(cfg, "min_free_gb", 15.0)
    low = db.kv_get(conn, DISK_LOW_KEY) == "1"
    if low:
        if free >= need + HYSTERESIS_GB:
            _clear_low(conn)
            return True
        return False
    if free < need:
        db.kv_set(conn, DISK_LOW_KEY, "1")
        return False
    return True


def _clear_low(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM kv WHERE key=?", (DISK_LOW_KEY,))
    conn.commit()
