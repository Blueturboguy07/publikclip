"""Layer B fixer job (docs/SELF_IMPROVE.md sections 4.9 to 4.12): give a captured failure bundle to a coding agent in a
throwaway git worktree, check the patch with code-enforced guards, run the test suite, and only then mark the fix
`ready`. `promote` is the only function that merges, and only fast-forward into the deploy branch.

Never imported by the loop, refuses to run when AUTOCLIP_IN_LOOP is set (H3), never touches a base branch in the live
checkout except through `promote`, never pushes anything but `fix/<sig>` (H6).
"""

from __future__ import annotations

import ast
import filecmp
import fnmatch
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from . import db, selfheal
from .config import iso, log_event
from .selfheal import GitRunner, contains_secret, redact

STAGE = "fixer"
EM = chr(0x2014)

PROTECTED_PATHS = (
    "src/autoclip/post/pacing.py", "src/autoclip/post/schedule.py", "src/autoclip/warmup.py", "src/autoclip/config.py", "src/autoclip/db.py", "src/autoclip/scout/scoring.py",
    "src/autoclip/niche.py", "src/autoclip/notify.py", "src/autoclip/learn.py", "src/autoclip/selfheal.py",
    "src/autoclip/fixer.py", "src/autoclip/cli_fixes.py", "pyproject.toml", "uv.lock", "docs/SELF_IMPROVE.md",
)
PROTECTED_DIRS = ("tests", ".github", "vendor")
PROTECTED_BASENAMES = ("pyproject.toml", "uv.lock", "package.json", "package-lock.json", "Cargo.toml", "Cargo.lock")
PROTECTED_DIR_PATHS = ("scripts/windows",)  # a directory chain, at any depth
PROTECTED_GLOBS = ("accounts.yaml*", "*.env*", "*.pem", "*.key")
PROTECTED_TOKENS = (
    "PAUSE", "pause_file", "paused", "BLOCKING_EVENTS", "blocked_until", "block_windows", "block_state",
    "account_events", "HARD_MAX_PER_DAY", "MIN_GAP_ACCOUNT_MIN", "NO_POST_DAYS", "daily_cap",
    "min_gap_between_posts_min", "MAX_FAILS", "SUBMIT_WINDOW_MIN", "BANNED_HASHTAGS", "geo_language_hits",
    "UGC_PATTERNS", "GAMBLING_ADULT_PATTERNS", "FORBIDDEN_EDIT_PATTERNS", "budget_gate", "account_ready",
    "plan_allows", "next_slot", "cooldown", "consec_fail", "BlockedError", "ensure_clear", "idempotency_key",
    "ShareUnknown", "phash", "originality",
)
# module names a patch may not shadow with a new file or package, nor reach by name through dynamic access
PROTECTED_MODULE_STEMS = ("pacing", "config", "db", "scoring", "niche", "notify", "learn", "selfheal", "fixer", "cli_fixes")
GUARDED_MODULE = "pacing"  # an added line naming it is allowed only in a file that already named it before the patch
_DYNAMIC = re.compile(r"setattr\s*\(|__dict__|importlib|__import__|import_module|sys\.modules|\bvars\s*\(|globals\s*\(|locals\s*\("
                      r"|\bexec\s*\(|\beval\s*\(|(?<![\w.])compile\s*\(|getattr\s*\(|__\w*attr\w*__|attrgetter|__builtins__|__globals__"
                      r"|__loader__|__spec__|\bModuleType\b")
MAX_NEW_BINARY_BYTES = 200 * 1024
_BUILDS_NAMES = re.compile(r"\+|\.join\s*\(|\.format\s*\(|%\s*[(\w]|\bf[\"']|chr\s*\(|\[::-1\]|base64|codecs|bytes\.fromhex|\.decode")
_BUILDS_STR = re.compile(r"[\"']\s*\+|\+\s*[\"']|\.join\s*\(|\.format\s*\(|[\"']\s*%\s*[(\w]|\bf[\"']|chr\s*\(|\[::-1\]|base64|codecs|bytes\.fromhex|\.decode")
LOOP_ALLOWED_FUNCTIONS = ("join_stage", "_apply_join_result")
MAX_FILES = 6
MAX_LINES = 250
LOCK_STALE_S = 4 * 3600


class FixerRefused(Exception):
    pass


class PromoteRefused(Exception):
    pass


# ---- protocols and result types ---------------------------------------------------------------------------------

@dataclass
class AgentResult:
    ok: bool
    summary: str = ""
    log_path: Path | None = None


@dataclass
class TestResult:
    __test__ = False  # not a pytest class
    exit_code: int
    summary: str = ""
    collected: int = 0
    failed: frozenset[str] = frozenset()  # ids of the failing tests, when the runner can name them


class AgentRunner(Protocol):
    def run(self, prompt: str, cwd: Path, timeout_s: int, env: Mapping[str, str]) -> AgentResult: ...


class TestRunner(Protocol):
    __test__ = False

    def run(self, cmd: Sequence[str], cwd: Path, timeout_s: int) -> TestResult: ...


@dataclass
class FixOutcome:
    sig: str
    attempt_id: int | None
    status: str
    branch: str
    base_sha: str | None
    head_sha: str | None
    tests_summary: str
    violations: list[str]
    pushed: bool


@dataclass
class PromoteResult:
    sig: str
    repo: str
    base_branch: str
    merged_sha: str
    pushed: bool
    push_error: str = ""
    message: str = "restart the loop to pick this up"


# Added to every claude command, after the owner's own arguments. The agent may edit files without a prompt, but only
# inside its working directory (the isolated clone): --restricted removes the shell and web tools, confines the file
# tools to the working directory, ignores the user's settings files and refuses bypassPermissions. Nobody answers a
# prompt, so anything else that would ask is denied. Without this every edit was denied (24 of the first 35 attempts).
CLAUDE_CONFINED_ARGS = ("--restricted", "--strict-mcp-config", "--permission-mode", "acceptEdits",
                        "--permission-prompts", "none")
_WIDENS_ACCESS = re.compile(r"(?i)^--(?:(?:allow-)?dangerously-skip-permissions|add-dir|settings|tools|allowed-?tools|mcp-config)(?:=|$)")


def confined_cmd(cmd: Sequence[str]) -> list[str]:
    """`cmd` with the confinement flags when it runs claude, else unchanged. Refuses arguments that widen the access."""
    out = [str(x) for x in cmd]
    if not out or not Path(out[0]).stem.lower().startswith("claude"):
        return out
    bad = [a.split("=", 1)[0] for a in out[1:] if _WIDENS_ACCESS.match(a)]
    if bad:
        raise FixerRefused(f"settings.selfheal.agent_cmd may not use {', '.join(bad)}")
    return [*out, *CLAUDE_CONFINED_ARGS]


GEMINI_KEY_DIR: Path | None = None


