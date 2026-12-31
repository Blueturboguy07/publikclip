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
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

import yaml

from . import (
    appeal, appdata, approval_policy, approvals, chatsetup, cli as climod, connections, db, fairrules, handcampaign, joinpolicy,
    other_computer, payout_pages, postquality, remote, signin, winprocess,
)
from .post import browser as post_browser
from .config import (
    BOT_WORK_MARKER, LLM_ENGINES, Account, Config, configured_llm, iso, load, load_accounts_yaml, log_event,
    resolve_publikclip_home,
)

PLATFORMS: tuple[str, ...] = ("youtube", "instagram", "tiktok")
_DROP_UNDO_PREFIX = "drop_undo:"
CLIP_ACTIONS: tuple[str, ...] = ("approve", "hold", "drop", "retry", "post_next", "use_edit", "undo_drop")
CAMPAIGN_ACTIONS: tuple[str, ...] = ("work", "skip")
APPEAL_MODES: tuple[str, ...] = ("auto", "ask", "off")
MARKETPLACE_ORDER: tuple[str, ...] = ("clipster", "vyro", "clipping", "tryshoot", "contentrewards")  # the order the app shows them in
OWNER_JOIN_APP_SOURCES: tuple[str, ...] = ("clipster", "vyro")
LIMIT_RANGES: dict[str, dict[str, Any]] = {
    "posting_hours": {"format": "HH:MM-HH:MM", "min_hour": 0, "max_hour": 23},
    "paid_per_day": {"min": 1, "max": 2, "step": 1},
    "min_gap_minutes": {"min": 5, "max": 180, "step": 1},
    "disk_cap_gb": {"min": 1, "max": 500, "step": 1},
    "hold_new_clips": {"type": "boolean"},
}
APPEAL_ABOUT_MAX_CHARS = 240
CLIP_QUEUE_PREFIX = db.CLIP_QUEUE_PREFIX
CLIP_QUEUE_TITLE_MAX_CHARS = 160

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
        if message.startswith("unrecognized arguments:"):  # name the flags, never repeat a value (it can be a secret)
            flags = re.findall(r"(?<!\S)--[a-z][a-z-]*(?=[\s=]|$)", message)
            message = f"Unknown arguments: {', '.join(flags)}." if flags else "Unknown arguments."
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


FILE_BUSY_WAIT_S = 5.0


def _replace_when_free(tmp: str, path: str) -> None:
    """os.replace, but Windows refuses it while another program reads `path` (WinError 5 or 32). Such a read ends in
    moments, so try again for FILE_BUSY_WAIT_S before the error goes up. On other systems the error is a real one."""
    end = time.monotonic() + FILE_BUSY_WAIT_S
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if os.name != "nt" or time.monotonic() >= end:
                raise
            time.sleep(0.05)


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
        _replace_when_free(str(tmp), str(path))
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
    loaded = load_accounts_yaml(text)
    if loaded is None:
        return text, {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} must be a YAML mapping")
    if "accounts" in loaded and loaded["accounts"] is not None and not isinstance(loaded["accounts"], list):
        raise ValueError(f"{path} 'accounts' must be a YAML list")
    if "settings" in loaded and loaded["settings"] is not None and not isinstance(loaded["settings"], dict):
        raise ValueError(f"{path} 'settings' must be a YAML mapping")
    return text, loaded


def _reads_back(text: str) -> bool:
    """Plain text that YAML keeps as text: a date, a number or a yes needs quotes."""
    try:
        return load_accounts_yaml(f"k: {text}") == {"k": text}
    except yaml.YAMLError:
        return False


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    s = str(value)
    if re.fullmatch(r"[A-Za-z0-9_./@-]+", s) and _reads_back(s):
        return s
    return json.dumps(s, ensure_ascii=False)  # YAML has no surrogate pairs: an escaped emoji would not read back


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
    keys = ["id", "platform", "handle", "channel_id", "platform_user_id", "profile_dir", "active", "posting"]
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
        parsed = load_accounts_yaml(candidate)
    except yaml.YAMLError:
        parsed = None
    if parsed != expected:
        text_to_write = yaml.safe_dump(expected, sort_keys=False, allow_unicode=True)
        if load_accounts_yaml(text_to_write) != expected:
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


def add_connected_account(cfg: Config, entry: dict[str, Any]) -> None:
    """Add an account a person connects in the app. Without its day the pacing rules never let it post, and
    without a time zone the first account's posting hours would be UTC, not the hours on this computer (CA1)."""
    first = not cfg.accounts
    yaml_add_account(cfg.accounts_file, {**entry, "connected_at": datetime.now().date().isoformat()})
    if first and not str((cfg.settings or {}).get("timezone") or "").strip():
        yaml_set_settings(cfg.accounts_file, {"timezone": "local"})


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
        return _yaml_remove_account_locked(path, account_id)


def _yaml_remove_account_locked(path: Path, account_id: str) -> bool:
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
    """Set one top-level setting under the same lock as other YAML writes."""
    yaml_set_settings(path, {key: value})


# ---- read-only DB helper (AB2) --------------------------------------------------------------------------------

_RO_DB_TIMEOUT_S = 2.0
_RW_DB_TIMEOUT_S = 3.0


def yaml_set_nested_setting(path: Path, section: str, updates: dict[str, Any]) -> None:
    """Set `settings.<section>.<key>` entries in accounts.yaml under lock with whole-file verification."""
    with _accounts_lock(path):
        text, old_data = _read_yaml_raw(path)
        expected = copy.deepcopy(old_data)
        settings = dict(expected.get("settings") or {})
        sub = dict(settings.get(section) or {}) if isinstance(settings.get(section), dict) else {}
        for k, v in updates.items():
            sub[k] = v
        settings[section] = sub
        expected["settings"] = settings

        if not text.strip():
            block_lines = ["settings:", f"  {section}:"] + [
                f"    {k}: {_yaml_scalar(v)}" for k, v in updates.items()
            ]
            _verify_and_write_yaml(path, "\n".join(block_lines) + "\n", expected)
            return

        lines = text.splitlines()
        sec = _find_top_section(lines, "settings")
        if sec is None:
            new_lines = list(lines)
            if new_lines and new_lines[-1].strip():
                new_lines.append("")
            new_lines += ["settings:", f"  {section}:"] + [
                f"    {k}: {_yaml_scalar(v)}" for k, v in updates.items()
            ]
        else:
            s_start, s_end = sec
            if re.match(r"^settings\s*:\s*\{\s*\}\s*(?:#.*)?$", lines[s_start]):
                insert = ["settings:", f"  {section}:"] + [
                    f"    {k}: {_yaml_scalar(v)}" for k, v in updates.items()
                ]
                new_lines = lines[:s_start] + insert + lines[s_start + 1:]
            else:
                sub_indent = 2
                for i in range(s_start + 1, s_end):
                    if not _is_blank_or_comment(lines[i]):
                        sub_indent = _line_indent(lines[i])
                        break
                sec_rx = re.compile(rf"^\s{{{sub_indent}}}{re.escape(section)}\s*:(.*)$")
                sub_start = None
                for i in range(s_start + 1, s_end):
                    if sec_rx.match(lines[i]):
                        sub_start = i
                        break
                new_lines = list(lines)
                if sub_start is None:
                    ins = s_end
                    while ins > s_start + 1 and _is_blank_or_comment(new_lines[ins - 1]):
                        ins -= 1
                    insert = [f"{' ' * sub_indent}{section}:"] + [
                        f"{' ' * (sub_indent + 2)}{k}: {_yaml_scalar(v)}" for k, v in updates.items()
                    ]
                    new_lines = new_lines[:ins] + insert + new_lines[ins:]
                else:
                    sub_end = sub_start + 1
                    while sub_end < s_end:
                        if not _is_blank_or_comment(new_lines[sub_end]) and _line_indent(new_lines[sub_end]) <= sub_indent:
                            break
                        sub_end += 1
                    if re.match(rf"^\s{{{sub_indent}}}{re.escape(section)}\s*:\s*\{{\s*\}}\s*(?:#.*)?$", new_lines[sub_start]):
                        insert = [f"{' ' * sub_indent}{section}:"] + [
                            f"{' ' * (sub_indent + 2)}{k}: {_yaml_scalar(v)}" for k, v in updates.items()
                        ]
                        new_lines = new_lines[:sub_start] + insert + new_lines[sub_end:]
                    else:
                        leaf_indent = sub_indent + 2
                        for i in range(sub_start + 1, sub_end):
                            if not _is_blank_or_comment(new_lines[i]):
                                leaf_indent = _line_indent(new_lines[i])
                                break
                        for k, v in updates.items():
                            val_s = _yaml_scalar(v)
                            rx = re.compile(rf"^(\s{{{leaf_indent}}}{re.escape(k)}\s*:\s*)([^#\n]*?)(\s*(?:#.*)?)$")
                            replaced = False
                            for i in range(sub_start + 1, sub_end):
                                m = rx.match(new_lines[i])
                                if m:
                                    new_lines[i] = f"{m.group(1)}{val_s}{m.group(3)}"
                                    replaced = True
                                    break
                            if not replaced:
                                ins = sub_end
                                while ins > sub_start + 1 and _is_blank_or_comment(new_lines[ins - 1]):
                                    ins -= 1
                                new_lines.insert(ins, f"{' ' * leaf_indent}{k}: {val_s}")
                                sub_end += 1
        candidate = "\n".join(new_lines) + "\n"
        _verify_and_write_yaml(path, candidate, expected)


