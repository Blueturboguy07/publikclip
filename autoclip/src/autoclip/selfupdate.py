"""Loop self-update: a small supervisor restarts the worker on new code, and the worker notices new code.

`autoclip loop` runs `python -m autoclip loop-worker <flags>` as a child. The worker fetches the ops repo and the
engine repo every `update_check_min` minutes. When upstream has commits HEAD lacks, it stops starting heavy work,
lets the running job finish, and exits with UPDATE_EXIT (75). The supervisor then runs `git pull --ff-only` in each
repo, `uv sync` (best effort), and starts a new child. Any other child exit code is passed through unchanged.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import sysconfig
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from . import boundrun, db
from .config import Config, iso, log_event

STAGE = "update"
UPDATE_EXIT = 75
GIT_TIMEOUT_S = 120.0  # a pull also writes files: killed at 60 s on a busy disk it left a lock (2026-12-30)
UV_TIMEOUT_S = 900
TIGHT_EXITS = 3  # more than this many UPDATE_EXITs ...
TIGHT_WINDOW_S = 600.0  # ... within this window means: wait this long before the next start
TIGHT_WAIT_S = 600.0
LAST_CHECK = "update:last_check"



def _run(argv: Sequence[str], cwd: Path, timeout_s: float, env: dict[str, str] | None = None,
         binary: bool = False) -> tuple[int, Any, str]:
    """Run a command: (returncode, stdout, stderr). Text mode by default; `binary` returns stdout as exact bytes (no
    newline translation, no decoding), stderr stays text. Never raises."""
    empty: Any = b"" if binary else ""
    try:
        cp = boundrun.run(argv, timeout=timeout_s, cwd=str(cwd), env=env, text=not binary)
        err = cp.stderr or b""
        return cp.returncode, cp.stdout or empty, err if isinstance(err, str) else err.decode("utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return 124, empty, f"timed out after {timeout_s:.0f}s"
    except OSError as e:
        return 127, empty, str(e)


def default_git(args: Sequence[str], cwd: Path, timeout_s: float | None = None,
                binary: bool = False) -> tuple[int, Any, str]:
    """The real `git <args>` in `cwd`: (returncode, stdout, stderr), 120 s timeout (or `timeout_s`), never prompts
    (a credential prompt fails fast), never raises. With `binary=True` stdout is the exact bytes git wrote (see
    `default_git_bytes`); the default text path is unchanged."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    return _run(["git", *args], Path(cwd), GIT_TIMEOUT_S if timeout_s is None else timeout_s, env, binary=binary)


def default_git_bytes(args: Sequence[str], cwd: Path, timeout_s: float | None = None) -> tuple[int, bytes, str]:
    """`default_git` with stdout as exact bytes: (returncode, stdout bytes, stderr text). Used where a content hash must
    match the committed bytes (no CRLF translation, no decoding)."""
    return default_git(args, cwd, timeout_s, binary=True)


def default_run_cmd(argv: Sequence[str], cwd: Path) -> tuple[int, str, str]:
    """Run a command (used for `uv sync`): (returncode, stdout, stderr), never raises."""
    return _run(argv, Path(cwd), UV_TIMEOUT_S)


def _git(git: Callable | None) -> Callable:
    return git or default_git


def _first_line(*texts: str) -> str:
    for t in texts:
        for line in (t or "").splitlines():
            if line.strip():
                return line.strip()
    return ""


SYNC_ERROR_MAX = 300
_SYNC_TOLD: set[tuple[str, str]] = set()  # fallback memory when pull_all is not given the supervisor's `told` set


def _sync_error_line(err: str, out: str, code: int) -> str:
    """The failure line of `uv sync`: the first output line (stderr, then stdout) that starts with "error:", else the
    first non-empty stderr line, else the first non-empty stdout line, else "exit <code>"; at most 300 characters.
    (uv prints "Resolved 30 packages in 3ms" before the real error, so the first line alone is misleading.)"""
    lines = (err or "").splitlines() + (out or "").splitlines()
    for ln in lines:
        if ln.lstrip().lower().startswith("error:"):
            return ln.strip()[:SYNC_ERROR_MAX]
    text = _first_line(err) or _first_line(out) or f"exit {code}"
    return text[:SYNC_ERROR_MAX]


def _git_error_line(err: str, out: str) -> str:
    """The real failure line of a git command: the first stderr line starting with fatal:, error: or hint:, else the
    last non-empty stderr line (git's progress lines come first), else the first stdout line."""
    lines = [ln.strip() for ln in (err or "").splitlines() if ln.strip()]
    for ln in lines:
        if ln.startswith(("fatal:", "error:", "hint:")):
            return ln
    if lines:
        return lines[-1]
    return _first_line(out)


def ops_root() -> Path:
    """The git repo that holds this autoclip package (nearest parent with a .git, else the usual layout)."""
    here = Path(__file__).resolve()
    for p in here.parents:
        if (p / ".git").exists():
            return p
    return here.parents[3]


def ops_autoclip_dir() -> Path:
    """The directory with pyproject.toml and uv.lock (where `uv sync` runs)."""
    return Path(__file__).resolve().parents[2]


