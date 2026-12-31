"""Put a tested self-fix live without the owner, watch it, and take it back when the bot gets worse.

Runs inside `autoclip fixes watch` (never in the loop) and only when settings.selfheal.auto_promote is true.

Order: the fix is `ready` (it stayed inside its copy, the guard found nothing, the tests passed) -> `manual_reasons`
finds nothing the owner keeps for himself -> tests that name the changed modules exist and pass -> local fast-forward
-> import check -> the loop picks the code up by itself -> a watch period -> push. When any check after the merge
fails, the merge is undone with a revert commit (history is never rewritten) and the owner is told. Nothing is pushed
before the watch period is over, so a bad fix never leaves this PC.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Sequence

from . import db, selfheal
from .config import log_event

STAGE = "autopromote"
PENDING = "autopromote:pending"
WATCH = timedelta(minutes=45)        # how long the new code must run well before it is pushed
PICKUP = timedelta(hours=3)          # a long render may hold back the loop's restart; after this the fix is taken back
BEAT_OLD = timedelta(minutes=30)
MAX_PER_DAY = 3

# Files whose changes always wait for the owner: posting caps and gaps, accounts and sign-in, campaign rules, money, the
# state store, and the machinery that fixes, promotes, restarts and updates the bot.
MANUAL_FILES = {
    "post/pacing.py": "posting caps or gaps", "post/browser.py": "account or login handling",
    "post/__init__.py": "posting rules", "config.py": "settings and accounts", "db.py": "the state store",
    "connections.py": "account or login handling", "submit/_profile_auth.py": "account or login handling",
    "submit/session_keepalive.py": "account or login handling", "submit/window.py": "campaign rules",
    "compliance.py": "campaign rules", "requirements.py": "campaign rules", "memberrules.py": "campaign rules",
    "rulelinks.py": "campaign rules", "joinpolicy.py": "campaign rules", "sourceage.py": "campaign rules", "niche.py": "campaign rules",
    "campaignstatus.py": "campaign rules", "loop.py": "posting and campaign rules", "clip.py": "campaign rules",
    "scout/scoring.py": "money", "report_earnings.py": "money", "track.py": "money", "marketplace_api.py": "money",
    "learn.py": "the scoring", "rsi_loop.py": "the self-improvement machinery", "notify.py": "owner notices",
    "cli.py": "the command line", "__main__.py": "the command line",
    **{f"{m}.py": "the fixer or its gate" for m in
       ("fixer", "cli_fixes", "selfheal", "autopromote", "selfupdate", "stuck", "remote", "fleet")},
}
MANUAL_WORDS = re.compile(
    r"(?i)password|passwd|credential|cookie|\blog[ _-]?in\b|login|sign[ _-]?in|signin|\b2fa\b|two.?factor|captcha|checkpoint|"
    r"challenge|account_?id|channel_id|daily|\bcaps?\b|_cap\b|min_gap|\bgap\b|pacing|payout|budget|\bprice|\bcost|\busd\b|"
    r"_usd|\brates?\b|\bcpm\b|payment|complian|violat|requirement|\brules?\b|banned|subprocess|os\.system|urlopen|requests\.|"
    r"api[_-]?key|token|secret")


def _git(git: Any, args: list[str], cwd: Path, timeout: int = 120) -> tuple[bool, str]:
    cp = selfheal._g(git, args, cwd, timeout)
    return selfheal._ok(cp), selfheal._out(cp)


def manual_reasons(git: Any, root: Path, base: str, head: str, repo: str) -> list[str]:
    """Why this fix must wait for the owner. Empty: it may go live by itself. Anything unreadable counts as a reason."""
    ok, names = _git(git, ["diff", "--name-status", "--no-renames", base, head], root)
    if not ok or not names.strip():
        return ["the change could not be read"]
    out: list[str] = []
    for line in names.splitlines():
        status, _, path = line.partition("\t")
        parts = PurePosixPath(path).parts
        if status.strip() != "M":
            out.append(f"{path}: file added or removed")
        if "tests" in parts:
            out.append(f"{path}: a test")
        if not path.endswith(".py"):
            out.append(f"{path}: not Python code")
        if repo == "autoclip" and "autoclip" in parts:
            rel = "/".join(parts[len(parts) - 1 - parts[::-1].index("autoclip") + 1:])
            if rel in MANUAL_FILES:
                out.append(f"{path}: {MANUAL_FILES[rel]}")
    ok, diff = _git(git, ["diff", "--unified=0", "--no-color", base, head], root)
    if not ok:
        return [*out, "the change could not be read"]
    for line in diff.splitlines():
        if line[:1] in "+-" and not line.startswith(("+++", "---")):
            m = MANUAL_WORDS.search(line)
            if m:
                out.append(f"touches '{m.group(0)[:30]}'")
    return list(dict.fromkeys(out))


def relevant_tests(cwd: Path, changed: Sequence[str]) -> list[str]:
    """Test files (relative to `cwd`) that import or name a changed module."""
    stems = {PurePosixPath(p).stem for p in changed if p.endswith(".py")} - {"__init__", "conftest"}
    if not stems:
        return []
    pat = re.compile(r"(?m)^\s*(?:from|import)\b.*\b(?:%s)\b|[\"'](?:\w+\.)+(?:%s)[\"'.]" % (("|".join(map(re.escape, sorted(stems))),) * 2))
    out = []
    for f in sorted((cwd / "tests").glob("test_*.py")):
        try:
            if pat.search(f.read_text(encoding="utf-8", errors="replace")):
                out.append(f"tests/{f.name}")
        except OSError:
            continue
    return out


def import_check(root: Path, repo: str, changed: Sequence[str]) -> tuple[bool, str]:
    """Does the live checkout still import? Uses the repo's own environment, imports only, no work."""
    if repo == "autoclip":
        cwd, python, first = root / "autoclip", Path(sys.executable), ["autoclip.loop", "autoclip.cli"]
        package = "autoclip"
    else:
        cwd, first, package = root / "pipeline", ["publikclip_pipeline.cli"], "publikclip_pipeline"
        python = cwd / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    mods = list(first)
    for p in changed:
        parts = PurePosixPath(p).with_suffix("").parts
        if package in parts:
            tail = parts[len(parts) - 1 - parts[::-1].index(package):]
            mods.append(".".join(x for x in tail if x != "__init__"))
    try:
        cp = subprocess.run([str(python), "-c", "import importlib,sys\nfor m in sys.argv[1:]: importlib.import_module(m)", *mods],
                            cwd=str(cwd), capture_output=True, encoding="utf-8", errors="replace", timeout=180)
    except (OSError, subprocess.SubprocessError) as e:
        return False, type(e).__name__
    lines = [x for x in (cp.stderr or "").splitlines() if x.strip()]
    return cp.returncode == 0, (lines[-1][:200] if lines and cp.returncode else "imports fine")


