"""Desktop app JSON bridge (`autoclip app <verb>`).

Every verb prints exactly one JSON object on stdout and exits with code 0:
  - Success: {"ok": true, ...}
  - Failure: {"ok": false, "code": "<short_code>", "error": "<plain sentence>"}

Hard rules (AB1..AB12 in docs/INVARIANTS.md):
  - `autoclip app status` is strictly read-only: never creates AUTOCLIP_HOME, state.db,
    accounts.yaml, or any file, and never acquires `loop.lock`.
  - Every `accounts.yaml` mutation runs under an advisory file lock, preserves comments
    and formatting where possible, verifies whole-file parsed equality against the
    expected full structure, and writes atomically (temp file + os.replace).
  - Never claims `connected` merely from a profile directory or cookie file existing.
  - `account-check` returns `handle_seen` strictly from what the platform page showed
    (null when unread, never the stored handle), and records `wrong_account` when the
    seen handle differs from the stored handle.
  - `autoclip.post.tiktok` is imported lazily so `app-bridge` works before and after
    the TikTok branch merges; only a missing module reports "TikTok is not in this version yet".
"""

from __future__ import annotations

import argparse
import copy
import importlib
import importlib.util
import errno
import hashlib
import uuid
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

import yaml

from . import appdata, cli as climod, connections, db, joinpolicy, remote, signin
from .post import browser as post_browser
from .config import Account, Config, iso, load, log_event

PLATFORMS: tuple[str, ...] = ("youtube", "instagram", "tiktok")
LLM_ENGINES: tuple[str, ...] = ("publik", "claude", "gemini", "ollama")
CLIP_ACTIONS: tuple[str, ...] = ("approve", "hold", "drop", "retry", "post_next", "use_edit")
CAMPAIGN_ACTIONS: tuple[str, ...] = ("work", "skip")

LOGIN_URLS: dict[str, str] = {
    "youtube": "https://studio.youtube.com/",
    "instagram": "https://www.instagram.com/accounts/login/",
    "tiktok": "https://www.tiktok.com/login",
}
CHECK_URLS: dict[str, str] = {
    "youtube": "https://studio.youtube.com/",
    "instagram": "https://www.instagram.com/",
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload",
}
_PLATFORM_PREFIX: dict[str, str] = {"youtube": "yt", "instagram": "ig", "tiktok": "tt"}
_TIKTOK_SESSION_COOKIES: frozenset[str] = frozenset({"sessionid", "sessionid_ss", "sid_tt", "uid_tt"})
_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_HANDLE_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_YT_HANDLE_RE = re.compile(r"@([A-Za-z0-9._-]{2,60})")

BOT_PID_FILE = "bot.pid"
_STOP_WAIT_S = 10.0
_STOP_POLL_S = 0.25
_CONNECT_WINDOW_TIMEOUT_S = 1800.0
_LOCK_WAIT_S = 5.0


class _BadArgs(Exception):
    """Raised by _JsonArgumentParser so argparse never prints usage text or exits non-zero."""


class _JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that turns every argument error into _BadArgs without printing anything."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise _BadArgs(message)

    def exit(self, status: int = 0, message: str | None = None) -> None:  # type: ignore[override]
        raise _BadArgs((message or "").strip() or "Invalid arguments.")

    def _print_message(self, message: str, file: Any = None) -> None:
        return None


def _ok(**fields: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True}
    out.update(fields)
    return out


def _err(code: str, error: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "error": error}


def _clean_handle(raw: Any) -> str:
    return str(raw or "").strip().lstrip("@").strip()


def _norm_handle(raw: Any) -> str:
    return _clean_handle(raw).lower()


def _parse_bool(raw: Any) -> bool:
    s = str(raw or "").strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    raise _BadArgs(f"Expected true or false, got {raw!r}.")


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9_]+", "_", _norm_handle(text)).strip("_")
    return (s or "account")[:40]


def _make_account_id(platform: str, handle: str, existing: set[str]) -> str:
    base = f"{_PLATFORM_PREFIX.get(platform, platform[:2])}_{_slug(handle)}"
    if base not in existing:
        return base
    i = 2
    while f"{base}_{i}" in existing:
        i += 1
    return f"{base}_{i}"


# ---- lazy TikTok module import (B7) ---------------------------------------------------------------------------

def _load_tiktok_module() -> tuple[Any | None, str | None, str | None]:
    """Lazily import autoclip.post.tiktok.

    Returns (module, error_code, error_message).
    Only a genuinely absent `autoclip.post.tiktok` module returns ("tiktok_unavailable",
    "TikTok is not in this version yet"). An ImportError raised inside tiktok.py surfaces
    as ("tiktok_load_failed", ...) and is never disguised as missing.
    """
    existing = sys.modules.get("autoclip.post.tiktok")
    if existing is not None:
        return existing, None, None
    try:
        spec = importlib.util.find_spec("autoclip.post.tiktok")
    except (ImportError, ModuleNotFoundError, ValueError):
        spec = None
    if spec is None:
        return None, "tiktok_unavailable", "TikTok is not in this version yet"
    try:
        mod = importlib.import_module("autoclip.post.tiktok")
        return mod, None, None
    except Exception as e:  # noqa: BLE001
        return None, "tiktok_load_failed", f"TikTok support failed to load: {e}"


# ---- cross-platform file lock + comment-preserving atomic YAML editor (AB5, B3, B4) ---------------------------