class ClaudeAgentRunner:
    """Runs settings.selfheal.agent_cmd with the prompt on stdin, inside the isolated clone, with a minimal environment
    and, for claude, file edits allowed in that clone only (confined_cmd)."""

    def __init__(self, cmd: Sequence[str], log_dir: Path | None = None) -> None:
        self.cmd = list(cmd)
        self.log_dir = log_dir

    def run(self, prompt: str, cwd: Path, timeout_s: int, env: Mapping[str, str]) -> AgentResult:
        log_path: Path | None = None
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log_path = self.log_dir / f"agent-{int(time.time())}.log"
        try:
            cp = subprocess.run(confined_cmd(self.cmd), input=prompt, cwd=str(cwd), env=dict(env), capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return AgentResult(False, "agent timeout", log_path)
        except OSError as e:
            return AgentResult(False, f"agent could not start: {type(e).__name__}", log_path)
        if log_path is not None:
            try:
                log_path.write_text(selfheal.redact((cp.stdout or "") + "\n" + (cp.stderr or "")), encoding="utf-8")
            except OSError:
                pass
        failure = (cp.stdout or "") + "\n" + (cp.stderr or "")
        if (cp.returncode != 0 and os.environ.get("AUTOCLIP_NO_AGENT_FALLBACK") != "1"
                and Path(self.cmd[0]).stem.lower().startswith("claude")
                and re.search(r"weekly limit|hit your|usage limit|rate limit|not logged in|please run /login", failure, re.I)):
            gemini_bin = shutil.which("gemini")
            if gemini_bin:
                child_env = dict(env)
                sa = GEMINI_KEY_DIR / "gemini-sa.json" if GEMINI_KEY_DIR else None
                if sa is not None and sa.exists():
                    folder = sa.parent
                    try:
                        cap_data = json.loads((folder / "gemini_config.json").read_text(encoding="utf-8-sig"))
                        cap = float(cap_data.get("cap_usd", 995.0))
                    except (OSError, ValueError, TypeError, json.JSONDecodeError):
                        cap = 995.0
                    try:
                        spend_data = json.loads((folder / "gemini_spend.json").read_text(encoding="utf-8-sig"))
                        spent = float(spend_data.get("usd", 0.0))
                    except (OSError, ValueError, TypeError, json.JSONDecodeError):
                        spent = 0.0
                    if spent < cap:
                        try:
                            sa_data = json.loads(sa.read_text(encoding="utf-8-sig"))
                        except (OSError, ValueError, json.JSONDecodeError):
                            sa_data = {}
                        child_env.update({"GOOGLE_APPLICATION_CREDENTIALS": str(sa),
                                          "GOOGLE_GENAI_USE_VERTEXAI": "true",
                                          "GOOGLE_CLOUD_PROJECT": str(sa_data.get("project_id") or ""),
                                          "GOOGLE_CLOUD_LOCATION": "global",
                                          "GEMINI_CLI_TRUST_WORKSPACE": "true"})
                    else:
                        child_env = {}
                if child_env:
                    try:
                        fallback = subprocess.run([gemini_bin, "-p", "", "--approval-mode", "auto_edit", "-m", "gemini-4-neon"],
                                                  input=prompt, cwd=str(cwd), env=child_env, capture_output=True,
                                                  text=True, encoding="utf-8", errors="replace", timeout=timeout_s)
                    except (OSError, subprocess.TimeoutExpired):
                        fallback = None
                    if fallback is not None:
                        if log_path is not None:
                            try:
                                log_path.write_text(selfheal.redact((fallback.stdout or "") + "\n" + (fallback.stderr or "")), encoding="utf-8")
                            except OSError:
                                pass
                        answer = " ".join((fallback.stdout or "").split())[-300:]
                        return AgentResult(fallback.returncode == 0, answer if fallback.returncode == 0 else f"Gemini fallback exit {fallback.returncode}", log_path)
        tail = " ".join((cp.stdout or "").split())[-300:]
        return AgentResult(cp.returncode == 0, tail if cp.returncode == 0 else f"agent exit {cp.returncode}", log_path)


class PytestRunner:
    __test__ = False

    def run(self, cmd: Sequence[str], cwd: Path, timeout_s: int) -> TestResult:
        try:
            # below normal priority: the suite must not slow a render or a post on the same PC
            cp = subprocess.run(list(cmd), cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=timeout_s,
                                creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
        except subprocess.TimeoutExpired:
            return TestResult(124, "test timeout", 0)
        except OSError as e:
            return TestResult(127, f"test command could not start: {type(e).__name__}", 0)
        lines = [ln.strip() for ln in (cp.stdout or "").splitlines() if ln.strip()]
        summary = lines[-1] if lines else f"exit {cp.returncode}"
        collected = sum(int(n) for n in re.findall(r"(\d+) (?:passed|failed|error)", summary))
        if cp.returncode == 0 and collected == 0 and "no tests ran" not in summary.lower():
            collected = 1
        failed = frozenset(m.group(1) for m in (re.match(r"(?:FAILED|ERROR) (\S+)", ln) for ln in lines) if m)
        return TestResult(cp.returncode, summary[:200], collected, failed)


# ---- guards -------------------------------------------------------------------------------------------------------

def _norm_path(path: str) -> str:
    p = path.replace("\\", "/")
    if p.startswith("./"):
        p = p[2:]
    return p[len("autoclip/"):] if p.startswith("autoclip/") else p


def _is_protected(path: str, extra: Sequence[str]) -> bool:
    p = _norm_path(path)
    parts = p.split("/")
    if p in PROTECTED_PATHS or any(d in parts[:-1] for d in PROTECTED_DIRS):
        return True
    base = parts[-1]
    if base in PROTECTED_BASENAMES or base.lower() in PROTECTED_BASENAMES:
        return True
    chain = "/" + "/".join(parts[:-1]) + "/"
    if any(f"/{d}/" in chain for d in PROTECTED_DIR_PATHS):
        return True
    if any(fnmatch.fnmatchcase(base, g) or fnmatch.fnmatchcase(p, g) for g in PROTECTED_GLOBS):
        return True
    for e in extra:
        en = _norm_path(e)
        if p == en or (en.endswith("/") and p.startswith(en)) or fnmatch.fnmatchcase(p, en) or fnmatch.fnmatchcase(base, en):
            return True
    return False


def _parse_numstat(text: str) -> list[tuple[str, int, str]]:
    out: list[tuple[str, int, str]] = []
    for ln in (text or "").splitlines():
        parts = ln.split("\t", 2)
        if len(parts) != 3:
            continue
        a, d, path = parts
        n = (int(a) if a.isdigit() else 0) + (int(d) if d.isdigit() else 0)
        out.append((path.strip(), n, ln))
    return out


@dataclass
class _FileDiff:
    path: str
    new: bool = False
    symlink: bool = False
    removed: list[int] = None  # type: ignore[assignment]
    added: list[int] = None  # type: ignore[assignment]
    lines: list[str] = None  # type: ignore[assignment]
    plus: list[str] = None  # type: ignore[assignment]  (added lines only)

    def __post_init__(self) -> None:
        self.removed, self.added, self.lines, self.plus = [], [], [], []


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _parse_u0(text: str) -> list[_FileDiff]:
    files: list[_FileDiff] = []
    cur: _FileDiff | None = None
    in_hunk = False
    for ln in (text or "").splitlines():
        if ln.startswith("diff --git "):
            m = re.match(r"diff --git a/(.*?) b/(.*)$", ln)
            cur = _FileDiff(m.group(2) if m else ln[11:])
            files.append(cur)
            in_hunk = False
        elif cur is None:
            continue
        elif ln.startswith("@@"):
            in_hunk = True
            m = _HUNK.match(ln)
            if m:
                a, b = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
                c, d = int(m.group(3)), int(m.group(4) if m.group(4) is not None else 1)
                cur.removed.extend(range(a, a + b))
                cur.added.extend(range(c, c + d))
        elif in_hunk:
            if ln.startswith("+") or ln.startswith("-"):
                cur.lines.append(ln[1:])
                if ln.startswith("+"):
                    cur.plus.append(ln[1:])
        elif ln.startswith("new file mode"):
            cur.new = True
            if ln.split()[-1] == "120000":
                cur.symlink = True
        elif ln.split()[-1:] == ["120000"] and ln.startswith(("index ", "new mode ", "old mode ")):
            cur.symlink = True
        elif ln.startswith("+++ "):
            if ln[4:] != "/dev/null":
                cur.path = ln[4:].removeprefix("b/")
        elif ln.startswith("--- ") and ln[4:] == "/dev/null":
            cur.new = True
    return files


def _func_spans(src: str) -> list[tuple[str, int, int]]:
    spans: list[tuple[str, int, int]] = []
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return spans
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = min([node.lineno] + [d.lineno for d in node.decorator_list])
            spans.append((node.name, start, node.end_lineno or node.lineno))
    return spans


def _enclosing(spans: list[tuple[str, int, int]], line: int) -> str:
    best: tuple[str, int, int] | None = None
    for s in spans:
        if s[1] <= line <= s[2] and (best is None or (s[2] - s[1]) < (best[2] - best[1])):
            best = s
    return best[0] if best else "<module>"


def _outer(spans: list[tuple[str, int, int]], line: int) -> str:
    """Name of the outermost function containing `line` (a method counts as its own function)."""
    return _enclosing(spans, line)


def _show(git: Any, root: Path, ref: str, path: str) -> str | None:
    try:
        cp = selfheal._g(git, ["show", f"{ref}:{path}"], root, 30)
    except Exception:
        return None
    return cp.stdout if selfheal._ok(cp) else None


def check_patch(root: Path, base: str, head: str, *, git: GitRunner | None = None, extra_paths: Sequence[str] = (),
                extra_tokens: Sequence[str] = ()) -> list[str]:
    """Violation strings for the diff base..head (empty means pass). The constants are a floor: extras only add."""
    root = Path(root)
    viol: list[str] = []

    def add(v: str) -> None:
        if v not in viol:
            viol.append(v)

    num = _parse_numstat(selfheal._g(git, ["diff", "--no-renames", "--numstat", base, head], root, 60).stdout or "")
    u0 = _parse_u0(selfheal._g(git, ["diff", "--no-renames", "-U0", base, head], root, 60).stdout or "")
    files = {p for p, _n, _l in num} | {f.path for f in u0}
    total_lines = sum(n for _p, n, _l in num)
    if len(files) > MAX_FILES or total_lines > MAX_LINES:
        add(f"too_large:{len(files)}files,{total_lines}lines")
    tokens = list(dict.fromkeys([*PROTECTED_TOKENS, *[str(t) for t in extra_tokens if str(t)]]))
    for p in sorted(files):
        if _is_protected(p, extra_paths):
            add(f"protected_path:{p}")
    for f in u0:
        np_ = _norm_path(f.path)
        if np_ == "src/autoclip/loop.py":
            bad = _loop_violations(git, root, base, head, f)
            for fn in bad:
                add(f"protected_function:loop.py:{fn}")
        joined = _join_literals("\n".join(f.lines))  # "PA" + "USE" is the token PAUSE
        for tok in tokens:
            if any(tok in ln for ln in f.lines) or tok in joined:
                add(f"protected_token:{tok}:{f.path}")
        if f.new and not np_.startswith("src/"):
            add(f"new_file_outside_src:{f.path}")
        if f.symlink:
            add(f"symlink:{f.path}")
        if f.new:
            for comp in np_.lower().split("/"):
                if comp.split(".")[0] in PROTECTED_MODULE_STEMS:
                    add(f"shadows_protected_module:{f.path}")
                    break
        viol_ref = _protected_reference(git, root, base, f)
        if viol_ref:
            add(f"{viol_ref}:{f.path}")
    binary = {_norm_path(p) for p, _n, ln in num if ln.startswith("-\t-\t")}
    new_paths = {_norm_path(f.path) for f in u0 if f.new}
    for p in sorted(files):
        np_ = _norm_path(p)
        if np_.startswith("src/") and (np_ in binary or np_ in new_paths):
            try:
                cp = selfheal._g(git, ["cat-file", "-s", f"{head}:{p}"], root, 30)
                size = int(selfheal._out(cp)) if selfheal._ok(cp) else 0
            except Exception:  # noqa: BLE001
                size = 0
            if size > MAX_NEW_BINARY_BYTES and (np_ in binary or np_ in new_paths):
                add(f"large_file:{p}")
    return viol


_ADJACENT_LITERALS = re.compile(r"""(["'])[ \t\r\n\\]*\+?[ \t\r\n\\]*["']""")


def _join_literals(text: str) -> str:
    """Adjacent string literals, joined with + or just next to each other, are merged ("PA" + "USE" becomes "PAUSE"),
    repeatedly, so a protected token cannot be hidden by splitting it."""
    for _ in range(8):
        nxt = _ADJACENT_LITERALS.sub("", text)
        if nxt == text:
            break
        text = nxt
    return text


def _protected_reference(git: Any, root: Path, base: str, f: _FileDiff) -> str | None:
    """A violation name when the added lines of `f` reach a protected module that the file did not reach before: a
    line naming `pacing`, or dynamic access (setattr, getattr, importlib, __dict__ ...) next to a protected module name
    or a built-up string."""
    if not f.plus:
        return None
    old = None if f.new else _show(git, root, base, f.path)
    for ln in f.plus:
        low = ln.lower()
        if GUARDED_MODULE in low and not (old is not None and GUARDED_MODULE in old.lower()):
            return f"protected_reference:{GUARDED_MODULE}"
    if any(_DYNAMIC.search(ln) for ln in f.plus):
        names = [stem for stem in PROTECTED_MODULE_STEMS if any(re.search(rf"\b{stem}\b", ln.lower()) for ln in f.plus)]
        names += _module_aliases("\n".join(f.plus) + "\n" + (old or ""))  # `import db as _m`: _m is db
        for i, ln in enumerate(f.plus):
            if not _DYNAMIC.search(ln):
                continue
            near = f.plus[max(0, i - 3):i + 4]  # a name built on a neighbouring line is as good as one on this line
            if _BUILDS_NAMES.search(ln) or any(_BUILDS_STR.search(x) for x in near) or any(re.search(rf"\b{n}\b", ln.lower()) for n in names):
                return "dynamic_protected_access"
    return None


_ALIAS = re.compile(r"(?m)^\s*(?:from\s+[\w.]+\s+import\s+(?P<a>[\w, ]+?)|import\s+(?P<b>[\w.]+))\s+as\s+(?P<alias>\w+)\s*$"
                    r"|^\s*from\s+[\w.]+\s+import\s+(?P<c>[\w, ]+?)\s*$")


def _module_aliases(text: str) -> list[str]:
    """Names (aliases) under which `text` imports a protected module."""
    out: list[str] = []
    for m in _ALIAS.finditer(text):
        if m.group("alias"):
            target = (m.group("a") or m.group("b") or "").split(",")[0].strip().split(".")[-1]
            if target in PROTECTED_MODULE_STEMS:
                out.append(m.group("alias"))
    return out


def _loop_violations(git: Any, root: Path, base: str, head: str, f: _FileDiff) -> list[str]:
    old = _show(git, root, base, f.path)
    new = _show(git, root, head, f.path)
    if old is None or new is None:
        return ["unknown"]
    old_spans, new_spans = _func_spans(old), _func_spans(new)
    bad: list[str] = []
    for ln in f.removed:
        fn = _outer(old_spans, ln)
        if fn not in LOOP_ALLOWED_FUNCTIONS and fn not in bad:
            bad.append(fn)
    for ln in f.added:
        fn = _outer(new_spans, ln)
        if fn not in LOOP_ALLOWED_FUNCTIONS and fn not in bad:
            bad.append(fn)
    return bad


# ---- prompt ---------------------------------------------------------------------------------------------------------

_RULES = (
    "Rules:\n"
    "- Make the smallest change that fixes this failure signature. Do not change behaviour elsewhere.\n"
    "- Do not edit anything under tests/ or .github/. Do not edit pyproject.toml, uv.lock or docs.\n"
    "- Do not touch pacing, caps, blocks, the PAUSE file, retry counters or any gate (geo, language, UGC, budget, "
    "originality, duplicate).\n"
    "- Protected files you must not edit: post/pacing.py, config.py, db.py, scout/scoring.py, niche.py, notify.py, "
    "learn.py, selfheal.py, fixer.py, cli_fixes.py. In loop.py only join_stage and _apply_join_result may change.\n"
    "- Never add secrets, credentials or tokens anywhere. Never read accounts.yaml, profile directories or state.db.\n"
    "- At most 6 files and 250 changed lines in total. New files only under src/.\n"
    "- Do not run git commands that change history. Leave the edits uncommitted in the working tree."
)

_HEADER_WORDS = re.compile(r"(?i)set-cookie|cookie|authorization")


def build_prompt(bundle: Mapping[str, Any], *, work_dir: Path, assets: Mapping[str, str] | None = None) -> str:
    """The agent prompt, built only from the (already redacted) bundle plus fixed rules text. It names no path outside
    the working directory: `assets` maps "page_html" and "screenshot" to the copy inside it."""
    err = bundle.get("error") or {}
    lines = [
        "You are fixing one recurring failure of an automation program. Work only inside the current directory.",
        "",
        "Failure bundle:",
        f"- signature: {_one_line(bundle.get('signature'), 20)}",
        f"- stage: {_one_line(bundle.get('stage'), 60)}",
        f"- lane: {_one_line(bundle.get('lane'), 80)}",
        f"- classification: {_one_line(bundle.get('classification'), 60)}",
        f"- error type: {_one_line(err.get('type'), 120)}",
        f"- error message: {_one_line(err.get('message'), 600)}",
        f"- normalized message: {_one_line(err.get('normalized'), 300)}",
        f"- top frame: {_one_line(bundle.get('top_frame'), 240)}",
    ]
    srcs = bundle.get("source_files") or []
    if srcs:
        lines.append("- likely source files: " + ", ".join(_one_line(s.get("path"), 200) for s in srcs if isinstance(s, dict)))
    for key, label in (("page_html", "page snapshot (redacted html, read it if you need the page structure)"),
                       ("screenshot", "screenshot (read the image if you can)")):
        rel = bundle.get(key)
        if rel and selfheal.asset_rel_ok(str(bundle.get("id") or ""), rel):
            copy = (assets or {}).get(key)
            shown = f"{rel}" + (f" (readable here as {copy})" if copy else "")
            lines.append(f"- {label}: {shown}")
    tb = str(bundle.get("traceback") or "")
    if tb:
        lines += ["", "Traceback (redacted):", tb[-6000:]]
    tail = [str(x) for x in (bundle.get("log_tail") or [])][-15:]
    if tail:
        lines += ["", "Recent log lines (redacted):", *tail]
    lines += ["", _RULES, "",
              "Task: make the smallest change that fixes this failure signature, then stop. Say in one line what you "
              "changed."]
    text = _HEADER_WORDS.sub("<header>", "\n".join(lines))
    text = text.replace(EM, ", ")
    if contains_secret(text):
        text = redact(text)
    return text


# ---- helpers --------------------------------------------------------------------------------------------------------

def _nodash(s: str) -> str:
    return (s or "").replace(EM, ", ")


def _now(now: datetime | None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _rev(git: Any, cwd: Path, ref: str = "HEAD") -> str | None:
    try:
        cp = selfheal._g(git, ["rev-parse", ref], cwd, 30)
    except Exception:
        return None
    return selfheal._out(cp) if selfheal._ok(cp) and selfheal._out(cp) else None


def _first_line(text: str, default: str, limit: int) -> str:
    """The first non-empty line of git's stderr, whole (never cut mid-URL), up to `limit` characters, redacted."""
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if ln:
            return selfheal.strip_controls(redact(ln))[:limit]
    return default


def _branch_name(sig: str, cycle: int) -> str:
    return f"fix/{sig}" if cycle <= 1 else f"fix/{sig}-c{cycle}"


def _set_status(conn: sqlite3.Connection, sig: str, status: str, note: str | None = None) -> None:
    conn.execute("UPDATE fix_signatures SET status=?, note=COALESCE(?, note) WHERE sig=?", (status, note, sig))
    conn.commit()


def _latest_bundle(conn: sqlite3.Connection, sig: str) -> tuple[dict[str, Any], str] | None:
    for r in conn.execute("SELECT id, path FROM fix_bundles WHERE sig=? ORDER BY created_at DESC, rowid DESC", (sig,)):
        try:
            return json.loads(Path(r["path"]).read_text(encoding="utf-8")), r["id"]
        except (OSError, ValueError):
            continue
    return None


class _Lock:
    """An OS level exclusive lock on fixes/fixer.lock (like LoopLock). A leftover file that nobody holds does not block."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.fh: Any = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self.fh = fh
        return True

    def release(self) -> None:
        if self.fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        self.fh.close()
        self.fh = None


def _acquire_lock(cfg: Any) -> _Lock:
    lock = _Lock(Path(cfg.home) / "fixes" / "fixer.lock")
    if not lock.acquire():
        raise FixerRefused("another fixer is running (fixes/fixer.lock is held)")
    return lock


def _attempts_in_cycle(conn: sqlite3.Connection, sig: str, cycle: int) -> int:
    return conn.execute("SELECT COUNT(*) n FROM fix_attempts WHERE sig=? AND cycle=?", (sig, cycle)).fetchone()["n"]


def _git_has_identity(git: Any, cwd: Path) -> bool:
    try:
        cp = selfheal._g(git, ["config", "user.email"], cwd, 20)
        cp2 = selfheal._g(git, ["config", "user.name"], cwd, 20)
    except Exception:
        return False
    return selfheal._ok(cp) and bool(selfheal._out(cp)) and selfheal._ok(cp2) and bool(selfheal._out(cp2))


def _remove_worktree(git: Any, root: Path, work: Path) -> None:
    try:
        selfheal._g(git, ["worktree", "remove", "--force", str(work)], root, 60)
    except Exception:
        pass
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(_agent_dir(work), ignore_errors=True)
    try:
        selfheal._g(git, ["worktree", "prune"], root, 60)
    except Exception:
        pass


# ---- run -------------------------------------------------------------------------------------------------------------

def run(conn: sqlite3.Connection, cfg: Any, *, sig: str | None = None, limit: int = 3, dry_run: bool = False,
        agent: AgentRunner | None = None, git: GitRunner | None = None, tests: TestRunner | None = None,
        now: datetime | None = None) -> list[FixOutcome]:
    if os.environ.get("AUTOCLIP_IN_LOOP"):
        raise FixerRefused("the fixer never runs inside the loop (AUTOCLIP_IN_LOOP is set)")
    if not selfheal.enabled(cfg):
        raise FixerRefused("self-heal is disabled (settings.selfheal.enabled is false)")
    when = _now(now)
    lock = _acquire_lock(cfg)
    try:
        cands = _candidates(conn, cfg, sig, limit, when)
        outcomes: list[FixOutcome] = []
        for row in cands:
            outcomes.append(_fix_one(conn, cfg, row, dry_run=dry_run, agent=agent, git=git, tests=tests, now=when))
        return outcomes
    finally:
        lock.release()


def _is_verdict_row(row: sqlite3.Row) -> bool:
    return selfheal.is_verdict(row["error_norm"])


def _candidates(conn: sqlite3.Connection, cfg: Any, sig: str | None, limit: int, now: datetime) -> list[sqlite3.Row]:
    max_attempts = int(selfheal.sh_setting(cfg, "max_fix_attempts", 2))
    if sig:
        if not conn.execute("SELECT 1 FROM fix_signatures WHERE sig=?", (sig,)).fetchone():
            sig = selfheal.resolve_sig(conn, sig)
        row = conn.execute("SELECT * FROM fix_signatures WHERE sig=?", (sig,)).fetchone()
        if row is None or row["status"] not in ("muted", "fix_failed", "needs_owner", "ready"):
            return []
        if _is_verdict_row(row):
            raise FixerRefused(f"sig {row['sig']} is a content verdict, not a code fault; not attempted")
        rows = [row]
    else:
        # no SQL LIMIT: verdict rows are skipped below, so a limit here could hide every real fault behind them
        rows = conn.execute("SELECT * FROM fix_signatures WHERE status IN ('muted','fix_failed') "
                            "ORDER BY COALESCE(muted_at, first_seen), sig").fetchall()
    out: list[sqlite3.Row] = []
    for r in rows:
        if _is_verdict_row(r):
            continue
        if r["status"] == "fix_failed" and _attempts_in_cycle(conn, r["sig"], r["cycle"]) >= max_attempts:
            _set_status(conn, r["sig"], "needs_owner", "fix attempts used up, needs the owner")
            log_event(cfg, STAGE, "warn", f"self-heal: {r['lane']} needs you, {max_attempts} fix attempts failed "
                      f"(sig {r['sig']})", notify_owner=True, sig=r["sig"])
            continue
        out.append(r)
        if len(out) >= max(int(limit), 1):
            break
    return out


def _fix_one(conn: sqlite3.Connection, cfg: Any, row: sqlite3.Row, *, dry_run: bool, agent: Any, git: Any, tests: Any,
             now: datetime) -> FixOutcome:
    sig, cycle, lane = row["sig"], int(row["cycle"]), row["lane"]
    branch = _branch_name(sig, cycle)
    found = _latest_bundle(conn, sig)
    repo_name = ((found[0].get("source_files") or [{}])[0].get("repo") if found else None) or row["repo"] or "autoclip"
    repos = selfheal.repo_settings(cfg, conn, git)
    fixes = Path(cfg.home) / "fixes"
    rs = repos.get(repo_name)
    if found is None or rs is None:
        why = "no bundle for this signature" if found is None else f"unknown repo {repo_name}"
        return _fail_early(conn, cfg, sig, cycle, branch, repo_name, why, dry_run, now)
    bundle, bundle_id = found
    root: Path = rs["root"]
    work = fixes / "work" / sig
    prompt = build_prompt(bundle, work_dir=work)
    if dry_run:
        return FixOutcome(sig, None, "dry_run", branch, None, None,
                          f"plan: repo={repo_name} branch={branch} bundle={bundle_id} prompt_bytes={len(prompt)}",
                          [], False)
    started = iso(now)
    cur = conn.execute("INSERT INTO fix_attempts(sig,cycle,bundle_id,repo,branch,agent,started_at,status) "
                       "VALUES(?,?,?,?,?,?,?,?)",
                       (sig, cycle, bundle_id, repo_name, branch,
                        " ".join(selfheal.sh_setting(cfg, "agent_cmd", ["claude", "-p", "--model", "claude-sonnet-5-5"])[:1]),
                        started, "error"))
    attempt_id = int(cur.lastrowid)
    conn.commit()
    _set_status(conn, sig, "fixing")
    state: dict[str, Any] = {"status": "error", "base_sha": None, "head_sha": None, "tests_passed": None,
                             "tests_summary": "", "diff_stat": "", "violations": [], "pushed": 0, "log_path": None}
    base_wt = fixes / "work" / f"{sig}-base"
    try:
        _run_attempt(conn, cfg, sig, lane, branch, rs, bundle, bundle_id, prompt, work, base_wt, state,
                     agent, git, tests)
    except Exception as e:  # noqa: BLE001
        state["status"] = "error"
        state["tests_summary"] = state["tests_summary"] or f"fixer error: {type(e).__name__}"
        log_event(cfg, STAGE, "error", "fixer attempt crashed", sig=sig, error=repr(e))
    finally:
        _remove_worktree(git, root, work)
        _remove_worktree(git, root, base_wt)
    st = state["status"]
    conn.execute("UPDATE fix_attempts SET finished_at=?, status=?, base_sha=?, head_sha=?, tests_passed=?, "
                 "tests_summary=?, diff_stat=?, violations=?, pushed=?, log_path=? WHERE id=?",
                 (iso(_now(None)), st, state["base_sha"], state["head_sha"], state["tests_passed"],
                  _nodash(state["tests_summary"]), state["diff_stat"], json.dumps(state["violations"]),
                  int(state["pushed"]), state["log_path"], attempt_id))
    conn.commit()
    if st == "ready":
        _set_status(conn, sig, "ready")
        log_event(cfg, STAGE, "info", f"self-heal: fix ready for {lane} (sig {sig}, branch {branch}); review, then: "
                  f"autoclip fixes promote {sig}", notify_owner=True, sig=sig)
    else:
        note = "the test suite was already red before the fix" if st == "blocked_baseline" else None
        _set_status(conn, sig, "fix_failed", note)
        if st == "blocked_baseline":
            log_event(cfg, STAGE, "warn", f"self-heal: fix for {lane} blocked, the test suite was red before the fix "
                      f"(sig {sig})", notify_owner=True, sig=sig)
    return FixOutcome(sig, attempt_id, st, branch, state["base_sha"], state["head_sha"],
                      _nodash(state["tests_summary"]), list(state["violations"]), bool(state["pushed"]))


def _fail_early(conn: sqlite3.Connection, cfg: Any, sig: str, cycle: int, branch: str, repo: str, why: str,
                dry_run: bool, now: datetime) -> FixOutcome:
    if dry_run:
        return FixOutcome(sig, None, "dry_run", branch, None, None, f"plan: cannot fix, {why}", [], False)
    cur = conn.execute("INSERT INTO fix_attempts(sig,cycle,repo,branch,started_at,finished_at,status,tests_summary) "
                       "VALUES(?,?,?,?,?,?,?,?)", (sig, cycle, repo, branch, iso(now), iso(now), "error", why))
    conn.commit()
    _set_status(conn, sig, "fix_failed", why)
    return FixOutcome(sig, int(cur.lastrowid), "error", branch, None, None, why, [], False)


# Windows variables: the claude CLI (Bun) needs these to start and reach the network. Passed through only when present;
# nothing else (no keys, tokens or AUTOCLIP_*) goes into the agent env.
WINDOWS_ENV_PASSTHROUGH = (
    "SystemRoot", "windir", "ComSpec", "PATHEXT", "TMP", "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH",
    "ProgramFiles", "ProgramFiles(x86)", "ProgramData", "SystemDrive", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "OS",
)


def _agent_base_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "HOME", "USERPROFILE", "TEMP") if k in os.environ}
    # Normally absent on Mac and Linux, so nothing changes there; passed whenever present so it is testable anywhere.
    env.update({k: os.environ[k] for k in WINDOWS_ENV_PASSTHROUGH if k in os.environ})
    return env


AGENT_GIT_ENV = {  # the agent can run git, but not talk to any remote or use a stored credential (the clone's own
    # config already has no remote, no push default, an empty credential.helper and no hooks)
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
    "GIT_ALLOW_PROTOCOL": "none",  # no transport at all, so an explicit URL (https or ssh) cannot be pushed to either
}
_HARVEST_SKIP = {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", ".mypy_cache", ".ruff_cache",
                 ".tox", ".autoclip_home", ".fix_assets", "htmlcov", ".coverage", ".DS_Store"}
_CTRL_LINE = re.compile("[\\x00-\\x1f\\x7f-\\x9f\\u2028\\u2029]")


def _one_line(v: Any, limit: int) -> str:
    """Text for a commit subject: one line, no control, newline or bidi characters, so nothing can inject a trailer."""
    return " ".join(selfheal.strip_controls(_CTRL_LINE.sub(" ", str(v or ""))).split())[:limit]


def _agent_dir(work: Path) -> Path:
    return work.with_name(work.name + ".agent")


def _make_isolated_clone(git: Any, root: Path, work: Path, base_ref: str) -> tuple[bool, str]:
    """A standalone copy of the repo at `base_ref` in `work`: objects copied (no hardlinks), every remote removed, no
    push default, no credential helper, no hooks. Returns (ok, reason)."""
    steps: list[tuple[list[str], Path, str]] = [
        (["clone", "-q", "--local", "--no-hardlinks", "--no-checkout", str(root), str(work)], root.parent if root.parent.is_dir() else root, "clone"),
    ]
    for args, cwd, label in steps:
        cp = selfheal._g(git, args, cwd, 300)
        if not selfheal._ok(cp):
            return False, f"{label} failed: " + " ".join((getattr(cp, "stderr", "") or "").split())[:160]
    cfg_steps = [
        ["config", "remote.pushDefault", ""], ["config", "credential.helper", ""],
        ["config", "core.hooksPath", os.devnull], ["config", "protocol.allow", "never"],
    ]
    names = selfheal._remote_names(work, git)
    for n in names:
        selfheal._g(git, ["remote", "remove", n], work, 30)
    for args in cfg_steps:
        selfheal._g(git, args, work, 30)
    co = selfheal._g(git, ["checkout", "-q", "--detach", base_ref], work, 300)
    if not selfheal._ok(co):
        return False, "checkout failed: " + " ".join((getattr(co, "stderr", "") or "").split())[:160]
    if selfheal._remote_names(work, git):
        return False, "isolated clone still has a remote"
    return True, ""


def _walk_files(base: Path) -> dict[str, Path]:
    """Relative path -> path of every file or symlink under `base`, skipping caches and the agent's scratch dirs."""
    found: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in _HARVEST_SKIP]
        rel_dir = Path(dirpath).relative_to(base)
        for d in list(dirnames):
            if (Path(dirpath) / d).is_symlink():  # a symlinked directory is an entry, never descended into
                dirnames.remove(d)
                found[(rel_dir / d).as_posix()] = Path(dirpath) / d
        for f in filenames:
            if f in _HARVEST_SKIP or f.endswith(".pyc"):
                continue
            found[(rel_dir / f).as_posix()] = Path(dirpath) / f
    return found


def _harvest(agent_dir: Path, work: Path) -> None:
    """Make `work` (a trusted checkout of the base) hold the same files as the agent's clone: changed, new and removed
    files, symlinks kept as symlinks (the guard rejects them), exec bits kept. No git command runs in the clone."""
    theirs = _walk_files(agent_dir)
    ours = _walk_files(work)
    for rel in sorted(ours):
        if rel not in theirs:
            p = work / rel
            try:
                p.unlink()
            except OSError:
                pass
    for rel, src in sorted(theirs.items()):
        dst = work / rel
        if src.is_symlink():
            target = os.readlink(src)
            if dst.is_symlink() and os.readlink(dst) == target:
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.is_symlink() or dst.exists():
                dst.unlink()
            os.symlink(target, dst)
            continue
        if not src.is_file():
            continue
        if dst.is_symlink():
            dst.unlink()
        same = dst.is_file() and filecmp.cmp(src, dst, shallow=False)
        if not same:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        if (src.stat().st_mode & 0o111) != (dst.stat().st_mode & 0o111):
            shutil.copymode(src, dst)


def _resolve_base(git: Any, root: Path, base_branch: str, rs: Mapping[str, Any], prefixes: Sequence[str]
                  ) -> tuple[str | None, str]:
    """(sha, "") of the base: refs/heads/<base>, else refs/remotes/<remote>/<base>; (None, why) when neither exists."""
    tried = [f"refs/heads/{base_branch}"]
    sha = _rev(git, root, f"refs/heads/{base_branch}^{{commit}}")
    if sha:
        return sha, ""
    names = selfheal._remote_names(root, git)
    configured = str(rs.get("push_remote") or "")
    remote = selfheal.resolve_push_remote(root, configured, git, prefixes)
    cands = [remote] if remote else ([configured] if configured in names else [])
    for r in cands:
        ref = f"refs/remotes/{r}/{base_branch}"
        tried.append(ref)
        sha = _rev(git, root, f"{ref}^{{commit}}")
        if sha:
            return sha, ""
    return None, f"base branch {base_branch} not found (tried {', '.join(tried)}); fetch it or fix settings.selfheal.repos"


def _no_new_failure(result: TestResult, base: TestResult | None) -> bool:
    """The suite was red before the fix and the fix added nothing to it: every failing test is known by name in both."""
    return (base is not None and result.exit_code == 1 and base.exit_code == 1 and bool(getattr(result, "failed", None))
            and result.failed <= getattr(base, "failed", frozenset()))


def _relevant_gate(cfg: Any, runner_t: Any, cmd: Sequence[str], cwd: Path, timeout_s: int,
                   changed: Sequence[str]) -> str | None:
    """Only with selfheal.auto_promote: run the tests that name the changed modules. Their summary when there are some
    and all pass, else None."""
    if selfheal.sh_setting(cfg, "auto_promote", False) is not True:
        return None
    from . import autopromote

    files = autopromote.relevant_tests(cwd, changed)
    if not files:
        return None
    r = runner_t.run([*cmd, *files], cwd, timeout_s)
    return f"{len(files)} relevant test files: {r.summary}" if r.exit_code == 0 and r.collected >= 1 else None


def _run_attempt(conn: sqlite3.Connection, cfg: Any, sig: str, lane: str, branch: str, rs: dict[str, Any],
                 bundle: Mapping[str, Any], bundle_id: str, prompt: str, work: Path, base_wt: Path,
                 state: dict[str, Any], agent: Any, git: Any, tests: Any) -> None:
    root: Path = rs["root"]
    base_branch = rs["base_branch"]
    if not branch.startswith("fix/"):
        raise RuntimeError("refusing to use a non fix branch")
    _remove_worktree(git, root, work)
    work.parent.mkdir(parents=True, exist_ok=True)
    base_ref, why = _resolve_base(git, root, base_branch, rs, selfheal.private_prefixes(cfg))
    if base_ref is None:
        state["tests_summary"] = why
        return
    # The agent never touches the real repository: it works in an ISOLATED CLONE (a copy of the objects, no remote, no
    # push default, no credential helper), because a worktree shares the repo's remotes and config and a misbehaving
    # agent could push from it. Its result comes back as a file level diff into a trusted worktree (see _harvest).
    ok_clone, why = _make_isolated_clone(git, root, work, base_ref)
    if not ok_clone:
        state["tests_summary"] = why
        return
    base_sha = base_ref
    state["base_sha"] = base_sha
    empty_home = work / ".autoclip_home"
    empty_home.mkdir(parents=True, exist_ok=True)
    assets: dict[str, str] = {}
    assets_dir = work / ".fix_assets"
    for key in ("page_html", "screenshot"):  # bundle assets, copied next to the work so the prompt needs no outside path
        rel = bundle.get(key)
        # only a file inside this bundle's own asset folder is ever copied into the agent's workdir
        src = selfheal.asset_path(Path(cfg.home) / "fixes", str(bundle.get("id") or bundle_id), rel) if rel else None
        if src is not None and src.is_file():
            try:
                assets_dir.mkdir(exist_ok=True)
                shutil.copyfile(src, assets_dir / src.name)
                assets[key] = f".fix_assets/{src.name}"
            except OSError:
                pass
    prompt = build_prompt(bundle, work_dir=work, assets=assets)
    env = _agent_base_env()
    env["AUTOCLIP_HOME"] = str(empty_home)
    env.update(AGENT_GIT_ENV)
    runner = agent or ClaudeAgentRunner(selfheal.sh_setting(cfg, "agent_cmd", ["claude", "-p", "--model", "claude-sonnet-5-5"]),
                                        Path(cfg.home) / "fixes" / "agent-logs")
    timeout = int(selfheal.sh_setting(cfg, "agent_timeout_s", 1200))
    try:
        res = runner.run(prompt, cwd=work, timeout_s=timeout, env=env)
    except (TimeoutError, subprocess.TimeoutExpired):
        state["tests_summary"] = "agent timeout"
        return
    finally:
        shutil.rmtree(empty_home, ignore_errors=True)
        shutil.rmtree(assets_dir, ignore_errors=True)
    state["log_path"] = str(res.log_path) if getattr(res, "log_path", None) else None
    if not res.ok:
        state["tests_summary"] = _nodash(res.summary or "agent failed")
        return
    # bring the agent's result into a trusted worktree on fix/<sig>; the clone (and anything the agent left in its
    # .git: hooks, config, filters) is thrown away and never used for a git command
    agent_dir = _agent_dir(work)
    shutil.rmtree(agent_dir, ignore_errors=True)
    try:
        os.rename(work, agent_dir)
    except OSError as e:
        state["tests_summary"] = f"cannot collect the agent result: {type(e).__name__}"
        return
    add = selfheal._g(git, ["worktree", "add", "-B", branch, str(work), base_ref], root, 120)
    if not selfheal._ok(add):
        state["tests_summary"] = "worktree failed: " + " ".join((getattr(add, "stderr", "") or "").split())[:160]
        return
    try:
        _harvest(agent_dir, work)
    except OSError as e:
        state["tests_summary"] = f"cannot collect the agent result: {type(e).__name__}"
        return
    finally:
        shutil.rmtree(agent_dir, ignore_errors=True)
    selfheal._g(git, ["add", "-A"], work, 60)
    staged = selfheal._g(git, ["diff", "--cached", "--quiet"], work, 60)
    if getattr(staged, "returncode", 0) != 0:
        ident = [] if _git_has_identity(git, work) else ["-c", "user.name=autoclip-fixer",
                                                          "-c", "user.email=noreply@localhost"]
        err = bundle.get("error") or {}
        msg = _nodash(f"fix({_one_line(lane, 60)}): {_one_line(err.get('type'), 80) or 'Error'} in "
                      f"{_one_line(bundle.get('top_frame'), 160) or 'unknown'} [sig {sig}]"
                      f"\n\nBundle {_one_line(bundle_id, 80)}\nProposed by the autoclip fixer, not yet verified against the live site.")
        cm = selfheal._g(git, [*ident, "commit", "-q", "-m", msg], work, 120)
        if not selfheal._ok(cm):
            state["tests_summary"] = "commit failed: " + " ".join((getattr(cm, "stderr", "") or "").split())[:160]
            return
    head = _rev(git, work)
    state["head_sha"] = head
    if head is None or head == base_sha:
        state["status"] = "no_patch"
        state["tests_summary"] = "agent made no change"
        return
    try:
        stat = selfheal._g(git, ["diff", "--stat", base_sha, head], work, 60)
        state["diff_stat"] = selfheal._out(stat)
    except Exception:
        pass
    violations = check_patch(work, base_sha, head, git=git,
                             extra_paths=selfheal.sh_setting(cfg, "protected_paths", []),
                             extra_tokens=selfheal.sh_setting(cfg, "protected_tokens", []))
    if violations:
        state["status"], state["violations"] = "rejected_guard", violations
        state["tests_summary"] = "guard: " + "; ".join(violations)[:160]
        return
    runner_t = tests or PytestRunner()
    cmd = list(rs["test_cmd"])
    t_timeout = int(selfheal.sh_setting(cfg, "test_timeout_s", 2400))
    cwd = work / rs["test_cwd"] if (work / rs["test_cwd"]).is_dir() else work
    result = runner_t.run(cmd, cwd, t_timeout)
    passed = result.exit_code == 0 and result.collected >= 1
    state["tests_summary"] = result.summary
    state["tests_passed"] = int(passed)
    names = selfheal._out(selfheal._g(git, ["diff", "--name-only", "--no-renames", base_sha, head], work, 60)).splitlines()
    if not passed:
        base_ok = False
        br: TestResult | None = None
        try:
            _remove_worktree(git, root, base_wt)
            bw = selfheal._g(git, ["worktree", "add", "--detach", str(base_wt), base_sha], root, 120)
            if selfheal._ok(bw):
                bcwd = base_wt / rs["test_cwd"] if (base_wt / rs["test_cwd"]).is_dir() else base_wt
                br = runner_t.run(cmd, bcwd, t_timeout)
                base_ok = br.exit_code == 0 and br.collected >= 1
        finally:
            _remove_worktree(git, root, base_wt)
        relevant = None
        if not base_ok and _no_new_failure(result, br):
            relevant = _relevant_gate(cfg, runner_t, cmd, cwd, t_timeout, names)
        if relevant is None:
            state["status"] = "tests_failed" if base_ok else "blocked_baseline"
            return
        state["tests_summary"] = f"{relevant}; full suite: no new failure ({len(result.failed)} were already failing)"[:200]
        state["tests_passed"] = 1
    else:
        relevant = _relevant_gate(cfg, runner_t, cmd, cwd, t_timeout, names)
        if relevant is not None:
            state["tests_summary"] = f"{result.summary}; {relevant}"[:200]
    state["status"] = "ready"
    prefixes = selfheal.private_prefixes(cfg)
    remote = selfheal.resolve_push_remote(root, rs["push_remote"], git, prefixes)
    if remote and branch.startswith("fix/"):
        try:
            args = ["push", remote, f"{branch}:{branch}"]
            refreshed = conn.execute("SELECT 1 FROM fix_attempts WHERE sig=? AND branch=? AND pushed=1 LIMIT 1",
                                     (sig, branch)).fetchone()
            if refreshed:  # the remote already holds an older attempt of this very branch: replace it, only if unchanged
                args = ["push", f"--force-with-lease=refs/heads/{branch}", remote, f"{branch}:{branch}"]
            push = selfheal._g(git, args, root, 180)
            state["pushed"] = 1 if selfheal._ok(push) else 0
            if not selfheal._ok(push):
                log_event(cfg, STAGE, "warn", f"fix branch push failed for {sig}: "
                          f"{' '.join((getattr(push, 'stderr', '') or '').split())[:160]}")
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "warn", f"fix branch push failed for {sig}: {type(e).__name__}")


# ---- promote ---------------------------------------------------------------------------------------------------------

def promote(conn: sqlite3.Connection, cfg: Any, sig: str, *, push: bool = True, git: GitRunner | None = None,
            now: datetime | None = None) -> PromoteResult:
    """Fast-forward the fix branch into the deploy branch of the live checkout. Every refusal leaves the repo as it was."""
    when = _now(now)
    row = conn.execute("SELECT * FROM fix_signatures WHERE sig=?", (sig,)).fetchone()
    if row is None:
        raise PromoteRefused(f"unknown fix id {sig}")
    att = conn.execute("SELECT * FROM fix_attempts WHERE sig=? ORDER BY id DESC LIMIT 1", (sig,)).fetchone()
    if row["status"] != "ready" or att is None or att["status"] != "ready":
        raise PromoteRefused(f"not ready: signature status is {row['status']}")
    repos = selfheal.repo_settings(cfg, conn, git)
    rs = repos.get(att["repo"])
    if rs is None:
        raise PromoteRefused(f"unknown repo {att['repo']}")
    root: Path = rs["root"]
    base_branch, branch = rs["base_branch"], att["branch"]
    if not branch.startswith("fix/"):
        raise PromoteRefused("refusing to merge a non fix branch")
    tip = _rev(git, root, f"refs/heads/{branch}")
    if tip is None:
        raise PromoteRefused(f"fix branch missing; run: autoclip fixes run --sig {sig}")
    if tip != att["head_sha"]:
        raise PromoteRefused(f"branch moved since tests passed; run: autoclip fixes run --sig {sig}")
    cur = selfheal._out(selfheal._g(git, ["rev-parse", "--abbrev-ref", "HEAD"], root, 30))
    if cur != base_branch:
        raise PromoteRefused(f"the live checkout is on {cur or 'a detached head'}, not {base_branch}")
    if selfheal._out(selfheal._g(git, ["status", "--porcelain"], root, 60)):
        raise PromoteRefused("the live checkout has uncommitted changes")
    if not selfheal._ok(selfheal._g(git, ["merge-base", "--is-ancestor", base_branch, branch], root, 60)):
        raise PromoteRefused(f"base moved; run: autoclip fixes run --sig {sig}")
    remote: str | None = None
    if push:
        remote = selfheal.resolve_push_remote(root, rs["push_remote"], git, selfheal.private_prefixes(cfg))
        if remote is None or not selfheal.push_allowed(root, remote, git=git, prefixes=selfheal.private_prefixes(cfg)):
            raise PromoteRefused("no allowlisted private remote to push to; use --no-push to merge locally only")
    merge = selfheal._g(git, ["merge", "--ff-only", branch], root, 120)
    if not selfheal._ok(merge):
        raise PromoteRefused("fast-forward merge failed: " + " ".join((getattr(merge, "stderr", "") or "").split())[:200])
    merged = _rev(git, root) or tip
    pushed, err = 0, ""
    if push and remote:
        try:
            pr = selfheal._g(git, ["push", remote, base_branch], root, 180)
            pushed = 1 if selfheal._ok(pr) else 0
            if not pushed:
                err = _first_line(getattr(pr, "stderr", "") or "", "push failed", 400)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}"
    conn.execute("INSERT INTO fix_promotions(sig,attempt_id,repo,base_branch,merged_sha,pushed,promoted_at) "
                 "VALUES(?,?,?,?,?,?,?)", (sig, att["id"], att["repo"], base_branch, merged, pushed, iso(when)))
    conn.commit()
    _set_status(conn, sig, "promoted")
    return PromoteResult(sig, att["repo"], base_branch, merged, bool(pushed), err)