def repos(cfg: Config) -> list[Path]:
    """The ops repo root (when it has a .git), plus the engine repo (publikclip_repo) when it has a .git."""
    out: list[Path] = []
    ops = ops_root()
    try:
        if (ops / ".git").exists():
            out.append(ops)
    except OSError:
        pass
    eng = getattr(cfg, "publikclip_repo", None)
    if eng:
        eng = Path(eng)
        try:
            if (eng / ".git").exists() and all(eng.resolve() != r.resolve() for r in out):
                out.append(eng)
        except OSError:
            pass
    return out


def split_repos(cfg: Config) -> tuple[Path | None, Path | None]:
    """(ops repo, engine repo) of `repos(cfg)`. The bot inside the app has no ops .git, then the only entry is the engine."""
    rs = repos(cfg)
    if len(rs) > 1:
        return rs[0], rs[1]
    if not rs:
        return None, None
    eng = getattr(cfg, "publikclip_repo", None)
    if eng and Path(eng) == Path(rs[0]) and Path(eng).resolve() != ops_root().resolve():
        return None, rs[0]
    return rs[0], None


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _upstream_sha(git: Callable, repo: Path) -> str:
    try:
        rc, out, _ = git(["rev-parse", "@{u}"], repo)
    except Exception:  # noqa: BLE001
        return ""
    return out.strip() if rc == 0 else ""


def _head_sha(git: Callable, repo: Path) -> str:
    try:
        rc, out, _ = git(["rev-parse", "HEAD"], repo)
    except Exception:  # noqa: BLE001
        return ""
    return out.strip() if rc == 0 else ""


def _upstream_target(git: Callable, repo: Path) -> tuple[str, str] | None:
    """(remote, branch) for the checked-out branch's upstream, or None when detached or unconfigured."""
    rc, out, _ = git(["symbolic-ref", "--quiet", "--short", "HEAD"], repo)
    branch = out.strip() if rc == 0 else ""
    if not branch:
        return None
    rc, out, _ = git(["config", "--get", f"branch.{branch}.remote"], repo)
    remote = out.strip() if rc == 0 else ""
    if not remote:
        return None
    rc, out, _ = git(["config", "--get", f"branch.{branch}.merge"], repo)
    merge = out.strip() if rc == 0 else ""
    upstream_branch = merge.removeprefix("refs/heads/")
    if not upstream_branch:
        return None
    return remote, upstream_branch


def ops_head(git: Callable | None = None) -> str:
    """The ops repo's current HEAD sha ("" when git cannot say). Never raises."""
    try:
        return _head_sha(_git(git), ops_root())
    except Exception:  # noqa: BLE001
        return ""


def engine_head(cfg: Config, git: Callable | None = None) -> str:
    """The engine repo's current HEAD sha ("" when it is not a git checkout or git cannot say). Never raises."""
    try:
        eng = split_repos(cfg)[1]
        return _head_sha(_git(git), eng) if eng else ""
    except Exception:  # noqa: BLE001
        return ""


def _start_key(repo: Path) -> str:
    return f"update:start_head:{repo}"


def record_start_heads(conn: Any, cfg: Config, git: Callable | None = None) -> dict[str, str]:
    """Store each repo's current HEAD sha (kv update:start_head:<repo>) as the code this worker runs. A git failure
    stores nothing for that repo; never raises. Returns {repo: sha} of what was stored."""
    if os.environ.get("AUTOCLIP_NO_SYNC") == "1":
        return {}
    run = _git(git)
    stored: dict[str, str] = {}
    try:
        repo_list = repos(cfg)
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "warn", "could not list repos", error=repr(e))
        return stored
    for repo in repo_list:
        try:
            sha = _head_sha(run, repo)
            if sha:
                db.kv_set(conn, _start_key(repo), sha)
                stored[str(repo)] = sha
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "warn", "could not record start head", repo=str(repo), error=repr(e))
    return stored


def check_for_update(conn: Any, cfg: Config, now: datetime | None = None, git: Callable | None = None) -> list[str]:
    """Repos whose upstream has commits HEAD lacks, or whose HEAD differs from the head recorded at worker start
    (something else pulled new code). Empty when not due, disabled (update_check_min 0) or nothing new.
    Fetch errors are logged at warn level and ignored. Stores kv update:last_check when it really checked."""
    if os.environ.get("AUTOCLIP_NO_SYNC") == "1":
        return []
    try:
        every_min = float(getattr(cfg, "update_check_min", 10.0))
    except (TypeError, ValueError):
        every_min = 10.0
    if every_min <= 0:
        return []
    now = now or datetime.now(timezone.utc)
    last = db.kv_time(conn, LAST_CHECK)
    if last is not None and now - _aware(last) < timedelta(minutes=every_min):
        return []
    db.kv_set(conn, LAST_CHECK, iso(now))
    run = _git(git)
    found: list[str] = []
    for repo in repos(cfg):
        try:
            new_upstream = False
            target = _upstream_target(run, repo)
            fetch_args = ["fetch", "--quiet", *target] if target else ["fetch", "--quiet"]
            rc, _, err = run(fetch_args, repo)
            if rc != 0:
                log_event(cfg, STAGE, "warn", "update fetch failed", repo=str(repo), error=_first_line(err))
            else:
                rc, out, err = run(["rev-list", "--count", "HEAD..@{u}"], repo)
                if rc != 0:
                    log_event(cfg, STAGE, "warn", "update compare failed", repo=str(repo), error=_first_line(err))
                else:
                    new_upstream = int((out or "0").strip() or 0) > 0
            if new_upstream:
                found.append(str(repo))
                log_event(cfg, STAGE, "info", "new code found", repo=str(repo), upstream=_upstream_sha(run, repo))
                continue
            recorded = db.kv_get(conn, _start_key(repo))
            if recorded:
                sha = _head_sha(run, repo)
                if sha and sha != recorded:
                    found.append(str(repo))
                    log_event(cfg, STAGE, "info", "new code found (pulled by something else)", repo=str(repo),
                              started_at=recorded, head=sha)
        except Exception as e:  # noqa: BLE001  (an update check never crashes a tick)
            log_event(cfg, STAGE, "warn", "update check failed", repo=str(repo), error=repr(e))
    return found