def _apply_settings_lines(
    lines: list[str],
    updates: dict[str, Any],
    nested: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    """Apply top-level and nested settings updates onto YAML lines while preserving comments and other keys."""
    new_lines = list(lines)
    if updates:
        sec = _find_top_section(new_lines, "settings")
        if sec is None:
            if new_lines and new_lines[-1].strip():
                new_lines.append("")
            new_lines += ["settings:"] + [f"  {k}: {_yaml_scalar(v)}" for k, v in updates.items()]
        else:
            s_start, s_end = sec
            if re.match(r"^settings\s*:\s*\{\s*\}\s*(?:#.*)?$", new_lines[s_start]):
                insert = ["settings:"] + [f"  {k}: {_yaml_scalar(v)}" for k, v in updates.items()]
                new_lines = new_lines[:s_start] + insert + new_lines[s_start + 1:]
            else:
                sub_indent = 2
                for i in range(s_start + 1, s_end):
                    if not _is_blank_or_comment(new_lines[i]):
                        sub_indent = _line_indent(new_lines[i])
                        break
                for k, v in updates.items():
                    val_s = _yaml_scalar(v)
                    rx = re.compile(rf"^(\s{{{sub_indent}}}{re.escape(k)}\s*:\s*)([^#\n]*?)(\s*(?:#.*)?)$")
                    replaced = False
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
                        new_lines.insert(ins, f"{' ' * sub_indent}{k}: {val_s}")
                        s_end += 1

    for section, sub_updates in (nested or {}).items():
        if not sub_updates:
            continue
        sec = _find_top_section(new_lines, "settings")
        if sec is None:
            if new_lines and new_lines[-1].strip():
                new_lines.append("")
            new_lines += ["settings:", f"  {section}:"] + [
                f"    {k}: {_yaml_scalar(v)}" for k, v in sub_updates.items()
            ]
            continue
        s_start, s_end = sec
        if re.match(r"^settings\s*:\s*\{\s*\}\s*(?:#.*)?$", new_lines[s_start]):
            insert = ["settings:", f"  {section}:"] + [
                f"    {k}: {_yaml_scalar(v)}" for k, v in sub_updates.items()
            ]
            new_lines = new_lines[:s_start] + insert + new_lines[s_start + 1:]
            continue
        sub_indent = 2
        for i in range(s_start + 1, s_end):
            if not _is_blank_or_comment(new_lines[i]):
                sub_indent = _line_indent(new_lines[i])
                break
        sec_rx = re.compile(rf"^\s{{{sub_indent}}}{re.escape(section)}\s*:(.*)$")
        sub_start = None
        for i in range(s_start + 1, s_end):
            if sec_rx.match(new_lines[i]):
                sub_start = i
                break
        if sub_start is None:
            ins = s_end
            while ins > s_start + 1 and _is_blank_or_comment(new_lines[ins - 1]):
                ins -= 1
            insert = [f"{' ' * sub_indent}{section}:"] + [
                f"{' ' * (sub_indent + 2)}{k}: {_yaml_scalar(v)}" for k, v in sub_updates.items()
            ]
            new_lines = new_lines[:ins] + insert + new_lines[ins:]
        else:
            sub_end = sub_start + 1
            while sub_end < s_end:
                if not _is_blank_or_comment(new_lines[sub_end]) and _line_indent(new_lines[sub_end]) <= sub_indent:
                    break
                sub_end += 1
            if re.match(rf"^\s{{{sub_indent}}}{re.escape(section)}\s*:\s*\{{\s*\}}\s*(?:#.*)?$", new_lines[sub_start]):
                insert = [f"{' ' * sub_indent}{section}:"] + [
                    f"{' ' * (sub_indent + 2)}{k}: {_yaml_scalar(v)}" for k, v in sub_updates.items()
                ]
                new_lines = new_lines[:sub_start] + insert + new_lines[sub_end:]
            else:
                leaf_indent = sub_indent + 2
                for i in range(sub_start + 1, sub_end):
                    if not _is_blank_or_comment(new_lines[i]):
                        leaf_indent = _line_indent(new_lines[i])
                        break
                for k, v in sub_updates.items():
                    val_s = _yaml_scalar(v)
                    rx = re.compile(rf"^(\s{{{leaf_indent}}}{re.escape(k)}\s*:\s*)([^#\n]*?)(\s*(?:#.*)?)$")
                    replaced = False
                    for i in range(sub_start + 1, sub_end):
                        m = rx.match(new_lines[i])
                        if m:
                            new_lines[i] = f"{m.group(1)}{val_s}{m.group(3)}"
                            replaced = True
                            break
                    if not replaced:
                        ins = sub_end
                        while ins > sub_start + 1 and _is_blank_or_comment(new_lines[ins - 1]):
                            ins -= 1
                        new_lines.insert(ins, f"{' ' * leaf_indent}{k}: {val_s}")
                        sub_end += 1
    return new_lines


def yaml_set_settings(
    path: Path,
    updates: dict[str, Any],
    nested: dict[str, dict[str, Any]] | None = None,
    *,
    remove: str | None = None,
) -> None:
    """Atomically set multiple `settings.<key>` and `settings.<section>.<key>` entries under one lock."""
    with _accounts_lock(path):
        text, old_data = _read_yaml_raw(path)
        expected = copy.deepcopy(old_data)
        settings = dict(expected.get("settings") or {})
        if remove is not None:
            settings.pop(remove, None)
        settings.update(updates)
        for section, sub_updates in (nested or {}).items():
            if not sub_updates:
                continue
            sub = dict(settings.get(section) or {}) if isinstance(settings.get(section), dict) else {}
            for k, v in sub_updates.items():
                sub[k] = v
            settings[section] = sub
        expected["settings"] = settings

        lines = text.splitlines() if text.strip() else []
        new_lines = _apply_settings_lines(lines, updates, nested)
        sec = _find_top_section(new_lines, "settings")
        if remove is not None and sec is not None:
            first, end = sec
            indent = min((_line_indent(line) for line in new_lines[first + 1:end]
                          if not _is_blank_or_comment(line)), default=2)
            key_line = re.compile(rf"^\s{{{indent}}}{re.escape(remove)}\s*:")
            removing = False
            kept = list(new_lines[:first + 1])
            for line in new_lines[first + 1:end]:
                if not _is_blank_or_comment(line) and _line_indent(line) <= indent:
                    removing = bool(key_line.match(line))
                if not removing or _is_blank_or_comment(line):
                    kept.append(line)
            new_lines = kept + new_lines[end:]
        candidate = "\n".join(new_lines) + "\n"
        _verify_and_write_yaml(path, candidate, expected)


def yaml_update_allowed_sources(
    path: Path,
    campaign_id: str,
    *,
    add_url: str | None = None,
    remove_url: str | None = None,
) -> list[str]:
    """Atomically add or remove a user-added source URL under `settings.research.allowed_sources[campaign_id]` (TV9)."""
    import yaml

    cid = str(campaign_id or "").strip()
    if not cid:
        raise ValueError("campaign_id is required")
    with _accounts_lock(path):
        _text, old_data = _read_yaml_raw(path)
        data = copy.deepcopy(old_data) if isinstance(old_data, dict) else {}
        settings = dict(data.get("settings") or {}) if isinstance(data.get("settings"), dict) else {}
        research_cfg = dict(settings.get("research") or {}) if isinstance(settings.get("research"), dict) else {}
        allowed_map = dict(research_cfg.get("allowed_sources") or {}) if isinstance(research_cfg.get("allowed_sources"), dict) else {}
        cur_raw = allowed_map.get(cid)
        if isinstance(cur_raw, str):
            cur = [cur_raw.strip()] if cur_raw.strip() else []
        elif isinstance(cur_raw, list):
            cur = [str(u).strip() for u in cur_raw if str(u or "").strip()]
        else:
            cur = []
        if add_url:
            u = add_url.strip()
            if u and u not in cur:
                cur.append(u)
        if remove_url:
            rm = remove_url.strip()
            cur = [u for u in cur if u != rm]
        if cur:
            allowed_map[cid] = cur
        else:
            allowed_map.pop(cid, None)
        research_cfg["allowed_sources"] = allowed_map
        settings["research"] = research_cfg
        data["settings"] = settings
        rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        _verify_and_write_yaml(path, rendered, data)
        return cur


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
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            return False
        pa = candidate.resolve()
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
        if not p.is_absolute():
            continue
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


def _looks_like_loop(cmdline: str) -> bool:
    for entry in _AUTOCLIP_TOKEN_RE.finditer(cmdline):
        args = cmdline[entry.end():].lstrip()
        if _LOOP_SUBCMD_RE.match(args) or (_HOME_FLAG_RE.match(args) and _LOOP_SUBCMD_RE.search(args)):
            return True
    return False


def _is_our_loop(cmdline: str, home: Path) -> bool:
    """True iff `cmdline` is an autoclip loop process whose explicit `--home` matches `home` (B6).

    Compares directly against the known `home` path without splitting on spaces so unquoted `ps`
    command lines containing spaces (e.g. macOS `Application Support`) match, while longer sibling
    paths such as `<home> 2` or `<home>/sub` do not match.
    """
    text = cmdline or ""
    if not _looks_like_loop(text):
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


def bot_code_version(pkg_dir: Path | None = None) -> str:
    """Deterministic SHA-256 content identity v(app) of the bundled bot code (BR1).

    Depends strictly on relative file paths and bytes of pyproject.toml, uv.lock, and every
    .py file under the autoclip package (excluding __pycache__ and fixtures).
    """
    pkg = Path(pkg_dir).resolve() if pkg_dir is not None else Path(__file__).resolve().parent
    root = pkg.parent.parent if pkg.parent.name == "src" else pkg
    entries: list[tuple[str, Path]] = []
    for name in ("pyproject.toml", "uv.lock"):
        p = root / name
        if p.is_file():
            entries.append((name, p))
    if pkg.is_dir():
        for p in sorted(pkg.rglob("*.py")):
            rel_parts = p.relative_to(pkg).parts
            if "__pycache__" in rel_parts or "fixtures" in rel_parts:
                continue
            if p.is_file():
                entries.append((p.relative_to(root).as_posix(), p))
    h = hashlib.sha256()
    for rel, p in sorted(entries, key=lambda item: item[0]):
        data = p.read_bytes()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(str(len(data)).encode("ascii"))
        h.update(b"\0")
        h.update(data)
        h.update(b"\0")
    return h.hexdigest()


# A post that has run this long is stuck, not running: it no longer keeps a stop or a restart waiting (BR3).
POSTING_STUCK_AFTER = timedelta(minutes=45)


def _is_posting_conn(conn: sqlite3.Connection) -> bool:
    """True iff state.db marks a post that is being published now (BR3)."""
    since = iso(datetime.now(timezone.utc) - POSTING_STUCK_AFTER)
    queries = (
        ("SELECT 1 FROM kv WHERE key LIKE 'posting_since:%' AND datetime(value) > datetime(?) LIMIT 1", (since,)),
        # a pending post whose start was not recorded: its age is unknown, so it counts
        ("SELECT 1 FROM posts p LEFT JOIN clips c ON c.id = p.clip_id "
         "WHERE p.status = 'pending' AND (p.error = 'in_progress' OR c.status = 'posting') "
         "AND NOT EXISTS (SELECT 1 FROM kv k WHERE k.key = 'posting_since:' || p.clip_id "
         "AND datetime(k.value) IS NOT NULL) LIMIT 1", ()),
    )
    for sql, args in queries:
        try:
            if conn.execute(sql, args).fetchone() is not None:
                return True
        except sqlite3.OperationalError as e:
            if "no such table" in str(e).lower():
                continue
            raise
    return False


def is_posting(cfg: Config) -> bool | None:
    """Read-only check for an active post in cfg.home (BR3). Returns None if DB is locked/unreadable."""
    try:
        with _ro_db(cfg.db_path) as conn:
            if conn is None:
                return False
            return _is_posting_conn(conn)
    except sqlite3.Error:
        return None


def _write_pid_record(
    cfg: Config,
    pid: int,
    cmd: list[str],
    *,
    code_version: str | None = None,
) -> None:
    ver = code_version if code_version is not None else bot_code_version()
    rec = {
        "pid": int(pid),
        "home": str(cfg.home.expanduser().resolve()),
        "started_at": iso(),
        "cmd": cmd,
        "code_version": ver,
    }
    _atomic_write(cfg.home / BOT_PID_FILE, json.dumps(rec, indent=2) + "\n")


def record_loop_code_version(cfg: Config, *, code_version: str | None = None) -> int | None:
    """Ensure H/bot.pid records code_version for a running loop after loop.lock is acquired (BR1).

    Returns this process's pid if it took ownership of bot.pid (so finally can clear it),
    or None if the parent supervisor already owns bot.pid.
    """
    ver = code_version if code_version is not None else bot_code_version()
    my_pid = os.getpid()
    parent_pid = os.getppid()
    rec = _read_pid_record(cfg)
    if rec and isinstance(rec.get("pid"), int) and parent_pid > 0 and rec["pid"] == parent_pid:
        if rec.get("code_version") == ver:
            return None
        owner_cmd = rec.get("cmd") if isinstance(rec.get("cmd"), list) else [sys.executable, *sys.argv]
        _write_pid_record(cfg, parent_pid, [str(x) for x in owner_cmd], code_version=ver)
        return None
    _write_pid_record(cfg, my_pid, [sys.executable, *sys.argv], code_version=ver)
    return my_pid


def clear_loop_pid_if_owner(cfg: Config, owner_pid: int) -> None:
    """Remove H/bot.pid only if its recorded pid matches owner_pid."""
    rec = _read_pid_record(cfg)
    if rec and rec.get("pid") == int(owner_pid):
        _clear_pid_record(cfg)


def running_code_version(
    cfg: Config,
    *,
    pid: int | None = None,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> str | None:
    """Read-only v(run) from H/bot.pid iff bot.pid.pid is a live loop for cfg.home (BR1, B5)."""
    rec = _read_pid_record(cfg)
    if not rec:
        return None
    raw_ver = rec.get("code_version")
    if not isinstance(raw_ver, str) or not raw_ver.strip():
        return None
    rpid = rec.get("pid")
    if not isinstance(rpid, int):
        return None
    ver = raw_ver.strip()
    if pid is not None and rpid == pid:
        return ver
    if os.name == "nt" and procs is None:
        snap = _windows_bot_snapshot()
        if snap is None:
            return None
        targets, _scheduled = _windows_bot_targets(cfg, snap)
        return ver if any(p.pid == rpid for p in targets) else None
    fn = procs or remote.list_processes
    try:
        proc_list = fn()
    except Exception:  # noqa: BLE001
        return None
    if proc_list is None:
        return None
    by_pid = {int(p): str(c or "") for p, c in proc_list}
    cmd = by_pid.get(rpid)
    if cmd is not None and (_is_our_loop(cmd, cfg.home) or (_looks_like_loop(cmd) and _recorded_loop_start(cfg, rpid) is not None)):
        return ver
    return None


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


def _windows_loop_args(process: winprocess.Process) -> list[str] | None:
    args = winprocess.argv(process.command)
    if len(args) >= 3 and args[1:3] == ["-m", "autoclip"]:
        args = args[3:]
    elif args and Path(args[0]).name.lower() == "autoclip.exe":
        args = args[1:]
    else:
        return None
    global_home = 0
    if args and args[0] == "--home":
        global_home = 2
    elif args and args[0].startswith("--home="):
        global_home = 1
    if len(args) > global_home and args[global_home] in ("loop", "loop-worker"):
        return args[:global_home] + args[global_home + 1:]
    return None


def _windows_bot_snapshot() -> winprocess.Snapshot | None:
    """The running processes, with the scheduled loop's action only when one of them could come from it: asking Task
    Scheduler is slow, and a loop that names its home needs no task to prove whose it is."""
    snap = winprocess.snapshot()
    if snap is None or not any(_may_be_scheduled(p) for p in snap.processes.values()):
        return snap
    return winprocess.snapshot(with_task=True)


def _may_be_scheduled(process: winprocess.Process) -> bool:
    command = process.command.lower()
    if "powershell" in command:
        return "autoclip loop" in command or " -encodedcommand " in command
    args = _windows_loop_args(process)
    return args is not None and not any(a == "--home" or a.startswith("--home=") for a in args)


def _windows_bot_targets(cfg: Config, snap: winprocess.Snapshot) -> tuple[list[winprocess.Process], bool]:
    scheduled_paths = winprocess.loop_task_paths(snap.loop_action)
    task_roots: set[winprocess.Process] = set()
    if scheduled_paths:
        checkout, home = scheduled_paths
        if Path(checkout).is_absolute() and _paths_equal(str(Path(checkout) / home), cfg.home):
            task_roots = {p for p in snap.processes.values() if winprocess.loop_action_for(p.command, snap.loop_action)}

    targets: list[winprocess.Process] = []
    for process in snap.processes.values():
        args = _windows_loop_args(process)
        if args is None:
            continue
        home = None
        i = 0
        while i < len(args):
            arg = args[i]
            if arg == "--home" and i + 1 < len(args):
                home = args[i + 1]
                i += 1
            elif arg.startswith("--home="):
                home = arg.partition("=")[2]
            i += 1
        if home is not None and Path(home).is_absolute():
            owned = _paths_equal(home, cfg.home)
        elif home is None and any(parent in task_roots for parent in snap.lineage(process)):
            # A task from the old setup only passed AUTOCLIP_HOME through the environment.
            owned = True
        else:
            owned = _recorded_loop_start(cfg, process.pid, process.created) is not None
        if owned:
            targets.append(process)
    return sorted(targets + list(task_roots), key=lambda p: p.created), bool(task_roots)


def _loop_record(cfg: Config, pid: int) -> Path:
    return cfg.home / "locks" / f"loop-process-{pid}"


def _loop_process_start(pid: int) -> int | float | None:
    if os.name != "nt":
        return post_browser._process_start(pid)
    snap = winprocess.snapshot()
    process = snap.processes.get(pid) if snap else None
    return process.created if process else None


def _loop_identity(cfg: Config, started: int | float) -> str:
    return json.dumps([str(cfg.home.resolve()), started])


def _recorded_loop_start(cfg: Config, pid: int, started: int | float | None = None) -> int | float | None:
    try:
        identity = _loop_record(cfg, pid).read_text(encoding="utf-8")
        if started is None:
            started = _loop_process_start(pid)
        if started is not None and identity == _loop_identity(cfg, started):
            return started
    except (OSError, ValueError):
        pass
    return None


@contextmanager
def record_loop(cfg: Config) -> Iterator[None]:
    """Record this loop's OS creation time in its own home."""
    record = None
    pid = os.getpid()
    started = _loop_process_start(pid)
    if started is not None:
        try:
            path = _loop_record(cfg, pid)
            _atomic_write(path, _loop_identity(cfg, started))
            record = path
        except OSError:
            pass
    try:
        yield
    finally:
        if record is not None:
            try:
                record.unlink(missing_ok=True)
            except OSError:
                pass


def _detect_bot_running_readonly(
    cfg: Config,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> tuple[bool | None, int | None]:
    """Read-only check of whether our loop is running, using the process list and ownership records (B5).

    Never touches or acquires `loop.lock`. Returns (None, None) when the process list cannot be read.
    """
    if os.name == "nt" and procs is None:
        snap = _windows_bot_snapshot()
        if snap is None:
            return None, None
        targets, scheduled = _windows_bot_targets(cfg, snap)
        pid = next((p.pid for p in targets if _windows_loop_args(p) is not None), None)
        return bool(targets or scheduled), pid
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
    for pid, cmd in by_pid.items():
        if _is_our_loop(cmd, cfg.home) or (_looks_like_loop(cmd) and _recorded_loop_start(cfg, pid) is not None):
            return True, pid
    return False, None


def _pid_alive(pid: int) -> bool:
    return post_browser._pid_alive(pid)


def _pid_running(pid: int) -> bool:
    """Alive, and not an ended process its parent has not collected yet."""
    if not _pid_alive(pid):
        return False
    if os.name == "nt":
        return True
    try:
        cp = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, encoding="utf-8", errors="replace", timeout=5)
    except Exception:  # noqa: BLE001
        return True
    return not str(cp.stdout or "").strip().startswith("Z")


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
        except OSError:
            pass  # gone, or not ours to stop: the caller looks whether it still runs and says so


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

    def connected_state() -> tuple[str, str | None, str | None]:
        if not acct.profile_dir.is_dir():
            return "sign_in_again", "Browser profile is missing. Sign in again.", last_checked_at
        return "connected", None, last_checked_at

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
                return connected_state()
            if st == "connected":
                return connected_state()
            if st in ("sign_in_again", "blocked", "not_connected"):
                return st, (str(why) if why else None), last_checked_at

    if pub_at is not None and (last_login_req is None or pub_at > last_login_req):
        return connected_state()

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
    remote_conflict = other_computer.conflict_for_account(cfg, acct, now=now)
    posting_flag = False if (state == "wrong_account" or remote_conflict is not None) else bool(getattr(acct, "posting", True))

    out: dict[str, Any] = {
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
    if remote_conflict is not None:
        out["remote_conflict"] = remote_conflict
    return out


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
                "campaigns": guard("campaigns", lambda: remote._campaigns(work_conn, now, chosen, cfg), []),
                "sources": guard("sources", lambda: remote._sources(work_conn), {}),
                "recent_posts": guard("recent posts", lambda: remote._recent_posts(work_conn), []),
                "earnings": guard("earnings", lambda: remote._earnings(work_conn), {}),
                "blocks": guard("blocks", lambda: remote._blocks(work_conn, work_cfg, now), None),
                "muted": guard("muted lanes", lambda: remote._muted(work_conn, set()), None),
                "appeals": guard("appeals", lambda: remote._appeals_status(work_conn, work_cfg, now), {}),
                "quality": guard("quality", lambda: postquality.summary(work_conn, work_cfg, now), {}),
            }
            appdata.add(status, work_conn, work_cfg, now, chosen)
            status["errors"] = errors
            return _without_home(status, cfg.home)
    finally:
        work_conn.close()


def _without_home(value: Any, home: Path, key: str = "") -> Any:
    """The status with the bot folder's own path taken out of every error text."""
    if isinstance(value, dict):
        return {k: _without_home(v, home, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_without_home(v, home, key) for v in value]
    if isinstance(value, str) and key in ("error", "errors"):
        for path in dict.fromkeys((str(home), str(home.expanduser().resolve()))):
            for form in dict.fromkeys((path, path.replace("\\", "/"))):
                if len(form) > 1:
                    value = value.replace(form, "<bot folder>")
    return value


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
                    return "connected", seen_h or None, None
            return "sign_in_again", None, "Pick a YouTube channel by signing in again."
        if outcome == "signed_in":
            seen_h = _clean_handle(payload.get("handle") or "") or None
            seen_cid = payload.get("channel_id")
            if platform == "youtube" and acct.channel_id and seen_cid:
                if seen_cid != acct.channel_id:
                    return "wrong_account", seen_h or seen_cid, signin.other_channel(seen_h, acct.handle)
                return "connected", seen_h, None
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
            return "wrong_account", seen_h or actual_ch, signin.other_channel(seen_h, acct.handle)
        if not (acct.channel_id and actual_ch == acct.channel_id) and seen_h and expected_h and _norm_handle(seen_h) != expected_h:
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

    llm = configured_llm(cfg.settings or {})

    try:
        with _ro_db(cfg.db_path) as conn:
            desk = _build_desk_readonly(conn, cfg, now) if conn is not None else None
            accounts = [_build_account_obj(a, conn, cfg, now, desk=desk) for a in cfg.accounts]
            posting_now = _is_posting_conn(conn) if conn is not None else False
    except sqlite3.OperationalError:
        return _err("db_locked", "Bot database is busy. Try again in a moment.")

    posting_on = any(a["active"] and a["posting"] and a["state"] != "wrong_account" for a in accounts)
    paused_by_hand = bool(cfg.paused)
    app_ver = bot_code_version()
    run_ver = running_code_version(cfg, pid=pid, procs=procs) if running is True else None
    bot_info = {
        "installed": True,
        "running": running,
        "pid": pid,
        "posting_on": posting_on,
        "paused_by_hand": paused_by_hand,
        "code_version": app_ver,
        "running_code_version": run_ver,
        "posting": posting_now,
    }
    account_warmup: dict[str, dict[str, int | None]] = {}
    for a in cfg.accounts:
        w_day, w_days = appdata.warmup_progress(cfg, a, now)
        account_warmup[a.id] = {"warmup_day": w_day, "warmup_days": w_days}
    return _ok(
        bot=bot_info,
        paused_by_hand=paused_by_hand,
        llm=llm,
        accounts=accounts,
        account_warmup=account_warmup,
        desk=desk,
        appeals_settings=_appeals_settings_dict(cfg),
    )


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
        add_connected_account(cfg, entry)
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
    seen_uid: str | None = None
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
                shown = handle_seen
                if state == "connected" and not shown and acct.platform == "instagram":
                    shown = signin._extract_instagram_handle(ctx, page, str(getattr(page, "url", "") or CHECK_URLS["instagram"]))
                if state == "connected" and shown and _norm_handle(shown) == _norm_handle(acct.handle):
                    seen_uid = _page_user_id(acct.platform, ctx, page)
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
        if seen_uid and _account_stored_uid(acct, conn) in (None, seen_uid) and not any(
            _account_stored_uid(a, conn) == seen_uid for a in cfg.accounts if a.platform == acct.platform and a.id != acct.id
        ):
            field = "channel_id" if acct.platform == "youtube" else "platform_user_id"
            if not getattr(acct, field):
                yaml_update_account(cfg.accounts_file, acct.id, {field: seen_uid})
            if acct.platform == "instagram":
                db.kv_set(conn, db.instagram_identity_key(acct.id, _clean_handle(acct.handle)), seen_uid)
    finally:
        conn.close()
    log_event(cfg, "appbridge", "info", "account checked", account_id=acct.id, state=state, handle_seen=handle_seen)
    return _ok(state=state, handle_seen=handle_seen)


def _page_user_id(platform: str, ctx: Any, page: Any) -> str | None:
    """The platform's stable user id on a signed-in page, or None when the page does not show one (AC2)."""
    try:
        url = str(getattr(page, "url", "") or CHECK_URLS[platform])
        if platform == "youtube":
            cid = signin._extract_youtube_identity(page, url)[1]
            return cid if cid and signin._CHANNEL_ID_RE.fullmatch(cid) else None
        if platform == "instagram":
            return signin._extract_instagram_user_id(ctx, page, url)
        return signin._extract_tiktok_user_id(page)
    except Exception:  # noqa: BLE001
        return None


def _account_stored_uid(acct: Account, conn: sqlite3.Connection | None) -> str | None:
    """Return the stored stable platform user id for `acct`, if known (AC2)."""
    if acct.platform == "youtube":
        return (acct.channel_id or acct.platform_user_id or "").strip() or None
    if acct.platform_user_id:
        return acct.platform_user_id.strip() or None
    if acct.platform == "instagram" and conn is not None and acct.handle:
        try:
            stored = db.kv_get(conn, db.instagram_identity_key(acct.id, _clean_handle(acct.handle)))
            if stored and str(stored).strip():
                return str(stored).strip()
        except Exception:  # noqa: BLE001
            pass
    return None


def _probe_account_identity(
    platform: str,
    ctx: Any,
    page: Any,
    acct: Account,
    tiktok_mod: Any | None = None,
) -> tuple[str, str | None, str | None, str | None]:
    """Read (probe_state, handle_seen, user_id_seen, why) strictly from the signed-in browser profile (AC1, AC2)."""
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
                    seen_h = _clean_handle(match.get("handle") or "") or None
                    return "signed_in", seen_h, match.get("channel_id"), None
            return "sign_in_again", None, None, "Pick a YouTube channel by signing in again."
        if outcome == "signed_in":
            seen_h = _clean_handle(payload.get("handle") or "") or None
            seen_uid = (
                payload.get("channel_id")
                if platform == "youtube"
                else (payload.get("platform_user_id") or payload.get("instagram_user_id"))
            )
            seen_uid = str(seen_uid).strip() if seen_uid else None
            return "signed_in", seen_h, seen_uid, None
        return "sign_in_again", None, None, "Sign in to this account first."

    if platform == "youtube":
        from .post import youtube as yt

        target = f"https://studio.youtube.com/channel/{acct.channel_id}" if acct.channel_id else CHECK_URLS["youtube"]
        connections._goto(page, target)
        yt.settle_signin_prompt(page, target)
        cur_url = yt._page_url(page)
        low_url = cur_url.lower()
        if "accounts.google.com" in low_url or "/signin_prompt" in low_url:
            return "sign_in_again", None, None, "Sign in to this account first."
        blk = post_browser.detect_block(page, "youtube")
        if blk is not None:
            if blk.kind == "login_required":
                return "sign_in_again", None, None, "Sign in to this account first."
            return "blocked", None, None, blk.detail or f"Blocked ({blk.kind})."
        ok_ch, actual_ch, denied = yt._settled_channel_state(page, acct.channel_id)
        seen_h = _read_youtube_handle(page)
        if not seen_h:
            yh, ycid = signin._extract_youtube_identity(page, cur_url)
            seen_h = yh or seen_h
            actual_ch = actual_ch or ycid
        if denied:
            return "signed_in", (_clean_handle(seen_h) if seen_h else None), (actual_ch or "__denied__"), "Signed in to a different Google account."
        if ok_ch and (actual_ch or "studio.youtube.com" in cur_url.lower()):
            return "signed_in", (_clean_handle(seen_h) if seen_h else None), actual_ch, None
        return "sign_in_again", None, None, "Sign in to this account first."

    if platform == "instagram":
        from .post import instagram as ig
        from .post.browser import BlockedError

        connections._goto(page, CHECK_URLS["instagram"])
        try:
            ig._logged_in(page, None)
        except BlockedError as e:
            if e.kind == "login_required":
                return "sign_in_again", None, None, "Sign in to this account first."
            return "blocked", None, None, e.detail or f"Blocked ({e.kind})."
        ids = {str(c["value"]) for c in (ctx.cookies(CHECK_URLS["instagram"]) or []) if isinstance(c, dict) and c.get("name") == "ds_user_id" and c.get("value")}
        if len(ids) != 1:
            return "sign_in_again", None, None, "Sign in to this account first."
        seen_uid = next(iter(ids))
        username = signin._extract_instagram_handle(ctx, page, str(getattr(page, "url", "") or CHECK_URLS["instagram"]))
        return "signed_in", (_clean_handle(username) if username else None), seen_uid, None

    if platform == "tiktok":
        target_url = getattr(tiktok_mod, "UPLOAD_URL", None) or CHECK_URLS["tiktok"]
        connections._goto(page, target_url)
        cur_url = str(getattr(page, "url", "") or "")
        if connections._LOGIN_PATH.search(urlparse(cur_url).path or ""):
            return "sign_in_again", None, None, "Sign in to this account first."
        seen_h = signin._extract_tiktok_handle(page, cur_url)
        seen_uid = signin._extract_tiktok_user_id(page)
        if seen_h:
            return "signed_in", _clean_handle(seen_h), seen_uid, None
        return "sign_in_again", None, None, "Sign in to this account first."

    return "sign_in_again", None, None, "Unsupported platform."


def verb_account_refresh_handle(
    cfg: Config,
    *,
    account_id: str,
    opener: Callable[..., Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Re-read the signed-in handle from an account's browser profile and rename in place if same account (AC1-AC3)."""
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
        return _ok(
            outcome="sign_in_again",
            changed=False,
            account_id=acct.id,
            handle=acct.handle,
            handle_seen=None,
            offer_switch=False,
            detail="Sign in to this account first.",
        )
    if post_browser.chrome_holds_profile(pdir):
        return _err("profile_busy", "Close the open browser window for this account before updating its username.")

    use_opener = opener or connections._default_opener()
    check_cfg = copy.copy(cfg)
    check_cfg.profile_lock_timeout_s = connections.CHECK_LOCK_TIMEOUT_S
    try:
        with connections._open(use_opener, pdir, True, check_cfg) as (ctx, page):
            probe_state, seen_h, seen_uid, why = _probe_account_identity(
                acct.platform, ctx, page, acct, tiktok_mod=tiktok_mod,
            )
    except Exception as e:  # noqa: BLE001
        return _err("check_failed", f"Could not read the signed-in profile: {e}")

    if probe_state != "signed_in" or not seen_h:
        return _ok(
            outcome="sign_in_again" if probe_state != "blocked" else "blocked",
            changed=False,
            account_id=acct.id,
            handle=acct.handle,
            handle_seen=seen_h,
            offer_switch=False,
            detail=why or "Sign in to this account first.",
        )

    old_h = _clean_handle(acct.handle)
    clean_seen = _clean_handle(seen_h)
    cfg.ensure_dirs()
    conn = _rw_db(cfg)
    try:
        stored_uid = _account_stored_uid(acct, conn)
        same_handle = bool(old_h) and _norm_handle(clean_seen) == _norm_handle(old_h)
        others = [a for a in cfg.accounts if a.platform == acct.platform and a.id != acct.id]
        other_owns_handle = any(_norm_handle(a.handle) == _norm_handle(clean_seen) for a in others)
        other_owns_uid = bool(seen_uid) and any(_account_stored_uid(a, conn) == seen_uid for a in others)

        def _record_wrong(detail_msg: str) -> dict[str, Any]:
            db.kv_set(
                conn,
                f"{db.ACCOUNT_CHECK_PREFIX}{acct.id}",
                json.dumps({
                    "state": "wrong_account",
                    "handle_seen": clean_seen,
                    "why": detail_msg,
                    "checked_at": iso(now),
                    "expected_handle": _norm_handle(old_h),
                }),
            )
            reloaded = load(cfg.home)
            re_acct = reloaded.account(acct.id)
            acct_obj = _build_account_obj(re_acct, conn, reloaded, now) if re_acct else None
            log_event(cfg, "appbridge", "warn", "username update refused: different account", account_id=acct.id, handle_seen=clean_seen)
            return _ok(
                outcome="different_account",
                changed=False,
                account_id=acct.id,
                old_handle=old_h,
                handle=old_h,
                handle_seen=clean_seen,
                offer_switch=True,
                detail=detail_msg,
                account=acct_obj,
            )

        # AC3(2): when stable user id is stored, seen_uid must exist and match.
        if stored_uid is not None:
            if seen_uid is None:
                detail = f"Signed in as @{clean_seen}, could not confirm it is the same account. Use another account to switch."
                reloaded = load(cfg.home)
                re_acct = reloaded.account(acct.id)
                acct_obj = _build_account_obj(re_acct, conn, reloaded, now) if re_acct else None
                return _ok(
                    outcome="different_account",
                    changed=False,
                    account_id=acct.id,
                    old_handle=old_h,
                    handle=old_h,
                    handle_seen=clean_seen,
                    offer_switch=True,
                    detail=detail,
                    account=acct_obj,
                )
            if seen_uid != stored_uid:
                detail = f"Signed in as @{clean_seen}, which is a different account from @{old_h}. Use another account to switch."
                return _record_wrong(detail)
        else:
            # AC3(4): no stored stable user id yet; refuse if seen handle or user id belongs to another row.
            if other_owns_uid or (not same_handle and other_owns_handle):
                detail = f"Signed in as @{clean_seen}, which belongs to another account. Use another account to switch."
                return _record_wrong(detail)

        if not same_handle and other_owns_handle:
            detail = f"@{clean_seen} is already connected as another account."
            return _record_wrong(detail)

        updates: dict[str, Any] = {}
        if not same_handle:
            updates["handle"] = clean_seen
        if seen_uid:
            if acct.platform == "youtube" and not acct.channel_id and signin._CHANNEL_ID_RE.fullmatch(seen_uid):
                updates["channel_id"] = seen_uid
            elif acct.platform != "youtube" and not acct.platform_user_id:
                updates["platform_user_id"] = seen_uid
        if updates:
            yaml_update_account(cfg.accounts_file, acct.id, updates)

        effective_uid = seen_uid or stored_uid
        if acct.platform == "instagram" and effective_uid:
            db.kv_set(conn, db.instagram_identity_key(acct.id, clean_seen), effective_uid, commit=False)
        db.kv_set(
            conn,
            f"{db.ACCOUNT_CHECK_PREFIX}{acct.id}",
            json.dumps({
                "state": "connected",
                "handle_seen": clean_seen,
                "why": None,
                "checked_at": iso(now),
                "expected_handle": _norm_handle(clean_seen),
            }),
        )
        reloaded = load(cfg.home)
        re_acct = reloaded.account(acct.id)
        acct_obj = _build_account_obj(re_acct, conn, reloaded, now) if re_acct else None
    finally:
        conn.close()

    if same_handle:
        log_event(cfg, "appbridge", "info", "username unchanged", account_id=acct.id, handle=clean_seen)
        return _ok(
            outcome="unchanged",
            changed=False,
            account_id=acct.id,
            old_handle=old_h,
            handle=clean_seen,
            handle_seen=clean_seen,
            offer_switch=False,
            detail=f"Username is still @{clean_seen}.",
            account=acct_obj,
        )

    log_event(cfg, "appbridge", "info", "username updated in place", account_id=acct.id, old_handle=old_h, new_handle=clean_seen)
    return _ok(
        outcome="updated",
        changed=True,
        account_id=acct.id,
        old_handle=old_h,
        handle=clean_seen,
        handle_seen=clean_seen,
        offer_switch=False,
        detail=f"Username updated from @{old_h} to @{clean_seen}.",
        account=acct_obj,
    )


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
            conflict = other_computer.conflict_for_account(cfg, acct)
            if conflict is not None:
                return _err("active_on_other_computer", conflict["reason"])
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
            if acct.platform == "instagram":
                conn.execute("DELETE FROM kv WHERE key=?", (db.instagram_identity_key(acct.id, acct.handle),))
                conn.commit()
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


_PROFILE_DELETE_DIR = ".pending-delete"


def _profiles_overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def _purge_profile_path(cfg: Config, target: Path, remaining: list[Account]) -> tuple[Path | None, str | None]:
    root = cfg.profiles_dir.resolve()
    raw = target.expanduser()
    resolved = raw.resolve()
    if (raw.is_symlink() or resolved == root or not resolved.is_relative_to(root)
            or _profiles_overlap(resolved, root / _PROFILE_DELETE_DIR)):
        return None, "This profile cannot be safely deleted."
    if any(_profiles_overlap(resolved, other.profile_dir.resolve()) for other in remaining):
        return None, "Another account uses this profile."
    return resolved, None


def _profile_delete_root(cfg: Config) -> Path:
    path = cfg.profiles_dir.resolve() / _PROFILE_DELETE_DIR
    if path.resolve() != path:
        raise OSError("Unsafe profile deletion folder.")
    return path


def _retry_profile_deletions_locked(cfg: Config) -> None:
    root = _profile_delete_root(cfg)
    for entry in root.glob("*.json"):
        if not re.fullmatch(r"[0-9a-f]{32}", entry.stem):
            continue
        try:
            source, why = _purge_profile_path(cfg, Path(json.loads(entry.read_text(encoding="utf-8"))), [])
            saved = entry.with_suffix(".profile")
            if source is None or why or saved.is_symlink():
                continue
            if saved.exists():
                if any(_profiles_overlap(source, a.profile_dir.resolve()) for a in cfg.accounts):
                    # An interrupted removal left the account in place. Restore its profile.
                    if source.exists():
                        continue
                    saved.rename(source)
                else:
                    shutil.rmtree(saved)
            entry.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError):
            continue


def retry_profile_deletions(cfg: Config) -> None:
    if (cfg.profiles_dir / _PROFILE_DELETE_DIR).is_dir():
        with _accounts_lock(cfg.accounts_file):
            _retry_profile_deletions_locked(load(cfg.home))


def _remove_account_state(cfg: Config, acct: Account) -> None:
    """Clear account check state only if the locked YAML update succeeds."""
    if not cfg.db_path.is_file():
        if not _yaml_remove_account_locked(cfg.accounts_file, acct.id):
            raise ValueError("Missing account row.")
        return
    original = cfg.accounts_file.read_text(encoding="utf-8")
    with closing(_rw_db(cfg)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        db.clear_account_check(conn, acct.id, commit=False)
        if acct.platform == "instagram":
            conn.execute("DELETE FROM kv WHERE key=?", (db.instagram_identity_key(acct.id, acct.handle),))
        if not _yaml_remove_account_locked(cfg.accounts_file, acct.id):
            raise ValueError("Missing account row.")
        try:
            conn.commit()
        except sqlite3.Error:
            _atomic_write(cfg.accounts_file, original)
            raise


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

    staged = None
    guard = post_browser.profile_lock(cfg.home, acct.profile_dir, timeout_s=0) if purge else nullcontext()
    try:
        with guard, _accounts_lock(cfg.accounts_file):
            fresh = load(cfg.home)
            if fresh.account(acct.id) != acct:
                return _err("write_failed", "The account changed. Try again.")
            if purge:
                remaining = [a for a in fresh.accounts if a.id != acct.id]
                profile, why = _purge_profile_path(fresh, acct.profile_dir, remaining)
                if why:
                    return _err("purge_refused", why)
                if profile is not None and profile.exists():
                    if not profile.is_dir():
                        return _err("purge_refused", "This profile cannot be safely deleted.")
                    entry = _profile_delete_root(fresh) / f"{uuid.uuid4().hex}.json"
                    staged = entry.with_suffix(".profile")
                    try:
                        _atomic_write(entry, json.dumps(str(profile)))
                        profile.rename(staged)
                    except OSError:
                        try:
                            entry.unlink(missing_ok=True)
                        except OSError:
                            pass
                        return _err("profile_busy", "The saved login is in use. Try again.")
            try:
                _remove_account_state(cfg, acct)
            except Exception:
                if staged is not None:
                    staged.rename(profile)
                    entry.unlink(missing_ok=True)
                raise
            if purge:
                try:
                    _retry_profile_deletions_locked(load(cfg.home))
                except OSError:
                    pass
    except post_browser.ProfileBusy:
        return _err("profile_busy", "The saved login is in use. Try again.")
    except (OSError, sqlite3.Error, ValueError, yaml.YAMLError):
        return _err("write_failed", "Could not remove the account.")
    purged = staged is not None

    log_event(cfg, "appbridge", "info", "account removed", account_id=acct.id, purged=purged)
    return _ok(id=acct.id, purged=purged)


def verb_bot_start(
    cfg: Config,
    *,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
    spawner: Callable[..., Any] | None = None,
    init_marketplaces: bool = True,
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
    is_restart = (not init_marketplaces) or (os.environ.get("AUTOCLIP_RESTART") == "1")
    if not is_restart:
        try:
            with closing(_rw_db(cfg)) as conn:
                for name in _fresh_marketplaces(conn):
                    fairrules.set_marketplace(conn, name, False)
        except sqlite3.OperationalError:
            return _err("db_locked", "Bot database is busy. Try again in a moment.")
    home_res = str(cfg.home.expanduser().resolve())
    cmd = [sys.executable, "-m", "autoclip", "loop", "--home", home_res]
    env = {**os.environ, "AUTOCLIP_HOME": home_res, "AUTOCLIP_NO_SYNC": "1"}
    env.pop("AUTOCLIP_RESTART", None)
    env.pop("AUTOCLIP_RESPECT_POSTING", None)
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


def _recorded_pid_is_foreign(cfg: Config, snap: winprocess.Snapshot, targets: list[winprocess.Process]) -> bool:
    """True when bot.pid names a live process that is not this folder's loop. A process younger than the record only
    reuses the number of an ended bot, so it does not count."""
    rec = _read_pid_record(cfg)
    process = snap.processes.get(rec["pid"]) if rec and isinstance(rec.get("pid"), int) else None
    if process is None or process in targets:
        return False
    try:
        recorded = (cfg.home / BOT_PID_FILE).stat().st_mtime
    except OSError:
        return False
    return winprocess.unix_time(process.created) <= recorded


def _stop_windows_bot(cfg: Config, timeout_s: float, *, respect_posting: bool = False) -> dict[str, Any]:
    snap = _windows_bot_snapshot()
    if snap is None:
        return _err("process_list_failed", "Could not inspect running processes.")
    targets, scheduled = _windows_bot_targets(cfg, snap)
    if _recorded_pid_is_foreign(cfg, snap, targets):
        return _err("not_our_process", "The recorded bot pid does not belong to a loop for this folder.")
    if not targets and not scheduled:
        return _bot_already_stopped(cfg)
    if respect_posting and is_posting(cfg) is not False:
        return _err("post_in_progress", "A post is currently being published.")

    marker = cfg.home / remote.BOT_STOPPED_FILE
    was_marked = marker.exists()
    _atomic_write(marker, "")
    if scheduled:
        ok, _ = remote._schtasks(["/End", "/TN", remote.LOOP_TASK])
        if not ok:
            if not was_marked:
                marker.unlink(missing_ok=True)
            return _err("stop_failed", "Could not end the scheduled bot.")

    # Task Scheduler may have stopped its action but left children behind. Check their
    # creation times again before passing a PID to taskkill.
    deadline = time.monotonic() + timeout_s
    attempted = False
    while True:
        current = winprocess.snapshot()
        if current is None:
            return _err("stop_failed", "Could not verify that the bot stopped.")
        alive = [p for p in targets if current.processes.get(p.pid) == p]
        if not alive:
            lock = _probe_loop_lock(cfg.home / "loop.lock")
            if lock is not False:
                return _err("stop_failed", "Could not verify that the bot stopped.")
            _clear_pid_record(cfg)
            log_event(cfg, "appbridge", "info", "bot stopped", pids=[p.pid for p in targets])
            return _ok(running=False)
        if is_posting(cfg) is not False:
            if not was_marked:
                marker.unlink(missing_ok=True)
            return _err("post_in_progress", "A post is currently being published; refusing to force-stop.")
        if attempted and time.monotonic() >= deadline:
            return _err("stop_failed", "Could not stop the bot.")
        attempted = True
        # Ending the oldest matching root stops its whole tree.
        for process in alive:
            if not any(parent in alive for parent in list(current.lineage(process))[1:]):
                with winprocess.same_process(process) as verified:
                    if verified:
                        remote.kill_tree(process.pid)
        time.sleep(_STOP_POLL_S)


def _bot_already_stopped(cfg: Config) -> dict[str, Any]:
    lock_state = _probe_loop_lock(cfg.home / "loop.lock")
    if lock_state is True:
        return _err("not_our_process", "Could not identify the running bot for this folder.")
    if lock_state is None:
        return _err("lock_unknown", "Could not check whether the bot is stopped.")
    _clear_pid_record(cfg)
    return _ok(running=False)


def verb_bot_stop(
    cfg: Config,
    *,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
    timeout_s: float = _STOP_WAIT_S,
    respect_posting: bool | None = None,
) -> dict[str, Any]:
    """Stop loop processes whose command or live ownership record matches this home."""
    respect = (os.environ.get("AUTOCLIP_RESPECT_POSTING") == "1") if respect_posting is None else bool(respect_posting)
    if os.name == "nt" and procs is None:
        return _stop_windows_bot(cfg, timeout_s, respect_posting=respect)
    fn = procs or remote.list_processes
    try:
        proc_list = fn()
    except Exception:  # noqa: BLE001
        return _err("process_list_failed", "Could not inspect running processes to stop the bot safely.")
    if proc_list is None:
        return _err("process_list_failed", "Could not inspect running processes to stop the bot safely.")

    by_pid = {int(pid): str(cmd or "") for pid, cmd in proc_list}
    targets: dict[int, int | float | None] = {}
    for pid, cmd in by_pid.items():
        if not _looks_like_loop(cmd):
            continue
        started = _recorded_loop_start(cfg, pid)
        if started is not None:
            targets[pid] = started
        elif _is_our_loop(cmd, cfg.home):
            started = _loop_process_start(pid) if procs is None else None
            if started is not None or procs is not None:
                targets[pid] = started

    rec = _read_pid_record(cfg)
    if rec and isinstance(rec.get("pid"), int) and rec["pid"] in by_pid and rec["pid"] not in targets:
        return _err("not_our_process", "The recorded bot pid does not belong to a loop for this folder.")

    if not targets:
        return _bot_already_stopped(cfg)

    if respect and is_posting(cfg) is not False:
        return _err("post_in_progress", "A post is currently being published.")

    other_groups: set[int] = set()
    if os.name != "nt":
        for pid, cmd in by_pid.items():
            if pid not in targets and _looks_like_loop(cmd):
                try:
                    other_groups.add(os.getpgid(pid))
                except OSError:
                    pass

    def same_loop(pid: int) -> bool:
        started = targets[pid]
        return started is None or _loop_process_start(pid) == started

    def running(pid: int) -> bool:
        return same_loop(pid) and _pid_running(pid)

    def stop(pid: int, *, force: bool) -> None:
        if not same_loop(pid):
            return
        if pid not in other_groups:
            _terminate_pid(pid, force=force)
            return
        try:
            os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
        except OSError:
            pass

    # Stop the supervisor first so a worker exiting for an update cannot be replaced.
    ordered = sorted(targets, key=lambda pid: targets[pid] or 0)
    for pid in ordered:
        stop(pid, force=False)
    deadline = time.monotonic() + max(0.2, timeout_s)
    while time.monotonic() < deadline and any(running(pid) for pid in ordered):
        time.sleep(_STOP_POLL_S)
    alive = [pid for pid in ordered if running(pid)]
    if alive:
        if is_posting(cfg) is not False:
            return _err("post_in_progress", "A post is currently being published; refusing to force-stop.")
        for pid in alive:
            stop(pid, force=True)
        end2 = time.monotonic() + 2.0
        while time.monotonic() < end2 and any(running(pid) for pid in alive):
            time.sleep(0.1)
    if any(running(pid) for pid in ordered):
        return _err("stop_failed", "Could not stop the bot loop process.")
    _clear_pid_record(cfg)
    log_event(cfg, "appbridge", "info", "bot stopped", pids=ordered)
    return _ok(running=False)


def restart_bot_if_stale(
    cfg: Config,
    *,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
    spawner: Callable[..., Any] | None = None,
    timeout_s: float = _STOP_WAIT_S,
    wait_posting: bool = True,
    poll_s: float = 1.0,
    max_wait_s: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Restart this home's running bot once iff its recorded code_version differs from v(app) (BR1-BR6).

    Never starts a stopped bot, never interrupts an active post, never changes PAUSE or settings.
    """
    app_ver = bot_code_version()
    deadline = (clock() + max_wait_s) if max_wait_s is not None else None
    waited = False

    while True:
        running, pid = _detect_bot_running_readonly(cfg, procs=procs)
        if running is False:
            return _ok(
                action="not_running",
                running=False,
                pid=None,
                code_version=app_ver,
                running_code_version=None,
                waited_for_post=waited,
            )
        if running is None:
            return {
                **_err("process_list_failed", "Could not inspect running processes."),
                "action": "failed",
                "code_version": app_ver,
                "waited_for_post": waited,
            }
        run_ver = running_code_version(cfg, pid=pid, procs=procs)
        if run_ver == app_ver:
            return _ok(
                action="up_to_date",
                running=True,
                pid=pid,
                code_version=app_ver,
                running_code_version=run_ver,
                waited_for_post=waited,
            )
        posting = is_posting(cfg)
        if posting is not False:
            if not wait_posting or (deadline is not None and clock() >= deadline):
                return _ok(
                    action="wait_posting",
                    running=True,
                    pid=pid,
                    code_version=app_ver,
                    running_code_version=run_ver,
                    posting=posting,
                    waited_for_post=waited,
                )
            waited = True
            sleep(poll_s)
            continue

        stop_res = verb_bot_stop(cfg, procs=procs, timeout_s=timeout_s, respect_posting=True)
        if not stop_res.get("ok"):
            if stop_res.get("code") == "post_in_progress":
                if not wait_posting or (deadline is not None and clock() >= deadline):
                    return _ok(
                        action="wait_posting",
                        running=True,
                        pid=pid,
                        code_version=app_ver,
                        running_code_version=run_ver,
                        posting=True,
                        waited_for_post=waited,
                    )
                waited = True
                sleep(poll_s)
                continue
            return {**stop_res, "action": "failed", "code_version": app_ver, "waited_for_post": waited}

        start_res = verb_bot_start(cfg, procs=procs, spawner=spawner, init_marketplaces=False)
        if not start_res.get("ok"):
            return {**start_res, "action": "failed", "code_version": app_ver, "waited_for_post": waited}

        return _ok(
            action="restarted",
            running=True,
            pid=start_res.get("pid"),
            code_version=app_ver,
            running_code_version=app_ver,
            previous_code_version=run_ver,
            waited_for_post=waited,
        )


def verb_set_llm(cfg: Config, *, engine: str) -> dict[str, Any]:
    """Store the same engine setting the worker reads."""
    eng = str(engine or "").strip().lower()
    if eng not in LLM_ENGINES:
        return _err("invalid_engine", f"Engine must be one of {', '.join(LLM_ENGINES)}.")
    try:
        yaml_set_settings(cfg.accounts_file, {"llm": eng}, remove="llm_engine")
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


PROBE_BUDGET_S = 18.0
PROBE_BUSY = "This computer is busy right now. Try again in a minute."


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
    ends = time.monotonic() + PROBE_BUDGET_S  # one budget for all steps, below the app's limit for a call

    def left() -> float:
        return max(0.5, ends - time.monotonic())

    try:
        pr = subprocess.run(
            [ffprobe_bin, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True, encoding="utf-8", errors="replace", timeout=left(), check=False,
        )
    except subprocess.TimeoutExpired:
        return None, PROBE_BUSY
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
            capture_output=True, encoding="utf-8", errors="replace", timeout=left(), check=False,
        )
    except subprocess.TimeoutExpired:
        return None, PROBE_BUSY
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
                capture_output=True, timeout=left(), check=False,
            )
        except subprocess.TimeoutExpired:  # a missing frame would shift the fingerprint
            return None, PROBE_BUSY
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


def _studio_proof(path: Path, sha256: str) -> tuple[dict[str, Any], list[str]]:
    from .loop import _card_hidden

    try:
        proof = json.loads(path.with_suffix(".evidence.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, []
    if not isinstance(proof, dict) or proof.get("clip_sha256") != sha256 or proof.get("excluded"):
        return {}, []
    layers = proof.get("layers")
    if not isinstance(layers, list):
        return {}, []
    names = [
        str(layer.get("name") or layer.get("type") or "").strip()
        for layer in layers
        if isinstance(layer, dict) and layer.get("adds_info") is True
        and layer.get("type") not in ("sfx", "music") and not _card_hidden(layer, layers)
    ]
    return proof, [name for name in names if name]


def _studio_job(cfg: Config, path: Path) -> tuple[str, int] | None:
    """A Studio queue copy can be refreshed from its source job without claiming that job as bot-owned."""
    try:
        source = path.resolve()
        root = (resolve_publikclip_home(cfg) / "jobs").resolve()
        parts = source.relative_to(root).parts
        job_dir = appdata.safe_job_dir(cfg, parts[0]) if len(parts) > 1 else None
        if job_dir is None or job_dir.parent != root:
            return None
        raw = json.loads((job_dir / "render.json").read_text(encoding="utf-8"))
        data = raw.get("data", raw)
        for out in data.get("outputs", []):
            out_path = out.get("path")
            if isinstance(out_path, str) and (job_dir / out_path).resolve() == source:
                return job_dir.name, int(out["clip"])
    except (OSError, TypeError, KeyError, ValueError, AttributeError, RuntimeError):
        pass
    return None


_STUDIO_PROOF_REASON = "Add a headline that explains the clip (Headline tab), then press Render."


def _replace_studio_render(staged: Path, dest: Path, proof: dict[str, Any]) -> None:
    """Swap the proof under the same database claim lock as the video."""
    evidence = dest.with_suffix(".evidence.json")
    backup = _atomic_copy_stage(evidence, evidence) if evidence.is_file() else None
    try:
        _atomic_write(evidence, json.dumps(proof, ensure_ascii=False, indent=2) + "\n")
        try:
            os.replace(staged, dest)
        except OSError:
            if backup is None:
                evidence.unlink(missing_ok=True)
            else:
                os.replace(backup, evidence)
            raise
    finally:
        if backup is not None:
            backup.unlink(missing_ok=True)


def _apply_clip_use_edit(cfg: Config, clip_id: str) -> dict[str, Any]:
    """Replace the bot's clip file with the edited render from its own job folder (AB16-AB19).

    Never accepts a caller-supplied path. Verifies `render.json` `edited: true`, stream decode,
    subtitle/visual QC, campaign compliance (duration, vertical aspect), and phash/file deduplication
    before touching the bot's file. Replaces atomically, handles Windows open-file lock errors without
    damaging the old file, refreshes file-dependent fields and evidence, preserves any hand hold, and
    never changes caption, campaign, or account.
    """
    from . import clip as clip_mod, compliance, loop as loop_mod, unpaid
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

        queued = _safe_json(db.kv_get(conn, f"{CLIP_QUEUE_PREFIX}{full_id}"), {})
        studio = isinstance(queued, dict) and bool(queued.get("source_file"))
        job_id, clip_index = appdata._clip_job(row_dict)
        if studio and (not job_id or clip_index is None):
            job = (queued.get("editor_job"), queued.get("editor_clip"))
            if not isinstance(job[0], str) or not isinstance(job[1], int):
                job = _studio_job(cfg, Path(queued["source_file"]))
            if job is not None:
                job_id, clip_index = job
        if not job_id or clip_index is None:
            return _err("no_job", "This clip has no saved editor job.")
        editable_states = ("ready", unpaid.STATUS) if studio else ("ready",)
        if status not in editable_states and not is_held:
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
        studio_proof, studio_layers = _studio_proof(cand_res, new_sha256) if studio else ({}, [])
        if studio and not studio_layers:
            return _err("render_proof_missing", _STUDIO_PROOF_REASON)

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
        if studio:
            new_ev.update(studio_proof)
        elif isinstance(entry.get("evidence"), dict):
            new_ev.update(entry["evidence"])
        new_ev.update({
            "clip_id": full_id,
            "campaign_id": rec.campaign_id,
            "source_sha256": new_sha256 if studio else rec.source_sha256,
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
        from . import clip as clip_mod
        logical_src = clip_mod.logical_source_id(conn, rec.source_sha256)
        for plat in dict.fromkeys(check_plats):
            if loop_mod._is_dup(new_phash, logical_src, segments,
                               loop_mod._posted_phashes(conn, plat, but=full_id)):
                return _err("duplicate_phash", f"Edited clip looks too similar to a clip already posted on {plat}.")

        try:
            tmp_path = _atomic_copy_stage(cand_res, dest)
        except OSError as e:
            return _err("replace_failed", f"Could not stage the edited clip file: {e}")

        try:
            if _sha256_file(tmp_path) != new_sha256:
                tmp_path.unlink(missing_ok=True)
                return _err("render_changed", "The video changed while getting it ready. Try again.")
            conn.execute("BEGIN IMMEDIATE")
            fresh = conn.execute("SELECT status, json FROM clips WHERE id=?", (full_id,)).fetchone()
            if fresh is None:
                conn.rollback()
                tmp_path.unlink(missing_ok=True)
                return _err("no_such_clip", f"Unknown clip: {clip_id}.")
            fresh_status = str(fresh["status"] or "")
            fresh_held = fresh_status == "excluded" and db.kv_get(conn, hold_key) is not None
            if fresh_status not in editable_states and not fresh_held:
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
                if studio:
                    _replace_studio_render(tmp_path, dest, new_ev)
                else:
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
            if studio:
                fresh_rec.source_sha256 = new_sha256
                fresh_rec.originality = studio_layers
                queued["sha256"] = new_sha256
                db.kv_set(conn, f"{CLIP_QUEUE_PREFIX}{full_id}", json.dumps(queued), commit=False)
                unpaid_entry = unpaid.entry(conn, full_id)
                if unpaid_entry is not None:
                    unpaid_entry["sha256"] = new_sha256
                    db.kv_set(conn, f"{unpaid.KEY_PREFIX}{full_id}", json.dumps(unpaid_entry), commit=False)
                conn.execute("UPDATE clips SET source_sha256=?, json=? WHERE id=?",
                             (new_sha256, fresh_rec.to_json(), full_id))
            else:
                conn.execute("UPDATE clips SET json=? WHERE id=?", (fresh_rec.to_json(), full_id))
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            tmp_path.unlink(missing_ok=True)
            raise

        if not studio:
            try:
                _atomic_write(ev_path, json.dumps(new_ev, indent=2, sort_keys=True))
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
            state="held" if fresh_held else fresh_status,
            duration_s=new_duration,
            phash=new_phash,
            sha256=new_sha256,
            edited=True,
        )
    finally:
        conn.close()


def _reservation_problem(conn: sqlite3.Connection, cfg: Config, clip_id: str) -> str | None:
    """Why the account this clip is queued for cannot take it, or None."""
    reserved = db.clip_reservation(conn, clip_id)
    if reserved is None:
        return None
    acct = cfg.account(reserved) if reserved else None
    if acct is None:
        return "Choose an account for this clip first."
    if not acct.active or not acct.posting:
        return f"Posting is off for @{acct.handle.lstrip('@') or acct.id}. Turn it on or choose another account."
    return None


def verb_clip_set(
    cfg: Config,
    *,
    clip_id: str,
    action: str,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Apply approve|hold|drop|undo_drop|retry|post_next|use_edit to a clip using the bot's own tables (A6, AB16-AB19)."""
    act = str(action or "").strip().lower()
    if act not in CLIP_ACTIONS:
        return _err("invalid_action", f"Action must be one of {', '.join(CLIP_ACTIONS)}.")
    if not cfg.db_path.is_file():
        return _err("no_such_clip", f"Unknown clip: {clip_id}.")
    if act == "use_edit":
        return _apply_clip_use_edit(cfg, clip_id)

    if act == "post_next" and account_id in ("any", "*"):
        account_id = None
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
            from . import unpaid

            uploading = status == "posting" and db.clip_upload_can_be_held(conn, full_id)
            if status not in ("ready", unpaid.STATUS) and not uploading:
                conn.rollback()
                return _err("not_ready", f"Cannot hold clip because its status is {status}.")
            posted = conn.execute(
                "SELECT 1 FROM posts WHERE clip_id=? AND status NOT IN ('failed_safe', 'failed') LIMIT 1",
                (full_id,),
            ).fetchone()
            if posted is not None and not uploading:
                conn.rollback()
                return _err("already_posted", "This clip already has an active or published post.")
            payload = json.dumps({"reason": "held from app", "at": iso()})
            conn.execute("UPDATE clips SET status='excluded' WHERE id=? AND status IN ('ready', ?)", (full_id, unpaid.STATUS))
            conn.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (hold_key, payload),
            )
            db.preserve_clip_reservation(conn, full_id)
            conn.execute("DELETE FROM kv WHERE key LIKE ? AND value=?", (f"{db.POST_NEXT_PREFIX}%", full_id))
            conn.commit()
            log_event(cfg, "appbridge", "info", "clip held", clip=full_id)
            return _ok(clip_id=full_id, action=act, state="held", account=account_id)

        if act == "approve":
            if not path or not Path(path).is_file():
                conn.rollback()
                return _err("file_missing", "The clip file is no longer on disk.")
            if status == "ready":
                blocked = _reservation_problem(conn, cfg, full_id)
                conn.commit()
                if blocked:
                    return _err("reserved_account", blocked)
                return _ok(clip_id=full_id, action=act, state="ready", account=account_id)
            if status == "excluded" and db.kv_get(conn, hold_key) is not None:
                from . import unpaid

                is_unpaid_clip = str(row["campaign_id"] or "") == unpaid.CAMPAIGN_ID
                next_status = unpaid.STATUS if is_unpaid_clip else "ready"
                conn.execute("UPDATE clips SET status=? WHERE id=? AND status='excluded'", (next_status, full_id))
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
            undo_key = f"{_DROP_UNDO_PREFIX}{full_id}"
            if db.kv_get(conn, undo_key) is None:  # a second Drop must not forget what the first one changed
                before = {
                    "status": status,
                    "hold": db.kv_get(conn, hold_key),
                    "reason": db.kv_get(conn, f"exclude_reason:{full_id}"),
                }
                db.kv_set(conn, undo_key, json.dumps(before), commit=False)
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

        if act == "undo_drop":
            undo_key = f"{_DROP_UNDO_PREFIX}{full_id}"
            try:
                before = json.loads(db.kv_get(conn, undo_key) or "null")
            except ValueError:
                before = None
            if status != "excluded" or not isinstance(before, dict) or not before.get("status"):
                conn.rollback()
                return _err("not_dropped", "This clip was not dropped, so there is nothing to undo.")
            if not path or not Path(path).is_file():
                conn.rollback()
                return _err("file_missing", "The clip file is no longer on disk.")
            conn.execute("UPDATE clips SET status=? WHERE id=?", (before["status"], full_id))
            for key, value in ((hold_key, before.get("hold")), (f"exclude_reason:{full_id}", before.get("reason"))):
                if value is None:
                    conn.execute("DELETE FROM kv WHERE key=?", (key,))
                else:
                    db.kv_set(conn, key, value, commit=False)
            conn.execute("DELETE FROM kv WHERE key=?", (undo_key,))
            conn.commit()
            log_event(cfg, "appbridge", "info", "clip drop undone", clip=full_id)
            state = "held" if before["status"] == "excluded" else "ready"
            return _ok(clip_id=full_id, action=act, state=state, account=account_id)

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
            blocked = _reservation_problem(conn, cfg, full_id) if status == "ready" else None
            if blocked:
                conn.rollback()
                return _err("reserved_account", blocked)
            from . import unpaid

            is_unpaid_clip = str(row["campaign_id"] or "") == unpaid.CAMPAIGN_ID
            next_status = unpaid.STATUS if is_unpaid_clip else "ready"
            conn.execute("UPDATE clips SET status=? WHERE id=?", (next_status, full_id))
            conn.execute("DELETE FROM kv WHERE key=?", (hold_key,))
            conn.execute("DELETE FROM kv WHERE key LIKE ?", (f"post_attempts:{full_id}:%",))
            # The person says this failed post is not out. With a click time left on it the bot would never pick the clip (PS3).
            conn.execute("UPDATE posts SET posted_at=NULL WHERE clip_id=? AND status IN ('failed', 'failed_safe')", (full_id,))
            conn.commit()
            log_event(cfg, "appbridge", "info", "clip retried", clip=full_id)
            return _ok(clip_id=full_id, action=act, state="ready", account=account_id)

        if act == "post_next":
            from . import unpaid, warmup

            if not path or not Path(path).is_file():
                conn.rollback()
                return _err("file_missing", "The clip file is no longer on disk.")
            target_status = unpaid.STATUS if row["campaign_id"] == unpaid.CAMPAIGN_ID else "ready"
            if status == "excluded" and db.kv_get(conn, hold_key) is not None:
                conn.execute("UPDATE clips SET status=? WHERE id=? AND status='excluded'", (target_status, full_id))
                conn.execute("DELETE FROM kv WHERE key=?", (hold_key,))
            elif status not in ("ready", target_status):
                conn.rollback()
                return _err("not_ready", f"Only ready or hand-held clips can be queued next (current status: {status}).")
            target = cfg.account(account_id) if account_id else None
            warm = warmup.row_of(conn, full_id)
            entry = unpaid.entry(conn, full_id) if row["campaign_id"] == unpaid.CAMPAIGN_ID else None
            fixed = str((warm["account_id"] if warm is not None else (entry or {}).get("account")) or "")
            if target is not None and fixed and fixed != target.id:
                if warm is not None or (entry or {}).get("before_paid"):
                    conn.rollback()
                    return _err("wrong_account", "This clip belongs to its own account and cannot go to another.")
                caption, tags, _ = unpaid.text(conn, full_id)
                if not unpaid.fits(target.platform, caption, tags, first=bool(entry.get("first"))):
                    conn.rollback()
                    return _err("caption_needs_change", f"Change the caption first, {target.platform} does not take it as it is.")
                # An unpaid clip belongs to one account, so it moves with the choice (PS5).
                db.kv_set(conn, f"{unpaid.KEY_PREFIX}{full_id}",
                          json.dumps({**entry, "account": target.id}, ensure_ascii=False), commit=False)
            key = f"{db.POST_NEXT_PREFIX}{account_id or '*'}"
            prior = db.kv_get(conn, key)
            if prior and prior != full_id:
                db.preserve_clip_reservation(conn, prior)
            conn.execute("DELETE FROM kv WHERE key LIKE ? AND value=?", (f"{db.POST_NEXT_PREFIX}%", full_id))
            db.kv_set(conn, f"{db.POST_RESERVED_PREFIX}{full_id}", account_id or "*", commit=False)
            db.kv_set(conn, key, full_id, commit=False)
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
        job_id, clip_index, available, err_code = appdata.clip_job_availability(
            cfg, d, appdata.queued_studio_job(conn, str(d["id"])),
        )
        if err_code == "no_job" or not job_id or clip_index is None:
            return _err("no_job", "This clip has no saved editor job.")
        if not available or err_code == "job_gone":
            return _err("job_gone", "The clip's editor job folder or source video is no longer on disk.")
        path = d.get("path")
        return _ok(job_id=job_id, clip_index=int(clip_index), path=str(path) if path else None)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _campaign_takes(conn: sqlite3.Connection, wanted: str, acct: Any, now: datetime) -> tuple[Any, dict[str, Any] | None]:
    """The campaign named by `wanted`, and the refusal when it cannot take a clip of this account now."""
    from . import loop
    from .types import LIVE_CAMPAIGN_STATUSES

    camp = _resolve_campaign(conn, wanted)
    if camp is None:
        return None, _err("no_such_campaign", f"Unknown campaign: {wanted}.")
    if approval_policy.source_key(camp.source) == "contentrewards" and not fairrules.marketplace_on(conn, camp.source):
        return camp, _err("campaign_closed", "Content Rewards is switched off for new clips.")
    name, state = camp.title or camp.id, str(camp.status or "").strip().lower()
    if state not in LIVE_CAMPAIGN_STATUSES:
        return camp, _err("campaign_closed", f"Campaign {name} is not open (status: {state or 'closed'}).")
    if not loop._campaign_live(camp, now, conn):
        return camp, _err("campaign_closed", f"Campaign {name} is closed or no longer accepting clips.")
    platforms = {str(p).strip().lower() for p in (camp.platforms or []) if str(p).strip()}
    if platforms and acct.platform.lower() not in platforms:
        return camp, _err("wrong_platform", f"Campaign {name} does not accept {acct.platform} clips.")
    return camp, None


def verb_clip_queue(
    cfg: Config,
    *,
    file_path: str,
    account_id: str,
    campaign_id: str | None = None,
    title: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Queue a clip made in Studio or the Editor for the normal posting loop (AH15).

    Passes every bot check at post time (never bypasses warm-up, pacing, daily limits,
    disclosure, hold-new, originality, look-alike, or compliance rules).
    """
    from . import loop, unpaid
    from .types import ClipRecord

    raw_file = str(file_path or "").strip()
    if not raw_file or _has_control_chars(raw_file):
        return _err("bad_args", "A valid clip file path is required.")
    src_path = Path(raw_file).expanduser()
    try:
        if not src_path.is_file() or src_path.stat().st_size <= 0:
            return _err("file_missing", f"Clip file not found or empty: {raw_file}")
    except OSError:
        return _err("file_missing", f"Clip file could not be read: {raw_file}")

    acct_id = str(account_id or "").strip()
    acct = cfg.account(acct_id) if acct_id else None
    if acct is None:
        return _err("no_such_account", f"Unknown account: {acct_id}.")

    clean_title = ""
    if title is not None:
        raw_title = str(title)
        if _has_control_chars(raw_title):
            return _err("bad_args", "Title must be a single line of plain text.")
        clean_title = raw_title.strip()
        if len(clean_title) > CLIP_QUEUE_TITLE_MAX_CHARS:
            return _err("bad_args", f"Title must be at most {CLIP_QUEUE_TITLE_MAX_CHARS} characters.")
    if not clean_title:
        clean_title = (src_path.stem or "clip").strip()[:CLIP_QUEUE_TITLE_MAX_CHARS] or "clip"
    if not str(campaign_id or "").strip():  # the title is the caption: stored as the poster will type it
        fitted = unpaid.fitted(acct.platform, clean_title)
        if fitted is None:
            return _err("bad_args", "Give this clip a title with words first.")
        clean_title = fitted

    camp_arg = str(campaign_id or "").strip() or None
    if camp_arg is not None and not cfg.db_path.is_file():
        return _err("no_such_campaign", f"Unknown campaign: {camp_arg}.")
    now_dt = now or datetime.now(timezone.utc)
    if camp_arg is not None:  # said first: nobody should render again for a campaign that takes no clips
        look = _rw_db(cfg)
        try:
            refused = _campaign_takes(look, camp_arg, acct, now_dt)[1]
        finally:
            look.close()
        if refused is not None:
            return refused

    try:
        sha256 = _sha256_file(src_path)
    except OSError as e:
        return _err("file_missing", f"Could not read clip file: {e}")

    ev_data, orig_names = _studio_proof(src_path, sha256)
    if not orig_names:
        return _err("render_proof_missing", _STUDIO_PROOF_REASON)
    probe, probe_err = _probe_and_hash_video(src_path)
    if probe is None:
        return _err("decode_failed", PROBE_BUSY if probe_err == PROBE_BUSY else "Could not read the video. Open it in the editor and press Render.")
    duration_s = float(probe["duration_s"])
    phash = str(probe["phash"])
    studio_job = _studio_job(cfg, src_path)

    cfg.home.mkdir(parents=True, exist_ok=True)
    conn = _rw_db(cfg)
    dest: Path | None = None
    ev_dest: Path | None = None
    tmp_video: Path | None = None
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as e:
            if _is_db_locked_error(e):
                return _err("db_locked", "The bot database is busy right now. Try again shortly.")
            raise

        camp = None
        if camp_arg is not None:
            camp, refused = _campaign_takes(conn, camp_arg, acct, now_dt)
            if refused is not None:
                conn.rollback()
                return refused

        # Reject double-queuing the same file on the same account (active/held/posted).
        blocking_marks = ",".join("?" * len(loop.CLIP_BLOCKING_STATUSES))
        already_posted = conn.execute(
            f"SELECT 1 FROM posts p JOIN clips c ON c.id=p.clip_id "
            f"WHERE c.source_sha256=? AND p.account_id=? AND p.status IN ({blocking_marks}) LIMIT 1",
            (sha256, acct.id, *loop.CLIP_BLOCKING_STATUSES),
        ).fetchone()
        if already_posted is not None:
            conn.rollback()
            return _err("already_queued", "This clip file was already posted on this account.")

        for kv_prefix in (CLIP_QUEUE_PREFIX, unpaid.KEY_PREFIX):
            for krow in conn.execute("SELECT key, value FROM kv WHERE key LIKE ?", (f"{kv_prefix}%",)).fetchall():
                meta = _safe_json(krow["value"], {})
                if not isinstance(meta, dict):
                    continue
                if str(meta.get("account") or "") != acct.id or str(meta.get("sha256") or "") != sha256:
                    continue
                existing_cid = str(krow["key"])[len(kv_prefix):]
                crow = conn.execute("SELECT status FROM clips WHERE id=?", (existing_cid,)).fetchone()
                if crow is None:
                    continue
                cstatus = str(crow["status"] or "")
                is_held = cstatus == "excluded" and db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{existing_cid}") is not None
                if cstatus in ("ready", unpaid.STATUS, "posting", "posted") or is_held:
                    conn.rollback()
                    return _err("already_queued", "This clip file is already queued for this account.")

        is_unpaid = camp is None
        target_cid = unpaid.CAMPAIGN_ID if is_unpaid else camp.id
        clip_id = f"app-{sha256[:12]}-{uuid.uuid4().hex[:6]}"
        dest = Path(cfg.clips_dir) / target_cid / f"{clip_id}.mp4"
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_video = _atomic_copy_stage(src_path, dest)
        if _sha256_file(tmp_video) != sha256:
            tmp_video.unlink(missing_ok=True)
            conn.rollback()
            return _err("render_changed", "The video changed while getting it ready. Try again.")
        os.replace(tmp_video, dest)
        tmp_video = None

        ev_out = {
            **ev_data,
            "clip_id": clip_id,
            "campaign_id": target_cid,
            "source_sha256": sha256,
            "duration_s": duration_s,
            "width": int(probe["width"]),
            "height": int(probe["height"]),
            "phash": phash,
            "phash_frames": list(probe["phash_frames"]),
        }
        ev_dest = dest.with_suffix(".evidence.json")
        _atomic_write(ev_dest, json.dumps(ev_out, ensure_ascii=False, indent=2) + "\n")

        clip = ClipRecord(
            id=clip_id,
            campaign_id=target_cid,
            source_sha256=sha256,
            path=str(dest),
            duration_s=duration_s,
            score=0.0,
            best_platform=acct.platform,
            phash=phash,
            caption_text=clean_title if is_unpaid else "",
            title=clean_title,
            originality=orig_names,
        )

        hold_why = db.kv_get(conn, db.HOLD_NEW_KEY) or ""
        if is_unpaid:
            store_status = "excluded" if hold_why else unpaid.STATUS
            conn.execute(
                "INSERT INTO clips(id,campaign_id,source_sha256,path,json,score,status,created_at,job_id,clip_index) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (clip.id, clip.campaign_id, clip.source_sha256, clip.path, clip.to_json(),
                 clip.score, store_status, iso(now_dt), None, None),
            )
            if hold_why:
                db.kv_set(
                    conn,
                    f"{db.CLIP_HOLD_PREFIX}{clip_id}",
                    json.dumps({"reason": hold_why, "ts": iso(now_dt), "by": "hold-new"}),
                    commit=False,
                )
            db.kv_set(
                conn,
                f"{unpaid.KEY_PREFIX}{clip_id}",
                json.dumps(
                    {
                        "account": acct.id,
                        "caption": clean_title,
                        "hashtags": [],
                        "title": clean_title,
                        "sha256": sha256,
                        "before_paid": False,
                    },
                    ensure_ascii=False,
                ),
                commit=False,
            )
            final_state = "held" if hold_why else unpaid.STATUS
        else:
            store_status = "excluded" if hold_why else "ready"
            conn.execute(
                "INSERT INTO clips(id,campaign_id,source_sha256,path,json,score,status,created_at,job_id,clip_index) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (clip.id, clip.campaign_id, clip.source_sha256, clip.path, clip.to_json(),
                 clip.score, store_status, iso(now_dt), None, None),
            )
            if hold_why:
                db.kv_set(
                    conn,
                    f"{db.CLIP_HOLD_PREFIX}{clip_id}",
                    json.dumps({"reason": hold_why, "ts": iso(now_dt), "by": "hold-new"}),
                    commit=False,
                )
            final_state = "held" if hold_why else "ready"

        db.kv_set(
            conn,
            f"{CLIP_QUEUE_PREFIX}{clip_id}",
            json.dumps(
                {
                    "account": acct.id,
                    "sha256": sha256,
                    "source_file": str(src_path),
                    **({"editor_job": studio_job[0], "editor_clip": studio_job[1]} if studio_job else {}),
                    "title": clean_title,
                    "campaign_id": target_cid,
                    "queued_at": iso(now_dt),
                },
                ensure_ascii=False,
            ),
            commit=False,
        )
        conn.commit()
    except sqlite3.OperationalError as e:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        if tmp_video is not None:
            tmp_video.unlink(missing_ok=True)
        if dest is not None:
            dest.unlink(missing_ok=True)
        if ev_dest is not None:
            ev_dest.unlink(missing_ok=True)
        if _is_db_locked_error(e):
            return _err("db_locked", "The bot database is busy right now. Try again shortly.")
        return _err("write_failed", f"Could not queue clip: {e}")
    except Exception as e:  # noqa: BLE001
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        if tmp_video is not None:
            tmp_video.unlink(missing_ok=True)
        if dest is not None:
            dest.unlink(missing_ok=True)
        if ev_dest is not None:
            ev_dest.unlink(missing_ok=True)
        return _err("write_failed", f"Could not queue clip: {e}")
    finally:
        conn.close()

    log_event(
        cfg,
        "appbridge",
        "info",
        "clip queued from app",
        clip=clip_id,
        account=acct.id,
        campaign=camp.id if camp else unpaid.CAMPAIGN_ID,
        state=final_state,
    )
    return _ok(
        clip_id=clip_id,
        account=acct.id,
        platform=acct.platform,
        campaign_id=camp.id if camp else None,
        campaign_key=appdata.campaign_key(camp.id) if camp else None,
        title=clean_title,
        path=str(dest),
        state=final_state,
        unpaid=is_unpaid,
    )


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


def verb_campaign_brief(cfg: Config, *, campaign_id: str, revision: str = "", number: int = 0) -> dict[str, Any]:
    from . import briefjudge, clipsterbrief, loop

    from contextlib import closing

    access = closing(_rw_db(cfg)) if revision and cfg.db_path.is_file() else _ro_db(cfg.db_path)
    with access as conn:
        camp = _resolve_campaign(conn, campaign_id) if conn else None
        if not clipsterbrief.applies(camp):
            return _err("no_such_campaign", "Clipster campaign not found.")
        rules = loop._extra_rules(conn, camp)
        rows = loop.campaign_checklist(conn, camp)
        if revision:
            if not briefjudge.approve(conn, camp, rules, revision, number, rows):
                return _err("row_not_approvable", "Refresh the brief and choose a row marked Needs a look.")
            rows = loop.campaign_checklist(conn, camp)
        result = {"ok": True, "campaign_id": camp.id, "revision": clipsterbrief.revision(camp, rules),
                  "blocker": loop.campaign_block(conn, camp), "will_do": [], "will_check": [],
                  "stops": [], "payout_risks": []}
        buckets = {"construction": "will_do", "limit": "will_do", "guidance": "will_check", "person": "will_check",
                   "cannot": "stops", "review": "stops", "risk": "payout_risks"}
        for row in rows:
            if bucket := buckets.get(row["category"]):
                summary = (row.get("reason") or clipsterbrief._plain_quote(row["quote"])).splitlines()[0][:100]
                result[bucket].append({"row": row["number"], "text": row["quote"],
                                       "summary": summary,
                                       **({"platform": row["platform"]} if row.get("platform") else {}),
                                       **({"approvable": True} if row["category"] == "review" else {})})
        return result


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
            conn.execute("DELETE FROM kv WHERE key=?", (f"{fairrules.OK_PREFIX}{camp.id}",))
            conn.commit()
            log_event(cfg, "appbridge", "info", "campaign skipped", campaign_id=camp.id)
            return _ok(id=camp.id, key=pub_key, action=act, state="skipped")

        topic_why = joinpolicy.topic(camp)
        if topic_why:
            return _err("policy_blocked", f"Campaign is blocked by join policy ({topic_why}).")
        legal_why = joinpolicy.legal(camp)
        if legal_why:
            return _err("policy_blocked", f"Campaign has legal terms requiring manual review ({legal_why}).")
        from . import loop

        if not fairrules.marketplace_on(conn, camp.source):
            return _err("marketplace_off", "New clips for this marketplace are off. Turn them on first.")
        conn.execute("DELETE FROM kv WHERE key=?", (key,))
        conn.commit()
        if fairrules.traps(camp, loop._extra_rules(conn, camp), fairrules.engagement_ok_pct(conn)):  # the user picked it knowing its rules (FR4)
            db.kv_set(conn, f"{fairrules.OK_PREFIX}{camp.id}", iso(datetime.now(timezone.utc)))
        log_event(cfg, "appbridge", "info", "campaign marked work", campaign_id=camp.id)
        return _ok(id=camp.id, key=pub_key, action=act, state="working")
    finally:
        conn.close()


# ---- CLI parser & entrypoint (A1, A3) -------------------------------------------------------------------------

# ---- Appeals bridge helpers & verbs --------------------------------------------------------------------------

def _appeals_settings_dict(cfg: Config) -> dict[str, Any]:
    s = appeal.get_settings(cfg)
    mode = s.mode if s.mode in APPEAL_MODES else "ask"
    return {"mode": mode, "about": s.about}


def _safe_https_url(raw: Any) -> str | None:
    s = str(raw or "").strip()
    return s if s.startswith("https://") else None


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _safe_json(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        val = json.loads(str(raw))
        return val if isinstance(val, type(default)) else default
    except Exception:
        return default


def _parse_iso_utc(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _split_reasons_and_risks(raw_reasons: list[Any]) -> tuple[list[str], list[str], list[str]]:
    reasons: list[str] = []
    risks: list[str] = []
    missing: list[str] = []
    for item in raw_reasons:
        txt = str(item or "").strip()
        if not txt:
            continue
        if txt.upper().startswith("RISK:"):
            r_txt = txt[5:].strip()
            if r_txt:
                risks.append(r_txt)
        else:
            reasons.append(txt)
            low = txt.lower()
            if any(k in low for k in ("missing", "cannot verify", "no real", "not enough", "unavailable", "no studio")):
                missing.append(txt)
    return reasons, risks, missing


def _serialize_appeal_files(raw_files: Any, root: Path) -> tuple[list[dict[str, Any]], str | None, list[str]]:
    items = appeal._safe_json_loads(raw_files or "[]", None)
    if not isinstance(items, list):
        return [], "The appeal attachment list could not be read.", []
    out: list[dict[str, Any]] = []
    problem = None
    missing = []
    for item in items:
        if not isinstance(item, dict) or not item.get("path"):
            problem = problem or "An appeal attachment has no file path."
            continue
        path = appeal.evidence_path(root, item["path"])
        if path is None:
            problem = problem or "An attachment is outside the appeals folder."
            continue
        try:
            exists = path.is_file()
            size_bytes = path.stat().st_size if exists else 0
        except OSError:
            exists, size_bytes = False, 0
        if not exists:
            missing.append(path.name)
        else:
            limit = appeal.upload_limit_bytes(path)
            if size_bytes > limit:
                problem = problem or f"{path.name} is over the {limit // (1024 * 1024)} MB limit."
                continue
            if size_bytes == 0 or not appeal.file_matches_accept(path, None):
                problem = problem or f"{path.name} is empty or has an unsupported file type."
                continue
        if len(out) >= appeal.MAX_UPLOAD_FILES:
            problem = problem or f"An appeal can have up to {appeal.MAX_UPLOAD_FILES} attachments."
            continue
        out.append({
            "kind": str(item.get("kind") or "file").strip().lower(),
            "path": str(path),
            "name": path.name,
            "size_bytes": size_bytes,
            "exists": exists,
        })
    if missing:
        problem = appeal.missing_upload_files_error(missing)
    return out, problem, missing


def _serialize_appeal_row(
    conn: sqlite3.Connection, row: sqlite3.Row, now_dt: datetime, files_root: Path, mode: str,
) -> dict[str, Any]:
    sub_id = str(row["submission_id"] or "")
    post_id = row["post_id"]
    camp_id = str(row["campaign_id"] or "").strip() or None

    post_url: str | None = None
    clip_id: str | None = None
    clip_title: str | None = str(row["clip_title"] or "").strip() or None
    if post_id is not None and _table_exists(conn, "posts"):
        prow = conn.execute("SELECT post_url, clip_id FROM posts WHERE id=?", (int(post_id),)).fetchone()
        if prow is not None:
            post_url = _safe_https_url(prow["post_url"])
            clip_id = str(prow["clip_id"] or "").strip() or None
            if not clip_title and clip_id and _table_exists(conn, "clips"):
                clrow = conn.execute("SELECT json FROM clips WHERE id=?", (clip_id,)).fetchone()
                if clrow is not None:
                    cl_meta = _safe_json(clrow["json"], {})
                    clip_title = str(cl_meta.get("title") or "").strip() or None

    campaign_title: str | None = None
    if camp_id and _table_exists(conn, "campaigns"):
        crow = conn.execute("SELECT json FROM campaigns WHERE id=?", (camp_id,)).fetchone()
        if crow is not None:
            c_meta = _safe_json(crow["json"], {})
            campaign_title = str(c_meta.get("title") or "").strip() or None

    rejection_note: str | None = str(row["rejection_note"] or "").strip() or None
    if not rejection_note and _table_exists(conn, "submissions"):
        srow = conn.execute("SELECT rejection_note FROM submissions WHERE id=?", (sub_id,)).fetchone()
        if srow is not None:
            rejection_note = str(srow["rejection_note"] or "").strip() or None

    feedback: dict[str, Any] | None = None
    if _table_exists(conn, "rejection_feedback"):
        frow = conn.execute(
            "SELECT action, detail, applied_at, active FROM rejection_feedback WHERE submission_id=? ORDER BY applied_at DESC LIMIT 1",
            (sub_id,),
        ).fetchone()
        if frow is not None:
            feedback = {
                "action": str(frow["action"] or ""),
                "detail": str(frow["detail"] or ""),
                "applied_at": str(frow["applied_at"] or ""),
            }
    if feedback is None:
        fb_raw = _safe_json(row["feedback_json"], {})
        if isinstance(fb_raw, dict) and fb_raw.get("detail"):
            feedback = {
                "action": str(fb_raw.get("action") or ""),
                "detail": str(fb_raw.get("detail") or ""),
                "applied_at": str(fb_raw.get("applied_at") or ""),
            }

    state = str(row["state"] or "pending_evidence")
    raw_reasons = _safe_json(row["reasons_json"], [])
    reasons, risks, missing = _split_reasons_and_risks(raw_reasons)

    deadline_at = str(row["deadline_at"] or "").strip() or None
    deadline_dt = _parse_iso_utc(deadline_at)
    days_left: int | None = None
    deadline_passed = False
    if deadline_dt is not None:
        delta_s = (deadline_dt - now_dt).total_seconds()
        if delta_s <= 0:
            days_left = 0
            deadline_passed = True
        else:
            days_left = int(math.ceil(delta_s / 86400.0))

    send_attempted_at = str(row["send_attempted_at"] or "").strip() or None
    sent_at = str(row["sent_at"] or "").strip() or None
    already_tried = (
        state in appeal.ATTEMPTED_OR_FINAL_STATES
        or bool(send_attempted_at)
        or bool(sent_at)
    )
    draft = str(row["draft"] or "").strip()
    draft_len = appeal.draft_field_length(draft)
    files, file_problem, missing_files = _serialize_appeal_files(row["files_json"], files_root)
    send_block_reason = (
        f"The draft is longer than {appeal.DRAFT_MAX_CHARS} characters."
        if draft_len > appeal.DRAFT_MAX_CHARS else file_problem
    )
    if mode == "off":
        send_block_reason = send_block_reason or "Appeals are turned off."
    verdict = str(row["verdict"] or "").strip() or None
    can_send = (
        not already_tried
        and state in ("ready", "needs_review")
        and verdict != "do_not_appeal"
        and not send_block_reason
        and not deadline_passed
        and bool(draft.strip())
    )
    can_skip = (not already_tried) and state not in ("skipped", "expired")

    return {
        "submission_id": sub_id,
        "cr_submission_id": str(row["cr_submission_id"] or "").strip() or None,
        "post_id": int(post_id) if post_id is not None else None,
        "clip_id": clip_id,
        "campaign_id": camp_id,
        "campaign_title": campaign_title,
        "account_id": str(row["account_id"] or "").strip() or None,
        "platform": str(row["platform"] or "").strip().lower() or None,
        "clip_title": clip_title,
        "post_url": post_url,
        "rejection_note": rejection_note,
        "category": str(row["category"] or "").strip() or None,
        "rejected_at": str(row["rejected_at"] or "").strip() or None,
        "deadline_at": deadline_at,
        "days_left": days_left,
        "deadline_passed": deadline_passed,
        "state": state,
        "verdict": verdict,
        "reasons": reasons,
        "risks": risks,
        "missing": missing,
        "next_time": str(row["next_time"] or "").strip(),
        "draft": draft,
        "draft_revision": row["draft_revision"] if "draft_revision" in row.keys() else 0,
        "sent_draft": row["attempted_draft"] if sent_at and "attempted_draft" in row.keys() else None,
        "draft_len": draft_len,
        "draft_max_chars": appeal.DRAFT_MAX_CHARS,
        "send_block_reason": send_block_reason,
        "files": files,
        "file_problem": file_problem,
        "missing_files": missing_files,
        "feedback": feedback,
        "reviewer": str(row["reviewer"] or "").strip() or None,
        "case_id": str(row["case_id"] or "").strip() or None,
        "org_verified": bool(row["org_verified"]) if row["org_verified"] is not None else None,
        "send_attempted_at": send_attempted_at,
        "sent_at": sent_at,
        "already_tried": already_tried,
        "can_send": can_send,
        "can_skip": can_skip,
        "outcome": str(row["outcome"] or "").strip() or None,
        "outcome_reason": str(row["outcome_reason"] or "").strip() or None,
        "outcome_at": str(row["outcome_at"] or "").strip() or None,
        "created_at": str(row["created_at"] or "").strip() or None,
        "updated_at": str(row["updated_at"] or "").strip() or None,
    }


def _find_appeal_row(conn: sqlite3.Connection, appeal_id: str) -> sqlite3.Row | None:
    if not _table_exists(conn, "appeals"):
        return None
    row = conn.execute("SELECT * FROM appeals WHERE submission_id=?", (appeal_id,)).fetchone()
    if row is not None:
        return row
    matches = conn.execute("SELECT * FROM appeals WHERE cr_submission_id=?", (appeal_id,)).fetchall()
    return matches[0] if len(matches) == 1 else None


def verb_appeals_list(cfg: Config, *, now: datetime | None = None) -> dict[str, Any]:
    """Read-only list of all appeals, feedback changes, and settings."""
    now_dt = now or datetime.now(timezone.utc)
    settings_out = _appeals_settings_dict(cfg)
    s_obj = appeal.get_settings(cfg)
    files_root = cfg.appeals_dir.resolve()
    try:
        with _ro_db(cfg.db_path) as conn:
            if conn is None or not _table_exists(conn, "appeals"):
                return _ok(
                    settings=settings_out,
                    total=0,
                    total_sent=0,
                    sent_today=0,
                    max_per_day=s_obj.max_per_day,
                    counts={},
                    items=[],
                    changes=[],
                )
            rows = conn.execute("SELECT * FROM appeals ORDER BY updated_at DESC, created_at DESC").fetchall()
            counts: dict[str, int] = {}
            items: list[dict[str, Any]] = []
            for r in rows:
                st = str(r["state"] or "")
                counts[st] = counts.get(st, 0) + 1
                items.append(_serialize_appeal_row(conn, r, now_dt, files_root, s_obj.mode))
            changes = (
                appeal.list_feedback_changes(conn, active_only=True, limit=50)
                if _table_exists(conn, "rejection_feedback")
                else []
            )
            summary = appeal.status_summary(conn, cfg, now=now_dt)
            return _ok(
                settings=settings_out,
                total=len(items),
                total_sent=int(summary.get("total_sent", 0)),
                sent_today=int(summary.get("sent_today", 0)),
                max_per_day=int(summary.get("max_per_day", s_obj.max_per_day)),
                counts=counts,
                items=items,
                changes=changes,
            )
    except sqlite3.OperationalError:
        return _err("db_locked", "Bot database is busy. Try again in a moment.")


def verb_appeal_show(cfg: Config, *, appeal_id: str, now: datetime | None = None) -> dict[str, Any]:
    """Read-only full detail for one appeal."""
    aid = str(appeal_id or "").strip()
    if not aid:
        return _err("bad_args", "Appeal id is required.")
    now_dt = now or datetime.now(timezone.utc)
    files_root = cfg.appeals_dir.resolve()
    mode = appeal.get_settings(cfg).mode
    try:
        with _ro_db(cfg.db_path) as conn:
            if conn is None:
                return _err("not_found", "Appeal not found.")
            row = _find_appeal_row(conn, aid)
            if row is None:
                return _err("not_found", f"Appeal not found: {aid}.")
            return _ok(appeal=_serialize_appeal_row(conn, row, now_dt, files_root, mode))
    except sqlite3.OperationalError:
        return _err("db_locked", "Bot database is busy. Try again in a moment.")


def verb_appeal_send(
    cfg: Config,
    *,
    appeal_id: str,
    draft_revision: int | None = None,
    now: datetime | None = None,
    sender: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Send one un-attempted appeal. Never re-sends an appeal already sent or tried."""
    aid = str(appeal_id or "").strip()
    if not aid:
        return _err("bad_args", "Appeal id is required.")
    now_dt = now or datetime.now(timezone.utc)
    files_root = cfg.appeals_dir.resolve()
    mode = appeal.get_settings(cfg).mode
    conn = _rw_db(cfg)
    try:
        row = _find_appeal_row(conn, aid)
        if row is None:
            return _err("not_found", f"Appeal not found: {aid}.")
        current = _serialize_appeal_row(conn, row, now_dt, files_root, mode)
        if current["already_tried"]:
            return {
                "ok": False,
                "code": "already_sent",
                "error": f"This appeal was already sent or tried (state: {current['state']}).",
                "state": current["state"],
                "appeal": current,
            }
        if current["state"] == "skipped":
            return {
                "ok": False,
                "code": "skipped",
                "error": "This appeal was marked do not appeal.",
                "state": current["state"],
                "appeal": current,
            }
        if current["state"] == "expired" or current["deadline_passed"]:
            return {
                "ok": False,
                "code": "expired",
                "error": "The appeal deadline has passed.",
                "state": current["state"],
                "appeal": current,
            }
        expected_revision = current["draft_revision"] if draft_revision is None else draft_revision
        if expected_revision != current["draft_revision"]:
            return {
                **_err("draft_changed", appeal.DRAFT_CHANGED_ERROR),
                "reason": "draft_changed", "state": current["state"], "appeal": current,
            }
        if current["missing_files"]:
            return {
                "ok": False,
                "code": "file_missing",
                "reason": "file_missing",
                "error": current["file_problem"],
                "missing_files": current["missing_files"],
                "state": current["state"],
                "appeal": current,
            }
        if not current["can_send"]:
            return {
                "ok": False,
                "code": "send_failed",
                "error": current["send_block_reason"] or (
                    "This appeal was marked do not appeal."
                    if current["verdict"] == "do_not_appeal" or current["state"] == "do_not_appeal"
                    else "This appeal has no text ready to send."
                ),
                "state": current["state"],
                "appeal": current,
            }
        res = appeal.send_appeal(
            conn, cfg, aid, now=now_dt, sender=sender, draft_revision=expected_revision,
        )
        fresh_row = _find_appeal_row(conn, current["submission_id"])
        fresh = _serialize_appeal_row(conn, fresh_row, now_dt, files_root, mode) if fresh_row is not None else current
        if res.get("ok"):
            return _ok(state=fresh["state"], appeal=fresh)
        reason = res.get("reason")
        return {
            "ok": False,
            "code": reason if reason in ("draft_changed", "send_in_progress", "file_missing", "send_uncertain") else "send_failed",
            **{key: res[key] for key in ("reason", "missing_files") if key in res},
            "error": str(res.get("error") or "The appeal could not be sent."),
            "state": fresh["state"],
            "appeal": fresh,
        }
    finally:
        conn.close()


def verb_appeal_skip(cfg: Config, *, appeal_id: str, now: datetime | None = None) -> dict[str, Any]:
    """Mark one un-attempted appeal as skipped (Do not appeal)."""
    aid = str(appeal_id or "").strip()
    if not aid:
        return _err("bad_args", "Appeal id is required.")
    now_dt = now or datetime.now(timezone.utc)
    files_root = cfg.appeals_dir.resolve()
    mode = appeal.get_settings(cfg).mode
    conn = _rw_db(cfg)
    try:
        row = _find_appeal_row(conn, aid)
        if row is None:
            return _err("not_found", f"Appeal not found: {aid}.")
        current = _serialize_appeal_row(conn, row, now_dt, files_root, mode)
        if current["already_tried"]:
            return {
                "ok": False,
                "code": "already_sent",
                "error": f"This appeal was already sent or tried (state: {current['state']}).",
                "state": current["state"],
                "appeal": current,
            }
        res = appeal.skip_appeal(conn, cfg, current["submission_id"], now=now_dt)
        fresh_row = _find_appeal_row(conn, current["submission_id"])
        fresh = _serialize_appeal_row(conn, fresh_row, now_dt, files_root, mode) if fresh_row is not None else current
        if res.get("ok"):
            return _ok(state=fresh["state"], appeal=fresh)
        return {
            "ok": False,
            "code": "skip_failed",
            "error": str(res.get("error") or "The appeal could not be skipped."),
            "state": fresh["state"],
            "appeal": fresh,
        }
    finally:
        conn.close()


def verb_appeals_settings_set(
    cfg: Config,
    *,
    mode: str | None = None,
    about: str | None = None,
) -> dict[str, Any]:
    """Update settings.appeals.mode (auto|ask|off) and/or settings.appeals.about in accounts.yaml."""
    updates: dict[str, Any] = {}
    if mode is not None:
        m = str(mode).strip().lower()
        if m not in APPEAL_MODES:
            return _err("invalid_mode", "Mode must be auto, ask, or off.")
        updates["mode"] = m
    if about is not None:
        raw_about = str(about)
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_about):
            return _err("invalid_about", "About line must be a single line of plain text.")
        clean_about = raw_about.strip()
        if len(clean_about) > APPEAL_ABOUT_MAX_CHARS:
            return _err("invalid_about", f"About line must be at most {APPEAL_ABOUT_MAX_CHARS} characters.")
        if clean_about.startswith("-"):
            return _err("invalid_about", "About line cannot start with a dash.")
        updates["about"] = clean_about
    if not updates:
        return _err("bad_args", "Provide --mode or --about.")

    cfg.home.mkdir(parents=True, exist_ok=True)
    yaml_set_nested_setting(cfg.accounts_file, "appeals", updates)
    reloaded = load(cfg.home)
    return _ok(settings=_appeals_settings_dict(reloaded))




# ---- engine UX verbs (docs/INVARIANTS.md "App hooks", AH1 to AH14) -------------------------------------------


def verb_profit_get(cfg: Config, *, now: datetime | None = None) -> dict[str, Any]:
    """Read-only profit engine settings and campaign ranking including open unjoined campaigns (AH1)."""
    from . import profit
    from .types import LIVE_CAMPAIGN_STATUSES

    now_dt = now or datetime.now(timezone.utc)
    profiles = list(profit.PROFILES)
    needed = int(profit.setting(cfg, "test_clips"))

    try:
        with _ro_db(cfg.db_path) as conn:
            if conn is None:
                return _ok(
                    enabled=bool(profit.setting(cfg, "enabled")),
                    profile=str(profit.setting(cfg, "profile")),
                    profiles=profiles,
                    ranking=[],
                )
            is_enabled = bool(profit.enabled(conn, cfg))
            cur_profile = str(profit.profile(conn, cfg))
            scored = profit.scores(conn, cfg, now_dt)

            camp_meta: dict[str, dict[str, Any]] = {}
            if _table_exists(conn, "campaigns"):
                for crow in conn.execute("SELECT id, status, json FROM campaigns").fetchall():
                    cid = str(crow["id"] or "")
                    if not cid:
                        continue
                    blob = _safe_json(crow["json"], {})
                    camp_meta[cid] = {
                        "id": cid,
                        "status": str(crow["status"] or "").strip().lower(),
                        "title": str(blob.get("title") or cid).strip() or cid,
                        "source": str(blob.get("source") or "").strip().lower() or None,
                    }

            ranking: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for r in scored:
                cid = str(r.get("campaign_id") or "")
                if not cid:
                    continue
                seen_ids.add(cid)
                meta = camp_meta.get(cid) or {"status": "", "title": cid, "source": None}
                raw_usd = r.get("usd")
                usd_val = round(float(raw_usd), 2) if isinstance(raw_usd, (int, float)) and math.isfinite(float(raw_usd)) else None
                raw_measured = r.get("measured")
                measured_val = int(raw_measured) if isinstance(raw_measured, (int, float)) and not isinstance(raw_measured, bool) else None
                ranking.append({
                    "key": appdata.campaign_key(cid),
                    "id": cid,
                    "title": meta["title"],
                    "source": meta["source"],
                    "joined": meta["status"] == "joined",
                    "rank": int(r["rank"]) if isinstance(r.get("rank"), int) else None,
                    "usd_per_clip": usd_val,
                    "state": str(r.get("state") or "") or None,
                    "measured": measured_val,
                    "needed": needed,
                    "reason": _short_msg(str(r.get("reason") or "")),
                })

            unscored = [
                meta for cid, meta in camp_meta.items()
                if cid not in seen_ids and meta["status"] in LIVE_CAMPAIGN_STATUSES
            ]
            unscored.sort(key=lambda m: (0 if m["status"] == "joined" else 1, m["title"].lower(), m["id"]))
            for meta in unscored:
                cid = meta["id"]
                ranking.append({
                    "key": appdata.campaign_key(cid),
                    "id": cid,
                    "title": meta["title"],
                    "source": meta["source"],
                    "joined": meta["status"] == "joined",
                    "rank": None,
                    "usd_per_clip": None,
                    "state": None,
                    "measured": None,
                    "needed": needed,
                    "reason": "Not scored yet.",
                })

            return _ok(
                enabled=is_enabled,
                profile=cur_profile,
                profiles=profiles,
                ranking=ranking,
            )
    except sqlite3.OperationalError:
        return _err("db_locked", "Bot database is busy. Try again in a moment.")


def verb_profit_set(
    cfg: Config,
    *,
    profile: str | None = None,
    enabled: bool | None = None,
) -> dict[str, Any]:
    """Save profit engine profile and/or enabled flag in settings and live kv for the next loop pass (AH2)."""
    from . import profit

    updates: dict[str, Any] = {}
    if profile is not None:
        prof = str(profile).strip().lower()
        if prof not in profit.PROFILES:
            return _err("invalid_profile", f"Profile must be one of {', '.join(profit.PROFILES)}.")
        updates["profile"] = prof
    if enabled is not None:
        updates["enabled"] = bool(enabled)
    if not updates:
        return _err("bad_args", "Provide --profile or --enabled.")

    conn: sqlite3.Connection | None = None
    try:
        if cfg.db_path.is_file():
            conn = _rw_db(cfg)
            conn.execute("BEGIN IMMEDIATE")
            if "profile" in updates:
                conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", (profit.PROFILE_KEY, updates["profile"]))
            if "enabled" in updates:
                conn.execute(
                    "INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)",
                    (profit.OFF_KEY, "0" if updates["enabled"] else "1"),
                )
        cfg.home.mkdir(parents=True, exist_ok=True)
        yaml_set_nested_setting(cfg.accounts_file, "profit", updates)
        if conn is not None:
            conn.commit()
    except sqlite3.OperationalError:
        if conn is not None:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        return _err("db_locked", "Bot database is busy. Try again in a moment.")
    except Exception as e:  # noqa: BLE001
        if conn is not None:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        return _err("write_failed", f"Could not save profit settings: {e}")
    finally:
        if conn is not None:
            conn.close()

    reloaded = load(cfg.home)
    final_enabled = bool(profit.setting(reloaded, "enabled"))
    final_profile = str(profit.setting(reloaded, "profile"))
    if cfg.db_path.is_file():
        try:
            with _ro_db(cfg.db_path) as snap:
                if snap is not None:
                    final_enabled = bool(profit.enabled(snap, reloaded))
                    final_profile = str(profit.profile(snap, reloaded))
        except sqlite3.OperationalError:
            pass
    log_event(cfg, "appbridge", "info", "profit settings updated", **updates)
    return _ok(enabled=final_enabled, profile=final_profile, profiles=list(profit.PROFILES))


def verb_hand_campaign(cfg: Config, verb: str, ns: Any) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    try:
        with closing(_rw_db(cfg)) as conn:
            if verb == "campaign-add":
                return _ok(**handcampaign.add(conn, cfg, ns, now))
            if verb == "campaign-end":
                return _ok(**handcampaign.end(conn, ns.id))
            return _ok(**handcampaign.handed_in(conn, ns.id, now))
    except ValueError as exc:
        return _err("refused", str(exc).replace(chr(0x2014), "-"))


def verb_campaign_joined(cfg: Config, *, campaign_id: str) -> dict[str, Any]:
    """Mark a Clipster or Vyro campaign joined via loop.join_stage(..., owner_joined=True) (AH3)."""
    from . import loop

    raw = str(campaign_id or "").strip()
    if not raw:
        return _err("bad_args", "Campaign id is required.")
    if not cfg.db_path.is_file():
        return _err("no_such_campaign", f"Unknown campaign: {raw}.")

    conn = _rw_db(cfg)
    try:
        camp = _resolve_campaign(conn, raw)
        if camp is None:
            return _err("no_such_campaign", f"Unknown campaign: {raw}.")
        src = loop._norm_source(camp.source)
        if src not in OWNER_JOIN_APP_SOURCES and not approval_policy.hand_campaign(src):
            return _err(
                "unsupported_source",
                "This marketplace does not use hand joining.",
            )
        was_joined = camp.status == "joined"
        out = loop.join_stage(conn, cfg, camp.id, owner_joined=True)
        if out.get("action") in ("skip", "error"):
            reason = str(out.get("reason") or "Could not mark campaign as joined.")
            if reason == "PAUSE file present":
                reason = "The bot is paused. Resume it before changing campaign join status."
            return _err("cannot_join", _short_msg(reason))
        fresh = db.get_campaign(conn, camp.id)
        final_status = fresh.status if fresh is not None else "joined"
        return _ok(
            id=camp.id,
            key=appdata.campaign_key(camp.id),
            source=src,
            status=final_status,
            already_joined=was_joined,
        )
    finally:
        conn.close()


def _caption_payload(conn: sqlite3.Connection, cfg: Config, clip_id: str) -> dict[str, Any]:
    """Build the caption-get / caption-set JSON payload for one clip, reusing exactcaption and disclosure."""
    from . import compliance, disclosure, exactcaption, loop, unpaid, warmup
    from .post import captions, handed_text, paid_text

    clip = db.get_clip(conn, clip_id)
    if clip is None:
        return _err("no_such_clip", f"Unknown clip: {clip_id}.")

    camp = db.get_campaign(conn, clip.campaign_id or "") if clip.campaign_id else None
    if camp is None and clip.campaign_id != unpaid.CAMPAIGN_ID:
        return _err("no_such_campaign", f"Clip {clip_id} has no campaign.")

    review = approvals.review(conn, clip_id)
    account = cfg.account(review["account_id"]) if review else None
    raw_plat = (account.platform if account else clip.best_platform) or (camp.platforms if camp else None) or ["instagram"]
    plat = str(raw_plat if isinstance(raw_plat, str) else raw_plat[0]).strip().lower() or "instagram"
    niche = account.niche if account else next((x.niche for x in cfg.active_accounts() if x.platform == plat), "")
    camp_rules = loop.with_rules(conn, camp, plat) if camp is not None else unpaid.campaign(plat)
    rules_text = loop._extra_rules(conn, camp_rules) if camp is not None else ""
    exact = exactcaption.get(conn, clip_id)

    raw_caption, tags, _title = loop._post_text(conn, clip, camp_rules, plat, niche, exact)
    is_paid = disclosure.paid(camp_rules)
    if is_paid:
        caption, title = paid_text(plat, raw_caption, tags, exact, camp_rules, rules_text, clip=clip)
        ad_tag = disclosure.text_tag(camp_rules, rules_text)
        ad_label: str | None = ad_tag or None
    else:
        caption, title = handed_text(plat, raw_caption, tags, exact, mask=clip.campaign_id != unpaid.CAMPAIGN_ID)
        ad_label = None

    problems: list[str] = []
    if exact is not None:
        ep = exactcaption.pair_problem(camp_rules, exact)
        if ep:
            problems.append(ep)
    if is_paid:
        dp = disclosure.posting_problem(caption, camp_rules, plat, rules_text)
        if dp:
            problems.append(dp)
    if camp_rules.source != warmup.SOURCE:
        comp_tags = [] if exact is not None else list(tags)
        for item in compliance.check_clip_and_caption_compliance(
            camp_rules,
            clip,
            {"caption": caption, "hashtags": comp_tags, "title": title},
            plat,
        ):
            if item not in problems:
                problems.append(item)

    dedup_problems = list(dict.fromkeys(p.strip() for p in problems if str(p or "").strip()))
    cap_limits = {
        "youtube": captions.IG_CAPTION_MAX,
        "instagram": captions.IG_CAPTION_MAX,
        "tiktok": captions.IG_CAPTION_MAX,
    }
    return _ok(
        clip_id=clip_id,
        platform=plat,
        exact=exact is not None,
        title=title,
        caption=caption,
        title_limit=captions.YT_TITLE_MAX,
        caption_limit=captions.IG_CAPTION_MAX,
        caption_limits=cap_limits,
        ad_label=ad_label,
        problems=dedup_problems,
    )


def verb_caption_get(cfg: Config, *, clip_id: str) -> dict[str, Any]:
    """Read-only view of a clip's caption, limits, ad label, and problems (AH4)."""
    cid = str(clip_id or "").strip()
    if not cid:
        return _err("bad_args", "Clip id is required.")
    if not cfg.db_path.is_file():
        return _err("no_such_clip", f"Unknown clip: {cid}.")
    try:
        with _ro_db(cfg.db_path) as conn:
            if conn is None:
                return _err("no_such_clip", f"Unknown clip: {cid}.")
            return _caption_payload(conn, cfg, cid)
    except sqlite3.OperationalError:
        return _err("db_locked", "Bot database is busy. Try again in a moment.")


def verb_caption_set(
    cfg: Config,
    *,
    clip_id: str,
    title: str | None = None,
    caption: str | None = None,
    clear: bool = False,
) -> dict[str, Any]:
    """Store or clear an exact caption via exactcaption.set / exactcaption.clear (AH4)."""
    from . import exactcaption, unpaid

    cid = str(clip_id or "").strip()
    if not cid:
        return _err("bad_args", "Clip id is required.")
    if clear and (title is not None or caption is not None):
        return _err("bad_args", "Cannot combine --clear with --title or --caption.")
    if not clear and (title is None or caption is None):
        return _err("bad_args", "Provide both --title and --caption, or pass --clear.")
    if not cfg.db_path.is_file():
        return _err("no_such_clip", f"Unknown clip: {cid}.")

    conn = _rw_db(cfg)
    try:
        clip = db.get_clip(conn, cid)
        if clip is None:
            return _err("no_such_clip", f"Unknown clip: {cid}.")
        try:
            if clip.campaign_id == unpaid.CAMPAIGN_ID:  # a clip of the person's own: its text is stored with it
                if clear:
                    unpaid.clear_text(conn, cid)
                else:
                    unpaid.set_text(conn, cid, str(caption), str(title))
            elif clear:
                exactcaption.clear(conn, cid)
            else:
                review = approvals.review(conn, cid)
                account = cfg.account(review["account_id"]) if review else None
                if account:
                    exactcaption.set(conn, cid, str(caption), str(title), platform=account.platform)
                else:
                    exactcaption.set(conn, cid, str(caption), str(title))
        except ValueError as e:
            return _err("invalid_caption", _short_msg(str(e)))
        log_event(cfg, "appbridge", "info", "caption cleared" if clear else "caption set", clip_id=cid)
        return _caption_payload(conn, cfg, cid)
    finally:
        conn.close()


def _short_msg(text: str, limit: int = 90) -> str:
    """Plain single-line message at most `limit` chars with no em dash."""
    clean = " ".join(str(text or "").replace(chr(0x2014), " - ").split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3].rstrip() + "..."


_CLIP_PROBLEMS = {  # a clip check's code in plain words; `{}` is the part after the colon
    "non_vertical_aspect_ratio": "Clip is not vertical ({}).",
    "duration_below_min": "Clip is too short ({}).",
    "duration_above_max": "Clip is too long ({}).",
    "missing_required_tag": "Add {}. The campaign requires it.",
    "missing_required_mention": "Mention {}. The campaign requires it.",
    "min_followers_unmet": "This account has too few followers for the campaign ({}).",
    "duplicate_phash": "This clip looks like one already posted.",
    "duplicate_file": "This video was already posted.",
}


def _plain_post_refusal(reason: str) -> str:
    """Turn a loop.post_stage skip reason into a plain-English refusal (<= 90 chars)."""
    r = str(reason or "").strip()
    low = r.lower()
    if not r:
        return "This clip cannot be posted right now."
    if "pause file present" in low:
        return "The bot is paused. Resume it before posting."
    if "posting is off" in low or "posting=false" in low or low == "posting disabled":
        return "Posting is turned off for this account."
    if "inactive" in low:
        return "This account is turned off."
    if "wrong account" in low or "wrong_account" in low:
        return "Wrong profile signed in. Sign in again first."
    if "campaign is done" in low or "campaign is gated" in low or "campaign closed" in low or "not live" in low:
        return _short_msg(f"This campaign is closed ({r}).")
    if "no pacing slot" in low or "daily cap" in low or "daily limit" in low or "machine-wide post gap" in low:
        nxt = re.search(r"next at ([A-Z][a-z]{2} \d{2}, \d{2}:\d{2})", r)
        return f"Posting limit reached. This account can post again {nxt[1]}." if nxt else "Posting limit reached for this account."
    if low.startswith("no eligible clip: "):
        r = r[len("no eligible clip: "):]
    code, _, what = r.split("; ")[0].partition(":")
    if text := _CLIP_PROBLEMS.get(code.strip()):
        what = what.strip().replace("<", ", minimum ").replace(">", ", maximum ")
        return _short_msg(text.format(what) if what else text.replace(" ({})", "").replace("{}", "it"))
    return _short_msg(r[:1].upper() + r[1:])


def _post_now_error(code: str, reason: str, *, outcome: str = "not_posted") -> dict[str, Any]:
    return {**_err(code, reason), "outcome": outcome, "url": None, "reason": reason}

def verb_post_now(
    cfg: Config,
    *,
    clip_id: str,
    account_id: str,
    dry_run: bool = False,
    render_sha256: str | None = None,
) -> dict[str, Any]:
    """Post one clip to one account via loop.post_stage, never bypassing any check (AH5)."""
    from . import loop

    cid = str(clip_id or "").strip()
    aid = str(account_id or "").strip()
    if not cid or not aid:
        return _post_now_error("bad_args", "Both --clip and --account are required.")
    if render_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", render_sha256):
        return _post_now_error("bad_args", "The render SHA-256 must be 64 lowercase hexadecimal digits.")
    render = {"render_sha256": render_sha256} if render_sha256 is not None else {}
    acct = cfg.account(aid)
    if acct is None:
        return _post_now_error("no_such_account", f"Unknown account: {aid}.")
    if not cfg.db_path.is_file():
        return _post_now_error("no_such_clip", f"Unknown clip: {cid}.")

    def _existing_post(conn: sqlite3.Connection) -> dict[str, Any] | None:
        crow = conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()
        if crow is None:
            return _post_now_error("no_such_clip", f"Unknown clip: {cid}.")
        live = (*loop.CLIP_BLOCKING_STATUSES, "submitted")
        marks = ",".join("?" * len(live))
        posts = conn.execute(f"SELECT status FROM posts WHERE clip_id=? AND status IN ({marks})", (cid, *live))
        states = {r["status"] for r in posts}
        if states & {"unknown", "lost"}:
            return _post_now_error("already_posted", "Check the account first.", outcome="unknown")
        if crow["status"] == "posted" or states & {"published", "submitted"}:
            return _post_now_error("already_posted", "This clip was already posted.")
        if crow["status"] == "posting" or "pending" in states:
            return _post_now_error("already_posted", "This clip is already being posted.", outcome="unknown")
        return None

    started = False
    try:
        if dry_run:
            with _ro_db(cfg.db_path) as conn:
                if conn is None:
                    return _post_now_error("no_such_clip", f"Unknown clip: {cid}.")
                if duplicate := _existing_post(conn):
                    return duplicate
                rows = loop.post_stage(conn, cfg, account_id=aid, clip_id=cid, dry_run=True, **render)
        else:
            lock_name = hashlib.sha256(cid.encode("utf-8")).hexdigest()[:24]
            lock_path = cfg.home / "locks" / f"post-now-{lock_name}.lock"
            with post_browser.file_lock(lock_path, wait_seconds=0.0):
                conn = _rw_db(cfg)
                try:
                    if duplicate := _existing_post(conn):
                        return duplicate
                    started = True
                    rows = loop.post_stage(conn, cfg, account_id=aid, clip_id=cid, dry_run=False, **render)
                finally:
                    conn.close()
    except post_browser.LockBusy:
        return _post_now_error("already_posted", "This clip is already being posted.", outcome="unknown")
    except sqlite3.OperationalError:
        if started:
            return _post_now_error("db_locked", "Check the account first.", outcome="unknown")
        return _post_now_error("db_locked", "Bot database is busy. Try again in a moment.")
    except Exception as e:  # noqa: BLE001
        log_event(cfg, "appbridge", "error", "post-now interrupted", clip_id=cid, error=repr(e))
        if started:
            return _post_now_error("post_failed", "Check the account first.", outcome="unknown")
        return _post_now_error("post_failed", "The post could not be started.")

    if not rows:
        return _post_now_error("post_refused", "This clip cannot be posted right now.")
    first = rows[0]
    action = first.get("action")
    status = first.get("status")
    reason = str(first.get("reason") or first.get("error") or "")
    if status in ("unknown", "lost") or reason == "This clip is already being posted.":
        return _post_now_error("post_unknown", "Check the account first.", outcome="unknown")
    if action == "skip":
        return _post_now_error("post_refused", _plain_post_refusal(reason))
    if status != "published" and not (dry_run and action == "would_post"):
        return _post_now_error("post_failed", _plain_post_refusal(reason or "Posting failed."))
    return _ok(
        clip_id=cid,
        account_id=aid,
        action=action,
        dry_run=bool(dry_run),
        post_id=first.get("post_id"),
        outcome="not_posted" if dry_run else "posted",
        url=first.get("url") or first.get("post_url"),
        reason=None,
        result=first,
    )


def verb_bot_pause(cfg: Config, *, reason: str | None = None) -> dict[str, Any]:
    """Pause the bot by hand via cli.pause_bot (AH6)."""
    clean = climod.pause_bot(cfg, reason or "paused by user")
    log_event(cfg, "appbridge", "info", "bot paused by hand", reason=clean)
    return _ok(paused_by_hand=True, reason=clean)


def verb_bot_resume(cfg: Config) -> dict[str, Any]:
    """Resume the bot via cli.resume_bot (AH6)."""
    was_paused = climod.resume_bot(cfg)
    if was_paused:
        log_event(cfg, "appbridge", "info", "bot resumed by hand")
    return _ok(paused_by_hand=False, was_paused=was_paused)


def verb_account_resume(
    cfg: Config,
    *,
    account_id: str,
    full_volume: bool = False,
) -> dict[str, Any]:
    """Resume a stopped account via cli.resume_account (AH7)."""
    aid = str(account_id or "").strip()
    if not aid:
        return _err("bad_args", "Account id is required.")
    if cfg.account(aid) is None and not cfg.db_path.is_file():
        return _err("no_such_account", f"Unknown account: {aid}.")
    conn = _rw_db(cfg)
    try:
        try:
            res = climod.resume_account(conn, cfg, aid, full_volume=bool(full_volume))
        except KeyError:
            return _err("no_such_account", f"Unknown account: {aid}.")
        return _ok(id=aid, resumed=True, full_volume=bool(res["full_volume"]), message=_short_msg(res["message"]))
    finally:
        conn.close()


_HOURS_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


def _normalize_posting_hours(raw: Any) -> str | None:
    m = _HOURS_RE.fullmatch(str(raw or ""))
    if not m:
        return None
    h1, m1, h2, m2 = (int(m.group(i)) for i in range(1, 5))
    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
        return None
    if (h1, m1) == (h2, m2):
        return None
    return f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}"


def _read_limits_values(cfg: Config, conn: sqlite3.Connection | None) -> dict[str, Any]:
    settings = cfg.settings if isinstance(cfg.settings, dict) else {}
    raw_hours = settings.get("active_hours")
    if raw_hours is None and cfg.accounts:
        raw_hours = cfg.accounts[0].active_hours
    hours = _normalize_posting_hours(raw_hours) or "09:00-23:00"

    raw_ppd = settings.get("paid_per_day")
    if raw_ppd in (None, "") and cfg.accounts:
        raw_ppd = cfg.accounts[0].paid_per_day
    paid_per_day = 1 if str(raw_ppd).strip() == "1" else 2

    min_gap = float(getattr(cfg, "min_gap_between_posts_min", 15.0))
    disk_cap = float(getattr(cfg, "editable_max_gb", 20.0))
    hold_new = bool(conn is not None and db.kv_get(conn, db.HOLD_NEW_KEY) is not None)
    return {
        "posting_hours": hours,
        "paid_per_day": paid_per_day,
        "min_gap_minutes": int(min_gap) if min_gap.is_integer() else round(min_gap, 2),
        "disk_cap_gb": int(disk_cap) if disk_cap.is_integer() else round(disk_cap, 2),
        "hold_new_clips": hold_new,
    }


def _fresh_marketplaces(conn: sqlite3.Connection) -> list[str]:
    """Marketplaces that start switched off: never set by hand, and nothing was posted by this bot yet (FR6)."""
    if conn.execute("SELECT 1 FROM posts LIMIT 1").fetchone() is not None:
        return []
    return [n for n in fairrules.APP_OFF_BY_DEFAULT if db.kv_get(conn, f"{fairrules.MARKET_PREFIX}{n}") is None]


MARKETPLACE_PLATFORMS: dict[str, tuple[str, ...]] = {
    "clipster": ("instagram", "youtube", "tiktok"),
    "vyro": ("instagram", "youtube", "tiktok"),
    "clipping": ("instagram", "youtube", "tiktok"),
    "tryshoot": ("instagram", "youtube", "tiktok"),
    "contentrewards": ("instagram", "youtube", "tiktok"),
}
LINK_SUPPORTED_MARKETPLACES: frozenset[str] = frozenset({"clipster", "vyro", "contentrewards"})
_LINK_STATE_ORDER: dict[str, int] = {
    "reconnect": 0,
    "not_linked": 1,
    "unknown": 2,
    "linked": 3,
}


def _marketplace_account_state(
    conn: sqlite3.Connection,
    marketplace: str,
    acct: Account,
) -> str:
    """Pure local DB read of an account's link state on one marketplace (never makes a network call)."""
    handle = _clean_handle(getattr(acct, "handle", ""))
    platform = str(getattr(acct, "platform", "") or "").strip().lower()
    if marketplace == "clipster":
        from .submit import clipster as clipstermod

        return clipstermod.account_link_state(conn, handle, platform)
    if marketplace == "vyro":
        from .submit import vyro as vyromod

        return vyromod.account_link_state(conn, handle, platform)
    if marketplace == "contentrewards":
        from .submit import sync_cr as synccrmod

        return synccrmod.account_link_state(conn, handle, platform, account_id=getattr(acct, "id", None))
    return "unknown"


def _marketplace_checked_at(conn: sqlite3.Connection, marketplace: str) -> str | None:
    if marketplace == "clipster":
        from .submit import clipster as clipstermod

        return clipstermod.linked_checked_at(conn)
    if marketplace == "vyro":
        from .submit import vyro as vyromod

        return vyromod.linked_checked_at(conn)
    if marketplace == "contentrewards":
        from .submit import sync_cr as synccrmod

        return synccrmod.linked_checked_at(conn)
    return None


def _marketplace_accounts(conn: sqlite3.Connection, marketplace: str, cfg: Config | None) -> list[dict[str, Any]]:
    if cfg is None:
        return []
    paid = set(MARKETPLACE_PLATFORMS.get(marketplace, ()))
    indexed: list[tuple[int, int, dict[str, Any]]] = []
    for idx, acct in enumerate(getattr(cfg, "accounts", None) or []):
        if not getattr(acct, "active", False):
            continue
        plat = str(getattr(acct, "platform", "") or "").strip().lower()
        if plat not in paid:
            continue
        state = _marketplace_account_state(conn, marketplace, acct)
        indexed.append((
            _LINK_STATE_ORDER.get(state, 2),
            idx,
            {
                "id": str(acct.id),
                "platform": plat,
                "handle": _clean_handle(getattr(acct, "handle", "")),
                "state": state,
            },
        ))
    indexed.sort(key=lambda t: (t[0], t[1]))
    return [item for _, _, item in indexed]


def _marketplace_rows(conn: sqlite3.Connection, cfg: Config | None = None) -> list[dict[str, Any]]:
    off = _fresh_marketplaces(conn)
    rows: list[dict[str, Any]] = []
    for n in MARKETPLACE_ORDER:
        page = payout_pages.PAYOUT_PAGES.get(n)
        rows.append({
            "name": n,
            "new_clips": n not in off and fairrules.marketplace_on(conn, n),
            "mode": approval_policy.mode(conn, n),
            "manual_reason": approval_policy.manual_reason(conn, n),
            "terms_note": approval_policy.terms_note(n),
            "sync_supported": page.sync_supported if page else False,
            "sync_reason": page.sync_reason if page else None,
            "bot_browser_allowed": n not in connections.BOT_BROWSER_FORBIDDEN,
            "link_supported": n in LINK_SUPPORTED_MARKETPLACES,
            "accounts_checked_at": _marketplace_checked_at(conn, n),
            "accounts": _marketplace_accounts(conn, n, cfg),
        })
    return rows


def verb_marketplaces_get(cfg: Config) -> dict[str, Any]:
    """Read-only: which marketplaces get new clips and stored account link states (FR6, LK1). Never makes network calls."""
    if not cfg.db_path.is_file():
        return _ok(marketplaces=_marketplace_rows(_empty_mem_db(), cfg))
    try:
        with _ro_db(cfg.db_path) as conn:
            return _ok(marketplaces=_marketplace_rows(conn if conn is not None else _empty_mem_db(), cfg))
    except sqlite3.OperationalError:
        return _err("db_locked", "Bot database is busy. Try again in a moment.")


def verb_connection_self_confirm(cfg: Config, *, name: str, confirmed: bool) -> dict[str, Any]:
    """Record or clear a person's self-reported connection for a user-browser site such as CLIPPING (SITE-8)."""
    canon = approval_policy.source_key(name)
    if canon not in connections.BOT_BROWSER_FORBIDDEN:
        return _err("invalid_marketplace", f"Self-reported connection is not used for {name}.")
    with closing(db.connect(cfg)) as conn:
        c = connections.confirm_self_reported(conn, cfg, canon, confirmed)
    return _ok(
        connection={
            "marketplace": c.marketplace,
            "status": c.status,
            "detail": c.detail,
            "last_checked_at": c.last_checked_at,
            "last_connected_at": c.last_connected_at,
        }
    )


def verb_marketplaces_set(cfg: Config, *, name: str, new_clips: bool) -> dict[str, Any]:
    """Switch new clips for one marketplace on or off. Posts already out are still tracked and submitted (FR6)."""
    n = approval_policy.source_key(name)
    if n not in MARKETPLACE_ORDER:
        return _err("no_such_marketplace", f"Unknown marketplace: {name}.")
    conn = _rw_db(cfg)
    try:
        for other in _fresh_marketplaces(conn):  # a first choice keeps the others as they were shown
            if other != n:
                fairrules.set_marketplace(conn, other, False)
        fairrules.set_marketplace(conn, n, new_clips)
        log_event(cfg, "appbridge", "info", "marketplace switched", source=n, new_clips=new_clips)
        return _ok(marketplaces=_marketplace_rows(conn, cfg))
    finally:
        conn.close()


def verb_review(cfg: Config, verb: str, ns: Any) -> dict[str, Any]:
    if verb in ("review-approve", "review-mode-set", "review-manual-post", "review-manual-record"):
        if not approvals.desktop_mark():
            return _err("desktop_required", "Use the button in PublikClip for this action.")
    cfg = cfg.with_current_accounts()
    now = datetime.now(timezone.utc)
    if verb == "review-list":
        with _ro_db(cfg.db_path) as conn:
            return _ok(**(approvals.listing(conn, cfg, now) if conn else {"clips": [], "count": 0}))
    with closing(_rw_db(cfg)) as conn:
        try:
            if verb == "review-mode-set":
                canon_name = approval_policy.source_key(ns.name)
                if canon_name not in MARKETPLACE_ORDER:
                    return _err("no_such_marketplace", "Unknown marketplace.")
                if ns.mode != approval_policy.ASK and not approval_policy.terms_note(canon_name) and (
                        reason := approval_policy.manual_reason(conn, canon_name)):
                    return _err("manual_required", reason)
                db.kv_set(conn, f"approval_mode:{canon_name}", ns.mode)
                return _ok(marketplaces=_marketplace_rows(conn, cfg))
            if verb == "review-approve":
                return _ok(**approvals.approve(conn, cfg, now, ns.id, ns.revision))
            if verb == "review-manual-post":
                return _ok(**approvals.manual_post(conn, cfg, now, ns.id, ns.revision))
            if verb == "review-manual-record":
                return _ok(**approvals.manual_record(conn, cfg, now, ns.id, ns.revision, ns.url))
            return _ok(**approvals.skip_or_undo(conn, cfg, now, ns.id, verb == "review-undo"))
        except (ValueError, FileNotFoundError) as e:
            return _err("review_refused", str(e).replace(chr(0x2014), "-"))
        except post_browser.LockBusy:
            return _err("review_busy", "This post is already being recorded.")


def verb_limits_get(cfg: Config) -> dict[str, Any]:
    """Read-only view of bot limits and their valid ranges (AH8)."""
    try:
        with _ro_db(cfg.db_path) as conn:
            vals = _read_limits_values(cfg, conn)
    except sqlite3.OperationalError:
        return _err("db_locked", "Bot database is busy. Try again in a moment.")
    return _ok(**vals, ranges=copy.deepcopy(LIMIT_RANGES))


def _parse_number_in_range(raw: Any, name: str, lo: float, hi: float, *, integer: bool = False) -> float | int:
    if isinstance(raw, bool):
        raise _BadArgs(f"{name} must be a number between {lo} and {hi}.")
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise _BadArgs(f"{name} must be a number between {lo} and {hi}.") from exc
    if not math.isfinite(val):
        raise _BadArgs(f"{name} must be a finite number between {lo} and {hi}.")
    if integer and not val.is_integer():
        raise _BadArgs(f"{name} must be a whole number between {int(lo)} and {int(hi)}.")
    if val < lo or val > hi:
        lo_s = int(lo) if integer else lo
        hi_s = int(hi) if integer else hi
        raise _BadArgs(f"{name} must be between {lo_s} and {hi_s}.")
    if integer:
        return int(val)
    return int(val) if val.is_integer() else round(val, 2)


def verb_limits_set(
    cfg: Config,
    *,
    posting_hours: str | None = None,
    paid_per_day: Any = None,
    min_gap_minutes: Any = None,
    disk_cap_gb: Any = None,
    hold_new_clips: Any = None,
) -> dict[str, Any]:
    """Atomically validate and save bot limits; refuses out-of-range without half-saving (AH8)."""
    yaml_updates: dict[str, Any] = {}
    nested_updates: dict[str, dict[str, Any]] = {}
    hold_val: bool | None = None

    if posting_hours is not None:
        norm = _normalize_posting_hours(posting_hours)
        if norm is None:
            return _err("invalid_limit", "posting_hours must be HH:MM-HH:MM with distinct valid times.")
        yaml_updates["active_hours"] = norm
    if paid_per_day is not None:
        try:
            yaml_updates["paid_per_day"] = _parse_number_in_range(
                paid_per_day,
                "paid_per_day",
                LIMIT_RANGES["paid_per_day"]["min"],
                LIMIT_RANGES["paid_per_day"]["max"],
                integer=True,
            )
        except _BadArgs as e:
            return _err("invalid_limit", str(e))
    if min_gap_minutes is not None:
        try:
            yaml_updates["min_gap_between_posts_min"] = _parse_number_in_range(
                min_gap_minutes,
                "min_gap_minutes",
                LIMIT_RANGES["min_gap_minutes"]["min"],
                LIMIT_RANGES["min_gap_minutes"]["max"],
            )
        except _BadArgs as e:
            return _err("invalid_limit", str(e))
    if disk_cap_gb is not None:
        try:
            cap_val = _parse_number_in_range(
                disk_cap_gb,
                "disk_cap_gb",
                LIMIT_RANGES["disk_cap_gb"]["min"],
                LIMIT_RANGES["disk_cap_gb"]["max"],
            )
        except _BadArgs as e:
            return _err("invalid_limit", str(e))
        yaml_updates["editable_max_gb"] = cap_val
        old_clips = (cfg.settings or {}).get("clips") if isinstance(cfg.settings, dict) else None
        if isinstance(old_clips, dict) and "editable_max_gb" in old_clips:
            nested_updates["clips"] = {"editable_max_gb": cap_val}
    if hold_new_clips is not None:
        try:
            hold_val = _parse_bool(hold_new_clips)
        except _BadArgs as e:
            return _err("invalid_limit", str(e))

    if not yaml_updates and not nested_updates and hold_val is None:
        return _err("bad_args", "Provide at least one limit to update.")

    conn: sqlite3.Connection | None = None
    try:
        if hold_val is not None:
            cfg.home.mkdir(parents=True, exist_ok=True)
            conn = _rw_db(cfg)
            conn.execute("BEGIN IMMEDIATE")
            if hold_val:
                conn.execute(
                    "INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)",
                    (db.HOLD_NEW_KEY, climod.HOLD_NEW_REASON),
                )
            else:
                conn.execute("DELETE FROM kv WHERE key=?", (db.HOLD_NEW_KEY,))

        if yaml_updates or nested_updates:
            cfg.home.mkdir(parents=True, exist_ok=True)
            yaml_set_settings(cfg.accounts_file, yaml_updates, nested_updates or None)

        if conn is not None:
            conn.commit()
    except sqlite3.OperationalError:
        if conn is not None:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        return _err("db_locked", "Bot database is busy. Try again in a moment.")
    except Exception as e:  # noqa: BLE001
        if conn is not None:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        return _err("write_failed", f"Could not save limits: {e}")
    finally:
        if conn is not None:
            conn.close()

    reloaded = load(cfg.home)
    if hold_val is not None:
        log_event(cfg, "loop", "info", "new clips are held" if hold_val else "new clips are not held",
                  reason=climod.HOLD_NEW_REASON if hold_val else "")
    log_event(cfg, "appbridge", "info", "limits updated", yaml=sorted(yaml_updates.keys()), hold_new_clips=hold_val)
    return verb_limits_get(reloaded)


def _adlabel_pid_path(cfg: Config) -> Path:
    return cfg.home / "adlabel-fix.pid"


def _detect_adlabel_running(
    cfg: Config,
    *,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> tuple[bool, int | None]:
    pid_path = _adlabel_pid_path(cfg)
    if not pid_path.is_file():
        return False, None
    try:
        rec = json.loads(pid_path.read_text(encoding="utf-8"))
        pid = int(rec.get("pid") or 0)
    except Exception:  # noqa: BLE001
        return False, None
    if pid <= 0:
        return False, None
    fn = procs or remote.list_processes
    try:
        plist = fn()
    except Exception:  # noqa: BLE001
        plist = None
    if plist is not None:
        by_pid = {int(p): str(c or "") for p, c in plist}
        cmd = by_pid.get(pid, "")
        if "adlabel" in cmd and "backfill" in cmd:
            return True, pid
        return False, None
    return (_pid_alive(pid), pid) if _pid_alive(pid) else (False, None)


AD_LABEL_RUN_MAX = 5  # AH9: one press in the app changes at most five posts


def verb_adlabel_status(
    cfg: Config,
    *,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> dict[str, Any]:
    """Read-only counts of published paid posts with, without, and unknown ad label (AH9)."""
    from . import adlabel, disclosure

    by_platform: dict[str, dict[str, int]] = {
        name: {"with_label": 0, "without_label": 0, "unknown": 0}
        for name in ("instagram", "tiktok", "youtube")
    }
    try:
        with _ro_db(cfg.db_path) as conn:
            if conn is not None and _table_exists(conn, "posts") and _table_exists(conn, "campaigns"):
                for row in adlabel._published(conn):
                    plat = str(row["platform"] or "").strip().lower() or "unknown"
                    bucket = by_platform.setdefault(plat, {"with_label": 0, "without_label": 0, "unknown": 0})
                    if adlabel._confirmed(conn, row):
                        bucket["with_label"] += 1
                    else:
                        stored = adlabel.stored_text(conn, row)
                        if stored is None:
                            bucket["unknown"] += 1
                        elif disclosure.holds_tag(stored[0]):
                            bucket["with_label"] += 1
                        else:
                            bucket["without_label"] += 1
    except sqlite3.OperationalError:
        return _err("db_locked", "Bot database is busy. Try again in a moment.")

    with_label = sum(v["with_label"] for v in by_platform.values())
    without_label = sum(v["without_label"] for v in by_platform.values())
    unknown = sum(v["unknown"] for v in by_platform.values())
    running, pid = _detect_adlabel_running(cfg, procs=procs)
    return _ok(
        with_label=with_label,
        without_label=without_label,
        unknown=unknown,
        total=with_label + without_label + unknown,
        by_platform=by_platform,
        running=running,
        pid=pid,
        limit_max=AD_LABEL_RUN_MAX,
    )


def verb_adlabel_fix(
    cfg: Config,
    *,
    limit: Any = None,
    dry_run: bool = False,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
    spawner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Start ad label backfill in the background (or preview synchronously with dry_run) (AH9)."""
    from . import adlabel

    if limit is None:
        lim = AD_LABEL_RUN_MAX
    else:
        try:
            lim = int(_parse_number_in_range(limit, "limit", 1, AD_LABEL_RUN_MAX, integer=True))
        except _BadArgs as e:
            return _err("invalid_limit", str(e))

    if dry_run:
        try:
            with _ro_db(cfg.db_path) as conn:
                if conn is None:
                    return _ok(dry_run=True, started=False, limit=lim, rows=[])
                rows = adlabel.backfill(conn, cfg, dry_run=True, limit=lim)
                return _ok(dry_run=True, started=False, limit=lim, rows=rows)
        except sqlite3.OperationalError:
            return _err("db_locked", "Bot database is busy. Try again in a moment.")

    if cfg.paused:
        return _err("bot_paused", "The bot is paused. Resume it before running ad label backfill.")

    running, pid = _detect_adlabel_running(cfg, procs=procs)
    if running:
        return _ok(started=False, already_running=True, running=True, pid=pid, limit=lim)

    cfg.ensure_dirs()
    home_res = str(cfg.home.expanduser().resolve())
    cmd = [sys.executable, "-m", "autoclip", "--home", home_res, "adlabel", "backfill", "--limit", str(lim)]
    env = {**os.environ, "AUTOCLIP_HOME": home_res}
    log_path = cfg.logs_dir / "adlabel-backfill.log"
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
        return _err("start_failed", f"Could not start ad label backfill: {e}")

    new_pid = int(getattr(proc, "pid", 0) or 0)
    if new_pid > 0:
        _atomic_write(
            _adlabel_pid_path(cfg),
            json.dumps({"pid": new_pid, "started_at": iso(), "limit": lim, "cmd": cmd}) + "\n",
        )
    log_event(cfg, "appbridge", "info", "adlabel backfill started", pid=new_pid, limit=lim)
    return _ok(started=True, already_running=False, running=True, pid=new_pid or None, limit=lim)


def verb_appeal_draft_set(
    cfg: Config,
    *,
    appeal_id: str,
    text: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Edit an appeal draft (<= 500 chars) only before sending (AH10)."""
    aid = str(appeal_id or "").strip()
    if not aid:
        return _err("bad_args", "Appeal submission id is required.")
    raw = str(text if text is not None else "").replace("\r\n", "\n").replace("\r", "\n")
    if any((ord(ch) < 32 and ch != "\n") or ord(ch) == 127 for ch in raw):
        return _err("invalid_draft", "Appeal draft contains unsupported control characters.")
    clean = raw.strip()
    if not clean:
        return _err("invalid_draft", "Appeal draft cannot be empty.")
    if len(clean) > appeal.DRAFT_MAX_CHARS:
        return _err(
            "draft_too_long",
            f"Appeal draft must be at most {appeal.DRAFT_MAX_CHARS} characters (got {len(clean)}).",
        )
    if not cfg.db_path.is_file():
        return _err("no_such_appeal", f"Unknown appeal: {aid}.")

    now_dt = now or datetime.now(timezone.utc)
    conn = _rw_db(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = _find_appeal_row(conn, aid)
        if row is None:
            conn.rollback()
            return _err("no_such_appeal", f"Unknown appeal: {aid}.")
        state = str(row["state"] or "")
        sub_id = str(row["submission_id"])
        stale_lock = None
        if row["send_claimed"] or state == "sending":
            lock = appeal._send_lock(cfg, sub_id)
            if not lock.try_acquire():
                conn.rollback()
                return {**_err("send_in_progress", appeal.SEND_IN_PROGRESS_ERROR), "reason": "send_in_progress"}
            stale_lock = lock
        try:
            already_tried = (
                state in appeal.ATTEMPTED_OR_FINAL_STATES
                or bool(row["send_attempted_at"])
                or bool(row["sent_at"])
            )
            if already_tried:
                conn.rollback()
                return _err("appeal_already_sent", "This appeal has already been sent and its draft cannot be edited.")
            conn.execute(
                """UPDATE appeals
                   SET draft=?, draft_revision=draft_revision+(draft IS NOT ?), send_claimed=0, updated_at=?
                   WHERE submission_id=?""",
                (clean, clean, iso(now_dt), sub_id),
            )
            fresh = _find_appeal_row(conn, sub_id)
            conn.commit()
        finally:
            if stale_lock is not None:
                stale_lock.release()
        log_event(cfg, "appbridge", "info", "appeal draft updated", submission_id=sub_id, length=len(clean))
        return _ok(
            appeal=_serialize_appeal_row(
                conn, fresh, now_dt, cfg.appeals_dir.resolve(), appeal.get_settings(cfg).mode,
            ) if fresh is not None else None,
            draft_revision=int(fresh["draft_revision"]) if fresh is not None else None,
            max_chars=appeal.DRAFT_MAX_CHARS,
        )
    except sqlite3.OperationalError:
        try:
            if conn.in_transaction:
                conn.rollback()
        except sqlite3.Error:
            pass
        return _err("db_locked", "Bot database is busy. Try again in a moment.")
    finally:
        conn.close()


def _empty_mem_db() -> sqlite3.Connection:
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    mem.executescript(db.SCHEMA)
    return mem


def verb_source_check(cfg: Config, *, url: str) -> dict[str, Any]:
    """Check immediately if a source URL (Twitch, Kick, YouTube, Drive, Dropbox, Frame.io, direct, local) is usable (TV9)."""
    del cfg
    from . import vod

    raw = str(url or "").strip()
    if not raw or _has_control_chars(raw):
        return _err("bad_args", "A valid source URL is required.")
    res = vod.check_source_url(raw)
    if not res.ok:
        return {**_err(res.code or "unsupported", res.reason), "check": res.to_dict()}
    return _ok(check=res.to_dict(), url=res.canonical_url, platform=res.platform, kind=res.kind, message=res.reason)


def verb_source_add(cfg: Config, *, campaign_id: str, url: str) -> dict[str, Any]:
    """Check a source URL immediately and add it to `settings.research.allowed_sources[campaign_id]` when usable (TV9)."""
    from . import vod

    cid = str(campaign_id or "").strip()
    raw = str(url or "").strip()
    if not cid or _has_control_chars(cid):
        return _err("bad_args", "A valid campaign id is required.")
    if not raw or _has_control_chars(raw):
        return _err("bad_args", "A valid source URL is required.")
    res = vod.check_source_url(raw)
    if not res.ok:
        return {**_err(res.code or "unsupported", res.reason), "check": res.to_dict()}
    cfg.home.mkdir(parents=True, exist_ok=True)
    updated = yaml_update_allowed_sources(cfg.accounts_file, cid, add_url=res.canonical_url)
    return _ok(
        campaign_id=cid,
        url=res.canonical_url,
        sources=updated,
        check=res.to_dict(),
        message=f"Added usable source to {cid}: {res.reason}",
    )


def verb_source_remove(cfg: Config, *, campaign_id: str, url: str) -> dict[str, Any]:
    """Remove a user-added source URL from `settings.research.allowed_sources[campaign_id]` (TV9)."""
    from . import vod

    cid = str(campaign_id or "").strip()
    raw = str(url or "").strip()
    if not cid or _has_control_chars(cid):
        return _err("bad_args", "A valid campaign id is required.")
    if not raw or _has_control_chars(raw):
        return _err("bad_args", "A valid source URL is required.")
    canon = vod.canonical_url(raw) or raw
    cfg.home.mkdir(parents=True, exist_ok=True)
    updated = yaml_update_allowed_sources(cfg.accounts_file, cid, remove_url=raw)
    if canon != raw:
        updated = yaml_update_allowed_sources(cfg.accounts_file, cid, remove_url=canon)
    return _ok(campaign_id=cid, url=canon, sources=updated)


def verb_clean_preview(cfg: Config) -> dict[str, Any]:
    """Read-only preview of what `autoclip clean` would remove (AH11)."""
    from . import janitor

    try:
        with _ro_db(cfg.db_path) as conn:
            if conn is None:
                mem = _empty_mem_db()
                try:
                    res = janitor.sweep(mem, cfg, dry_run=True)
                finally:
                    mem.close()
            else:
                res = janitor.sweep(conn, cfg, dry_run=True)
    except sqlite3.OperationalError:
        return _err("db_locked", "Bot database is busy. Try again in a moment.")
    return _ok(
        dry_run=True,
        file_count=len(res.get("deleted") or []),
        freed_bytes=int(res.get("freed_bytes") or 0),
        errors=list(res.get("errors") or []),
    )


def verb_clean_run(cfg: Config) -> dict[str, Any]:
    """Delete spent files via janitor.sweep (AH11)."""
    from . import janitor

    if cfg.db_path.is_file():
        conn = _rw_db(cfg)
        try:
            res = janitor.sweep(conn, cfg, dry_run=False)
        finally:
            conn.close()
    else:
        mem = _empty_mem_db()
        try:
            res = janitor.sweep(mem, cfg, dry_run=False)
        finally:
            mem.close()
    return _ok(
        dry_run=False,
        file_count=len(res.get("deleted") or []),
        freed_bytes=int(res.get("freed_bytes") or 0),
        errors=list(res.get("errors") or []),
    )


_WIPE_HOME_ITEMS: tuple[str, ...] = (
    "state.db",
    "state.db-wal",
    "state.db-shm",
    "accounts.yaml",
    ".accounts.yaml.lock",
    "accounts.yaml.lock",
    "accounts.yaml.bak",
    "PAUSE",
    "bot.pid",
    "loop.lock",
    "adlabel-fix.pid",
    "profiles",
    "logs",
    "evidence",
    "appeals",
    "locks",
    "remote",
    "signin",
    "signin_sessions",
    "research",
)
_WIPE_DATA_SUBDIRS: tuple[str, ...] = ("sources", "clips", "clip_jobs")
_WIPE_APP_ITEMS: tuple[str, ...] = (
    "secrets.json",
    "publik.json",
    "publik-status.json",
    "instagram.json",
    "app-settings.json",
    "onboarded",
    "llm-cache",
)
# What the app downloads or builds to run. It holds nothing personal, and the open app needs it.
_WIPE_APP_PARTS: frozenset[str] = frozenset(
    {"models", "bin", "env", "env-autoclip", "pycache", ".pipeline_deps_synced", ".autoclip_deps_synced"}
)


def _os_reason(e: OSError) -> str:
    """The system's own words without the file path they carry."""
    return str(e.strerror or type(e).__name__)


def _wipe_label(path: Path, root: Path) -> str:
    return (Path(root.name) / path.relative_to(root)).as_posix()


def _wipe_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _remove_owned_path(
    target: Path,
    root: Path,
    removed: list[str],
    stayed: list[dict[str, str]],
) -> bool:
    shown = _wipe_label(target, root)
    if not (target.exists() or target.is_symlink()):
        return True
    try:
        root_res = root.resolve()
        if _wipe_link(target) or _wipe_link(root):
            stayed.append({"path": shown, "reason": "skipped symlink"})
            return False
        target_res = target.resolve()
        if root_res not in target_res.parents:
            stayed.append({"path": shown, "reason": "outside app folder"})
            return False
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        removed.append(shown)
        return True
    except OSError as e:
        stayed.append({"path": shown, "reason": _os_reason(e)})
        return False


def _wipe_entries(path: Path, root: Path, stayed: list[dict[str, str]]) -> list[Path]:
    if _wipe_link(path):
        stayed.append({"path": _wipe_label(path, root), "reason": "skipped symlink"})
        return []
    try:
        return sorted(path.iterdir(), key=lambda p: p.name)
    except FileNotFoundError:
        return []
    except OSError as e:
        stayed.append({"path": _wipe_label(path, root), "reason": _os_reason(e)})
        return []


def _wipe_media(
    cfg: Config, root: Path, paths: dict[str, set[Path]], removed: list[str], stayed: list[dict[str, str]]
) -> bool:
    from .janitor import _clip_files

    done = True
    owner = os.path.normcase(str(cfg.home.resolve()))
    owned = {**paths, "clips": {Path(f) for p in paths["clips"] for f in _clip_files(str(p))}}
    for name in _WIPE_DATA_SUBDIRS:
        folder = root / name
        emptied: set[Path] = set()
        pending = _wipe_entries(folder, root, stayed)
        while pending:
            entry = pending.pop()
            if _wipe_link(entry):
                stayed.append({"path": _wipe_label(entry, root), "reason": "skipped symlink"})
                continue
            if entry.is_dir():
                marker = entry / BOT_WORK_MARKER
                if name == "clip_jobs" and entry.parent == folder and marker.is_file() and not _wipe_link(marker):
                    try:
                        if os.path.normcase(marker.read_text(encoding="utf-8")) == owner:
                            done = _remove_owned_path(entry, root, removed, stayed) and done
                            continue
                    except (OSError, ValueError):
                        pass
                children = _wipe_entries(entry, root, stayed)
                if children:
                    pending.extend(children)
                else:
                    stayed.append({"path": _wipe_label(entry, root), "reason": "not made by this app"})
                continue
            if entry.absolute() in owned[name] and entry.is_file():
                done = _remove_owned_path(entry, root, removed, stayed) and done
                emptied.add(entry.parent)
            else:
                stayed.append({"path": _wipe_label(entry, root), "reason": "not made by this app"})
        for parent in emptied:
            while parent != folder and folder in parent.parents:
                try:
                    parent.rmdir()  # only an empty folder goes
                except OSError:
                    break
                parent = parent.parent
    return done


def verb_wipe(
    cfg: Config,
    *,
    confirm: str | None = None,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> dict[str, Any]:
    """Stop the bot and remove only data, logins, jobs, and saved keys made by this app (AH12)."""
    if str(confirm or "") != "DELETE":
        return _err("confirm_required", "Type DELETE to confirm wiping local data.")

    stayed: list[dict[str, str]] = []
    removed: list[str] = []

    stop_res = verb_bot_stop(cfg, procs=procs)
    if not stop_res.get("ok") or stop_res.get("running"):
        return _err("stop_failed", str(stop_res.get("error") or "Could not stop the bot."))

    ad_running, ad_pid = _detect_adlabel_running(cfg, procs=procs)
    if ad_running and ad_pid:
        for force in (False, True):  # Windows never ends a task without a window unless it is forced
            try:
                _terminate_pid(ad_pid, force=force)
            except (OSError, subprocess.SubprocessError):
                return _err("stop_failed", "Could not stop the ad label task.")
            until = time.monotonic() + 2.0
            while _pid_running(ad_pid) and time.monotonic() < until:
                time.sleep(0.1)
            if not _pid_running(ad_pid):
                break
        else:
            return _err("stop_failed", "Could not stop the ad label task.")

    if _wipe_link(cfg.db_path):
        return _err("foreign_data", "Could not verify which files the bot owns.")
    paths: dict[str, set[Path]] = {name: set() for name in _WIPE_DATA_SUBDIRS}
    owned_jobs: set[str] = set()
    try:
        with _ro_db(cfg.db_path) as conn:
            if conn is not None:
                for name in ("sources", "clips"):
                    paths[name] = {
                        Path(row["path"]).expanduser().absolute()
                        for row in conn.execute(f"SELECT path FROM {name}") if row["path"]
                    }
                owned_jobs = db.bot_job_ids(conn)
                for row in conn.execute("SELECT * FROM clips"):
                    job_id, _ = appdata._clip_job(dict(row))
                    if job_id:
                        owned_jobs.add(job_id)
    except sqlite3.Error:
        return _err("db_locked", "Could not read which files the bot owns. Try again.")

    home_dir = cfg.home.expanduser().absolute()
    data_dir = (cfg.data_dir or cfg.home).expanduser().absolute()
    env_app = os.environ.get("PUBLIKCLIP_HOME")
    if env_app:
        app_home = Path(os.path.expandvars(env_app)).expanduser().absolute()
    else:
        app_home = resolve_publikclip_home(cfg).absolute()
    explicit_app = bool(env_app or cfg.publikclip_home or (cfg.settings or {}).get("publikclip_home"))
    from .janitor import foreign_jobs_reason

    roots = {home_dir: set(_WIPE_HOME_ITEMS)}
    roots.setdefault(data_dir, set())
    jobs = app_home / "jobs"
    foreign_jobs = bool(foreign_jobs_reason(cfg, app_home))
    if explicit_app:
        app_items = roots.setdefault(app_home, set())
        if not foreign_jobs:
            app_items.update(_WIPE_APP_ITEMS)
    media_done = True
    if (explicit_app or owned_jobs) and not _wipe_link(app_home):
        for entry in _wipe_entries(jobs, app_home, stayed):
            if entry.name in owned_jobs and not foreign_jobs and entry.is_dir():
                media_done = _remove_owned_path(entry, app_home, removed, stayed) and media_done
            else:
                stayed.append({"path": _wipe_label(entry, app_home), "reason": "not made by this bot"})

    for root in dict.fromkeys((home_dir, data_dir)):
        if not _wipe_link(root):
            media_done = _wipe_media(cfg, root, paths, removed, stayed) and media_done

    for root, app_items in roots.items():
        entries = _wipe_entries(root, root, stayed)
        if _wipe_link(root):
            continue
        has_media = root in (home_dir, data_dir)
        for entry in entries:
            if entry.name in app_items:
                keep_for_retry = root == home_dir and not media_done and (
                    entry.name.startswith("state.db") or entry.name == "accounts.yaml"
                )
                if keep_for_retry:
                    stayed.append({"path": _wipe_label(entry, root), "reason": "needed to retry deleting bot files"})
                else:
                    _remove_owned_path(entry, root, removed, stayed)
            elif (not has_media or entry.name not in _WIPE_DATA_SUBDIRS) and (entry != jobs or not explicit_app):
                part = root == app_home and entry.name in _WIPE_APP_PARTS and not _wipe_link(entry)
                reason = "part of the app" if part else "not made by this app"
                if root == app_home and entry.name.startswith("db.sqlite3"):
                    reason = "Studio work, delete it in Studio"
                stayed.append({"path": _wipe_label(entry, root), "reason": reason})

    return _ok(
        bot_stopped=True,
        removed=removed,
        removed_count=len(removed),
        stayed=stayed,
        stayed_count=len(stayed),
    )


# ---- Views list & gentle read-only refresh (VW1-VW9) ---------------------------------------------------------

VIEWS_LIST_DEFAULT_LIMIT = 200
VIEWS_LIST_MAX_LIMIT = 500
VIEWS_SORTS = ("newest", "views", "earnings", "account", "likes", "engagement")


def _views_refresh_state_path(cfg: Config) -> Path:
    return cfg.home / "views-refresh.json"


def _views_refresh_lock_path(cfg: Config) -> Path:
    return cfg.home / "views-refresh.lock"


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _blank_views_refresh_state() -> dict[str, Any]:
    return {
        "run_id": None,
        "pid": None,
        "running": False,
        "account": None,
        "started_at": None,
        "updated_at": None,
        "finished_at": None,
        "total": 0,
        "checked": 0,
        "updated": 0,
        "skipped_fresh": 0,
        "failed": 0,
        "offline": 0,
        "stopped_reason": None,
        "message": None,
        "results": {},
    }


def _views_pid_running(
    pid: int,
    *,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> bool:
    if pid <= 0:
        return False
    fn = procs or remote.list_processes
    try:
        plist = fn()
    except Exception:  # noqa: BLE001
        plist = None
    if plist is not None:
        by_pid = {int(p): str(c or "") for p, c in plist}
        cmd = by_pid.get(pid, "")
        return "_views_refresh_worker" in cmd
    return _pid_alive(pid)


def _read_views_refresh_state(
    cfg: Config,
    *,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> dict[str, Any]:
    state = _blank_views_refresh_state()
    state_path = _views_refresh_state_path(cfg)
    if state_path.is_file():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                state.update(raw)
        except Exception:  # noqa: BLE001
            pass
    if state.get("running"):
        pid = int(state.get("pid") or 0)
        if pid > 0 and not _views_pid_running(pid, procs=procs):
            state["running"] = False
            state["finished_at"] = state.get("finished_at") or iso()
            if not state.get("stopped_reason") and state.get("checked", 0) < state.get("total", 0):
                state["stopped_reason"] = "interrupted"
                state["message"] = state.get("message") or "Refresh stopped before finishing."
            try:
                _write_json_atomic(state_path, state)
            except OSError:
                pass
            try:
                _views_refresh_lock_path(cfg).unlink(missing_ok=True)
            except OSError:
                pass
    return state


def _acquire_views_lock(
    cfg: Config,
    run_id: str,
    *,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> bool:
    """Atomically claim views-refresh.lock (VW4). Returns False if another live refresh owns it."""
    lock_path = _views_refresh_lock_path(cfg)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"run_id": run_id, "pid": 0, "started_at": iso()}) + "\n"
    for attempt in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, payload.encode("utf-8"))
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            try:
                rec = json.loads(lock_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                rec = {}
            old_pid = int(rec.get("pid") or 0)
            if old_pid > 0 and _views_pid_running(old_pid, procs=procs):
                return False
            if old_pid == 0:
                started = rec.get("started_at")
                try:
                    if started:
                        age = (datetime.now(timezone.utc) - datetime.fromisoformat(str(started).replace("Z", "+00:00"))).total_seconds()
                    else:  # created by the other press, its record not written yet
                        age = time.time() - lock_path.stat().st_mtime
                    if age < 5.0:
                        return False
                except Exception:  # noqa: BLE001
                    pass
            if attempt == 0:
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    return False
    return False


def _views_sort_key(row: dict[str, Any], sort: str) -> tuple[Any, ...]:
    posted = str(row.get("posted_at") or "")
    pid = int(row.get("id") or 0)
    ts = float("-inf")
    if posted:
        try:
            dt = datetime.fromisoformat(posted.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
        except ValueError:
            ts = float("-inf")
    if sort == "views":
        v = row.get("views")
        return (v is None, -(int(v) if v is not None else 0), -ts, -pid)
    if sort == "earnings":
        e = row.get("earned_usd")
        return (e is None, -(float(e) if e is not None else 0.0), -ts, -pid)
    if sort == "likes":
        lk = row.get("likes")
        v = row.get("views")
        return (lk is None, -(int(lk) if lk is not None else 0), v is None, -(int(v) if v is not None else 0), -ts, -pid)
    if sort == "engagement":
        ep = row.get("engagement_pct")
        v = row.get("views")
        return (ep is None, -(float(ep) if ep is not None else 0.0), v is None, -(int(v) if v is not None else 0), -ts, -pid)
    if sort == "account":
        return (
            str(row.get("account") or "").lower(),
            str(row.get("platform") or "").lower(),
            posted == "",
            -ts,
            -pid,
        )
    return (posted == "", -ts, -pid)


def verb_views_list(
    cfg: Config,
    *,
    account: str | None = None,
    offset: Any = 0,
    limit: Any = VIEWS_LIST_DEFAULT_LIMIT,
    sort: str | None = "newest",
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> dict[str, Any]:
    """Paged list of every online post across every account with views, deltas, likes, truthful earnings,
    per-account totals and grand totals (VW1-VW3, VW8, VW9)."""
    from . import payout as payout_mod

    try:
        off = int(_parse_number_in_range(0 if offset is None else offset, "offset", 0, 1_000_000, integer=True))
    except _BadArgs as e:
        return _err("bad_args", str(e))
    try:
        lim = int(
            _parse_number_in_range(
                VIEWS_LIST_DEFAULT_LIMIT if limit is None else limit,
                "limit",
                1,
                VIEWS_LIST_MAX_LIMIT,
                integer=True,
            )
        )
    except _BadArgs as e:
        return _err("bad_args", str(e))
    sort_by = str(sort or "newest").strip().lower()
    if sort_by not in VIEWS_SORTS:
        return _err("bad_args", f"Invalid sort {sort!r}. Expected one of: {', '.join(VIEWS_SORTS)}.")
    acct_filter = str(account).strip() if account is not None and str(account).strip() else None

    handle_by_acct = {a.id: a.handle for a in (cfg.accounts or [])}
    plat_by_acct = {a.id: a.platform for a in (cfg.accounts or [])}

    all_rows: list[dict[str, Any]] = []
    try:
        with _ro_db(cfg.db_path) as conn:
            if conn is not None:
                snap = appdata.snapshot(conn)
                try:
                    d = appdata._Data(snap)
                    for p in d.posts or []:
                        url = str(p.get("post_url") or "").strip()
                        if not url:
                            continue
                        rec = appdata.post_record(d, p)
                        m_stat = str(rec.get("market_status") or "").lower()
                        p_stat = str(rec.get("payout_status") or "").lower()
                        s_stat = str(rec.get("submission") or "").lower()
                        excluded = (
                            bool(rec.get("warmup"))
                            or bool(rec.get("unpaid"))
                            or m_stat in ("rejected", "missing_on_cr")
                            or s_stat == "rejected"
                        )
                        settled = (
                            m_stat == "approved"
                            or p_stat in ("paid", "complete", "completed")
                            or (rec.get("net_usd") or 0) > 0
                            or (rec.get("paid_usd") or 0) > 0
                        )
                        earned = payout_mod.post_earned_usd(
                            paid_usd=rec.get("paid_usd"),
                            net_usd=rec.get("net_usd"),
                            est_payable_usd=rec.get("est_payable_usd"),
                            est_usd=rec.get("est_usd"),
                            need=rec.get("need"),
                            settled=settled,
                            excluded=excluded,
                            engagement_status=rec.get("engagement_status"),
                        )
                        all_rows.append(
                            {
                                "id": rec["id"],
                                "account": rec["account"],
                                "handle": handle_by_acct.get(rec["account"]) or rec["account"],
                                "platform": rec["platform"],
                                "title": rec["title"],
                                "campaign": rec["campaign"],
                                "campaign_key": rec["campaign_key"],
                                "warmup": bool(rec["warmup"]),
                                "unpaid": bool(rec["unpaid"]),
                                "url": rec["url"],
                                "status": rec["status"],
                                "posted_at": rec["posted_at"],
                                "views": rec["views"],
                                "views_at": rec["views_at"],
                                "prev_views": rec["prev_views"],
                                "views_delta": rec["views_delta"],
                                "likes": rec["likes"],
                                "comments": rec.get("comments"),
                                "engagement_pct": rec.get("engagement_pct"),
                                "engagement_likes_only": bool(rec.get("engagement_likes_only")),
                                "min_engagement_pct": rec.get("min_engagement_pct"),
                                "min_engagement_source": rec.get("min_engagement_source"),
                                "engagement_status": rec.get("engagement_status") or "unknown",
                                "offline": bool(rec["offline"]),
                                "read_error": rec["read_error"],
                                "read_at": rec["read_at"],
                                "need": rec["need"],
                                "est_usd": rec["est_usd"],
                                "est_payable_usd": rec["est_payable_usd"],
                                "net_usd": rec["net_usd"],
                                "paid_usd": rec["paid_usd"],
                                "earned_usd": earned,
                                "market_status": rec["market_status"],
                                "payout_status": rec["payout_status"],
                                "submission": rec["submission"],
                                "rejection_note": rec["rejection_note"],
                                "thumb_url": rec["thumb_url"],
                            }
                        )
                finally:
                    snap.close()
    except sqlite3.OperationalError:
        return _err("db_locked", "Bot database is busy. Try again in a moment.")

    acct_buckets: dict[str, list[dict[str, Any]]] = {}
    for a in cfg.accounts or []:
        acct_buckets.setdefault(a.id, [])
    for r in all_rows:
        acct_buckets.setdefault(r["account"], []).append(r)

    def _summarize(rows_in: list[dict[str, Any]]) -> dict[str, Any]:
        views_vals = [int(r["views"]) for r in rows_in if r["views"] is not None]
        earn_vals = [float(r["earned_usd"]) for r in rows_in if r["earned_usd"] is not None]
        times = [str(r["views_at"]) for r in rows_in if r.get("views_at")]
        return {
            "posts": len(rows_in),
            "views_read": len(views_vals),
            "views": sum(views_vals),
            "views_at": max(times) if times else None,
            "earnings_usd": round(sum(earn_vals), 2),
        }

    accounts_out: list[dict[str, Any]] = []
    for aid in sorted(acct_buckets.keys(), key=lambda x: x.lower()):
        bucket = acct_buckets[aid]
        plat = plat_by_acct.get(aid) or (bucket[0]["platform"] if bucket else "")
        accounts_out.append(
            {
                "account": aid,
                "handle": handle_by_acct.get(aid) or aid,
                "platform": plat,
                **_summarize(bucket),
            }
        )

    matched = [r for r in all_rows if r["account"] == acct_filter] if acct_filter else list(all_rows)
    matched.sort(key=lambda r: _views_sort_key(r, sort_by))
    totals = _summarize(matched)
    page = matched[off : off + lim]
    has_more = (off + len(page)) < len(matched)
    refresh = _read_views_refresh_state(cfg, procs=procs)

    return _ok(
        posts=page,
        total=len(matched),
        offset=off,
        limit=lim,
        has_more=has_more,
        sort=sort_by,
        account=acct_filter,
        accounts=accounts_out,
        totals=totals,
        refresh=refresh,
    )


def verb_views_refresh_status(
    cfg: Config,
    *,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> dict[str, Any]:
    """Return current or latest views refresh progress (VW4-VW7)."""
    return _ok(**_read_views_refresh_state(cfg, procs=procs))


def verb_views_refresh(
    cfg: Config,
    *,
    account: str | None = None,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
    spawner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Start a gentle read-only views refresh in the background; deduplicated so pressing twice never starts two (VW4)."""
    acct_filter = str(account).strip() if account is not None and str(account).strip() else None

    current = _read_views_refresh_state(cfg, procs=procs)
    if current.get("running"):
        return _ok(started=False, already_running=True, **current)

    run_id = uuid.uuid4().hex[:12]
    if not _acquire_views_lock(cfg, run_id, procs=procs):
        latest = _read_views_refresh_state(cfg, procs=procs)
        for _ in range(40):  # the other press holds the lock and writes its progress file next
            if latest.get("running"):
                break
            time.sleep(0.05)
            latest = _read_views_refresh_state(cfg, procs=procs)
        return _ok(started=False, already_running=bool(latest.get("running")), **latest)

    cfg.ensure_dirs()
    home_res = str(cfg.home.expanduser().resolve())
    now_iso = iso()
    initial = {
        **_blank_views_refresh_state(),
        "run_id": run_id,
        "running": True,
        "account": acct_filter,
        "started_at": now_iso,
        "updated_at": now_iso,
    }
    _write_json_atomic(_views_refresh_state_path(cfg), initial)

    cmd = [
        sys.executable,
        "-m",
        "autoclip.appbridge",
        "_views_refresh_worker",
        "--home",
        home_res,
        "--run-id",
        run_id,
    ]
    if acct_filter:
        cmd.extend(["--account", acct_filter])

    env = {**os.environ, "AUTOCLIP_HOME": home_res}
    log_path = cfg.logs_dir / "views-refresh.log"
    try:
        if spawner is not None:
            proc = spawner(cmd, env=env)
        else:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_file = open(log_path, "ab")
            try:
                kwargs: dict[str, Any] = {
                    "stdin": subprocess.DEVNULL,
                    "stdout": log_file,
                    "stderr": subprocess.STDOUT,
                    "env": env,
                    "close_fds": True,
                }
                if os.name == "nt":
                    kwargs["creationflags"] = (
                        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                        | getattr(subprocess, "DETACHED_PROCESS", 0)
                        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    )
                else:
                    kwargs["start_new_session"] = True
                proc = subprocess.Popen(cmd, **kwargs)
            finally:
                log_file.close()
        new_pid = int(getattr(proc, "pid", 0) or 0)
    except Exception as e:  # noqa: BLE001
        initial["running"] = False
        initial["finished_at"] = iso()
        initial["stopped_reason"] = "spawn_failed"
        initial["message"] = f"Could not start refresh: {e}"
        try:
            _write_json_atomic(_views_refresh_state_path(cfg), initial)
        except OSError:
            pass
        try:
            _views_refresh_lock_path(cfg).unlink(missing_ok=True)
        except OSError:
            pass
        return _err("spawn_failed", f"Could not start refresh: {e}")

    initial["pid"] = new_pid
    _write_json_atomic(_views_refresh_state_path(cfg), initial)
    try:
        _write_json_atomic(_views_refresh_lock_path(cfg), {"run_id": run_id, "pid": new_pid, "started_at": now_iso})
    except OSError:
        pass
    log_event(cfg, "appbridge", "info", "views refresh started", run_id=run_id, pid=new_pid, account=acct_filter)
    return _ok(started=True, already_running=False, **initial)


def _run_views_refresh_worker(home: Path, run_id: str, *, account: str | None = None) -> int:
    """Detached worker executing track.refresh_views and writing atomic progress to views-refresh.json."""
    from . import track as track_mod

    cfg = load(home)
    state_path = _views_refresh_state_path(cfg)
    lock_path = _views_refresh_lock_path(cfg)
    my_pid = os.getpid()
    conn: sqlite3.Connection | None = None
    last_state: dict[str, Any] = {
        **_blank_views_refresh_state(),
        "run_id": run_id,
        "pid": my_pid,
        "running": True,
        "account": account or None,
        "started_at": iso(),
        "updated_at": iso(),
    }

    def _on_progress(st: dict[str, Any]) -> None:
        nonlocal last_state
        last_state = {**st, "run_id": run_id, "pid": my_pid}
        try:
            _write_json_atomic(state_path, last_state)
        except OSError:
            pass

    try:
        _write_json_atomic(lock_path, {"run_id": run_id, "pid": my_pid, "started_at": last_state["started_at"]})
        _write_json_atomic(state_path, last_state)
        conn = db.connect(cfg)
        track_mod.refresh_views(conn, cfg, account=account or None, on_progress=_on_progress)
        return 0
    except Exception as e:  # noqa: BLE001
        last_state["running"] = False
        last_state["finished_at"] = iso()
        last_state["updated_at"] = last_state["finished_at"]
        last_state["stopped_reason"] = "error"
        last_state["message"] = f"Refresh could not finish: {type(e).__name__}"
        try:
            _write_json_atomic(state_path, last_state)
        except OSError:
            pass
        log_event(cfg, "appbridge", "error", "views refresh worker error", run_id=run_id, error=repr(e))
        return 1
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        if last_state.get("running"):
            last_state["running"] = False
            last_state["finished_at"] = last_state.get("finished_at") or iso()
            try:
                _write_json_atomic(state_path, last_state)
            except OSError:
                pass
        try:
            if lock_path.is_file():
                rec = json.loads(lock_path.read_text(encoding="utf-8"))
                if rec.get("run_id") == run_id or int(rec.get("pid") or 0) == my_pid:
                    lock_path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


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

    arh = sub.add_parser("account-refresh-handle", add_help=False)
    arh.add_argument("--id", required=True)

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

    cq = sub.add_parser("clip-queue", add_help=False)
    cq.add_argument("--file", required=True)
    cq.add_argument("--account", required=True)
    cq.add_argument("--campaign", default=None)
    cq.add_argument("--title", default=None)

    handcampaign.add_arguments(sub.add_parser("campaign-add", add_help=False))
    for name in ("campaign-end", "campaign-handed-in"):
        command = sub.add_parser(name, add_help=False)
        command.add_argument("--id", required=True)

    cps = sub.add_parser("campaign-set", add_help=False)
    cps.add_argument("--id", required=True)
    cps.add_argument("--action", required=True)

    cb = sub.add_parser("campaign-brief", add_help=False)
    cb.add_argument("--id", required=True)
    cba = sub.add_parser("campaign-brief-approve", add_help=False)
    cba.add_argument("--id", required=True)
    cba.add_argument("--revision", required=True)
    cba.add_argument("--row", required=True, type=int)

    sub.add_parser("browser-status", add_help=False)
    sub.add_parser("browser-install", add_help=False)

    sis = sub.add_parser("account-signin-start", add_help=False)
    sis.add_argument("--platform", required=True)
    sis.add_argument("--id", default=None)
    sis.add_argument("--clean", action="store_true")
    sis.add_argument("--replace", default=None)

    sist = sub.add_parser("account-signin-status", add_help=False)
    sist.add_argument("--session", required=True)

    sip = sub.add_parser("account-signin-pick", add_help=False)
    sip.add_argument("--session", required=True)
    sip.add_argument("--channel-id", required=True)
    sip.add_argument("--handle", default=None)

    sic = sub.add_parser("account-signin-cancel", add_help=False)
    sic.add_argument("--session", required=True)

    sub.add_parser("connect-run-start", add_help=False)
    sub.add_parser("connect-run-status", add_help=False)
    sub.add_parser("connect-run-stop", add_help=False)
    cu = sub.add_parser("connect-signin-control", add_help=False)
    cu.add_argument("--session", required=True)
    cu.add_argument("--action", required=True, choices=("open", "stop"))

    sub.add_parser("next", add_help=False)

    sub.add_parser("appeals-list", add_help=False)

    ap_show = sub.add_parser("appeal-show", add_help=False)
    ap_show.add_argument("--id", required=True)

    ap_send = sub.add_parser("appeal-send", add_help=False)
    ap_send.add_argument("--id", required=True)
    ap_send.add_argument("--draft-revision", type=int, default=None)

    ap_skip = sub.add_parser("appeal-skip", add_help=False)
    ap_skip.add_argument("--id", required=True)

    ap_set = sub.add_parser("appeals-settings-set", add_help=False)
    ap_set.add_argument("--mode", default=None)
    ap_set.add_argument("--about", default=None)

    ap_draft = sub.add_parser("appeal-draft-set", add_help=False)
    ap_draft.add_argument("--id", required=True)
    ap_draft.add_argument("--text", required=True)

    sub.add_parser("profit-get", add_help=False)

    pf_set = sub.add_parser("profit-set", add_help=False)
    pf_set.add_argument("--profile", default=None)
    pf_set.add_argument("--enabled", default=None)

    cj_own = sub.add_parser("campaign-joined", add_help=False)
    cj_own.add_argument("--id", required=True)

    cap_get = sub.add_parser("caption-get", add_help=False)
    cap_get.add_argument("--id", required=True)

    cap_set = sub.add_parser("caption-set", add_help=False)
    cap_set.add_argument("--id", required=True)
    cap_set.add_argument("--title", default=None)
    cap_set.add_argument("--caption", default=None)
    cap_set.add_argument("--clear", action="store_true")

    pn = sub.add_parser("post-now", add_help=False)
    pn.add_argument("--clip", required=True)
    pn.add_argument("--account", required=True)
    pn.add_argument("--render-sha256", default=None)
    pn.add_argument("--dry-run", action="store_true")

    bp = sub.add_parser("bot-pause", add_help=False)
    bp.add_argument("--reason", default=None)

    sub.add_parser("bot-resume", add_help=False)

    ares = sub.add_parser("account-resume", add_help=False)
    ares.add_argument("--id", required=True)
    ares.add_argument("--full-volume", action="store_true")

    sub.add_parser("marketplaces-get", add_help=False)
    mset = sub.add_parser("marketplaces-set", add_help=False)
    mset.add_argument("--name", required=True)
    mset.add_argument("--new-clips", required=True)
    cself = sub.add_parser("connection-self-confirm", add_help=False)
    cself.add_argument("--name", required=True)
    cself.add_argument("--confirmed", required=True)

    sub.add_parser("review-list", add_help=False)
    for name in ("review-approve", "review-skip", "review-undo", "review-manual-post", "review-manual-record"):
        action = sub.add_parser(name, add_help=False)
        action.add_argument("--id", required=True)
        if name in ("review-approve", "review-manual-post", "review-manual-record"):
            action.add_argument("--revision", required=True)
        if name == "review-manual-record":
            action.add_argument("--url", required=True)
    mode = sub.add_parser("review-mode-set", add_help=False)
    mode.add_argument("--name", required=True)
    mode.add_argument("--mode", choices=(approval_policy.ASK, approval_policy.AUTO), required=True)

    sub.add_parser("limits-get", add_help=False)

    lset = sub.add_parser("limits-set", add_help=False)
    lset.add_argument("--posting-hours", default=None)
    lset.add_argument("--paid-per-day", default=None)
    lset.add_argument("--min-gap-minutes", default=None)
    lset.add_argument("--disk-cap-gb", default=None)
    lset.add_argument("--hold-new-clips", default=None)

    sub.add_parser("adlabel-status", add_help=False)

    alf = sub.add_parser("adlabel-fix", add_help=False)
    alf.add_argument("--limit", default=None)
    alf.add_argument("--dry-run", action="store_true")

    sc = sub.add_parser("source-check", add_help=False)
    sc.add_argument("--url", required=True)

    sa = sub.add_parser("source-add", add_help=False)
    sa.add_argument("--campaign-id", required=True)
    sa.add_argument("--url", required=True)

    sr = sub.add_parser("source-remove", add_help=False)
    sr.add_argument("--campaign-id", required=True)
    sr.add_argument("--url", required=True)

    sub.add_parser("clean-preview", add_help=False)
    sub.add_parser("clean-run", add_help=False)

    wp = sub.add_parser("wipe", add_help=False)
    wp.add_argument("--confirm", default=None)

    vl = sub.add_parser("views-list", add_help=False)
    vl.add_argument("--account", default=None)
    vl.add_argument("--offset", default=None)
    vl.add_argument("--limit", default=None)
    vl.add_argument("--sort", default=None)

    vr = sub.add_parser("views-refresh", add_help=False)
    vr.add_argument("--account", default=None)

    sub.add_parser("views-refresh-status", add_help=False)
    ocs = sub.add_parser("other-computer-status", add_help=False)
    ocs.add_argument("--refresh", action="store_true")

    ocset = sub.add_parser("other-computer-set", add_help=False)
    ocset.add_argument("--kind", required=True)
    ocset.add_argument("--name", required=True)
    ocset.add_argument("--url", default=None)
    ocset.add_argument("--branch", default=None)
    ocset.add_argument("--path", default=None)

    sub.add_parser("other-computer-clear", add_help=False)

    ocm = sub.add_parser("other-computer-move-here", add_help=False)
    ocm.add_argument("--id", required=True)
    sub.add_parser("setup-state", add_help=False)

    tset = sub.add_parser("topics-set", add_help=False)
    tset.add_argument("--topics", required=True)
    tset.add_argument("--account-id", default=None)

    return p


# Re-exported additive verbs (OB2-OB7)
verb_browser_status = signin.verb_browser_status
verb_browser_install = signin.verb_browser_install
verb_account_signin_start = signin.verb_account_signin_start
verb_account_signin_status = signin.verb_account_signin_status
verb_account_signin_pick = signin.verb_account_signin_pick
verb_account_signin_cancel = signin.verb_account_signin_cancel
verb_next = signin.verb_next
verb_other_computer_status = other_computer.verb_other_computer_status
verb_other_computer_set = other_computer.verb_other_computer_set
verb_other_computer_clear = other_computer.verb_other_computer_clear
verb_other_computer_move_here = other_computer.verb_other_computer_move_here
verb_setup_state = chatsetup.verb_setup_state
verb_topics_set = chatsetup.verb_topics_set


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
        if app_args[0] == "post-now":
            return _post_now_error("bad_args", str(e))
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
        if verb == "account-refresh-handle":
            return verb_account_refresh_handle(cfg, account_id=ns.id)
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
            if os.environ.get("AUTOCLIP_RESTART") == "1":
                return restart_bot_if_stale(cfg, wait_posting=False)
            return verb_bot_start(cfg)
        if verb == "bot-stop":
            return verb_bot_stop(cfg)
        if verb == "set-llm":
            return verb_set_llm(cfg, engine=ns.engine)
        if verb == "clip-set":
            return verb_clip_set(cfg, clip_id=ns.id, action=ns.action, account_id=ns.account)
        if verb == "clip-job":
            return verb_clip_job(cfg, clip_id=ns.id)
        if verb == "clip-queue":
            return verb_clip_queue(
                cfg,
                file_path=ns.file,
                account_id=ns.account,
                campaign_id=ns.campaign,
                title=ns.title,
            )
        if verb in ("campaign-add", "campaign-end", "campaign-handed-in"):
            return verb_hand_campaign(cfg, verb, ns)
        if verb == "campaign-set":
            return verb_campaign_set(cfg, campaign_id=ns.id, action=ns.action)
        if verb == "campaign-brief":
            return verb_campaign_brief(cfg, campaign_id=ns.id)
        if verb == "campaign-brief-approve":
            return verb_campaign_brief(cfg, campaign_id=ns.id, revision=ns.revision, number=ns.row)
        if verb == "browser-status":
            return verb_browser_status()
        if verb == "browser-install":
            return verb_browser_install()
        if verb == "account-signin-start":
            return verb_account_signin_start(
                cfg,
                platform=ns.platform,
                account_id=ns.id,
                clean=bool(ns.clean),
                replace_account_id=ns.replace,
            )
        if verb == "account-signin-status":
            return verb_account_signin_status(cfg, session_id=ns.session)
        if verb == "account-signin-pick":
            return verb_account_signin_pick(cfg, session_id=ns.session, channel_id=ns.channel_id, handle=ns.handle)
        if verb == "account-signin-cancel":
            return verb_account_signin_cancel(cfg, session_id=ns.session)
        if verb in {"connect-run-start", "connect-run-status", "connect-run-stop", "connect-signin-control"}:
            from . import connect_setup

            if verb == "connect-run-start":
                try:
                    return connect_setup.start(cfg)
                except connect_setup.browser.LockBusy:
                    return _err("busy", "Account setup is already starting.")
            if verb == "connect-run-stop":
                return connect_setup.stop(cfg)
            if verb == "connect-signin-control":
                return connect_setup.control(cfg, ns.session, ns.action)
            return connect_setup.status(cfg)
        if verb == "next":
            return verb_next(cfg)
        if verb == "appeals-list":
            return verb_appeals_list(cfg)
        if verb == "appeal-show":
            return verb_appeal_show(cfg, appeal_id=ns.id)
        if verb == "appeal-send":
            return verb_appeal_send(cfg, appeal_id=ns.id, draft_revision=ns.draft_revision)
        if verb == "appeal-skip":
            return verb_appeal_skip(cfg, appeal_id=ns.id)
        if verb == "appeals-settings-set":
            return verb_appeals_settings_set(cfg, mode=ns.mode, about=ns.about)
        if verb == "appeal-draft-set":
            return verb_appeal_draft_set(cfg, appeal_id=ns.id, text=ns.text)
        if verb == "profit-get":
            return verb_profit_get(cfg)
        if verb == "profit-set":
            en_v = _parse_bool(ns.enabled) if ns.enabled is not None else None
            return verb_profit_set(cfg, profile=ns.profile, enabled=en_v)
        if verb == "campaign-joined":
            return verb_campaign_joined(cfg, campaign_id=ns.id)
        if verb == "caption-get":
            return verb_caption_get(cfg, clip_id=ns.id)
        if verb == "caption-set":
            return verb_caption_set(cfg, clip_id=ns.id, title=ns.title, caption=ns.caption, clear=bool(ns.clear))
        if verb == "post-now":
            render = {"render_sha256": ns.render_sha256} if ns.render_sha256 is not None else {}
            return verb_post_now(cfg, clip_id=ns.clip, account_id=ns.account, dry_run=bool(ns.dry_run), **render)
        if verb == "bot-pause":
            return verb_bot_pause(cfg, reason=ns.reason)
        if verb == "bot-resume":
            return verb_bot_resume(cfg)
        if verb == "account-resume":
            return verb_account_resume(cfg, account_id=ns.id, full_volume=bool(ns.full_volume))
        if verb == "marketplaces-get":
            return verb_marketplaces_get(cfg)
        if verb == "marketplaces-set":
            return verb_marketplaces_set(cfg, name=ns.name, new_clips=_parse_bool(ns.new_clips))
        if verb == "connection-self-confirm":
            return verb_connection_self_confirm(cfg, name=ns.name, confirmed=_parse_bool(ns.confirmed))
        if verb.startswith("review-"):
            return verb_review(cfg, verb, ns)
        if verb == "limits-get":
            return verb_limits_get(cfg)
        if verb == "limits-set":
            return verb_limits_set(
                cfg,
                posting_hours=ns.posting_hours,
                paid_per_day=ns.paid_per_day,
                min_gap_minutes=ns.min_gap_minutes,
                disk_cap_gb=ns.disk_cap_gb,
                hold_new_clips=ns.hold_new_clips,
            )
        if verb == "adlabel-status":
            return verb_adlabel_status(cfg)
        if verb == "adlabel-fix":
            return verb_adlabel_fix(cfg, limit=ns.limit, dry_run=bool(ns.dry_run))
        if verb == "source-check":
            return verb_source_check(cfg, url=ns.url)
        if verb == "source-add":
            return verb_source_add(cfg, campaign_id=ns.campaign_id, url=ns.url)
        if verb == "source-remove":
            return verb_source_remove(cfg, campaign_id=ns.campaign_id, url=ns.url)
        if verb == "clean-preview":
            return verb_clean_preview(cfg)
        if verb == "clean-run":
            return verb_clean_run(cfg)
        if verb == "wipe":
            return verb_wipe(cfg, confirm=ns.confirm)
        if verb == "views-list":
            return verb_views_list(
                cfg,
                account=ns.account,
                offset=ns.offset,
                limit=ns.limit,
                sort=ns.sort,
            )
        if verb == "views-refresh":
            return verb_views_refresh(cfg, account=ns.account)
        if verb == "views-refresh-status":
            return verb_views_refresh_status(cfg)
        if verb == "other-computer-status":
            return verb_other_computer_status(cfg, refresh=bool(ns.refresh))
        if verb == "other-computer-set":
            return verb_other_computer_set(
                cfg,
                kind=ns.kind,
                name=ns.name,
                url=ns.url,
                branch=ns.branch,
                path=ns.path,
            )
        if verb == "other-computer-clear":
            return verb_other_computer_clear(cfg)
        if verb == "other-computer-move-here":
            return verb_other_computer_move_here(cfg, account_id=ns.id)
        if verb == "setup-state":
            return verb_setup_state(cfg)
        if verb == "topics-set":
            return verb_topics_set(cfg, topics=ns.topics, account_id=ns.account_id)
        return _err("unknown_verb", f"Unknown verb: {verb}.")
    except _BadArgs as e:
        return _err("bad_args", str(e))
    except sqlite3.OperationalError:
        return _err("db_locked", "Bot database is busy. Try again in a moment.")
    except Exception as e:  # noqa: BLE001
        return _err("internal_error", f"Unexpected error: {type(e).__name__}: {e}")


def cmd_app(cfg: Config, a: argparse.Namespace) -> int:
    """CLI handler for `autoclip app <verb> ...`: always prints one JSON object and returns 0 (A3)."""
    args = list(getattr(a, "app_args", []) or [])
    if args == ["campaign-add", "--desktop-input"]:
        # Desktop paste can exceed the Windows process command-line limit. Read UTF-8 argv
        # through stdin and apply the same parser and validation as the ordinary app command.
        limit = 2_000_000
        try:
            raw = sys.stdin.buffer.read(limit + 1)
            values = json.loads(raw) if len(raw) <= limit else None
        except (OSError, ValueError):
            values = None
        if isinstance(values, list) and all(isinstance(value, str) for value in values):
            payload = dispatch(cfg, ["campaign-add", *values])
        else:
            payload = _err("bad_args", "Could not read the pasted campaign.")
    else:
        payload = dispatch(cfg, args)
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
    if args and args[0] == "_views_refresh_worker":
        p = argparse.ArgumentParser(prog="autoclip.appbridge _views_refresh_worker")
        p.add_argument("--home", required=True)
        p.add_argument("--run-id", required=True)
        p.add_argument("--account", default="")
        ns = p.parse_args(args[1:])
        return _run_views_refresh_worker(Path(ns.home), ns.run_id, account=ns.account or None)
    if args and args[0] == "_signin_worker":
        p = argparse.ArgumentParser(prog="autoclip.appbridge _signin_worker")
        p.add_argument("--home", required=True)
        p.add_argument("--session", required=True)
        ns = p.parse_args(args[1:])
        return signin.signin_worker_entry(Path(ns.home), ns.session)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
