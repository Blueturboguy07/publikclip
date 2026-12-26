"""Tell the owner when something needs a human (SPEC section 7). No external services.

Every event logged with notify_owner=True (see config.log_event) and every daily digest that has a "Needs you" list
does two things:
  (a) appends a line to $AUTOCLIP_HOME/logs/needs-you.md (always; the file is the record, newest at the bottom),
  (b) shows a desktop toast: PowerShell with the built-in Windows.UI.Notifications classes on Windows,
      `osascript display notification` on macOS. Rate limit: 1 toast per account per hour (state in
      $AUTOCLIP_HOME/notify-state.json); the .md line is written even when the toast is held back.

Nothing here may raise or block the loop: every failure is swallowed, the toast process is not waited for.
AUTOCLIP_NO_TOAST=1 switches toasts off (the file is still written). Toasts are also off inside a pytest run unless
AUTOCLIP_FORCE_TOAST=1, so the suite never launches a real notification process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import Any

from .config import Config, iso

TOAST_EVERY_S = 3600.0  # 1 toast per account (or per "digest") per hour
FILE_NAME = "needs-you.md"
_HEADER = ("# Needs you\n\nEvery autoclip event and daily digest item that needs a human, oldest first. "
           "Safe to delete lines you have dealt with.\n\n")

_WIN_SCRIPT = (
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
    "$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
    "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
    "$t = $x.GetElementsByTagName('text');"
    "$t.Item(0).AppendChild($x.CreateTextNode($env:AUTOCLIP_TOAST_TITLE)) | Out-Null;"
    "$t.Item(1).AppendChild($x.CreateTextNode($env:AUTOCLIP_TOAST_BODY)) | Out-Null;"
    "$id = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id)"
    ".Show([Windows.UI.Notifications.ToastNotification]::new($x))"
)


def _clean(text: Any) -> str:
    """Owner facing text: no control or format (bidi, zero width) characters, em and en dashes as a hyphen."""
    from .selfheal import display_text

    return " ".join(display_text(str(text if text is not None else "")).split())


def needs_you_path(cfg: Config):
    return cfg.logs_dir / FILE_NAME


def append_line(cfg: Config, who: str, text: str) -> None:
    """Append `- <time> [<who>] <text>` to logs/needs-you.md."""
    p = needs_you_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    new = not p.exists() or p.stat().st_size == 0
    with open(p, "a", encoding="utf-8") as fh:
        if new:
            fh.write(_HEADER)
        fh.write(f"- {iso()} [{_clean(who)}] {_clean(text)}\n")


def _state_path(cfg: Config):
    return cfg.home / "notify-state.json"


def toast_allowed(cfg: Config, key: str, now: float | None = None) -> bool:
    """True (and the time is recorded) when `key` has had no toast for an hour."""
    now = time.time() if now is None else now
    path = _state_path(cfg)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    last = state.get(key)
    if isinstance(last, (int, float)) and 0 <= now - last < TOAST_EVERY_S:
        return False
    state[key] = now
    try:
        path.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass
    return True


def _toasts_enabled() -> bool:
    if os.environ.get("AUTOCLIP_NO_TOAST"):
        return False
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("AUTOCLIP_FORCE_TOAST"):
        return False
    return True


def show_toast(title: str, body: str) -> bool:
    """Fire and forget one desktop notification. True when a notifier process was started."""
    title, body = _clean(title)[:100], _clean(body)[:240]
    try:
        if sys.platform == "win32":
            env = {**os.environ, "AUTOCLIP_TOAST_TITLE": title, "AUTOCLIP_TOAST_BODY": body}
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", _WIN_SCRIPT],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return True
        if sys.platform == "darwin":
            subprocess.Popen(
                ["osascript", "-e", "on run {t, m}", "-e", "display notification m with title t", "-e", "end run",
                 title, body],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    except Exception:  # noqa: BLE001
        return False
    return False


def tell_owner(cfg: Config, who: str, text: str, title: str = "autoclip needs you") -> None:
    """The one entry point: needs-you.md line, then a toast unless `who` already had one this hour. Never raises."""
    try:
        append_line(cfg, who, text)
    except Exception:  # noqa: BLE001
        pass
    try:
        if _toasts_enabled() and toast_allowed(cfg, who):
            show_toast(f"{title}: {who}" if who else title, text)
    except Exception:  # noqa: BLE001
        pass


def owner_event(cfg: Config, stage: str, msg: str, fields: dict[str, Any]) -> None:
    """Called by config.log_event for an event logged with notify_owner=True."""
    who = str(fields.get("account_id") or fields.get("account") or stage)
    extra = fields.get("detail") or fields.get("last_error") or fields.get("error") or fields.get("status") or ""
    tell_owner(cfg, who, f"{msg}" + (f": {str(extra)[:160]}" if extra else ""))


def digest_items(cfg: Config, items: list[str]) -> None:
    """The daily digest's "Needs you" list: every item goes into needs-you.md, one toast says how many."""
    if not items:
        return
    try:
        for it in items:
            append_line(cfg, "digest", it)
    except Exception:  # noqa: BLE001
        pass
    try:
        if _toasts_enabled() and toast_allowed(cfg, "digest"):
            first = items[0] + (f" (+{len(items) - 1} more)" if len(items) > 1 else "")
            show_toast("autoclip daily digest: needs you", first)
    except Exception:  # noqa: BLE001
        pass