DEP_FILES = ("pyproject.toml", "uv.lock")
SYNC_SCRIPT = "sync-restart.ps1"
HANDED_OFF: dict[str, bool] = {}  # str(cfg.logs_dir) -> whether the last pull_all call handed the sync off (V2)


def last_handoff(cfg: Config) -> bool:
    """True iff the most recent `pull_all(cfg, ...)` handed the dependency sync to sync-restart.ps1 (rule V2)."""
    return bool(HANDED_OFF.get(str(cfg.logs_dir), False))


def sync_script_path(cfg: Config | None = None) -> Path:
    """<ops repo being pulled>/autoclip/scripts/windows/sync-restart.ps1 (the ops repo of `repos(cfg)`; the ops autoclip
    folder of this package when there is no repo)."""
    try:
        ops = split_repos(cfg)[0] if cfg is not None else None
    except Exception:  # noqa: BLE001
        ops = None
    base = Path(ops) / "autoclip" if ops else ops_autoclip_dir()
    return base / "scripts" / "windows" / SYNC_SCRIPT


_BREAKAWAY_REFUSED = [False]  # set by default_handoff when the job object refused the breakaway flag


def _is_windows() -> bool:
    return sys.platform == "win32"


# Start flags of the hand-off (W1). CREATE_NO_WINDOW lets powershell.exe run the script every time; DETACHED_PROCESS
# (0x8) is never set (a console program started with it exits 0 at once without running the script).
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
HANDOFF_FLAGS = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
HANDOFF_OUT = "sync-restart.out"  # the starter's own stdout and stderr; sync-restart.log is written by the script only


def default_handoff(script: Path, log_path: Path, digest: str = "", head: str = "") -> None:
    """Start `powershell.exe -NoProfile -ExecutionPolicy Bypass -File <script> [-Digest d] [-Head h]` apart from this
    process: CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB (the breakaway flag is dropped,
    with the "started without breakaway" warning of pull_all, when the job object refuses it), stdin the null device,
    stdout and stderr appended to sync-restart.out next to `log_path` (never to `log_path` itself, which only the
    script writes). Raises on failure."""
    script = Path(script)
    if not script.is_file():
        raise FileNotFoundError(f"{script} does not exist")
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    out_path = log_path.with_name(HANDOFF_OUT)
    argv = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
    if digest:
        argv += ["-Digest", str(digest)]
    if head:
        argv += ["-Head", str(head)]
    with open(out_path, "ab") as out:
        kw: dict[str, Any] = dict(stdin=subprocess.DEVNULL, stdout=out, stderr=out, close_fds=True,
                                  cwd=str(script.parent))
        try:
            try:
                subprocess.Popen(argv, creationflags=HANDOFF_FLAGS, **kw)
            except OSError:  # the job object does not allow a breakaway
                _BREAKAWAY_REFUSED[0] = True
                subprocess.Popen(argv, creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP, **kw)
        except ValueError:  # creationflags exist only on Windows: elsewhere use a new session
            _BREAKAWAY_REFUSED[0] = False
            subprocess.Popen(argv, start_new_session=True, **kw)


def _site_dirs() -> list[Path]:
    """The site-packages folders of the interpreter in use (purelib and platlib, without repeats)."""
    seen: list[Path] = []
    for key in ("purelib", "platlib"):
        try:
            d = Path(sysconfig.get_paths()[key])
        except Exception:  # noqa: BLE001
            continue
        if d not in seen:
            seen.append(d)
    return seen


def broken_dist_infos(site_dirs: Sequence[Path] | None = None) -> list[Path]:
    """Every *.dist-info folder in the site-packages folders that has no RECORD file (a half-removed package)."""
    out: list[Path] = []
    for d in (site_dirs if site_dirs is not None else _site_dirs()):
        try:
            for p in sorted(Path(d).glob("*.dist-info")):
                if p.is_dir() and not (p / "RECORD").is_file():
                    out.append(p)
        except OSError:
            continue
    return out


_DRY_CHANGE = re.compile(r"^\s*[+\-~]\s+\S|\bwould\s+(install|uninstall|update|remove|download|create|replace)\b",
                         re.IGNORECASE)


def dry_run_changes(text: str) -> str:
    """The first line of `uv sync --dry-run` output that says something would change, "" when nothing would. The
    phrase "Would make no changes" settles it; otherwise a +, - or ~ package line or a "Would install" line counts."""
    low = (text or "").lower()
    if "would make no changes" in low:
        return ""
    for ln in (text or "").splitlines():
        if _DRY_CHANGE.search(ln):
            return ln.strip()
    return ""