def _pending(conn: Any) -> dict[str, Any] | None:
    try:
        d = json.loads(db.kv_get(conn, PENDING, "") or "null")
    except ValueError:
        return None
    return d if isinstance(d, dict) and d.get("sig") else None


def _changed(git: Any, root: Path, base: str, head: str) -> list[str]:
    ok, names = _git(git, ["diff", "--name-only", "--no-renames", base, head], root)
    return names.splitlines() if ok else []


def try_promote(conn: Any, cfg: Any, sig: str, now: datetime, *, git: Any = None, promote: Callable | None = None,
                check: Callable = import_check) -> str:
    """Promote one ready fix locally and start watching it. Returns a short line for the log."""
    from . import fixer

    if selfheal.sh_setting(cfg, "auto_promote", False) is not True or getattr(cfg, "paused", False):
        return "off"
    if _pending(conn):
        return "another fix is being watched"
    day_key = f"autopromote:{now.date().isoformat()}"
    if int(db.kv_get(conn, day_key, "0") or 0) >= MAX_PER_DAY:
        return "daily limit reached"
    att = conn.execute("SELECT * FROM fix_attempts WHERE sig=? ORDER BY id DESC LIMIT 1", (sig,)).fetchone()
    if att is None or att["status"] != "ready" or not att["base_sha"] or not att["head_sha"]:
        return "not ready"
    rs = selfheal.repo_settings(cfg, conn, git).get(att["repo"])
    if rs is None:
        return "unknown repo"
    root: Path = rs["root"]
    base, head = att["base_sha"], att["head_sha"]
    why = manual_reasons(git, root, base, head, att["repo"])
    if why:
        log_event(cfg, STAGE, "info", f"self-fix {sig} waits for you: {'; '.join(why)[:300]}. Review it, then: "
                  f"autoclip fixes promote {sig}", notify_owner=True, sig=sig)
        return "manual: " + "; ".join(why)[:200]
    changed = _changed(git, root, base, head)
    if "relevant test files" not in str(att["tests_summary"] or ""):
        return "manual: no test names the changed code"
    try:
        res = (promote or fixer.promote)(conn, cfg, sig, push=False, git=git, now=now)
    except fixer.PromoteRefused as e:
        return f"refused: {e}"
    db.kv_set(conn, day_key, int(db.kv_get(conn, day_key, "0") or 0) + 1)
    rec = {"sig": sig, "repo": att["repo"], "before": base, "after": res.merged_sha, "at": now.isoformat(), "changed": changed}
    db.kv_set(conn, PENDING, json.dumps(rec))
    log_event(cfg, STAGE, "info", f"self-fix {sig} is live on this PC and being watched", sig=sig, sha=res.merged_sha[:12])
    ok, text = check(root, att["repo"], changed)
    if not ok:
        return roll_back(conn, cfg, rec, f"import check failed: {text}", git=git)
    return "live, being watched"