# ---- import ----------------------------------------------------------------------------------------------------------

MAX_BUNDLE_BYTES = 2 * 1024 * 1024


def _plain_json(v: Any, depth: int) -> None:
    """Raises when a parsed bundle is nested deeper than any real bundle (so later code never recurses into it)."""
    if depth > 40:
        raise ValueError("nested too deep")
    if isinstance(v, dict):
        for x in v.values():
            _plain_json(x, depth + 1)
    elif isinstance(v, list):
        for x in v:
            _plain_json(x, depth + 1)


_REQUIRED = ("schema", "id", "signature", "stage", "lane", "classification")


def import_bundle(conn: sqlite3.Connection, cfg: Any, path: Path) -> list[str]:
    """Register bundles from a file or a folder (copied into the local fixes/). Idempotent. Returns signatures."""
    src = Path(path)
    files = sorted(src.glob("*.json")) if src.is_dir() else [src]
    fixes = Path(cfg.home) / "fixes"
    fixes.mkdir(parents=True, exist_ok=True)
    sigs: list[str] = []
    parsed: list[tuple[Path, str, dict[str, Any], str, str]] = []
    escaping: set[str] = set()  # signatures with a bundle whose assets leave its own folder: none of theirs is imported
    for f in files:
        try:  # a bundle is outside data: too big, too deep or malformed means this file is not imported, never a crash
            if f.stat().st_size > MAX_BUNDLE_BYTES:
                continue
            text = f.read_text(encoding="utf-8")
            b = json.loads(text)
            if not isinstance(b, dict) or any(k not in b for k in _REQUIRED) or b.get("schema") != 1:
                continue
            bid = str(b["id"])
            sig = str(b["signature"])
            if not re.fullmatch(r"[0-9a-f]{12}", sig) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", bid) \
                    or contains_secret(text):
                continue
            known = selfheal.configured_repo_names(cfg)
            sf = b.get("source_files") or []
            if not isinstance(sf, list) or any(not isinstance(x, dict) or (x.get("repo") is not None and str(x.get("repo")) not in known)
                                               for x in sf):
                continue  # names a repo this home does not have configured
            assets_src = f.parent / bid
            if any(b.get(k) is not None and not selfheal.asset_rel_ok(bid, b.get(k)) for k in ("page_html", "screenshot")) \
                    or (assets_src.exists() and selfheal.tree_has_symlink(assets_src)):
                escaping.add(sig)  # same check on every import path (one file or a folder), per bundle
                continue
            _plain_json(b, 0)
        except (RecursionError, Exception):  # noqa: BLE001
            continue
        parsed.append((f, text, b, bid, sig))
    for f, text, b, bid, sig in parsed:
        if sig in escaping:
            continue
        dest = fixes / f"{bid}.json"
        assets_src = f.parent / bid
        if dest.exists() and _stored_signature(conn, dest, bid) not in (None, sig):
            # a different signature already owns this bundle id: this bundle gets a suffixed id (as capture does), and
            # its id and asset paths are rewritten to match, so both bundles keep their files
            old_bid, n = bid, 1
            while (fixes / f"{bid}.json").exists() or (fixes / bid).exists():
                n += 1
                bid = f"{old_bid}-{n}"
            dest = fixes / f"{bid}.json"
            b = dict(b)
            b["id"] = bid
            for k in ("page_html", "screenshot"):
                if isinstance(b.get(k), str):
                    b[k] = bid + b[k].replace("\\", "/")[len(old_bid):]
            text = json.dumps(b, indent=2, sort_keys=True)
            if assets_src.is_dir() and not (fixes / bid).exists():
                shutil.copytree(assets_src, fixes / bid)
        elif assets_src.is_dir() and not (fixes / bid).exists():
            shutil.copytree(assets_src, fixes / bid)
        if not dest.exists():
            dest.write_text(text, encoding="utf-8")
        err = b.get("error") or {}
        srcs = b.get("source_files") or []
        now_s = iso()
        # the bundle's own capture time is the signature's first_seen and muted_at (the pickup of a fix promoted
        # elsewhere only looks at commits after it); a bundle without one gets the epoch, which accepts any commit
        first_seen = _bundle_time(b.get("created_at")) or "1970-01-01T00:00:00+00:00"
        conn.execute(
            "INSERT OR IGNORE INTO fix_signatures(sig,stage,lane,error_type,error_norm,top_frame,classification,repo,"
            "status,count,cycle,first_seen,last_seen,muted_at,bundle_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sig, _one_line(b["stage"], 60), _one_line(b["lane"], 80), _one_line(err.get("type"), 120) or None,
             selfheal.normalized_safe(err.get("normalized")), _one_line(b.get("top_frame"), 240) or None,
             _one_line(b["classification"], 60), (srcs[0].get("repo") if srcs and isinstance(srcs[0], dict) else None) or "autoclip",
             "muted", _imported_count(cfg, b), 1, first_seen, b.get("created_at") or now_s, first_seen, bid))
        conn.execute("INSERT OR IGNORE INTO fix_bundles(id,sig,stage,path,created_at,attempt,git_sha) VALUES(?,?,?,?,?,?,?)",
                     (bid, sig, b["stage"], str(dest), b.get("created_at") or now_s, int(b.get("attempt") or 1),
                      ((b.get("git") or {}).get("autoclip") or {}).get("sha")))
        merged = str(b.get("merged_sha") or "")
        if re.fullmatch(r"[0-9a-f]{40}", merged):
            _import_promotion(conn, sig, srcs, b, merged, now_s)
        conn.commit()
        if sig not in sigs:
            sigs.append(sig)
    return sigs