def default_health() -> tuple[bool, str]:
    """The environment check (W6): all four must hold. In fresh processes with this interpreter, `python -m autoclip
    --version` and `python -c "import yaml; yaml.safe_load('a: 1')"` exit 0; no *.dist-info folder of the
    site-packages lacks a RECORD file; `uv sync --dry-run` (in the ops autoclip folder) exits 0 and reports no
    changes. Returns (ok, first error line)."""
    checks = (["-m", "autoclip", "--version"], ["-c", "import yaml; yaml.safe_load('a: 1')"])
    for args in checks:
        rc, out, err = _run([sys.executable, *args], ops_autoclip_dir(), 120)
        if rc != 0:
            return False, _sync_error_line(err, out, rc)
    broken = broken_dist_infos()
    if broken:
        return False, f"incomplete package metadata (no RECORD file): {broken[0].name}"
    rc, out, err = _run(["uv", "sync", "--dry-run"], ops_autoclip_dir(), 300)
    if rc != 0:
        return False, _sync_error_line(err, out, rc)
    change = dry_run_changes((out or "") + "\n" + (err or ""))
    if change:
        return False, f"uv sync --dry-run would change the environment: {change}"[:SYNC_ERROR_MAX]
    return True, ""


# ---- the applied-dependency record (W2) ------------------------------------------------------------------------

def _dep_prefix() -> str:
    try:
        rel = ops_autoclip_dir().relative_to(ops_root()).as_posix()
    except ValueError:
        rel = "autoclip"
    return "" if rel in ("", ".") else rel + "/"


def _git_bytes(git: Callable | None, repo: Path, rev_path: str, git_bytes: Callable | None = None) -> bytes | None:
    """The exact bytes of `git show <rev_path>`, or None when git cannot show them. With `git_bytes` (the injected
    reader of committed bytes, same shape as `default_git_bytes`: git_bytes(args, cwd) -> (returncode, bytes, stderr))
    that reader alone decides: a non-zero returncode or an exception means None. Otherwise the default seam is asked for
    binary output. An injected seam that takes only (args, cwd) answers with text (git's own newline translation and
    decoding already applied): its verdict (failure, or the text) stands, and when the real git can show the same
    object with the same text, the exact bytes of that read are used, so a CRLF file hashes as committed."""
    args = ["show", rev_path]
    if git_bytes is not None:
        try:
            brc, braw, _ = git_bytes(args, repo)
        except Exception:  # noqa: BLE001
            return None
        if brc != 0:
            return None
        return braw.encode("utf-8") if isinstance(braw, str) else bytes(braw or b"")
    try:
        if git is None or git is default_git:
            rc, data, _ = default_git_bytes(args, repo)
        else:
            try:
                rc, data, _ = git(args, repo, binary=True)  # type: ignore[call-arg]
            except TypeError:
                rc, data, _ = git(args, repo)
            if rc == 0 and isinstance(data, str):
                brc, raw, _ = default_git_bytes(args, repo)
                if brc == 0 and raw.decode("utf-8", errors="replace").replace("\r\n", "\n") == data.replace("\r\n", "\n"):
                    return raw
    except Exception:  # noqa: BLE001
        return None
    if rc != 0:
        return None
    if isinstance(data, str):
        return data.encode("utf-8")
    return bytes(data or b"")


def dep_digest(git: Callable | None, repo: Path | None, head: str, git_bytes: Callable | None = None) -> str:
    """dep(h): the hex sha256 of the bytes of `git show h:autoclip/pyproject.toml`, a zero byte, then the bytes of
    `git show h:autoclip/uv.lock`, read from git (never the working tree, where Windows git may have converted line
    endings). `git_bytes`, when given, is the reader of the committed bytes: git_bytes(args, cwd) -> (returncode,
    bytes, stderr), called with args = ["show", "<head>:<path>"]; it is used instead of `git` for the bytes. "" when `repo`
    or `head` is missing or git cannot show either file."""
    if repo is None or not head:
        return ""
    prefix = _dep_prefix()
    parts: list[bytes] = []
    for name in DEP_FILES:
        data = _git_bytes(git, Path(repo), f"{head}:{prefix}{name}", git_bytes)
        if data is None:
            return ""
        parts.append(data)
    return hashlib.sha256(parts[0] + b"\x00" + parts[1]).hexdigest()


def applied_record_path(cfg: Config) -> Path:
    """<AUTOCLIP_HOME>/deps-applied.json"""
    return Path(cfg.home) / "deps-applied.json"


def read_applied(cfg: Config) -> dict | None:
    """The record {"digest", "head", "ts"} of the last healthy environment, None when missing or unreadable."""
    try:
        data = json.loads(applied_record_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("digest"), str) or not data["digest"]:
        return None
    return data


def write_applied(cfg: Config, digest: str, head: str) -> None:
    """Write deps-applied.json ({"digest", "head", "ts"}), replacing the file in one step."""
    p = applied_record_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps({"digest": digest, "head": head, "ts": iso(datetime.now(timezone.utc))}, indent=2,
                              sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)


# ---- the unhealthy marker (X1) ---------------------------------------------------------------------------------

UNHEALTHY_NAME = "sync-restart.unhealthy"


def unhealthy_marker_path(cfg: Config) -> Path:
    """<AUTOCLIP_HOME>/sync-restart.unhealthy"""
    return Path(cfg.home) / UNHEALTHY_NAME