def health(conn: Any, rec: dict[str, Any], now: datetime) -> tuple[str, str]:
    """("good" | "bad" | "wait", why) for the fix being watched."""
    at = datetime.fromisoformat(rec["at"])
    row = conn.execute("SELECT picked_up_at FROM fix_promotions WHERE sig=? AND merged_sha=? ORDER BY id DESC LIMIT 1",
                       (rec["sig"], rec["after"])).fetchone()
    since = at.isoformat(timespec="seconds")
    sg = conn.execute("SELECT last_seen FROM fix_signatures WHERE sig=?", (rec["sig"],)).fetchone()
    picked = row["picked_up_at"] if row is not None else None
    start = _aware(picked) if picked else None
    if start is not None and sg is not None and (_aware(sg["last_seen"]) or at) > start:
        return "bad", "the same error came back"
    files = [PurePosixPath(p).name for p in rec.get("changed") or []]
    for r in conn.execute("SELECT sig, top_frame FROM fix_signatures WHERE first_seen > ?", (since,)).fetchall():
        if any(f in str(r["top_frame"] or "") for f in files):
            return "bad", f"a new error came from the changed file (sig {r['sig']})"
    beat = _aware(db.kv_get(conn, "heartbeat"))
    if beat is not None and now - beat > BEAT_OLD:
        return "bad", "the loop's heartbeat stopped"
    if start is None:
        return ("bad", "the loop did not come back with the new code") if now - at > PICKUP else ("wait", "not loaded yet")
    return ("good", "ran well") if now - start >= WATCH else ("wait", "being watched")


def _aware(v: Any) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def roll_back(conn: Any, cfg: Any, rec: dict[str, Any], why: str, *, git: Any = None) -> str:
    """Undo the merge with a revert commit. Only when that is impossible is the owner asked to act."""
    rs = selfheal.repo_settings(cfg, conn, git)[rec["repo"]]
    root: Path = rs["root"]
    ident = ["-c", "user.name=autoclip-fixer", "-c", "user.email=noreply@localhost"]
    clean, dirty = _git(git, ["status", "--porcelain", "--untracked-files=no"], root)
    ok = clean and not dirty.strip()
    if ok:
        ok, _ = _git(git, [*ident, "revert", "--no-edit", f"{rec['before']}..{rec['after']}"], root)
        if not ok:
            _git(git, ["revert", "--abort"], root)
    db.kv_set(conn, PENDING, "")
    conn.execute("UPDATE fix_signatures SET status='needs_owner', note=? WHERE sig=?",
                 (f"went live and was taken back: {why}"[:300], rec["sig"]))
    conn.commit()
    text = f"self-fix {rec['sig']} was taken back: {why}" if ok else (
        f"self-fix {rec['sig']} is bad ({why}) and could not be undone by itself; please run: "
        f"git revert {rec['before'][:12]}..{rec['after'][:12]} in {root.name}")
    log_event(cfg, STAGE, "warn" if ok else "error", text, notify_owner=True, sig=rec["sig"])
    return "rolled back" if ok else "roll back failed"


def follow_up(conn: Any, cfg: Any, now: datetime, *, git: Any = None) -> str | None:
    """Judge the fix being watched: push it, undo it, or keep waiting."""
    rec = _pending(conn)
    if rec is None:
        return None
    state, why = health(conn, rec, now)
    if state == "wait":
        return why
    if state == "bad":
        return roll_back(conn, cfg, rec, why, git=git)
    rs = selfheal.repo_settings(cfg, conn, git)[rec["repo"]]
    root, prefixes = rs["root"], selfheal.private_prefixes(cfg)
    remote = selfheal.resolve_push_remote(root, rs["push_remote"], git, prefixes)
    pushed = False
    if remote and selfheal.push_allowed(root, remote, git=git, prefixes=prefixes):
        pushed, _ = _git(git, ["push", remote, rs["base_branch"]], root, 180)
    db.kv_set(conn, PENDING, "")
    if pushed:
        conn.execute("UPDATE fix_promotions SET pushed=1 WHERE sig=? AND merged_sha=?", (rec["sig"], rec["after"]))
        conn.commit()
    log_event(cfg, STAGE, "info" if pushed else "warn", f"self-fix {rec['sig']} runs well, " +
              ("pushed" if pushed else "but the push did not work; push by hand"), notify_owner=True, sig=rec["sig"])
    return "good, pushed" if pushed else "good, not pushed"