def _imported_count(cfg: Any, b: Mapping[str, Any]) -> int:
    """A muted signature stopped after max_attempts identical failures, so an imported one counts at least that many."""
    try:
        have = int(b.get("attempt") or 0)
    except (TypeError, ValueError):
        have = 0
    try:
        need = int(selfheal.sh_setting(cfg, "max_attempts", 3))
    except (TypeError, ValueError):
        need = 3
    return max(have, need, 1)


def _stored_signature(conn: sqlite3.Connection, dest: Path, bid: str) -> str | None:
    """The signature of the bundle already stored under `bid` (its file, else the db row), None when unknown."""
    try:
        v = json.loads(dest.read_text(encoding="utf-8")).get("signature")
        if isinstance(v, str):
            return v
    except (OSError, ValueError, AttributeError):
        pass
    row = conn.execute("SELECT sig FROM fix_bundles WHERE id=?", (bid,)).fetchone()
    return row[0] if row else None


def _bundle_time(v: Any) -> str | None:
    try:
        d = datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")


def _import_promotion(conn: sqlite3.Connection, sig: str, srcs: Any, b: Mapping[str, Any], merged: str, now_s: str) -> None:
    """A bundle that records the merged sha of its fix also records the promotion, so this machine's next sync can
    pick the fix up (unmute the lane) as soon as its checkout contains that commit."""
    repo = (srcs[0].get("repo") if srcs and isinstance(srcs[0], dict) else None) or "autoclip"
    if conn.execute("SELECT 1 FROM fix_promotions WHERE sig=? AND merged_sha=?", (sig, merged)).fetchone():
        return
    conn.execute("INSERT INTO fix_promotions(sig,attempt_id,repo,base_branch,merged_sha,pushed,promoted_at) "
                 "VALUES(?,?,?,?,?,?,?)",
                 (sig, 0, repo, str(b.get("base_branch") or "deploy"), merged, 1, str(b.get("promoted_at") or now_s)))
    conn.execute("UPDATE fix_signatures SET status='promoted' WHERE sig=? AND status IN "
                 "('open','muted','fix_failed','needs_owner')", (sig,))