def mark_unhealthy(cfg: Config, reason: str, digest: str = "") -> None:
    """X1: leave the marker after a sync that failed or ended unhealthy (text: ISO time, digest, reason, one per line).
    The next sync, whoever runs it, reinstalls every package first. Never raises."""
    try:
        p = unhealthy_marker_path(cfg)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"{iso(datetime.now(timezone.utc))}\n{digest}\n{_first_line(str(reason or ''))}\n", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def clear_unhealthy(cfg: Config) -> None:
    """X1: remove the marker (only after a healthy verdict). Never raises."""
    try:
        unhealthy_marker_path(cfg).unlink()
    except Exception:  # noqa: BLE001
        pass


def was_unhealthy(cfg: Config) -> bool:
    """X1: True when the marker file exists, whether or not it can be read."""
    try:
        return unhealthy_marker_path(cfg).exists()
    except Exception:  # noqa: BLE001
        return False


# ---- the restart guard (W4) ------------------------------------------------------------------------------------

GUARD_NAME = "sync-restart.guard"


def restart_guard_path(cfg: Config) -> Path:
    """<AUTOCLIP_HOME>/sync-restart.guard"""
    return Path(cfg.home) / GUARD_NAME


def _parse_time(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return _aware(v)
    if not isinstance(v, str) or not v.strip():
        return None
    try:
        return _aware(datetime.fromisoformat(v.strip().replace("Z", "+00:00")))
    except ValueError:
        return None


_GUARD_KEYS = {"pid": ("pid", "processid", "process_id"),
               "start": ("start", "start_time", "started", "starttime", "start_iso"),
               "expires": ("expires", "expiry", "expires_at", "expiry_time", "expiry_iso", "expire")}


def _read_guard(path: Path) -> tuple[int, str, str] | None:
    """(pid, start, expiry) from a guard file. The script writes JSON {"pid", "start", "expires"} (ISO times); the
    same three values as "key: value" or "key=value" lines, or as three bare lines in that order, are read too.
    None when unreadable or incomplete."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    found: dict[str, Any] = {}
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            found = {str(k).lower(): v for k, v in data.items()}
    except ValueError:
        for ln in text.splitlines():
            m = re.match(r"^\s*([A-Za-z_]+)\s*[:=]\s*(.+?)\s*$", ln)
            if m:
                found[m.group(1).lower()] = m.group(2)
    try:
        if found:
            vals = {k: next(found[a] for a in names if a in found) for k, names in _GUARD_KEYS.items()}
            return int(vals["pid"]), str(vals["start"]), str(vals["expires"])
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if len(lines) >= 3:
            return int(lines[0]), lines[1], lines[2]
    except (ValueError, StopIteration, TypeError):
        return None
    return None


def _process_alive(pid: int, start_iso: str) -> bool:
    """Is the process `pid` running and started at `start_iso` (within 2 seconds)? Windows asks CIM, elsewhere ps."""
    want = _parse_time(start_iso)
    if want is None:
        return False
    try:
        if sys.platform == "win32":
            rc, out, _ = _run(["powershell.exe", "-NoProfile", "-Command",
                               f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CreationDate"
                               ".ToUniversalTime().ToString(\"yyyy-MM-dd'T'HH:mm:ss.ffffff'Z'\", "
                               "[System.Globalization.CultureInfo]::InvariantCulture)"], Path.cwd(), 30)
            have = _parse_time(out.strip()) if rc == 0 and out.strip() else None
        else:
            rc, out, _ = _run(["ps", "-o", "lstart=", "-p", str(int(pid))], Path.cwd(), 10,
                              {**os.environ, "LC_ALL": "C"})
            have = None
            if rc == 0 and out.strip():
                have = datetime.strptime(" ".join(out.split()), "%a %b %d %H:%M:%S %Y").astimezone()
    except Exception:  # noqa: BLE001
        return False
    return have is not None and abs((have - want).total_seconds()) <= 2.0


def restart_guard_active(cfg: Config, now: datetime | None = None,
                         alive: Callable[[int, str], bool] | None = None) -> bool:
    """W4: True iff sync-restart.guard exists, its expiry is in the future (against `now`) and its process (same id and
    start time, `alive(pid, start_iso)`) is running. A guard that is expired, unreadable or whose process is gone is
    ignored and deleted. Never raises."""
    path = restart_guard_path(cfg)
    try:
        if not path.exists():
            return False
        parsed = _read_guard(path)
        now = _aware(now or datetime.now(timezone.utc))
        expiry = _parse_time(parsed[2]) if parsed else None
        active = False
        if parsed is not None and expiry is not None and now < expiry:
            active = bool((alive or _process_alive)(parsed[0], parsed[1]))
        if not active:
            try:
                path.unlink()
            except OSError:
                pass
        return active
    except Exception:  # noqa: BLE001
        return False


def _first_for_head(cfg: Config, run: Callable, memory: set[tuple[str, str]], kind: str, fallback: str) -> bool:
    """True the first time `kind` is reported for the current ops head (memory: the same set the sync failure notice
    uses). Falls back to `fallback` as the key when git cannot say the head. Never raises (True on any problem)."""
    try:
        ops = split_repos(cfg)[0]
        head = _head_sha(run, ops) if ops else ""
        key = (f"{kind} {cfg.logs_dir}", head or fallback)
        first = key not in memory
        memory.add(key)
        return first
    except Exception:  # noqa: BLE001  (the memory never hides a problem from the owner)
        return True


PULL_TRIES = 3  # one pull and at most two more after a clash
_PULL_CLASH = "cannot fast-forward to multiple branches"


STALE_LOCK_S = 600.0  # every git call of ours is killed long before this, so an older lock has no owner


def set_aside_stale_lock(repo: Path, now_s: float | None = None) -> Path | None:
    """PC2. Rename <repo>/.git/index.lock to index.lock.stale-<mtime> when it is at least STALE_LOCK_S old. A git
    process killed in the middle of a checkout leaves that file, and every later pull fails on it. Returns the new
    path, or None when there was nothing to do or the rename failed. Never raises, never deletes."""
    lock = Path(repo) / ".git" / "index.lock"
    try:
        mtime = lock.stat().st_mtime
        if (time.time() if now_s is None else now_s) - mtime < STALE_LOCK_S:
            return None
        target = lock.with_name(f"index.lock.stale-{int(mtime)}")
        os.replace(lock, target)
        return target
    except OSError:
        return None


def pull_ff(call: Callable[[], tuple[int, str, str]], repo: Path | None = None) -> tuple[int, str, str]:
    """The result of `call()`, one `git pull --ff-only`, repeated at once when git says "Cannot fast-forward to
    multiple branches". That happens when another git fetches in the same repo at the same moment: both write
    FETCH_HEAD, so the branch is listed twice. Nothing was merged then, so trying again is safe. At most PULL_TRIES
    calls; every other result, a failure included, is returned as it is, and so is what `call` raises.
    PC2: with `repo`, a failure that names index.lock sets a stale lock aside and pulls once more."""
    rc, out, err = call()
    for _ in range(PULL_TRIES - 1):
        if rc == 0 or _PULL_CLASH not in f"{err or ''} {out or ''}".lower():
            break
        rc, out, err = call()
    if rc != 0 and repo is not None and "index.lock" in f"{err or ''} {out or ''}" and set_aside_stale_lock(repo):
        rc, out, err = call()
    return rc, out, err


def _pull_repos(cfg: Config, run: Callable) -> list[tuple[Path, bool, str]]:
    results: list[tuple[Path, bool, str]] = []
    for repo in repos(cfg):
        try:
            rc, out, err = pull_ff(lambda: run(["pull", "--ff-only"], repo), repo)
        except Exception as e:  # noqa: BLE001
            rc, out, err = 1, "", repr(e)
        ok = rc == 0
        if ok:
            msg = _first_line(out, err)
            log_event(cfg, STAGE, "info", "pulled", repo=str(repo), detail=msg)
        else:
            msg = _git_error_line(err, out) or f"git exited {rc}"
            log_event(cfg, STAGE, "warn", "pull failed", repo=str(repo), error=msg)
        results.append((repo, ok, msg))
    return results


def pull_all(cfg: Config, git: Callable | None = None, run_cmd: Callable | None = None,
             told: set[tuple[str, str]] | None = None, is_windows: bool | None = None,
             handoff: Callable[[Path, Path, str, str], None] | None = None,
             health: Callable[[], tuple[bool, str]] | None = None,
             git_bytes: Callable | None = None) -> list[tuple[Path, bool, str]]:
    """`git pull --ff-only` in every repo, then the dependency check for the ops autoclip dir. Returns
    (repo, ok, text): the first line of git output, or the failure line on error. Git failure notices are the
    supervisor's job; the notices here (failed sync, hand-off, broken environment) go to the owner once per ops head
    (memory: `told`, the supervisor's set of notices already sent; a module-level set when not given).
    W2: with H the ops head now (whether or not this call moved it) and dep(H) = `dep_digest`, compare it with the
    digest in <home>/deps-applied.json (the last healthy environment): no usable record means changed (X2); equal means
    no sync and no hand-off; different means the dependencies changed. X4: a present unhealthy marker also counts as
    changed, so an equal digest with the marker still syncs (or hands off) and reinstalls. X1: while sync-restart.unhealthy exists the sync
    is `uv sync --reinstall` when it was there before this attempt; every attempt writes it before the sync, a healthy
    sync removes it, a failed or unhealthy one updates its reason and leaves it.
    On Windows a change hands the sync to scripts/windows/sync-restart.ps1 (`handoff(script, log, digest, head)`,
    detached; see `last_handoff`; the script writes the record after a healthy result); if that cannot start, the
    in-process sync runs. Elsewhere `uv sync` runs here and, when it succeeds and `health()` (W6) is ok, the record is
    written; a failed or unhealthy sync leaves the record, so the next call tries again.
    `git_bytes(args, cwd) -> (returncode, bytes, stderr)` is the optional reader of the committed bytes behind dep(H)
    (default None: `default_git_bytes` for the default git, the injected text runner otherwise).
    The caller restarts on the old code anyway when the sync fails."""
    run = _git(git)
    memory = _SYNC_TOLD if told is None else told
    HANDED_OFF[str(cfg.logs_dir)] = False
    results = _pull_repos(cfg, run)
    try:
        ops = split_repos(cfg)[0]
        head = _head_sha(run, ops) if ops else ""
        digest = dep_digest(run, ops, head, git_bytes) if head else ""
    except Exception:  # noqa: BLE001
        ops, head, digest = None, "", ""
    record = read_applied(cfg)  # X2: no usable record means the dependencies count as changed (never a silent baseline)
    # X4: a present unhealthy marker means "changed", whatever the record and dep(head) say (the skip needs no marker)
    if digest and record is not None and record.get("digest") == digest and not was_unhealthy(cfg):
        log_event(cfg, STAGE, "info", "uv sync skipped, dependencies unchanged")
        return results

    def remember() -> None:
        if not digest:
            return
        try:
            write_applied(cfg, digest, head)
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "warn", "could not write the dependency record", error=repr(e))

    windows = _is_windows() if is_windows is None else bool(is_windows)
    if windows:
        script = sync_script_path(cfg)
        log_path = cfg.logs_dir / "sync-restart.log"
        _BREAKAWAY_REFUSED[0] = False
        try:
            if not script.is_file():
                raise FileNotFoundError(f"{script} does not exist")
            (handoff or default_handoff)(script, log_path, digest, head)
        except Exception as e:  # noqa: BLE001
            err_text = _first_line(str(e)) or repr(e)
            notify = _first_for_head(cfg, run, memory, "dependency hand-off failed", err_text)
            log_event(cfg, STAGE, "warn", "dependency hand-off failed", error=err_text, script=str(script),
                      **({"notify_owner": True} if notify else {}))
        else:
            HANDED_OFF[str(cfg.logs_dir)] = True
            if _BREAKAWAY_REFUSED[0]:
                log_event(cfg, STAGE, "warn", "dependency hand-off started without breakaway", script=str(script))
            notify = _first_for_head(cfg, run, memory, "dependency handoff", "handoff")
            log_event(cfg, STAGE, "warn", "dependency update handed off", script=str(script), log=str(log_path),
                      **({"notify_owner": True} if notify else {}))
            return results
    sync_error: str | None = None
    try:
        # X1b: the marker exists before the sync of every attempt (a run killed mid-sync leaves it behind); the sync
        # reinstalls every package exactly when the marker was already there before this attempt
        had_marker = was_unhealthy(cfg)
        mark_unhealthy(cfg, "sync in progress", digest)
        sync_argv = ["uv", "sync", "--reinstall"] if had_marker else ["uv", "sync"]
        rc, out, err = (run_cmd or default_run_cmd)(sync_argv, ops_autoclip_dir())
        if rc == 0:
            log_event(cfg, STAGE, "info", "uv sync ok")
        else:
            sync_error = _sync_error_line(err, out, rc)
    except Exception as e:  # noqa: BLE001
        sync_error = repr(e)
    if sync_error is not None:
        mark_unhealthy(cfg, sync_error, digest)
        if _first_for_head(cfg, run, memory, "uv sync", sync_error):
            log_event(cfg, STAGE, "warn", "uv sync failed", error=sync_error, notify_owner=True)
        else:
            log_event(cfg, STAGE, "warn", "uv sync failed", error=sync_error)
        return results
    try:
        ok, health_error = (health or default_health)()
    except Exception as e:  # noqa: BLE001
        ok, health_error = False, repr(e)
    if ok:
        remember()
        clear_unhealthy(cfg)
        return results
    health_error = _sync_error_line(str(health_error or ""), "", 1) if str(health_error or "").strip() \
        else "environment check failed"
    mark_unhealthy(cfg, health_error, digest)
    if _first_for_head(cfg, run, memory, "environment broken", health_error):
        log_event(cfg, STAGE, "warn", "environment broken after sync", error=health_error, notify_owner=True)
    else:
        log_event(cfg, STAGE, "warn", "environment broken after sync", error=health_error)
    return results


PROGRESS_FILE = "loop-progress.json"
POST_LANE = "post"  # the post lane runs beside the tick and keeps its own note (loop-progress-post.json)
HANG_LIMIT_S = 3600.0  # stuck, not slow: on an overloaded disk a healthy captions pass took 1,236 s
HANG_LIMIT_LONG_S = 7200.0  # stages that do one long thing per account or campaign
LONG_STAGES = frozenset({"post", "submit", "scout", "track", "janitor", "fleet_health"})
WATCH_EVERY_S = 15.0


def _progress_path(cfg: Config, lane: str = "") -> Path:
    path = Path(cfg.logs_dir) / PROGRESS_FILE
    return path.with_name(f"{path.stem}-{lane}{path.suffix}") if lane else path


def note_progress(cfg: Config, stage: str, now: float | None = None, lane: str = "") -> None:
    """The worker says which stage it starts (or "idle" between stages). Read by the supervisor. Never raises."""
    try:
        path = _progress_path(cfg, lane)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"stage": str(stage), "at": time.time() if now is None else float(now)}),
                       encoding="utf-8")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        pass


def hung_stage(cfg: Config, started_at: float, now: float) -> str | None:
    """HG2: the stage the worker is stuck in, or None. `started_at` is the start of this worker or the last wake of
    the computer: time before it never counts. The tick and the post lane are judged each by its own note, so one that
    moves never hides one that is stuck."""
    for lane in ("", POST_LANE):
        stage, at = "startup", float(started_at)
        try:
            note = json.loads(_progress_path(cfg, lane).read_text(encoding="utf-8"))
            stage, at = str(note["stage"]), max(at, float(note["at"]))
        except FileNotFoundError:
            if lane:
                continue  # this worker runs no post lane
        except Exception:  # noqa: BLE001
            pass
        if now - at > (HANG_LIMIT_LONG_S if stage in LONG_STAGES else HANG_LIMIT_S):
            return stage
    return None


def watched_spawn(cfg: Config) -> Callable[[Sequence[str]], int]:
    """Run the child with inherited env and output and return its exit code. HG2: a worker stuck in one stage is
    stopped with its children, and UPDATE_EXIT makes the supervisor start it again. Ctrl+C stops it, then re-raises."""
    def spawn(argv: Sequence[str]) -> int:
        started = seen = time.time()
        note_progress(cfg, "startup", started)
        try:
            _progress_path(cfg, POST_LANE).unlink(missing_ok=True)  # the note of an earlier worker
        except OSError:
            pass
        proc = subprocess.Popen(list(argv))  # same process group: stopping the bot's group stops the worker too
        try:
            while True:
                try:
                    return proc.wait(timeout=WATCH_EVERY_S)
                except subprocess.TimeoutExpired:
                    now = time.time()
                    if now - seen > 4 * WATCH_EVERY_S:  # the computer slept: that time is not the worker's
                        started = now
                    seen = now
                    stuck = hung_stage(cfg, started, now)
                    if stuck is not None:
                        log_event(cfg, STAGE, "error", f"loop worker hung in {stuck}, restarting it",
                                  stage_name=stuck, notify_owner=True)
                        boundrun.kill_tree(proc)
                        return UPDATE_EXIT
        except KeyboardInterrupt:
            try:
                proc.terminate()
                proc.wait(timeout=30)
            except Exception:  # noqa: BLE001
                proc.kill()
            raise

    return spawn


def _secs(v: Any) -> float:
    return v.timestamp() if isinstance(v, datetime) else float(v)


def worker_command(flags: Sequence[str]) -> list[str]:
    """The child command: the same python, `-m autoclip loop-worker`, then the flags given to `autoclip loop`."""
    return [sys.executable, "-m", "autoclip", "loop-worker", *flags]


def _notice_key(repo: Path, text: str, git: Callable | None = None) -> tuple[str, str]:
    sha = _upstream_sha(_git(git), Path(repo))
    return (str(repo), sha or _first_line(text))


def supervise(argv: Sequence[str], spawn: Callable[[Sequence[str]], int] | None = None,
              pull: Callable[[], Any] | None = None, sleep: Callable[[float], None] = time.sleep,
              clock: Callable[[], Any] = time.monotonic, cfg: Config | None = None,
              git: Callable | None = None, is_windows: bool | None = None,
              handoff: Callable[[Path, Path, str, str], None] | None = None,
              health: Callable[[], tuple[bool, str]] | None = None, run_cmd: Callable | None = None) -> int:
    """Run the worker as a child (`argv` are the flags after `loop`; `spawn(command)` returns its exit code). On
    UPDATE_EXIT run `pull()`, tell the owner about each failed repo (once per repo and upstream commit), and start
    the child again (unless the pull handed the dependency sync to sync-restart.ps1, rule V2: then return 0 at once and
    start no worker); any other code is returned as is. More than 3 UPDATE_EXITs within 10 minutes: wait 10 minutes
    before the next start. Ctrl+C returns 0 after the child is stopped."""
    if cfg is None:
        from .config import load

        cfg = load()
    spawn = spawn or watched_spawn(cfg)
    if pull is None:
        pull = lambda: pull_all(cfg, git=git, run_cmd=run_cmd, told=told, is_windows=is_windows,  # noqa: E731
                                handoff=handoff, health=health)
    command = worker_command(argv)
    told: set[tuple[str, str]] = set()

    def say(level: str, msg: str, **f: Any) -> None:
        log_event(cfg, STAGE, level, msg, **f)

    def tell_failures(results: Any) -> None:
        for item in results or []:
            try:
                repo, ok, text = item
                if ok:
                    continue
                key = _notice_key(repo, str(text), git)
                if key in told:
                    continue
                told.add(key)
                say("error", f"self-update failed in {repo}: {_first_line(str(text))}; still running the old code",
                    repo=str(repo), notify_owner=True)
            except Exception as e:  # noqa: BLE001
                say("warn", "could not report an update failure", error=repr(e))

    exits: list[float] = []
    try:
        while True:
            say("info", "starting loop worker")
            code = spawn(command)
            if code != UPDATE_EXIT:
                say("info", "loop worker exited", code=code)
                return int(code)
            t = _secs(clock())
            exits = [x for x in exits if t - x < TIGHT_WINDOW_S] + [t]
            say("info", "loop worker asked for an update, pulling new code")
            HANDED_OFF[str(cfg.logs_dir)] = False
            try:
                tell_failures(pull())
            except Exception as e:  # noqa: BLE001  (a failed update still restarts the worker)
                say("error", "update pull crashed", error=repr(e))
            if last_handoff(cfg):
                say("info", "dependency sync handed off, supervisor exiting without a new worker")
                return 0
            if len(exits) > TIGHT_EXITS:
                say("warn", "worker keeps exiting for updates, waiting before restart", wait_s=TIGHT_WAIT_S,
                    exits=len(exits))
                sleep(TIGHT_WAIT_S)
    except KeyboardInterrupt:
        say("info", "supervisor interrupted")
        return 0