@contextmanager
def _accounts_lock(path: Path) -> Iterator[None]:
    """Advisory exclusive file lock around read-modify-write of accounts.yaml."""
    lock_path = path.parent / f".{path.name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + _LOCK_WAIT_S
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Could not acquire accounts.yaml lock.")
                    time.sleep(0.05)
        else:
            import fcntl

            deadline = time.monotonic() + _LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Could not acquire accounts.yaml lock.")
                    time.sleep(0.05)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _atomic_write(path: Path, text: str) -> None:
    """Write `text` to a sibling temp file, fsync, and atomically replace `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(str(tmp), str(path))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_yaml_raw(path: Path) -> tuple[str, dict[str, Any]]:
    if not path.is_file():
        return "", {}
    text = path.read_text(encoding="utf-8")
    loaded = yaml.safe_load(text)
    if loaded is None:
        return text, {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} must be a YAML mapping")
    if "accounts" in loaded and loaded["accounts"] is not None and not isinstance(loaded["accounts"], list):
        raise ValueError(f"{path} 'accounts' must be a YAML list")
    if "settings" in loaded and loaded["settings"] is not None and not isinstance(loaded["settings"], dict):
        raise ValueError(f"{path} 'settings' must be a YAML mapping")
    return text, loaded


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    s = str(value)
    if re.fullmatch(r"[A-Za-z0-9_./@-]+", s) and s.lower() not in ("true", "false", "null", "yes", "no", "on", "off"):
        return s
    return json.dumps(s)


def _line_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_blank_or_comment(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith("#")


def _find_top_section(lines: list[str], key: str) -> tuple[int, int] | None:
    """Return (header_idx, end_idx) of top-level YAML key `key:`, or None."""
    rx = re.compile(rf"^{re.escape(key)}\s*:(?:\s*(?:#.*)?)?$")
    rx_inline = re.compile(rf"^{re.escape(key)}\s*:")
    for i, line in enumerate(lines):
        if _line_indent(line) == 0 and (rx.match(line) or rx_inline.match(line)):
            j = i + 1
            while j < len(lines):
                if not _is_blank_or_comment(lines[j]) and _line_indent(lines[j]) == 0:
                    break
                j += 1
            return i, j
    return None


def _account_blocks(lines: list[str], sec_start: int, sec_end: int) -> list[tuple[int, int, str, int]]:
    """Return [(start, end, account_id, item_indent), ...] inside the `accounts:` section."""
    items: list[tuple[int, int]] = []
    item_indent: int | None = None
    for i in range(sec_start + 1, sec_end):
        ln = lines[i]
        if _is_blank_or_comment(ln):
            continue
        ind = _line_indent(ln)
        if ln[ind:].startswith("- ") or ln[ind:].rstrip() == "-":
            if item_indent is None:
                item_indent = ind
            if ind == item_indent:
                items.append((i, ind))
    blocks: list[tuple[int, int, str, int]] = []
    for idx, (start, ind) in enumerate(items):
        end = items[idx + 1][0] if idx + 1 < len(items) else sec_end
        while end > start + 1 and _is_blank_or_comment(lines[end - 1]):
            end -= 1
        chunk = "\n".join(lines[start:end])
        aid = ""
        try:
            parsed = yaml.safe_load(chunk)
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                aid = str(parsed[0].get("id") or "")
        except yaml.YAMLError:
            pass
        blocks.append((start, end, aid, ind))
    return blocks


def _render_account_block(entry: dict[str, Any], item_indent: int = 2) -> list[str]:
    pad = " " * item_indent
    sub = " " * (item_indent + 2)
    keys = ["id", "platform", "handle", "channel_id", "profile_dir", "active", "posting"]
    ordered = [(k, entry[k]) for k in keys if k in entry and entry[k] is not None]
    for k, v in entry.items():
        if k not in keys and v is not None:
            ordered.append((k, v))
    out: list[str] = []
    for idx, (k, v) in enumerate(ordered):
        prefix = f"{pad}- " if idx == 0 else sub
        out.append(f"{prefix}{k}: {_yaml_scalar(v)}")
    return out


def _verify_and_write_yaml(path: Path, candidate: str, expected: dict[str, Any]) -> None:
    """Verify the entire parsed YAML matches `expected`; fall back to full safe_dump if not (AB5, B3)."""
    text_to_write = candidate
    try:
        parsed = yaml.safe_load(candidate)
    except yaml.YAMLError:
        parsed = None
    if parsed != expected:
        text_to_write = yaml.safe_dump(expected, sort_keys=False, allow_unicode=True)
        if yaml.safe_load(text_to_write) != expected:
            raise ValueError("YAML verification failed against expected full document.")
    if text_to_write and not text_to_write.endswith("\n"):
        text_to_write += "\n"
    _atomic_write(path, text_to_write)


def _set_account_fields_in_lines(
    lines: list[str],
    start: int,
    end: int,
    item_indent: int,
    updates: dict[str, Any],
) -> list[str]:
    field_indent = item_indent + 2
    sub = " " * field_indent
    block = list(lines[start:end])
    for key, val in updates.items():
        val_s = _yaml_scalar(val)
        replaced = False
        first_rx = re.compile(rf"^(\s*-\s+{re.escape(key)}\s*:\s*)([^#\n]*?)(\s*(?:#.*)?)$")
        field_rx = re.compile(rf"^(\s{{{field_indent}}}{re.escape(key)}\s*:\s*)([^#\n]*?)(\s*(?:#.*)?)$")
        for bi, ln in enumerate(block):
            m = first_rx.match(ln) if bi == 0 else field_rx.match(ln)
            if m:
                block[bi] = f"{m.group(1)}{val_s}{m.group(3)}"
                replaced = True
                break
        if not replaced:
            block.append(f"{sub}{key}: {val_s}")
    return lines[:start] + block + lines[end:]


def yaml_add_account(path: Path, entry: dict[str, Any]) -> None:
    """Append an account entry to accounts.yaml under file lock with whole-file verification."""
    with _accounts_lock(path):
        text, old_data = _read_yaml_raw(path)
        expected = copy.deepcopy(old_data)
        raw_accts = expected.get("accounts")
        if raw_accts is not None and not isinstance(raw_accts, list):
            raise ValueError(f"{path} 'accounts' must be a YAML list")
        accts = list(raw_accts or [])
        accts.append(copy.deepcopy(entry))
        expected["accounts"] = accts

        if not text.strip():
            candidate = "\n".join(["accounts:", *_render_account_block(entry, 2)]) + "\n"
            _verify_and_write_yaml(path, candidate, expected)
            return

        lines = text.splitlines()
        sec = _find_top_section(lines, "accounts")
        if sec is None:
            new_lines = list(lines)
            if new_lines and new_lines[-1].strip():
                new_lines.append("")
            new_lines.append("accounts:")
            new_lines.extend(_render_account_block(entry, 2))
        else:
            s_start, s_end = sec
            if re.match(r"^accounts\s*:\s*\[\s*\]\s*(?:#.*)?$", lines[s_start]):
                new_lines = lines[:s_start] + ["accounts:"] + _render_account_block(entry, 2) + lines[s_start + 1:]
            else:
                blocks = _account_blocks(lines, s_start, s_end)
                indent = blocks[0][3] if blocks else 2
                insert_at = blocks[-1][1] if blocks else s_start + 1
                new_lines = lines[:insert_at] + _render_account_block(entry, indent) + lines[insert_at:]
        _verify_and_write_yaml(path, "\n".join(new_lines) + "\n", expected)


def yaml_update_account(path: Path, account_id: str, updates: dict[str, Any]) -> bool:
    """Update fields on an existing account in accounts.yaml under lock with whole-file verification."""
    with _accounts_lock(path):
        text, old_data = _read_yaml_raw(path)
        expected = copy.deepcopy(old_data)
        accts = expected.get("accounts")
        if not isinstance(accts, list):
            return False
        target = None
        for row in accts:
            if isinstance(row, dict) and str(row.get("id") or "") == account_id:
                target = row
                break
        if target is None:
            return False
        for k, v in updates.items():
            target[k] = v

        lines = text.splitlines()
        sec = _find_top_section(lines, "accounts")
        candidate = ""
        if sec is not None:
            for start, end, aid, ind in _account_blocks(lines, sec[0], sec[1]):
                if aid == account_id:
                    candidate = "\n".join(_set_account_fields_in_lines(lines, start, end, ind, updates)) + "\n"
                    break
        _verify_and_write_yaml(path, candidate, expected)
        return True


def yaml_remove_account(path: Path, account_id: str) -> bool:
    """Remove an account from accounts.yaml under lock with whole-file verification."""
    with _accounts_lock(path):
        text, old_data = _read_yaml_raw(path)
        expected = copy.deepcopy(old_data)
        accts = expected.get("accounts")
        if not isinstance(accts, list):
            return False
        kept = [r for r in accts if not (isinstance(r, dict) and str(r.get("id") or "") == account_id)]
        if len(kept) == len(accts):
            return False
        expected["accounts"] = kept

        lines = text.splitlines()
        sec = _find_top_section(lines, "accounts")
        candidate = ""
        if sec is not None:
            blocks = _account_blocks(lines, sec[0], sec[1])
            for start, end, aid, _ind in blocks:
                if aid == account_id:
                    if len(blocks) == 1:
                        new_lines = lines[:sec[0]] + ["accounts: []"] + lines[sec[1]:]
                    else:
                        new_lines = lines[:start] + lines[end:]
                    candidate = "\n".join(new_lines) + "\n"
                    break
        _verify_and_write_yaml(path, candidate, expected)
        return True


def yaml_set_setting(path: Path, key: str, value: Any) -> None:
    """Set `settings.<key>` in accounts.yaml under lock with whole-file verification."""
    with _accounts_lock(path):
        text, old_data = _read_yaml_raw(path)
        expected = copy.deepcopy(old_data)
        settings = dict(expected.get("settings") or {})
        settings[key] = value
        expected["settings"] = settings

        val_s = _yaml_scalar(value)
        if not text.strip():
            candidate = f"settings:\n  {key}: {val_s}\n"
            _verify_and_write_yaml(path, candidate, expected)
            return

        lines = text.splitlines()
        sec = _find_top_section(lines, "settings")
        if sec is None:
            new_lines = list(lines)
            if new_lines and new_lines[-1].strip():
                new_lines.append("")
            new_lines += ["settings:", f"  {key}: {val_s}"]
        else:
            s_start, s_end = sec
            if re.match(r"^settings\s*:\s*\{\s*\}\s*(?:#.*)?$", lines[s_start]):
                new_lines = lines[:s_start] + ["settings:", f"  {key}: {val_s}"] + lines[s_start + 1:]
            else:
                sub_indent = 2
                for i in range(s_start + 1, s_end):
                    if not _is_blank_or_comment(lines[i]):
                        sub_indent = _line_indent(lines[i])
                        break
                rx = re.compile(rf"^(\s{{{sub_indent}}}{re.escape(key)}\s*:\s*)([^#\n]*?)(\s*(?:#.*)?)$")
                replaced = False
                new_lines = list(lines)
                for i in range(s_start + 1, s_end):
                    m = rx.match(new_lines[i])
                    if m:
                        new_lines[i] = f"{m.group(1)}{val_s}{m.group(3)}"
                        replaced = True
                        break
                if not replaced:
                    ins = s_end
                    while ins > s_start + 1 and _is_blank_or_comment(new_lines[ins - 1]):
                        ins -= 1
                    new_lines.insert(ins, f"{' ' * sub_indent}{key}: {val_s}")
        _verify_and_write_yaml(path, "\n".join(new_lines) + "\n", expected)


# ---- read-only DB helper (AB2) --------------------------------------------------------------------------------

_RO_DB_TIMEOUT_S = 2.0
_RW_DB_TIMEOUT_S = 3.0


def _bounded_backup(
    src: sqlite3.Connection,
    dst: sqlite3.Connection,
    *,
    timeout_s: float = _RO_DB_TIMEOUT_S,
) -> None:
    """Copy `src` into `dst` with a hard wall-clock deadline so locked DBs never hang."""
    deadline = time.monotonic() + max(0.1, float(timeout_s))

    def _progress(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() >= deadline:
            raise sqlite3.OperationalError("database is locked")

    src.backup(dst, pages=128, progress=_progress, sleep=0.05)


@contextmanager
def _ro_db(db_path: Path, *, timeout_s: float = _RO_DB_TIMEOUT_S) -> Iterator[sqlite3.Connection | None]:
    """Open `db_path` strictly read-only via SQLite URI `mode=ro`, snapshot into memory with a hard deadline, and close the file handle.

    Yields None if `db_path` does not exist (never creates it). Raises `sqlite3.OperationalError`
    within ~`timeout_s` if another process holds an exclusive lock (never hangs in sqlite3.backup).
    Closing the on-disk handle before yielding avoids holding file locks on Windows (WinError 32).
    """
    if not db_path.is_file():
        yield None
        return
    t_s = max(0.1, float(timeout_s))
    uri = db_path.resolve().as_uri() + "?mode=ro"
    src = sqlite3.connect(uri, uri=True, timeout=t_s, isolation_level=None)
    mem: sqlite3.Connection | None = None
    try:
        src.execute(f"PRAGMA busy_timeout={int(t_s * 1000)}")
        src.execute("PRAGMA query_only=ON")
        # Acquire a read snapshot under busy_timeout before backup() so an exclusive lock fails fast
        # and no writer can take an exclusive lock mid-backup.
        src.execute("BEGIN")
        src.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        mem = sqlite3.connect(":memory:")
        _bounded_backup(src, mem, timeout_s=t_s)
    except BaseException:
        if mem is not None:
            mem.close()
        raise
    finally:
        try:
            if src.in_transaction:
                src.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        src.close()
    mem.row_factory = sqlite3.Row
    try:
        yield mem
    finally:
        mem.close()


def _rw_db(cfg: Config) -> sqlite3.Connection:
    """Open state.db for bridge writes with a short busy timeout so verbs answer within 20 s."""
    return db.connect(cfg, timeout_s=_RW_DB_TIMEOUT_S)


# ---- process & lock helpers (B5, B6, B8) ----------------------------------------------------------------------

def _detached_popen_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return {"creationflags": flags}
    return {"start_new_session": True}


_HOME_FLAG_RE = re.compile(
    r"""(?:^|\s)(?:(?P<eq_q>["'])--home=|(?P<flag_q>["'])--home(?P=flag_q)\s+|--home(?:=|\s+))"""
)
_AFTER_HOME_TOKENS = frozenset({"loop", "loop-worker"})
_AUTOCLIP_TOKEN_RE = re.compile(r'(?:^|[\s/\\])autoclip(\.exe)?"?(?:\s|$)', re.IGNORECASE)
_LOOP_SUBCMD_RE = re.compile(r"(?:^|\s)loop(-worker)?(?:\s|$)")


def _paths_equal(raw_path: str, target: Path) -> bool:
    try:
        pa = Path(raw_path).expanduser().resolve()
        pt = target.expanduser().resolve()
        if os.name == "nt":
            return os.path.normcase(str(pa)) == os.path.normcase(str(pt))
        return pa == pt
    except OSError:
        return False


def _candidate_home_strings(home: Path) -> list[str]:
    """Candidate string forms of `home` (resolved, expanded, /var vs /private/var), longest first."""
    cands: list[str] = []
    seen: set[str] = set()
    for p in (home.expanduser().resolve(), home.expanduser()):
        raw = str(p).rstrip("/\\") or str(p)
        for s in (raw, raw.replace("\\", "/")):
            key = os.path.normcase(s)
            if key not in seen:
                seen.add(key)
                cands.append(s)
    for s in list(cands):
        if s.startswith("/private/var/"):
            alt = s[len("/private"):]
            key = os.path.normcase(alt)
            if key not in seen:
                seen.add(key)
                cands.append(alt)
    cands.sort(key=len, reverse=True)
    return cands


def _boundary_ok_after_unquoted_home(after: str) -> bool:
    """True when text after an unquoted `--home <path>` ends the path cleanly.

    Rejects longer sibling paths such as `<home> 2`, `<home> copy`, `<home>_2`, or `<home>/sub`.
    Accepts end-of-line, trailing whitespace, a CLI flag (`-...`), or `loop`/`loop-worker`.
    """
    if not after:
        return True
    after = after.lstrip("/\\")
    if not after:
        return True
    if not after[0].isspace():
        return False
    tail = after.lstrip()
    if not tail:
        return True
    next_tok = tail.split(None, 1)[0]
    return next_tok.startswith("-") or next_tok in _AFTER_HOME_TOKENS


def _is_our_loop(cmdline: str, home: Path) -> bool:
    """True iff `cmdline` is an autoclip loop process whose explicit `--home` matches `home` (B6).

    Compares directly against the known `home` path without splitting on spaces so unquoted `ps`
    command lines containing spaces (e.g. macOS `Application Support`) match, while longer sibling
    paths such as `<home> 2` or `<home>/sub` do not match.
    """
    text = cmdline or ""
    if not remote.is_loop_cmdline(text):
        if not (_AUTOCLIP_TOKEN_RE.search(text) and _LOOP_SUBCMD_RE.search(text) and "fixes" not in text):
            return False
    cands = _candidate_home_strings(home)
    for m in _HOME_FLAG_RE.finditer(text):
        rest = text[m.end():]
        if not rest:
            continue
        eq_q = m.group("eq_q")
        if eq_q:
            # Whole `--home=<path>` argument wrapped in quotes (e.g. Windows subprocess.list2cmdline).
            end_q = rest.find(eq_q)
            if end_q > 0 and _paths_equal(rest[:end_q], home):
                return True
            continue
        if rest[0] in ('"', "'"):
            q = rest[0]
            end_q = rest.find(q, 1)
            if end_q != -1 and _paths_equal(rest[1:end_q], home):
                return True
            continue
        rest_norm = os.path.normcase(rest)
        prefix_hit = False
        for cand in cands:
            cand_norm = os.path.normcase(cand)
            if rest_norm.startswith(cand_norm):
                if _boundary_ok_after_unquoted_home(rest[len(cand):]):
                    return True
                prefix_hit = True
                break
        if prefix_hit:
            continue
        for idx, ch in enumerate(rest):
            if ch.isspace() and _boundary_ok_after_unquoted_home(rest[idx:]):
                tok = rest[:idx]
                if tok and _paths_equal(tok, home):
                    return True
        if _paths_equal(rest, home):
            return True
    return False


def _read_pid_record(cfg: Config) -> dict[str, Any] | None:
    p = cfg.home / BOT_PID_FILE
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_pid_record(cfg: Config, pid: int, cmd: list[str]) -> None:
    rec = {"pid": int(pid), "home": str(cfg.home.expanduser().resolve()), "started_at": iso(), "cmd": cmd}
    _atomic_write(cfg.home / BOT_PID_FILE, json.dumps(rec, indent=2) + "\n")


def _clear_pid_record(cfg: Config) -> None:
    try:
        (cfg.home / BOT_PID_FILE).unlink(missing_ok=True)
    except OSError:
        pass


def _probe_loop_lock(lock_path: Path) -> bool | None:
    """Probe whether `loop.lock` is held. ONLY for bot-start and bot-stop, NEVER status (B5).

    Returns:
      True  - lock is held by another process
      False - lock is definitely not held (file absent or lock acquired+released cleanly)
      None  - unknown (file unreadable / permission error / OS error)
    """
    if not lock_path.exists():
        return False
    try:
        fh = open(lock_path, "r+b")
    except OSError:
        return None
    try:
        if os.name == "nt":
            import msvcrt

            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                return False
            except OSError as e:
                if getattr(e, "errno", None) in (13, 36):
                    return True
                return None
        else:
            import fcntl

            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                return False
            except BlockingIOError:
                return True
            except OSError:
                return None
    finally:
        fh.close()


def _detect_bot_running_readonly(
    cfg: Config,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> tuple[bool | None, int | None]:
    """Read-only check of whether our loop is running, using ONLY process list and bot.pid (B5).

    Never touches or acquires `loop.lock`. Returns (None, None) when the process list cannot be read.
    """
    fn = procs or remote.list_processes
    try:
        proc_list = fn()
    except Exception:  # noqa: BLE001
        return None, None
    if proc_list is None:
        return None, None
    by_pid = {int(pid): str(cmd or "") for pid, cmd in proc_list}
    rec = _read_pid_record(cfg)
    if rec and isinstance(rec.get("pid"), int):
        rpid = int(rec["pid"])
        if rpid in by_pid and _is_our_loop(by_pid[rpid], cfg.home):
            return True, rpid
    for pid, cmd in proc_list:
        if _is_our_loop(str(cmd or ""), cfg.home):
            return True, int(pid)
    return False, None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            cp = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, timeout=5)
            return str(pid) in (cp.stdout or "")
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_pid(pid: int, *, force: bool = False) -> None:
    if os.name == "nt":
        args = ["taskkill", "/PID", str(pid), "/T"] + (["/F"] if force else [])
        subprocess.run(args, capture_output=True, timeout=10)
        return
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


# ---- account state & 12-field Account shape (A4, B1, B2) ------------------------------------------------------

def _parse_iso(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _account_state(
    acct: Account,
    conn: sqlite3.Connection | None,
    cfg: Config,
    now: datetime,
) -> tuple[str, str | None, str | None]:
    """Return (state, state_why, last_checked_at) without ever using cookie file existence (B1, B2)."""
    if not acct.active:
        return "paused", "Paused.", None
    if conn is None:
        return "not_connected", "Not checked yet", None

    until = db.blocked_until(conn, acct.id, cfg.block_hours, now=now)
    last_login_req_row = conn.execute(
        "SELECT ts FROM account_events WHERE account_id=? AND kind='login_required' ORDER BY rowid DESC LIMIT 1",
        (acct.id,),
    ).fetchone()
    last_login_req = _parse_iso(last_login_req_row["ts"]) if last_login_req_row else None

    chk = db.account_check_record(conn, acct.id)
    last_checked_at: str | None = None
    valid_chk: dict[str, Any] | None = None
    if chk:
        exp = chk.get("expected_handle")
        if not exp or _norm_handle(acct.handle) == _norm_handle(exp):
            valid_chk = chk
            checked_raw = chk.get("checked_at")
            if isinstance(checked_raw, str) and checked_raw:
                last_checked_at = checked_raw

    pub_at: datetime | None = None
    for prow in conn.execute(
        "SELECT posted_at FROM posts WHERE account_id=? AND status='published' "
        "AND post_url IS NOT NULL AND TRIM(post_url) != ''",
        (acct.id,),
    ).fetchall():
        pt = _parse_iso(prow["posted_at"])
        if pt is not None and (pub_at is None or pt > pub_at):
            pub_at = pt

    if until is not None:
        ev = conn.execute(
            "SELECT kind, detail, ts FROM account_events WHERE account_id=? ORDER BY rowid DESC LIMIT 1",
            (acct.id,),
        ).fetchone()
        ev_at = _parse_iso(ev["ts"]) if ev else None
        chk_at = _parse_iso(last_checked_at)
        kind = str(ev["kind"] or "") if ev is not None else ""
        chk_supersedes = bool(
            valid_chk and chk_at and ev_at and chk_at > ev_at and valid_chk.get("state") == "connected"
        )
        post_supersedes = bool(kind == "login_required" and pub_at and ev_at and pub_at > ev_at)
        if ev is not None and not chk_supersedes and not post_supersedes:
            if kind == "login_required":
                return "sign_in_again", "Sign in again.", last_checked_at
            detail = str(ev["detail"] or "").strip()
            return "blocked", detail or f"Blocked ({kind}).", last_checked_at

    if valid_chk is not None:
        chk_at = _parse_iso(valid_chk.get("checked_at"))
        if last_login_req is None or (chk_at is not None and chk_at > last_login_req):
            st = str(valid_chk.get("state") or "not_connected")
            why = valid_chk.get("why")
            if st == "wrong_account":
                seen = valid_chk.get("handle_seen")
                why_text = str(why) if why else (
                    f"Signed in as @{seen}, expected @{_clean_handle(acct.handle)}."
                    if seen else "Signed in as a different account."
                )
                return "wrong_account", why_text, last_checked_at
            if (
                st in ("sign_in_again", "not_connected")
                and pub_at is not None
                and (chk_at is None or pub_at > chk_at)
                and (last_login_req is None or pub_at > last_login_req)
            ):
                return "connected", None, last_checked_at
            if st in ("connected", "sign_in_again", "blocked", "not_connected"):
                return st, (str(why) if why else None), last_checked_at

    if pub_at is not None and (last_login_req is None or pub_at > last_login_req):
        return "connected", None, last_checked_at

    if last_login_req is not None:
        return "sign_in_again", "Sign in again.", last_checked_at

    return "not_connected", "Not checked yet", last_checked_at


def _daily_cap_for(acct: Account, conn: sqlite3.Connection | None, cfg: Config, now: datetime) -> int | None:
    """Account daily cap, or None when unknown."""
    explicit = (acct.caps or {}).get("daily_cap") if isinstance(getattr(acct, "caps", None), dict) else None
    if explicit is not None:
        try:
            return int(explicit)
        except (TypeError, ValueError):
            pass
    if conn is None or (acct.created_at is None and acct.schedule_start is None):
        return None
    try:
        from .post import pacing

        local_today = now.astimezone(pacing.zone(cfg)).date()
        return int(pacing.daily_cap(acct, local_today, conn, cfg))
    except Exception:  # noqa: BLE001
        return None


def _build_account_obj(
    acct: Account,
    conn: sqlite3.Connection | None,
    cfg: Config,
    now: datetime,
    desk: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Exact 12-field Account object from PLAN.md (unknown is null, never 0)."""
    state, state_why, last_checked_at = _account_state(acct, conn, cfg, now)

    posts_today: int | None = None
    views: int | None = None
    next_slot: str | None = None

    if desk is not None:
        pt_map = desk.get("posts_today")
        if isinstance(pt_map, dict) and acct.id in pt_map and isinstance(pt_map[acct.id], int):
            posts_today = pt_map[acct.id]
        for row in desk.get("accounts") or []:
            if isinstance(row, dict) and row.get("account") == acct.id:
                v = row.get("views")
                if isinstance(v, int):
                    views = v
                break

    if conn is not None and state != "wrong_account":
        try:
            snap = sqlite3.connect(":memory:")
            try:
                _bounded_backup(conn, snap, timeout_s=_RO_DB_TIMEOUT_S)
                snap.row_factory = sqlite3.Row
                next_slot = appdata.next_slot_at(snap, cfg, acct, now)
            finally:
                snap.close()
        except Exception:  # noqa: BLE001
            next_slot = None

    cap = _daily_cap_for(acct, conn, cfg, now)
    posting_flag = False if state == "wrong_account" else bool(getattr(acct, "posting", True))

    return {
        "id": acct.id,
        "platform": acct.platform,
        "handle": _clean_handle(acct.handle),
        "state": state,
        "state_why": state_why,
        "active": bool(acct.active),
        "posting": posting_flag,
        "posts_today": posts_today,
        "daily_cap": cap,
        "views": views,
        "next_slot_at": next_slot,
        "last_checked_at": last_checked_at,
    }


def _build_desk_readonly(conn: sqlite3.Connection, cfg: Config, now: datetime) -> dict[str, Any]:
    """Build the exact `status.json` shape strictly read-only on an in-memory copy of state.db."""
    errors: list[str] = []
    chosen: list[Any] = []

    def guard(label: str, fn: Callable[[], Any], default: Any) -> Any:
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{label}: {type(e).__name__}: {appdata._text(e)}")
            return default

    work_conn = sqlite3.connect(":memory:")
    try:
        _bounded_backup(conn, work_conn, timeout_s=_RO_DB_TIMEOUT_S)
        work_conn.row_factory = sqlite3.Row
        raw, work_conn = work_conn, guard("status copy", lambda: appdata.readable(work_conn, errors), work_conn)
        if raw is not work_conn:
            raw.close()
        with tempfile.TemporaryDirectory(prefix="autoclip-appbridge-") as td:
            work_cfg = copy.copy(cfg)
            paused = cfg.paused
            work_cfg.home = Path(td)
            if paused:
                (work_cfg.home / "PAUSE").write_text("", encoding="utf-8")
            status: dict[str, Any] = {
                "schema": 1,
                "time": iso(now),
                "paused": paused,
                "posts_today": guard("posts today", lambda: remote._posts_today(work_conn, work_cfg, now), None),
                "clips": guard("clip counts", lambda: remote._clip_counts(work_conn, now), {}),
                "post_plan": guard("post plan", lambda: remote._post_plan(work_conn, work_cfg, now), []),
                "campaigns": guard("campaigns", lambda: remote._campaigns(work_conn, now, chosen), []),
                "sources": guard("sources", lambda: remote._sources(work_conn), {}),
                "recent_posts": guard("recent posts", lambda: remote._recent_posts(work_conn), []),
                "earnings": guard("earnings", lambda: remote._earnings(work_conn), {}),
                "blocks": guard("blocks", lambda: remote._blocks(work_conn, work_cfg, now), None),
                "muted": guard("muted lanes", lambda: remote._muted(work_conn, set()), None),
            }
            appdata.add(status, work_conn, work_cfg, now, chosen)
            status["errors"] = errors
            return status
    finally:
        work_conn.close()


# ---- detached browser window for account-connect --------------------------------------------------------------

def _spawn_connect_window(
    cfg: Config,
    profile_dir: Path,
    login_url: str,
    *,
    platform: str = "",
    account_id: str = "",
) -> subprocess.Popen[Any]:
    cmd = [
        sys.executable, "-m", "autoclip.appbridge", "_connect_window",
        "--home", str(cfg.home.expanduser().resolve()),
        "--profile-dir", str(profile_dir.expanduser().resolve()),
        "--url", login_url,
    ]
    if platform:
        cmd += ["--platform", platform]
    if account_id:
        cmd += ["--account-id", account_id]
    env = {**os.environ, "AUTOCLIP_HOME": str(cfg.home.expanduser().resolve())}
    return subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **_detached_popen_kwargs(),
    )


def _run_connect_window(
    home: Path,
    profile_dir: Path,
    url: str,
    *,
    platform: str = "",
    account_id: str = "",
) -> int:
    """Detached helper process: opens the sign-in window and blocks until closed."""
    cfg = load(home)
    cfg.profile_lock_timeout_s = connections.CHECK_LOCK_TIMEOUT_S
    if platform == "tiktok" and account_id:
        tt, _code, _err = _load_tiktok_module()
        if tt is None or not callable(getattr(tt, "open_signin_window", None)):
            return 1
        try:
            tt.open_signin_window(cfg, account_id)
            return 0
        except Exception:  # noqa: BLE001
            return 1
    opener = connections._default_opener()
    try:
        with connections._open(opener, profile_dir, False, cfg) as (ctx, page):
            connections._goto(page, url)
            start = time.monotonic()
            while not connections._page_closed(ctx, page):
                if time.monotonic() - start >= _CONNECT_WINDOW_TIMEOUT_S:
                    break
                time.sleep(1.0)
        return 0
    except Exception:  # noqa: BLE001
        return 1


# ---- platform login probe (A5: handle_seen strictly from page, never stored handle) ---------------------------

def _read_youtube_handle(page: Any) -> str | None:
    """Read visible @handle from YouTube Studio DOM if present, else None."""
    for sel in ("#channel-handle", "ytd-channel-name", "#entity-name", "yt-formatted-string"):
        try:
            loc = page.locator(sel)
            cnt = min(int(loc.count()), 5)
            for i in range(cnt):
                txt = loc.nth(i).inner_text(timeout=1000)
                if isinstance(txt, str):
                    m = _YT_HANDLE_RE.search(txt)
                    if m:
                        return m.group(1)
        except Exception:  # noqa: BLE001
            continue
    return None


def _probe_account_page(
    platform: str,
    ctx: Any,
    page: Any,
    acct: Account,
    tiktok_mod: Any | None = None,
) -> tuple[str, str | None, str | None]:
    """Return (state, handle_seen, why). `handle_seen` is strictly what the page showed, else None."""
    expected_h = _norm_handle(acct.handle)

    override_url = signin.check_url_override(platform)
    if override_url:
        connections._goto(page, override_url)
        outcome, payload = signin.inspect_signin_page(platform, ctx, page)
        if outcome == "popup_dismissed":
            time.sleep(0.3)
            outcome, payload = signin.inspect_signin_page(platform, ctx, page)
        if outcome == "pick_channel":
            channels = payload.get("channels") or []
            if acct.channel_id:
                match = next((c for c in channels if c.get("channel_id") == acct.channel_id), None)
                if match is not None:
                    seen_h = _clean_handle(match.get("handle") or "")
                    if seen_h and expected_h and _norm_handle(seen_h) != expected_h:
                        return "wrong_account", seen_h, f"Signed in as @{seen_h}, expected @{_clean_handle(acct.handle)}."
                    return "connected", seen_h or None, None
            return "sign_in_again", None, "Pick a YouTube channel by signing in again."
        if outcome == "signed_in":
            seen_h = _clean_handle(payload.get("handle") or "") or None
            seen_cid = payload.get("channel_id")
            if platform == "youtube" and acct.channel_id and seen_cid and seen_cid != acct.channel_id:
                return "wrong_account", seen_h or seen_cid, f"Signed in to channel {seen_cid}, expected {acct.channel_id}."
            if seen_h and expected_h and _norm_handle(seen_h) != expected_h:
                return "wrong_account", seen_h, f"Signed in as @{seen_h}, expected @{_clean_handle(acct.handle)}."
            return "connected", seen_h, None
        return "sign_in_again", None, "Sign in again." 

    if platform == "youtube":
        from .post import youtube as yt

        target = f"https://studio.youtube.com/channel/{acct.channel_id}" if acct.channel_id else CHECK_URLS["youtube"]
        connections._goto(page, target)
        yt.settle_signin_prompt(page, target)
        cur_url = yt._page_url(page)
        low_url = cur_url.lower()
        if "accounts.google.com" in low_url or "/signin_prompt" in low_url:
            return "sign_in_again", None, "Sign in again."
        blk = post_browser.detect_block(page, "youtube")
        if blk is not None:
            if blk.kind == "login_required":
                return "sign_in_again", None, "Sign in again."
            return "blocked", None, blk.detail or f"Blocked ({blk.kind})."
        ok_ch, actual_ch, denied = yt._settled_channel_state(page, acct.channel_id)
        seen_h = _read_youtube_handle(page)
        if denied:
            return "wrong_account", seen_h or actual_ch, "Signed in to a Google account without access to this channel."
        if acct.channel_id and actual_ch and actual_ch != acct.channel_id:
            return "wrong_account", seen_h or actual_ch, f"Signed in to channel {actual_ch}, expected {acct.channel_id}."
        if seen_h and expected_h and _norm_handle(seen_h) != expected_h:
            return "wrong_account", _clean_handle(seen_h), f"Signed in as @{_clean_handle(seen_h)}, expected @{_clean_handle(acct.handle)}."
        if ok_ch and (actual_ch or "studio.youtube.com" in yt._page_url(page).lower()):
            return "connected", (_clean_handle(seen_h) if seen_h else None), None
        return "sign_in_again", None, "Sign in again."

    if platform == "instagram":
        from .post import instagram as ig
        from .post.browser import BlockedError

        connections._goto(page, CHECK_URLS["instagram"])
        try:
            ig._logged_in(page, None)
        except BlockedError as e:
            if e.kind == "login_required":
                return "sign_in_again", None, "Sign in again."
            return "blocked", None, e.detail or f"Blocked ({e.kind})."
        ids = {c["value"] for c in (ctx.cookies(CHECK_URLS["instagram"]) or []) if isinstance(c, dict) and c.get("name") == "ds_user_id"}
        if len(ids) != 1:
            return "sign_in_again", None, "Sign in again."
        username: str | None = None
        try:
            own = page.locator("a[href]").filter(has=page.locator("[aria-selected] img"))
            if own.count() == 1:
                href = own.get_attribute("href") or ""
                name = urlparse(href).path.strip("/")
                if name and "/" not in name:
                    username = _clean_handle(name)
        except Exception:  # noqa: BLE001
            username = None
        if username and expected_h and _norm_handle(username) != expected_h:
            return "wrong_account", username, f"Signed in as @{username}, expected @{_clean_handle(acct.handle)}."
        return "connected", username, None

    if platform == "tiktok":
        target_url = getattr(tiktok_mod, "UPLOAD_URL", None) or CHECK_URLS["tiktok"]
        connections._goto(page, target_url)
        cur_url = str(getattr(page, "url", "") or "")
        if connections._LOGIN_PATH.search(urlparse(cur_url).path or ""):
            return "sign_in_again", None, "Sign in again."
        read_handle = getattr(tiktok_mod, "read_signed_in_handle", None) if tiktok_mod is not None else None
        seen_tt: str | None = None
        if callable(read_handle):
            try:
                found = read_handle(page)
                if found:
                    seen_tt = _clean_handle(found)
            except Exception:  # noqa: BLE001
                seen_tt = None
        if seen_tt:
            if expected_h and _norm_handle(seen_tt) != expected_h:
                return "wrong_account", seen_tt, f"Signed in as @{seen_tt}, expected @{_clean_handle(acct.handle)}."
            return "connected", seen_tt, None
        cookie_names: set[str] = set()
        try:
            for c in ctx.cookies("https://www.tiktok.com") or []:
                if isinstance(c, dict) and c.get("value"):
                    cookie_names.add(str(c.get("name") or ""))
        except Exception:  # noqa: BLE001
            pass
        if cookie_names & _TIKTOK_SESSION_COOKIES:
            return "connected", None, None
        return "sign_in_again", None, "Sign in again."

    return "not_connected", None, "Unsupported platform."


# ---- 12 bridge verbs (PLAN.md "Bridge") -----------------------------------------------------------------------

def verb_status(
    cfg: Config,
    *,
    now: datetime | None = None,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> dict[str, Any]:
    """Read-only snapshot: {ok: true, bot, llm, accounts, desk} (AB2, A4, B1, B5)."""
    now = now or datetime.now(timezone.utc)
    running, pid = _detect_bot_running_readonly(cfg, procs=procs)

    raw_llm = str((cfg.settings or {}).get("llm_engine") or "").strip().lower()
    llm: str | None = raw_llm if raw_llm in LLM_ENGINES else None

    try:
        with _ro_db(cfg.db_path) as conn:
            desk = _build_desk_readonly(conn, cfg, now) if conn is not None else None
            accounts = [_build_account_obj(a, conn, cfg, now, desk=desk) for a in cfg.accounts]
    except sqlite3.OperationalError:
        return _err("db_locked", "The bot database is locked by another process. Try again in a moment.")

    posting_on = any(a["active"] and a["posting"] and a["state"] != "wrong_account" for a in accounts)
    bot_info = {
        "installed": True,
        "running": running,
        "pid": pid,
        "posting_on": posting_on,
    }
    return _ok(bot=bot_info, llm=llm, accounts=accounts, desk=desk)


def verb_account_add(
    cfg: Config,
    *,
    platform: str,
    handle: str,
    channel_id: str | None = None,
) -> dict[str, Any]:
    """Add an account to accounts.yaml (active: true, posting: false) without opening a browser (A2)."""
    plat = str(platform or "").strip().lower()
    if plat not in PLATFORMS:
        return _err("invalid_platform", f"Platform must be one of {', '.join(PLATFORMS)}.")
    clean_h = _clean_handle(handle)
    if not clean_h or not _HANDLE_RE.fullmatch(clean_h):
        return _err("invalid_handle", "Handle must be 1 to 80 letters, digits, dots, underscores, or hyphens.")
    cid_clean: str | None = None
    if channel_id is not None and str(channel_id).strip():
        cid_clean = str(channel_id).strip()
        if plat != "youtube":
            return _err("invalid_channel_id", "Channel id is only supported for YouTube accounts.")
        if not _CHANNEL_ID_RE.fullmatch(cid_clean):
            return _err("invalid_channel_id", "YouTube channel id must look like UC followed by 22 characters.")

    for existing in cfg.accounts:
        if existing.platform == plat and _norm_handle(existing.handle) == _norm_handle(clean_h):
            return _err("already_exists", f"Account @{clean_h} on {plat} is already added.")

    existing_ids = {a.id for a in cfg.accounts}
    aid = _make_account_id(plat, clean_h, existing_ids)
    entry: dict[str, Any] = {
        "id": aid,
        "platform": plat,
        "handle": clean_h,
        "profile_dir": f"profiles/{aid}",
        "active": True,
        "posting": False,
    }
    if cid_clean:
        entry["channel_id"] = cid_clean

    try:
        yaml_add_account(cfg.accounts_file, entry)
    except Exception as e:  # noqa: BLE001
        return _err("write_failed", f"Could not save accounts.yaml: {e}")

    fresh = load(cfg.home)
    acct = fresh.account(aid)
    if acct is None:
        return _err("write_failed", "Account was written but could not be loaded back.")
    now = datetime.now(timezone.utc)
    with _ro_db(fresh.db_path) as conn:
        acct_obj = _build_account_obj(acct, conn, fresh, now)
    log_event(fresh, "appbridge", "info", "account added", account_id=aid, platform=plat)
    return _ok(account=acct_obj)


def find_chrome_executable() -> Path | None:
    """Locate an installed Google Chrome executable on macOS, Windows, or Linux; None if not found."""
    candidates: list[Path] = []
    if sys.platform == "darwin":
        candidates.extend([
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path.home() / "Applications" / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome",
        ])
        which_names: tuple[str, ...] = ("google-chrome", "chrome")
    elif sys.platform == "win32" or os.name == "nt":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if base:
                candidates.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")
        candidates.extend([
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        ])
        which_names = ("chrome.exe", "chrome", "google-chrome")
    else:
        candidates.extend([
            Path("/usr/bin/google-chrome"),
            Path("/usr/bin/google-chrome-stable"),
            Path("/usr/bin/chromium"),
            Path("/usr/bin/chromium-browser"),
        ])
        which_names = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")

    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    for name in which_names:
        found = shutil.which(name)
        if found:
            p = Path(found)
            try:
                if p.is_file():
                    return p
            except OSError:
                continue
    return None


def verb_account_connect(
    cfg: Config,
    *,
    account_id: str,
    spawner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Open a detached sign-in window for an existing account and return {ok: true, started: true} (A2, B7)."""
    acct = cfg.account(account_id)
    if acct is None:
        return _err("no_such_account", f"Unknown account: {account_id}.")
    if acct.platform == "tiktok":
        tt, code, err_msg = _load_tiktok_module()
        if tt is None:
            return _err(code or "tiktok_unavailable", err_msg or "TikTok is not in this version yet")
        if not callable(getattr(tt, "open_signin_window", None)):
            return _err("tiktok_load_failed", "TikTok sign-in helper is missing from autoclip.post.tiktok.")

    pdir = acct.profile_dir
    if post_browser.chrome_holds_profile(pdir):
        return _err("profile_busy", "A browser window is already open for this account.")
    if find_chrome_executable() is None and post_browser.resolve_browser() is None:
        return _err(
            "browser_not_found",
            "No supported browser is installed. Install Google Chrome, Microsoft Edge (Windows), or run `autoclip app browser-install`.",
        )
    pdir.mkdir(parents=True, exist_ok=True)

    login_url = LOGIN_URLS[acct.platform]
    try:
        if spawner is not None:
            proc = spawner(cfg, pdir, login_url)
        else:
            proc = _spawn_connect_window(cfg, pdir, login_url, platform=acct.platform, account_id=acct.id)
    except OSError as e:
        return _err("launch_failed", f"Could not start browser window: {e}")

    pid = getattr(proc, "pid", None)
    log_event(cfg, "appbridge", "info", "account connect window opened", account_id=acct.id, platform=acct.platform, pid=pid)
    return _ok(started=True)


def verb_account_check(
    cfg: Config,
    *,
    account_id: str,
    opener: Callable[..., Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Probe an existing account's profile and return {ok: true, state, handle_seen} (A5, B1, B7)."""
    acct = cfg.account(account_id)
    if acct is None:
        return _err("no_such_account", f"Unknown account: {account_id}.")

    tiktok_mod: Any | None = None
    if acct.platform == "tiktok" and not signin.check_url_override("tiktok"):
        tiktok_mod, code, err_msg = _load_tiktok_module()
        if tiktok_mod is None:
            return _err(code or "tiktok_unavailable", err_msg or "TikTok is not in this version yet")

    now = now or datetime.now(timezone.utc)
    pdir = acct.profile_dir
    if not pdir.is_dir() or not any(pdir.iterdir()):
        state, handle_seen, why = "not_connected", None, "Not signed in yet."
    elif post_browser.chrome_holds_profile(pdir):
        return _err("profile_busy", "Close the open browser window for this account before checking it.")
    else:
        use_opener = opener or connections._default_opener()
        check_cfg = copy.copy(cfg)
        check_cfg.profile_lock_timeout_s = connections.CHECK_LOCK_TIMEOUT_S
        try:
            with connections._open(use_opener, pdir, True, check_cfg) as (ctx, page):
                state, handle_seen, why = _probe_account_page(acct.platform, ctx, page, acct, tiktok_mod=tiktok_mod)
        except Exception as e:  # noqa: BLE001
            return _err("check_failed", f"Could not check account: {e}")

    cfg.ensure_dirs()
    conn = _rw_db(cfg)
    try:
        db.kv_set(
            conn,
            f"{db.ACCOUNT_CHECK_PREFIX}{acct.id}",
            json.dumps({
                "state": state,
                "handle_seen": handle_seen,
                "why": why,
                "checked_at": iso(now),
                "expected_handle": _norm_handle(acct.handle),
            }),
        )
    finally:
        conn.close()
    log_event(cfg, "appbridge", "info", "account checked", account_id=acct.id, state=state, handle_seen=handle_seen)
    return _ok(state=state, handle_seen=handle_seen)


def verb_account_set(
    cfg: Config,
    *,
    account_id: str,
    active: bool | None = None,
    posting: bool | None = None,
    handle: str | None = None,
    channel_id: str | None = None,
) -> dict[str, Any]:
    """Update active/posting/handle/channel_id for an account (A1, A5, B2)."""
    acct = cfg.account(account_id)
    if acct is None:
        return _err("no_such_account", f"Unknown account: {account_id}.")
    if active is None and posting is None and handle is None and channel_id is None:
        return _err("bad_args", "Pass at least one of --active, --posting, --handle, or --channel-id.")

    updates: dict[str, Any] = {}
    handle_changed = False

    if handle is not None:
        clean_h = _clean_handle(handle)
        if not clean_h or not _HANDLE_RE.fullmatch(clean_h):
            return _err("invalid_handle", "Handle must be 1 to 80 letters, digits, dots, underscores, or hyphens.")
        if _norm_handle(clean_h) != _norm_handle(acct.handle):
            handle_changed = True
        updates["handle"] = clean_h

    if channel_id is not None:
        cid_clean = str(channel_id).strip()
        if acct.platform != "youtube":
            return _err("invalid_channel_id", "Channel id is only supported for YouTube accounts.")
        if not _CHANNEL_ID_RE.fullmatch(cid_clean):
            return _err("invalid_channel_id", "YouTube channel id must look like UC followed by 22 characters.")
        if cid_clean != (acct.channel_id or ""):
            handle_changed = True
        updates["channel_id"] = cid_clean

    if active is not None:
        updates["active"] = bool(active)

    if handle_changed:
        updates["posting"] = False
    elif posting is not None:
        if posting:
            with _ro_db(cfg.db_path) as conn:
                if conn is not None and db.account_wrong_account(conn, acct.id):
                    return _err(
                        "wrong_account",
                        "The wrong account is signed in. Sign in to the right account and check it before turning posting on.",
                    )
        updates["posting"] = bool(posting)

    try:
        if not yaml_update_account(cfg.accounts_file, acct.id, updates):
            return _err("no_such_account", f"Unknown account: {account_id}.")
    except Exception as e:  # noqa: BLE001
        return _err("write_failed", f"Could not update accounts.yaml: {e}")

    if handle_changed and cfg.db_path.is_file():
        conn = _rw_db(cfg)
        try:
            db.clear_account_check(conn, acct.id)
        finally:
            conn.close()

    fresh = load(cfg.home)
    updated = fresh.account(acct.id)
    if updated is None:
        return _err("write_failed", "Updated account could not be loaded back.")
    now = datetime.now(timezone.utc)
    with _ro_db(fresh.db_path) as conn:
        desk = _build_desk_readonly(conn, fresh, now) if conn is not None else None
        acct_obj = _build_account_obj(updated, conn, fresh, now, desk=desk)
    log_event(fresh, "appbridge", "info", "account updated", account_id=acct.id, updates=updates)
    return _ok(account=acct_obj)


def _safe_purge_profile(cfg: Config, target: Path, remaining: list[Account]) -> tuple[bool, str | None]:
    """Delete `target` only when strictly inside cfg.profiles_dir, not a symlink, and unshared (A7)."""
    profiles_root = cfg.profiles_dir.expanduser().resolve()
    raw = target.expanduser()
    if raw.is_symlink():
        return False, "Refusing to purge a symlinked profile directory."
    if not raw.exists():
        return False, None
    resolved = raw.resolve()
    if resolved == profiles_root:
        return False, "Refusing to purge the profiles root directory."
    try:
        resolved.relative_to(profiles_root)
    except ValueError:
        return False, "Refusing to purge a profile directory outside AUTOCLIP_HOME/profiles."
    for other in remaining:
        try:
            if other.profile_dir.expanduser().resolve() == resolved:
                return False, "Refusing to purge a profile directory shared with another account."
        except OSError:
            continue
    shutil.rmtree(resolved)
    return True, None


def verb_account_remove(
    cfg: Config,
    *,
    account_id: str,
    purge: bool = False,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> dict[str, Any]:
    """Remove an account from accounts.yaml (and delete its profile only when --purge is passed) (A7, B8)."""
    acct = cfg.account(account_id)
    if acct is None:
        return _err("no_such_account", f"Unknown account: {account_id}.")

    if getattr(acct, "posting", True):
        running, _pid = _detect_bot_running_readonly(cfg, procs=procs)
        if running is True:
            return _err(
                "bot_running_posting_on",
                "Cannot remove this account while the bot loop is running with posting turned on. Stop the bot or turn posting off first.",
            )
        if running is None:
            return _err(
                "bot_state_unknown",
                "Could not verify that the bot loop is stopped while posting is turned on for this account. Turn posting off first.",
            )

    if post_browser.chrome_holds_profile(acct.profile_dir):
        return _err(
            "profile_busy",
            "A browser window is holding this account's profile lock. Close it before removing the account.",
        )

    remaining = [a for a in cfg.accounts if a.id != acct.id]
    try:
        if not yaml_remove_account(cfg.accounts_file, acct.id):
            return _err("no_such_account", f"Unknown account: {account_id}.")
    except Exception as e:  # noqa: BLE001
        return _err("write_failed", f"Could not update accounts.yaml: {e}")

    if cfg.db_path.is_file():
        conn = _rw_db(cfg)
        try:
            db.clear_account_check(conn, acct.id)
        finally:
            conn.close()

    purged = False
    if purge:
        ok_p, why = _safe_purge_profile(cfg, acct.profile_dir, remaining)
        if why is not None:
            return _err("purge_refused", why)
        purged = ok_p

    log_event(cfg, "appbridge", "info", "account removed", account_id=acct.id, purged=purged)
    return _ok(id=acct.id, purged=purged)


def verb_bot_start(
    cfg: Config,
    *,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
    spawner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Start the bot loop detached with explicit --home, AUTOCLIP_HOME, and AUTOCLIP_NO_SYNC=1 (B5, B6, C)."""
    running, pid = _detect_bot_running_readonly(cfg, procs=procs)
    if running is True:
        return _ok(running=True, pid=pid)
    lock_state = _probe_loop_lock(cfg.home / "loop.lock")
    if lock_state is True:
        return _ok(running=True, pid=pid)
    if lock_state is None:
        return _err("lock_unknown", "Could not read loop.lock to confirm whether the bot is already running.")

    cfg.ensure_dirs()
    home_res = str(cfg.home.expanduser().resolve())
    cmd = [sys.executable, "-m", "autoclip", "loop", "--home", home_res]
    env = {**os.environ, "AUTOCLIP_HOME": home_res, "AUTOCLIP_NO_SYNC": "1"}
    log_path = cfg.logs_dir / "bot-start.log"
    try:
        if spawner is not None:
            proc = spawner(cmd, env)
        else:
            with open(log_path, "ab") as lf:
                proc = subprocess.Popen(
                    cmd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=lf,
                    stderr=lf,
                    **_detached_popen_kwargs(),
                )
    except OSError as e:
        return _err("start_failed", f"Could not start bot loop: {e}")

    new_pid = int(getattr(proc, "pid", 0) or 0)
    if new_pid > 0:
        _write_pid_record(cfg, new_pid, cmd)
    log_event(cfg, "appbridge", "info", "bot started", pid=new_pid)
    return _ok(running=True, pid=new_pid or None)


def verb_bot_stop(
    cfg: Config,
    *,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
    timeout_s: float = _STOP_WAIT_S,
) -> dict[str, Any]:
    """Stop our bot loop process, strictly requiring --home == cfg.home (B5, B6)."""
    fn = procs or remote.list_processes
    try:
        proc_list = fn()
    except Exception:  # noqa: BLE001
        return _err("process_list_failed", "Could not inspect running processes to stop the bot safely.")
    if proc_list is None:
        return _err("process_list_failed", "Could not inspect running processes to stop the bot safely.")

    by_pid = {int(pid): str(cmd or "") for pid, cmd in proc_list}
    targets: list[int] = []
    rec = _read_pid_record(cfg)
    if rec and isinstance(rec.get("pid"), int):
        rpid = int(rec["pid"])
        if rpid in by_pid:
            if not _is_our_loop(by_pid[rpid], cfg.home):
                return _err(
                    "not_our_process",
                    "The recorded bot pid does not belong to a loop process for this AUTOCLIP_HOME.",
                )
            targets.append(rpid)
    for pid, cmd in proc_list:
        if _is_our_loop(str(cmd or ""), cfg.home) and int(pid) not in targets:
            targets.append(int(pid))

    if not targets:
        lock_state = _probe_loop_lock(cfg.home / "loop.lock")
        if lock_state is True:
            return _err(
                "not_our_process",
                "loop.lock is held, but no loop process with --home matching this AUTOCLIP_HOME was found.",
            )
        if lock_state is None:
            return _err("lock_unknown", "Could not read loop.lock to confirm whether the bot is stopped.")
        _clear_pid_record(cfg)
        return _ok(running=False)

    for pid in targets:
        _terminate_pid(pid, force=False)
    deadline = time.monotonic() + max(0.2, timeout_s)
    while time.monotonic() < deadline:
        if not any(_pid_alive(pid) for pid in targets):
            break
        time.sleep(_STOP_POLL_S)
    alive = [pid for pid in targets if _pid_alive(pid)]
    if alive:
        for pid in alive:
            _terminate_pid(pid, force=True)
        end2 = time.monotonic() + 2.0
        while time.monotonic() < end2 and any(_pid_alive(pid) for pid in alive):
            time.sleep(0.1)
    if any(_pid_alive(pid) for pid in targets):
        return _err("stop_failed", "Could not stop the bot loop process.")
    _clear_pid_record(cfg)
    log_event(cfg, "appbridge", "info", "bot stopped", pids=targets)
    return _ok(running=False)


def verb_set_llm(cfg: Config, *, engine: str) -> dict[str, Any]:
    """Set settings.llm_engine in accounts.yaml (A1)."""
    eng = str(engine or "").strip().lower()
    if eng not in LLM_ENGINES:
        return _err("invalid_engine", f"Engine must be one of {', '.join(LLM_ENGINES)}.")
    try:
        yaml_set_setting(cfg.accounts_file, "llm_engine", eng)
    except Exception as e:  # noqa: BLE001
        return _err("write_failed", f"Could not save accounts.yaml: {e}")
    log_event(cfg, "appbridge", "info", "llm engine set", engine=eng)
    return _ok(llm=eng)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _probe_and_hash_video(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Verify `path` decodes as a real video stream and return `(info, error)`.

    Returns `info = {"duration_s": float, "width": int, "height": int, "phash": str, "phash_frames": list[str]}`.
    Uses `ffprobe` for stream/container metadata and `ffmpeg` to decode real frames (first frame plus
    25%/50%/75% dHash frames matching `publikclip_pipeline.autoclip_profile.phash`).
    """
    ffprobe_bin = shutil.which("ffprobe")
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffprobe_bin or not ffmpeg_bin:
        return None, "ffprobe or ffmpeg is not installed on this machine."

    try:
        pr = subprocess.run(
            [ffprobe_bin, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=8, check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"ffprobe failed: {e}"
    if pr.returncode != 0:
        return None, "The edited file could not be probed as a valid video."
    try:
        meta = json.loads(pr.stdout or "{}")
    except ValueError:
        return None, "ffprobe returned unreadable metadata."

    streams = meta.get("streams") if isinstance(meta.get("streams"), list) else []
    vstream = next((st for st in streams if isinstance(st, dict) and st.get("codec_type") == "video"), None)
    if vstream is None:
        return None, "The edited file has no video stream."
    try:
        width = int(vstream.get("width") or 0)
        height = int(vstream.get("height") or 0)
    except (TypeError, ValueError):
        width, height = 0, 0
    if width <= 0 or height <= 0:
        return None, "The edited video has invalid dimensions."

    dur_raw = vstream.get("duration") or (meta.get("format") or {}).get("duration")
    try:
        duration = float(dur_raw or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0.0:
        return None, "The edited video has zero or unreadable duration."

    # Decode first video frame to catch corrupt bitstreams early.
    try:
        dec = subprocess.run(
            [ffmpeg_bin, "-v", "error", "-i", str(path), "-frames:v", "1", "-f", "null", "-"],
            capture_output=True, text=True, timeout=8, check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"ffmpeg decode check failed: {e}"
    if dec.returncode != 0:
        return None, "The edited video stream failed to decode cleanly."

    # Compute 64-bit dHash at 25%, 50%, 75% (identical algorithm to publikclip autoclip_profile.phash).
    frames: list[str] = []
    for frac in (0.25, 0.50, 0.75):
        ts = max(0.0, min(duration - 0.05, duration * frac)) if duration > 0.1 else 0.0
        try:
            fr = subprocess.run(
                [
                    ffmpeg_bin, "-v", "error", "-ss", f"{ts:.3f}", "-i", str(path),
                    "-frames:v", "1", "-vf", "scale=9:8:flags=area",
                    "-pix_fmt", "gray", "-f", "rawvideo", "-",
                ],
                capture_output=True, timeout=6, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        raw = fr.stdout or b""
        if fr.returncode != 0 or len(raw) < 72:
            continue
        bits = 0
        for row_i in range(8):
            base_i = row_i * 9
            for col_i in range(8):
                bits = (bits << 1) | (1 if raw[base_i + col_i] > raw[base_i + col_i + 1] else 0)
        frames.append(f"{bits:016x}")

    if not frames:
        return None, "Could not decode video frames from the edited file."
    mid_phash = frames[len(frames) // 2]
    return {
        "duration_s": round(duration, 2),
        "width": width,
        "height": height,
        "phash": mid_phash,
        "phash_frames": frames,
    }, None


def _atomic_copy_stage(src: Path, dest: Path) -> Path:
    """Copy `src` to a sibling temp file next to `dest` and fsync it for atomic `os.replace`."""
    tmp = dest.parent / f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with src.open("rb") as fin, tmp.open("wb") as fout:
            shutil.copyfileobj(fin, fout, 1024 * 1024)
            fout.flush()
            os.fsync(fout.fileno())
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def _apply_clip_use_edit(cfg: Config, clip_id: str) -> dict[str, Any]:
    """Replace the bot's clip file with the edited render from its own job folder (AB16-AB19).

    Never accepts a caller-supplied path. Verifies `render.json` `edited: true`, stream decode,
    subtitle/visual QC, campaign compliance (duration, vertical aspect), and phash/file deduplication
    before touching the bot's file. Replaces atomically, handles Windows open-file lock errors without
    damaging the old file, refreshes file-dependent fields and evidence, preserves any hand hold, and
    never changes caption, campaign, or account.
    """
    from . import clip as clip_mod, compliance, loop as loop_mod
    from .post.cover import cover_path_for
    from .types import ClipRecord

    conn = _rw_db(cfg)
    try:
        row, err = climod._resolve_clip(conn, clip_id)
        if err is not None or row is None:
            return _err("no_such_clip", err or f"Unknown clip: {clip_id}.")
        full_row = conn.execute("SELECT * FROM clips WHERE id=?", (row["id"],)).fetchone()
        if full_row is None:
            return _err("no_such_clip", f"Unknown clip: {clip_id}.")
        row_dict = dict(full_row)
        full_id = str(row_dict["id"])
        status = str(row_dict.get("status") or "")
        dest_str = str(row_dict.get("path") or "")
        hold_key = f"{db.CLIP_HOLD_PREFIX}{full_id}"
        is_held = status == "excluded" and db.kv_get(conn, hold_key) is not None

        job_id, clip_index = appdata._clip_job(row_dict)
        if not job_id or clip_index is None:
            return _err("no_job", "This clip has no saved editor job.")
        if status != "ready" and not is_held:
            return _err(
                "not_editable",
                f"Only ready or hand-held clips can use an edit (current status: {status}).",
            )
        blocking = conn.execute(
            "SELECT status FROM posts WHERE clip_id=? AND status IN ('pending', 'unknown', 'published', 'posting') LIMIT 1",
            (full_id,),
        ).fetchone()
        if blocking is not None:
            return _err(
                "post_in_progress",
                f"Cannot apply edit because this clip already has a {blocking['status']} post.",
            )
        if not dest_str:
            return _err("file_missing", "This clip has no destination file path recorded.")
        dest = Path(dest_str)
        if not dest.parent.is_dir():
            return _err("file_missing", "The clip's destination folder does not exist on disk.")

        job_dir = appdata.safe_job_dir(cfg, job_id)
        if job_dir is None or not job_dir.is_dir():
            return _err("job_gone", "The clip's editor job folder is missing.")
        render_file = job_dir / "render.json"
        try:
            raw_render = json.loads(render_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _err("render_missing", "render.json is missing or unreadable in the job folder.")
        render = raw_render.get("data", raw_render) if isinstance(raw_render, dict) else {}
        if not isinstance(render, dict):
            return _err("render_missing", "render.json has an unexpected structure.")
        outputs = render.get("outputs") if isinstance(render.get("outputs"), list) else []
        entry = None
        for o in outputs:
            if not isinstance(o, dict):
                continue
            try:
                if int(o.get("clip")) == int(clip_index):
                    entry = o
                    break
            except (TypeError, ValueError):
                continue
        if entry is None:
            return _err("no_render_entry", f"Clip {clip_index} was not found in render.json.")
        if entry.get("edited") is not True:
            return _err("not_edited", "render.json does not mark this clip as edited.")

        raw_entry_path = entry.get("path")
        if isinstance(raw_entry_path, str) and raw_entry_path.strip():
            cand = Path(raw_entry_path.strip())
            if not cand.is_absolute():
                cand = job_dir / cand
        else:
            cand = job_dir / "clips" / f"clip_{int(clip_index):02d}.mp4"
        try:
            job_res = job_dir.resolve()
            cand_res = cand.resolve()
        except (OSError, RuntimeError):
            return _err("invalid_edit_path", "Could not resolve the rendered clip path.")
        if job_res not in cand_res.parents:
            return _err("invalid_edit_path", "The rendered clip path lies outside the clip's job folder.")
        if not cand_res.is_file() or cand_res.stat().st_size <= 0:
            return _err("edit_file_missing", "The edited clip file is missing or empty in the job folder.")

        probe, probe_err = _probe_and_hash_video(cand_res)
        if probe_err is not None or probe is None:
            return _err("decode_failed", probe_err or "The edited video could not be decoded.")
        new_duration = float(probe["duration_s"])
        new_width = int(probe["width"])
        new_height = int(probe["height"])
        new_phash = str(probe["phash"])
        new_phash_frames = list(probe["phash_frames"])
        new_sha256 = _sha256_file(cand_res)

        score_clip: dict[str, Any] = {}
        score_file = job_dir / "score.json"
        if score_file.is_file():
            try:
                raw_score = json.loads(score_file.read_text(encoding="utf-8"))
                sdata = raw_score.get("data", raw_score) if isinstance(raw_score, dict) else {}
                sclips = sdata.get("clips") if isinstance(sdata, dict) else None
                if isinstance(sclips, list) and 0 <= int(clip_index) < len(sclips) and isinstance(sclips[int(clip_index)], dict):
                    score_clip = sclips[int(clip_index)]
            except (OSError, ValueError):
                score_clip = {}

        qc_reason = clip_mod.subtitle_qc_failure(render, entry, score_clip)
        if qc_reason:
            return _err("qc_failed", f"Edited clip failed subtitle/visual check: {qc_reason}.")

        rec = ClipRecord.from_json(row_dict["json"]) if row_dict.get("json") else ClipRecord(
            id=full_id,
            campaign_id=str(row_dict.get("campaign_id") or ""),
            source_sha256=str(row_dict.get("source_sha256") or ""),
            path=dest_str,
            duration_s=new_duration,
            score=float(row_dict.get("score") or 0.0),
            job_id=job_id,
            clip_index=int(clip_index),
        )

        ev_path = dest.with_suffix(".evidence.json")
        existing_ev: dict[str, Any] = {}
        if ev_path.is_file():
            try:
                parsed_ev = json.loads(ev_path.read_text(encoding="utf-8"))
                if isinstance(parsed_ev, dict):
                    existing_ev = parsed_ev
            except (OSError, ValueError):
                existing_ev = {}
        new_ev: dict[str, Any] = dict(existing_ev)
        if isinstance(entry.get("evidence"), dict):
            new_ev.update(entry["evidence"])
        new_ev.update({
            "clip_id": full_id,
            "campaign_id": rec.campaign_id,
            "source_sha256": rec.source_sha256,
            "duration_s": new_duration,
            "width": new_width,
            "height": new_height,
            "phash": new_phash,
            "phash_frames": new_phash_frames,
            "clip_sha256": new_sha256,
            "edited": True,
            "edited_at": iso(),
        })
        if entry.get("caption_preset"):
            new_ev["caption_preset"] = str(entry["caption_preset"])

        camp = db.get_campaign(conn, rec.campaign_id) if rec.campaign_id else None
        # every platform the clip may still go to
        check_plats = (
            [str(p).strip().lower() for p in camp.platforms if str(p).strip()]
            if camp is not None and camp.platforms
            else ([str(rec.best_platform).strip().lower()] if rec.best_platform else ["instagram", "youtube", "tiktok"])
        )
        if camp is not None:
            camp = loop_mod.with_rules(conn, camp)
            cand_meta = json.loads(rec.to_json())
            cand_meta.update({
                "duration_s": new_duration,
                "width": new_width,
                "height": new_height,
                "phash": new_phash,
                "path": str(cand_res),
                "_evidence": new_ev,
            })
            reasons: list[str] = []
            for plat in dict.fromkeys(check_plats):
                for reason in compliance.check_clip_and_caption_compliance(camp, cand_meta, None, plat):
                    if reason not in reasons:
                        reasons.append(reason)
            if reasons:
                return _err("compliance_failed", f"Edited clip failed campaign checks: {'; '.join(reasons)}.")
        else:
            if new_width >= new_height:
                return _err("compliance_failed", f"Edited clip is not vertical ({new_width}x{new_height}).")

        for prow in conn.execute(
            "SELECT DISTINCT c.id, c.path FROM clips c JOIN posts p ON p.clip_id = c.id "
            "WHERE c.id != ? AND p.status IN ('published', 'unknown', 'lost', 'pending')",
            (full_id,),
        ).fetchall():
            other_p = Path(str(prow["path"] or ""))
            if other_p.is_file():
                try:
                    if _sha256_file(other_p) == new_sha256:
                        return _err("duplicate_file", "Edited clip is identical to a clip that was already posted.")
                except OSError:
                    continue

        # the picker's own test, without the clip's own earlier posts
        segments = new_ev.get("segments") or rec.segments
        for plat in dict.fromkeys(check_plats):
            if loop_mod._is_dup(new_phash, rec.source_sha256, segments,
                               loop_mod._posted_phashes(conn, plat, but=full_id)):
                return _err("duplicate_phash", f"Edited clip looks too similar to a clip already posted on {plat}.")

        try:
            tmp_path = _atomic_copy_stage(cand_res, dest)
        except OSError as e:
            return _err("replace_failed", f"Could not stage the edited clip file: {e}")

        try:
            conn.execute("BEGIN IMMEDIATE")
            fresh = conn.execute("SELECT status, json FROM clips WHERE id=?", (full_id,)).fetchone()
            if fresh is None:
                conn.rollback()
                tmp_path.unlink(missing_ok=True)
                return _err("no_such_clip", f"Unknown clip: {clip_id}.")
            fresh_status = str(fresh["status"] or "")
            fresh_held = fresh_status == "excluded" and db.kv_get(conn, hold_key) is not None
            if fresh_status != "ready" and not fresh_held:
                conn.rollback()
                tmp_path.unlink(missing_ok=True)
                return _err(
                    "not_editable",
                    f"Clip status changed to {fresh_status}; only ready or hand-held clips can use an edit.",
                )
            fresh_block = conn.execute(
                "SELECT status FROM posts WHERE clip_id=? AND status IN ('pending', 'unknown', 'published', 'posting') LIMIT 1",
                (full_id,),
            ).fetchone()
            if fresh_block is not None:
                conn.rollback()
                tmp_path.unlink(missing_ok=True)
                return _err(
                    "post_in_progress",
                    f"Cannot apply edit because this clip now has a {fresh_block['status']} post.",
                )

            try:
                os.replace(tmp_path, dest)
            except PermissionError as e:
                conn.rollback()
                tmp_path.unlink(missing_ok=True)
                return _err(
                    "file_in_use",
                    f"Could not replace the clip file because it is currently open in another program ({e}). Close it and try again.",
                )
            except OSError as e:
                conn.rollback()
                tmp_path.unlink(missing_ok=True)
                winerr = getattr(e, "winerror", None)
                if winerr in (5, 32, 33) or e.errno in (errno.EACCES, errno.EBUSY, errno.EPERM):
                    return _err(
                        "file_in_use",
                        f"Could not replace the clip file because it is currently open in another program ({e}). Close it and try again.",
                    )
                return _err("replace_failed", f"Could not replace the clip file: {e}")

            fresh_rec = ClipRecord.from_json(fresh["json"]) if fresh["json"] else rec
            fresh_rec.duration_s = new_duration
            fresh_rec.phash = new_phash
            if entry.get("caption_preset"):
                fresh_rec.caption_preset = str(entry["caption_preset"])
            conn.execute("UPDATE clips SET json=? WHERE id=?", (fresh_rec.to_json(), full_id))
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            tmp_path.unlink(missing_ok=True)
            raise

        try:
            ev_tmp = ev_path.parent / f".{ev_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            ev_tmp.write_text(json.dumps(new_ev, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(ev_tmp, ev_path)
        except OSError:
            pass
        try:
            cover_path_for(dest).unlink(missing_ok=True)
        except OSError:
            pass

        log_event(
            cfg, "appbridge", "info", "clip edit applied",
            clip=full_id, duration_s=new_duration, phash=new_phash, sha256=new_sha256[:16],
        )
        return _ok(
            clip_id=full_id,
            action="use_edit",
            state="held" if fresh_held else "ready",
            duration_s=new_duration,
            phash=new_phash,
            sha256=new_sha256,
            edited=True,
        )
    finally:
        conn.close()


def verb_clip_set(
    cfg: Config,
    *,
    clip_id: str,
    action: str,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Apply approve|hold|drop|retry|post_next|use_edit to a clip using the bot's own tables (A6, AB16-AB19)."""
    act = str(action or "").strip().lower()
    if act not in CLIP_ACTIONS:
        return _err("invalid_action", f"Action must be one of {', '.join(CLIP_ACTIONS)}.")
    if not cfg.db_path.is_file():
        return _err("no_such_clip", f"Unknown clip: {clip_id}.")
    if act == "use_edit":
        return _apply_clip_use_edit(cfg, clip_id)

    if account_id is not None:
        if cfg.account(account_id) is None:
            return _err("no_such_account", f"Unknown account: {account_id}.")

    conn = _rw_db(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row, err = climod._resolve_clip(conn, clip_id)
        if err is not None or row is None:
            conn.rollback()
            return _err("no_such_clip", err or f"Unknown clip: {clip_id}.")
        full_id = str(row["id"])
        status = str(row["status"] or "")
        path = str(row["path"] or "")
        hold_key = f"{db.CLIP_HOLD_PREFIX}{full_id}"

        if act == "hold":
            if status != "ready":
                conn.rollback()
                return _err("not_ready", f"Cannot hold clip because its status is {status}.")
            posted = conn.execute(
                "SELECT 1 FROM posts WHERE clip_id=? AND status NOT IN ('failed_safe', 'failed') LIMIT 1",
                (full_id,),
            ).fetchone()
            if posted is not None:
                conn.rollback()
                return _err("already_posted", "This clip already has an active or published post.")
            payload = json.dumps({"reason": "held from app", "at": iso()})
            conn.execute("UPDATE clips SET status='excluded' WHERE id=? AND status='ready'", (full_id,))
            conn.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (hold_key, payload),
            )
            conn.execute("DELETE FROM kv WHERE key LIKE ? AND value=?", (f"{db.POST_NEXT_PREFIX}%", full_id))
            conn.commit()
            log_event(cfg, "appbridge", "info", "clip held", clip=full_id)
            return _ok(clip_id=full_id, action=act, state="held", account=account_id)

        if act == "approve":
            if not path or not Path(path).is_file():
                conn.rollback()
                return _err("file_missing", "The clip file is no longer on disk.")
            if status == "ready":
                conn.commit()
                return _ok(clip_id=full_id, action=act, state="ready", account=account_id)
            if status == "excluded" and db.kv_get(conn, hold_key) is not None:
                conn.execute("UPDATE clips SET status='ready' WHERE id=? AND status='excluded'", (full_id,))
                conn.execute("DELETE FROM kv WHERE key=?", (hold_key,))
                conn.commit()
                log_event(cfg, "appbridge", "info", "clip approved", clip=full_id)
                return _ok(clip_id=full_id, action=act, state="ready", account=account_id)
            conn.rollback()
            return _err("not_held", f"Cannot approve clip with status {status}; only ready or hand-held clips can be approved.")

        if act == "drop":
            if status in ("posted", "posting"):
                conn.rollback()
                return _err("already_posted", f"Cannot drop a clip whose status is {status}.")
            conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (full_id,))
            conn.execute("DELETE FROM kv WHERE key=?", (hold_key,))
            conn.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"exclude_reason:{full_id}", "dropped by user"),
            )
            conn.execute("DELETE FROM kv WHERE key LIKE ? AND value=?", (f"{db.POST_NEXT_PREFIX}%", full_id))
            conn.commit()
            log_event(cfg, "appbridge", "info", "clip dropped", clip=full_id)
            return _ok(clip_id=full_id, action=act, state="dropped", account=account_id)

        if act == "retry":
            if not path or not Path(path).is_file():
                conn.rollback()
                return _err("file_missing", "The clip file is no longer on disk.")
            blocking_post = conn.execute(
                "SELECT status FROM posts WHERE clip_id=? AND status IN ('published', 'unknown', 'pending') LIMIT 1",
                (full_id,),
            ).fetchone()
            if blocking_post is not None:
                conn.rollback()
                return _err("cannot_retry", f"Cannot retry clip because it has a {blocking_post['status']} post.")
            if status not in ("failed", "ready"):
                conn.rollback()
                return _err("cannot_retry", f"Only failed clips can be retried (current status: {status}).")
            conn.execute("UPDATE clips SET status='ready' WHERE id=?", (full_id,))
            conn.execute("DELETE FROM kv WHERE key=?", (hold_key,))
            conn.commit()
            log_event(cfg, "appbridge", "info", "clip retried", clip=full_id)
            return _ok(clip_id=full_id, action=act, state="ready", account=account_id)

        if act == "post_next":
            if not path or not Path(path).is_file():
                conn.rollback()
                return _err("file_missing", "The clip file is no longer on disk.")
            if status == "excluded" and db.kv_get(conn, hold_key) is not None:
                conn.execute("UPDATE clips SET status='ready' WHERE id=? AND status='excluded'", (full_id,))
                conn.execute("DELETE FROM kv WHERE key=?", (hold_key,))
            elif status != "ready":
                conn.rollback()
                return _err("not_ready", f"Only ready or hand-held clips can be queued next (current status: {status}).")
            key = f"{db.POST_NEXT_PREFIX}{account_id}" if account_id else f"{db.POST_NEXT_PREFIX}*"
            conn.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, full_id),
            )
            conn.commit()
            log_event(cfg, "appbridge", "info", "clip queued next", clip=full_id, account_id=account_id)
            return _ok(clip_id=full_id, action=act, state="queued_next", account=account_id)

        conn.rollback()
        return _err("not_supported", f"Action {act!r} is not supported.")
    finally:
        conn.close()


def verb_clip_job(cfg: Config, *, clip_id: str) -> dict[str, Any]:
    """Return {ok: true, job_id, clip_index, path} for a clip, read-only (A1, AB15)."""
    with _ro_db(cfg.db_path) as conn:
        if conn is None:
            return _err("no_such_clip", f"Unknown clip: {clip_id}.")
        row, err = climod._resolve_clip(conn, clip_id)
        if err is not None or row is None:
            return _err("no_such_clip", err or f"Unknown clip: {clip_id}.")
        full = conn.execute("SELECT * FROM clips WHERE id=?", (row["id"],)).fetchone()
        if full is None:
            return _err("no_such_clip", f"Unknown clip: {clip_id}.")
        d = dict(full)
        job_id, clip_index, available, err_code = appdata.clip_job_availability(cfg, d)
        if err_code == "no_job" or not job_id or clip_index is None:
            return _err("no_job", "This clip has no saved editor job.")
        if not available or err_code == "job_gone":
            return _err("job_gone", "The clip's editor job folder or source video is no longer on disk.")
        path = d.get("path")
        return _ok(job_id=job_id, clip_index=int(clip_index), path=str(path) if path else None)


def _resolve_campaign(conn: sqlite3.Connection, raw_id: str) -> Any | None:
    """Resolve a campaign by exact `id` or public `appdata.campaign_key(id)`."""
    q = str(raw_id or "").strip()
    if not q:
        return None
    camp = db.get_campaign(conn, q)
    if camp is not None:
        return camp
    for r in conn.execute("SELECT id FROM campaigns").fetchall():
        cid = str(r["id"] or "")
        if appdata.campaign_key(cid) == q:
            return db.get_campaign(conn, cid)
    return None


def verb_campaign_set(cfg: Config, *, campaign_id: str, action: str) -> dict[str, Any]:
    """Mark a campaign work|skip using the bot's own joinpolicy `never_join:<id>` kv table (A6)."""
    act = str(action or "").strip().lower()
    if act not in CAMPAIGN_ACTIONS:
        return _err("invalid_action", f"Action must be one of {', '.join(CAMPAIGN_ACTIONS)}.")
    if not cfg.db_path.is_file():
        return _err("no_such_campaign", f"Unknown campaign: {campaign_id}.")

    conn = _rw_db(cfg)
    try:
        camp = _resolve_campaign(conn, campaign_id)
        if camp is None:
            return _err("no_such_campaign", f"Unknown campaign: {campaign_id}.")
        key = f"{joinpolicy.NEVER_PREFIX}{camp.id}"
        pub_key = appdata.campaign_key(camp.id)
        if act == "skip":
            db.kv_set(conn, key, "skipped by user")
            log_event(cfg, "appbridge", "info", "campaign skipped", campaign_id=camp.id)
            return _ok(id=camp.id, key=pub_key, action=act, state="skipped")

        topic_why = joinpolicy.topic(camp)
        if topic_why:
            return _err("policy_blocked", f"Campaign is blocked by join policy ({topic_why}).")
        legal_why = joinpolicy.legal(camp)
        if legal_why:
            return _err("policy_blocked", f"Campaign has legal terms requiring manual review ({legal_why}).")
        conn.execute("DELETE FROM kv WHERE key=?", (key,))
        conn.commit()
        log_event(cfg, "appbridge", "info", "campaign marked work", campaign_id=camp.id)
        return _ok(id=camp.id, key=pub_key, action=act, state="working")
    finally:
        conn.close()


# ---- CLI parser & entrypoint (A1, A3) -------------------------------------------------------------------------

def _build_app_parser() -> _JsonArgumentParser:
    p = _JsonArgumentParser(prog="autoclip app", add_help=False)
    sub = p.add_subparsers(dest="verb")

    sub.add_parser("status", add_help=False)

    aa = sub.add_parser("account-add", add_help=False)
    aa.add_argument("--platform", required=True)
    aa.add_argument("--handle", required=True)
    aa.add_argument("--channel-id", default=None)

    ac = sub.add_parser("account-connect", add_help=False)
    ac.add_argument("--id", required=True)

    ak = sub.add_parser("account-check", add_help=False)
    ak.add_argument("--id", required=True)

    aset = sub.add_parser("account-set", add_help=False)
    aset.add_argument("--id", required=True)
    aset.add_argument("--active", default=None)
    aset.add_argument("--posting", default=None)
    aset.add_argument("--handle", default=None)
    aset.add_argument("--channel-id", default=None)

    ar = sub.add_parser("account-remove", add_help=False)
    ar.add_argument("--id", required=True)
    ar.add_argument("--purge", action="store_true")

    sub.add_parser("bot-start", add_help=False)
    sub.add_parser("bot-stop", add_help=False)

    sl = sub.add_parser("set-llm", add_help=False)
    sl.add_argument("--engine", required=True)

    cs = sub.add_parser("clip-set", add_help=False)
    cs.add_argument("--id", required=True)
    cs.add_argument("--action", required=True)
    cs.add_argument("--account", default=None)

    cj = sub.add_parser("clip-job", add_help=False)
    cj.add_argument("--id", required=True)

    cps = sub.add_parser("campaign-set", add_help=False)
    cps.add_argument("--id", required=True)
    cps.add_argument("--action", required=True)

    sub.add_parser("browser-status", add_help=False)
    sub.add_parser("browser-install", add_help=False)

    sis = sub.add_parser("account-signin-start", add_help=False)
    sis.add_argument("--platform", required=True)
    sis.add_argument("--id", default=None)

    sist = sub.add_parser("account-signin-status", add_help=False)
    sist.add_argument("--session", required=True)

    sip = sub.add_parser("account-signin-pick", add_help=False)
    sip.add_argument("--session", required=True)
    sip.add_argument("--channel-id", required=True)
    sip.add_argument("--handle", default=None)

    sic = sub.add_parser("account-signin-cancel", add_help=False)
    sic.add_argument("--session", required=True)

    sub.add_parser("next", add_help=False)

    return p


# Re-exported additive verbs (OB2-OB7)
verb_browser_status = signin.verb_browser_status
verb_browser_install = signin.verb_browser_install
verb_account_signin_start = signin.verb_account_signin_start
verb_account_signin_status = signin.verb_account_signin_status
verb_account_signin_pick = signin.verb_account_signin_pick
verb_account_signin_cancel = signin.verb_account_signin_cancel
verb_next = signin.verb_next


def dispatch(cfg: Config, app_args: list[str]) -> dict[str, Any]:
    """Parse `app_args`, run the requested verb, and always return a single JSON-serializable dict."""
    if not app_args:
        return _err(
            "bad_args",
            "Missing verb. Expected one of: status, account-add, account-connect, account-check, account-set, account-remove, bot-start, bot-stop, set-llm, clip-set, clip-job, campaign-set.",
        )
    parser = _build_app_parser()
    try:
        ns = parser.parse_args(app_args)
    except _BadArgs as e:
        return _err("bad_args", str(e))

    verb = getattr(ns, "verb", None)
    if not verb:
        return _err("bad_args", "Missing or unknown verb.")

    try:
        if verb == "status":
            return verb_status(cfg)
        if verb == "account-add":
            return verb_account_add(cfg, platform=ns.platform, handle=ns.handle, channel_id=ns.channel_id)
        if verb == "account-connect":
            return verb_account_connect(cfg, account_id=ns.id)
        if verb == "account-check":
            return verb_account_check(cfg, account_id=ns.id)
        if verb == "account-set":
            act_v = _parse_bool(ns.active) if ns.active is not None else None
            post_v = _parse_bool(ns.posting) if ns.posting is not None else None
            return verb_account_set(
                cfg,
                account_id=ns.id,
                active=act_v,
                posting=post_v,
                handle=ns.handle,
                channel_id=ns.channel_id,
            )
        if verb == "account-remove":
            return verb_account_remove(cfg, account_id=ns.id, purge=bool(ns.purge))
        if verb == "bot-start":
            return verb_bot_start(cfg)
        if verb == "bot-stop":
            return verb_bot_stop(cfg)
        if verb == "set-llm":
            return verb_set_llm(cfg, engine=ns.engine)
        if verb == "clip-set":
            return verb_clip_set(cfg, clip_id=ns.id, action=ns.action, account_id=ns.account)
        if verb == "clip-job":
            return verb_clip_job(cfg, clip_id=ns.id)
        if verb == "campaign-set":
            return verb_campaign_set(cfg, campaign_id=ns.id, action=ns.action)
        if verb == "browser-status":
            return verb_browser_status()
        if verb == "browser-install":
            return verb_browser_install()
        if verb == "account-signin-start":
            return verb_account_signin_start(cfg, platform=ns.platform, account_id=ns.id)
        if verb == "account-signin-status":
            return verb_account_signin_status(cfg, session_id=ns.session)
        if verb == "account-signin-pick":
            return verb_account_signin_pick(cfg, session_id=ns.session, channel_id=ns.channel_id, handle=ns.handle)
        if verb == "account-signin-cancel":
            return verb_account_signin_cancel(cfg, session_id=ns.session)
        if verb == "next":
            return verb_next(cfg)
        return _err("unknown_verb", f"Unknown verb: {verb}.")
    except _BadArgs as e:
        return _err("bad_args", str(e))
    except sqlite3.OperationalError:
        return _err("db_locked", "The bot database is locked by another process. Try again in a moment.")
    except Exception as e:  # noqa: BLE001
        return _err("internal_error", f"Unexpected error: {type(e).__name__}: {e}")


def cmd_app(cfg: Config, a: argparse.Namespace) -> int:
    """CLI handler for `autoclip app <verb> ...`: always prints one JSON object and returns 0 (A3)."""
    payload = dispatch(cfg, list(getattr(a, "app_args", []) or []))
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "_connect_window":
        p = argparse.ArgumentParser(prog="autoclip.appbridge _connect_window")
        p.add_argument("--home", required=True)
        p.add_argument("--profile-dir", required=True)
        p.add_argument("--url", required=True)
        p.add_argument("--platform", default="")
        p.add_argument("--account-id", default="")
        ns = p.parse_args(args[1:])
        return _run_connect_window(
            Path(ns.home),
            Path(ns.profile_dir),
            ns.url,
            platform=ns.platform,
            account_id=ns.account_id,
        )
    if args and args[0] == "_signin_worker":
        p = argparse.ArgumentParser(prog="autoclip.appbridge _signin_worker")
        p.add_argument("--home", required=True)
        p.add_argument("--session", required=True)
        ns = p.parse_args(args[1:])
        return signin.run_signin_worker(Path(ns.home), ns.session)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
