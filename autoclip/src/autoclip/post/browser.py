"""Browser helper shared by post and submit.

One persistent real-Chrome profile per account (patchright, channel="chrome", headed, no_viewport, no UA,
viewport, locale or timezone spoofing). Human-like pacing helpers. Detection of login, checkpoint, challenge,
action-block and CAPTCHA pages.

Hard rules (SPEC section 4):
  * never type a password, never try to log in, never solve a CAPTCHA;
  * a login, checkpoint, challenge or CAPTCHA page raises BlockedError, the caller records an account_event
    and returns failed_safe.

The sync patchright API is used. Call from plain synchronous code, not from inside a running asyncio loop.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

# ---------------------------------------------------------------------------------------------------
# exceptions
# ---------------------------------------------------------------------------------------------------


class BlockedError(Exception):
    """A login, checkpoint, challenge, action-block or CAPTCHA page was detected.

    kind is one of the account_events kinds: login_required, challenge, captcha, action_block.
    """

    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail


class StepError(Exception):
    """A step failed BEFORE the irreversible Share/Publish/Submit click. Safe to retry later."""


class ShareUnknown(Exception):
    """The Share/Publish/Submit click may have happened but the result is unclear. NEVER retry by uploading."""

    def __init__(self, message: str, cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.cause = cause


class LockBusy(Exception):
    """Another autoclip process holds the browser lock."""


class BrowserMissingError(Exception):
    """No supported browser (Chrome, Edge on Windows, or Playwright Chromium) is installed."""


class ProfileBusy(LockBusy):
    """The Chrome profile dir stayed in use (another session here, or a running Chrome) past the wait timeout.

    A try-later condition: callers return their stage's normal "try later" result, never a failure that
    counts against or blocks an account.
    """


# ---------------------------------------------------------------------------------------------------
# file locks (global "one browser at a time" and per account), stdlib only, Windows and macOS
# ---------------------------------------------------------------------------------------------------

class _DarwinProcBSDInfo(ctypes.Structure):
    """Layout of struct proc_bsdinfo in the macOS SDK's sys/proc_info.h."""

    _fields_ = [
        ("flags", ctypes.c_uint32),
        ("status", ctypes.c_uint32),
        ("ids_and_reserved", ctypes.c_uint32 * 10),
        ("comm", ctypes.c_char * 16),
        ("name", ctypes.c_char * 32),
        ("file_and_process_group_info", ctypes.c_uint32 * 6),
        ("start_seconds", ctypes.c_uint64),
        ("start_microseconds", ctypes.c_uint64),
    ]



def _darwin_process_info(pid: int) -> _DarwinProcBSDInfo | None:
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    info = _DarwinProcBSDInfo()
    proc_pidinfo = libproc.proc_pidinfo
    proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    if proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info)) == ctypes.sizeof(info):
        return info
    return None

def _process_start(pid: int) -> float | None:
    """Start time in epoch seconds, if the OS allows us to read it."""
    try:
        if sys.platform == "darwin":
            if (info := _darwin_process_info(pid)) is not None:
                return info.start_seconds + info.start_microseconds / 1_000_000
        elif os.name == "nt":
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = _windows_process_handle(kernel32, pid)
            if not handle:
                return None
            try:
                times = [wintypes.FILETIME() for _ in range(4)]
                kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
                if kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                    ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                    return (ticks - 116444736000000000) / 10_000_000
            finally:
                kernel32.CloseHandle(handle)
        elif sys.platform.startswith("linux"):
            stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[-1].split()
            boot_line = next(line for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime "))
            return int(boot_line.split()[1]) + int(stat[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, OverflowError, IndexError, StopIteration):
        pass
    return None


def _windows_process_handle(kernel32: Any, pid: int) -> Any:
    from ctypes import wintypes

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32.OpenProcess(0x1000 | 0x100000, False, pid)  # QUERY_LIMITED_INFORMATION | SYNCHRONIZE


LOCK_WRITE_GRACE_S = 5.0  # an owner record is written in far less; after this an unreadable one is a leftover


def _dead_lock_owner(path: Path) -> bool:
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        try:
            return time.time() - path.stat().st_mtime > LOCK_WRITE_GRACE_S
        except OSError:
            return False
    except OSError:
        return False
    try:
        pid = info["pid"]
        if type(pid) is not int or pid <= 0:
            return False
        if not _pid_alive(pid):
            return True
        start = _process_start(pid)
        saved_start = info.get("start")
        if start is not None and isinstance(saved_start, (float, int)):
            return start != saved_start
        # Old lock files recorded the creation time but not the owner's start time.
        created = info.get("ts")
        return start is not None and isinstance(created, (float, int)) and start > created + 1
    except (OSError, ValueError, TypeError, KeyError):
        return False  # unreadable ownership is reason to wait


@contextmanager
def file_lock(path: Path, *, wait_seconds: float = 600.0) -> Iterator[None]:
    """Hold one OS-backed lease and keep a PID and start record for legacy callers."""
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, wait_seconds)
    guard = _OSFileLock(path.with_name(path.name + ".guard"))
    while True:
        if guard.try_acquire():
            try:
                if _dead_lock_owner(path):
                    path.unlink(missing_ok=True)
                owner = {"pid": os.getpid(), "start": _process_start(os.getpid()), "ts": time.time()}
                # Publish the owner record atomically without replacing a legacy writer's lock.
                with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".lock-", delete=False) as temp:
                    staged = Path(temp.name)
                    temp.write(json.dumps(owner).encode("utf-8"))
                try:
                    try:
                        if os.name == "nt":
                            os.rename(staged, path)  # Windows rename refuses to replace an existing path.
                        else:
                            os.link(staged, path)
                        acquired = True
                    except FileExistsError:
                        acquired = False
                finally:
                    staged.unlink(missing_ok=True)
                if acquired:
                    try:
                        yield
                    finally:
                        path.unlink(missing_ok=True)
                    return
            finally:
                guard.release()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LockBusy(f"lock busy: {path}")
        time.sleep(min(0.25, remaining))


@contextmanager
def browser_locks(home: Path, key: str, *, wait_seconds: float = 600.0) -> Iterator[None]:
    """Global one-browser lock plus a per-key (account) lock."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", key)
    with file_lock(home / "locks" / f"acct-{safe}.lock", wait_seconds=wait_seconds):
        with file_lock(home / "locks" / "browser.lock", wait_seconds=wait_seconds):
            yield


# ---------------------------------------------------------------------------------------------------
# per-profile-dir lock: one persistent context per Chrome user-data dir (Chrome allows one owner per profile)
# ---------------------------------------------------------------------------------------------------

DEFAULT_PROFILE_LOCK_TIMEOUT_S = 15 * 60.0
PROFILE_LOCK_POLL_S = 0.5
CHROME_IN_USE_MSG = "profile in use by a running Chrome, close it"

_log = logging.getLogger("autoclip.profile_lock")
_thread_locks: dict[str, threading.Lock] = {}
_thread_locks_guard = threading.Lock()
_chrome_warned: set[str] = set()


def _profile_key(profile_dir: Path | str) -> str:
    key = str(Path(profile_dir).expanduser().resolve())
    return key.lower() if os.name == "nt" else key


def _thread_lock_for(key: str) -> threading.Lock:
    with _thread_locks_guard:
        lk = _thread_locks.get(key)
        if lk is None:
            lk = _thread_locks[key] = threading.Lock()
        return lk


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = _windows_process_handle(kernel32, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER means no such PID
        try:
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            return kernel32.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0 means it exited
        finally:
            kernel32.CloseHandle(handle)
    try:
        if sys.platform == "darwin":
            info = _darwin_process_info(pid)
            if info is not None:
                return info.status != 5  # SZOMB
        elif sys.platform.startswith("linux"):
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[-1].split()
            if state and state[0] in ("Z", "X"):
                return False
    except OSError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def chrome_holds_profile(profile_dir: Path | str) -> bool:
    """True when a live Chrome process owns this user-data dir.

    macOS and Linux: SingletonLock is a symlink "host-pid", the owner is live when that pid is. Windows:
    Chrome keeps `lockfile` open without sharing, so it cannot be opened while Chrome runs.
    """
    pdir = Path(profile_dir).expanduser()
    if os.name == "nt":
        lf = pdir / "lockfile"
        if not lf.exists():
            return False
        try:
            with open(lf, "rb"):
                return False
        except PermissionError:
            return True
        except OSError:
            return False
    lock = pdir / "SingletonLock"
    try:
        target = os.readlink(lock)
    except OSError:
        return False
    m = re.search(r"-(\d+)$", target)
    return bool(m) and _pid_alive(int(m.group(1)))


class _OSFileLock:
    """Cross-process advisory lock on one byte (msvcrt on Windows, fcntl elsewhere); same pattern as loop.LoopLock."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.fh: Any = None

    def try_acquire(self) -> bool:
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
        fh, self.fh = self.fh, None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        fh.close()


@contextmanager
def profile_lock(home: Path | str, profile_dir: Path | str, *, timeout_s: float | None = None, log: Any = None) -> Iterator[None]:
    """Hold the lock for one Chrome profile dir for the life of a browser session.

    In-process: a threading.Lock keyed by the resolved path. Cross-process: an OS file lock in
    home/locks/profile-<sha1 of path>.lock. Also waits while a live Chrome (for example the owner's own
    window) holds the profile, logging once. Raises ProfileBusy after timeout_s (default 15 minutes).
    `log`, if given, is called with each warning message in addition to the logger.
    """
    timeout = DEFAULT_PROFILE_LOCK_TIMEOUT_S if timeout_s is None else float(timeout_s)
    key = _profile_key(profile_dir)
    deadline = time.monotonic() + max(0.0, timeout)
    tlock = _thread_lock_for(key)
    if not tlock.acquire(timeout=max(0.0, timeout)):
        raise ProfileBusy(f"profile busy (another session in this process): {key}")
    oslock: _OSFileLock | None = None
    try:
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
        oslock = _OSFileLock(Path(home) / "locks" / f"profile-{digest}.lock")
        while True:
            if chrome_holds_profile(profile_dir):
                if key not in _chrome_warned:
                    _chrome_warned.add(key)
                    _log.warning("%s: %s", CHROME_IN_USE_MSG, key)
                    if log:
                        try:
                            log(f"{CHROME_IN_USE_MSG}: {key}")
                        except Exception:
                            pass
                reason = "a running Chrome holds it"
            else:
                _chrome_warned.discard(key)
                if oslock.try_acquire():
                    break
                reason = "another autoclip process holds it"
            if time.monotonic() >= deadline:
                raise ProfileBusy(f"profile busy ({reason}): {key}")
            time.sleep(min(PROFILE_LOCK_POLL_S, max(0.01, deadline - time.monotonic())))
        try:
            yield
        finally:
            oslock.release()
    finally:
        tlock.release()


def profile_lock_timeout(cfg: Any) -> float:
    return float(getattr(cfg, "profile_lock_timeout_s", DEFAULT_PROFILE_LOCK_TIMEOUT_S))


# ---------------------------------------------------------------------------------------------------
# browser discovery & fallback (OB4: Chrome -> Edge on Windows -> Playwright Chromium)
# ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class BrowserSpec:
    """Resolved browser binary/channel for persistent profiles."""

    kind: str  # "chrome" | "msedge" | "chromium" | "custom"
    channel: str | None  # "chrome" | "msedge" | None
    executable_path: Path | None
    label: str


_OFFLINE_PATTERNS = (
    "eai_again",
    "enotfound",
    "enetunreach",
    "econnrefused",
    "etimedout",
    "err_internet_disconnected",
    "temporary failure in name resolution",
    "failed to establish a new connection",
    "could not resolve host",
    "getaddrinfo",
    "network is unreachable",
    "name or service not known",
    "offline",
)

_PCT_RE = re.compile(r"(\d{1,3})%")


def _is_windows() -> bool:
    return sys.platform == "win32" or os.name == "nt"


def find_chrome_executable() -> Path | None:
    """Locate an installed Google Chrome executable on macOS, Windows, or Linux; None if not found."""
    candidates: list[Path] = []
    if sys.platform == "darwin":
        candidates.extend([
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path.home() / "Applications" / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome",
        ])
        which_names: tuple[str, ...] = ("google-chrome", "chrome")
    elif _is_windows():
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
            Path("/opt/google/chrome/chrome"),
        ])
        which_names = ("google-chrome", "google-chrome-stable", "chrome")
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    for name in which_names:
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def find_edge_executable() -> Path | None:
    """Locate an installed Microsoft Edge executable on Windows; None on other platforms or if absent."""
    if not _is_windows():
        return None
    candidates: list[Path] = []
    for env_key in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        base = os.environ.get(env_key)
        if base:
            candidates.append(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    candidates.extend([
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ])
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    for name in ("msedge.exe", "msedge"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def _playwright_cache_dirs() -> list[Path]:
    dirs: list[Path] = []
    env_dir = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if env_dir and env_dir != "0":
        dirs.append(Path(env_dir).expanduser())
    if sys.platform == "darwin":
        dirs.append(Path.home() / "Library" / "Caches" / "ms-playwright")
    elif _is_windows():
        local = os.environ.get("LOCALAPPDATA")
        if local:
            dirs.append(Path(local) / "ms-playwright")
        dirs.append(Path.home() / "AppData" / "Local" / "ms-playwright")
    else:
        xdg = os.environ.get("XDG_CACHE_HOME")
        if xdg:
            dirs.append(Path(xdg).expanduser() / "ms-playwright")
        dirs.append(Path.home() / ".cache" / "ms-playwright")
    seen: set[str] = set()
    out: list[Path] = []
    for d in dirs:
        key = str(d)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _can_start(exe: Path) -> bool:
    """An interrupted download can leave a browser file that is empty or not executable."""
    try:
        return exe.is_file() and exe.stat().st_size > 0 and os.access(exe, os.X_OK)
    except OSError:
        return False


def find_playwright_chromium() -> Path | None:
    """Locate an already-downloaded Playwright/Patchright Chromium binary without starting a browser."""
    rel_candidates: tuple[str, ...]
    if sys.platform == "darwin":
        rel_candidates = (
            "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
            "chrome-mac/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
            "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
            "chrome-mac-arm64/Chromium.app/Contents/MacOS/Chromium",
        )
    elif _is_windows():
        rel_candidates = (
            "chrome-win/chrome.exe",
            "chrome-win64/chrome.exe",
        )
    else:
        rel_candidates = (
            "chrome-linux/chrome",
            "chrome-linux64/chrome",
        )
    for root in _playwright_cache_dirs():
        if not root.is_dir():
            continue
        try:
            rev_dirs = sorted(
                (p for p in root.iterdir() if p.is_dir() and p.name.startswith("chromium-")),
                key=lambda p: p.name,
                reverse=True,
            )
        except OSError:
            continue
        for rev in rev_dirs:
            for rel in rel_candidates:
                exe = rev / rel
                if _can_start(exe):
                    return exe
    return None


def own_start(spec: BrowserSpec | None) -> dict[str, str]:
    """CO1: the extra launch options that make the browser answer for itself on macOS."""
    from . import chrome_own

    if spec is None or spec.executable_path is None:
        return {}
    path = chrome_own.browser_path(spec.executable_path)
    if spec.channel and path == str(spec.executable_path):
        return {}  # the channel finds the same browser
    return {"executable_path": path}


def own_chrome() -> dict[str, str]:
    """The same for a caller that asks for channel="chrome" itself."""
    chrome = find_chrome_executable()
    if chrome is None:
        return {}
    return own_start(BrowserSpec(kind="chrome", channel="chrome", executable_path=chrome, label="Google Chrome"))


def own_bundled(playwright: Any) -> dict[str, str]:
    """The same for the browser that comes with Playwright, the fallback of such a caller."""
    if sys.platform != "darwin":
        return {}
    from . import chrome_own

    try:
        path = Path(str(playwright.chromium.executable_path))
        found = path if path.is_file() else find_playwright_chromium()
    except Exception:
        return {}
    return {"executable_path": chrome_own.browser_path(found)} if found else {}


def resolve_browser() -> BrowserSpec | None:
    """Return the best available browser in OB4 priority: Chrome -> Edge (Windows) -> Playwright Chromium."""
    override = os.environ.get("AUTOCLIP_BROWSER_BIN", "").strip()
    if override:
        ov_path = Path(override).expanduser()
        if _can_start(ov_path):
            return BrowserSpec(kind="custom", channel=None, executable_path=ov_path, label="Browser")

    if os.environ.get("AUTOCLIP_DISABLE_SYSTEM_BROWSERS", "").strip() != "1":
        chrome = find_chrome_executable()
        if chrome is not None:
            return BrowserSpec(kind="chrome", channel="chrome", executable_path=chrome, label="Google Chrome")
        edge = find_edge_executable()
        if edge is not None:
            return BrowserSpec(kind="msedge", channel="msedge", executable_path=edge, label="Microsoft Edge")

    chromium = find_playwright_chromium()
    if chromium is not None:
        return BrowserSpec(kind="chromium", channel=None, executable_path=chromium, label="Chromium")
    return None


def _installer_command() -> list[str]:
    """Build the CLI command that installs Chromium via patchright (or playwright fallback)."""
    import importlib.util

    if importlib.util.find_spec("patchright") is not None:
        return [sys.executable, "-m", "patchright", "install", "chromium"]
    if importlib.util.find_spec("playwright") is not None:
        return [sys.executable, "-m", "playwright", "install", "chromium"]
    return [sys.executable, "-m", "patchright", "install", "chromium"]


def install_chromium(
    *,
    progress_cb: Callable[[int, str], None] | None = None,
    timeout_s: float = 600.0,
) -> tuple[bool, str, str]:
    """Install Playwright/Patchright Chromium once with streaming progress callbacks.

    Returns (ok, code, message). On offline/network failure returns code='offline'.
    """
    existing = resolve_browser()
    if existing is not None:
        if progress_cb is not None:
            progress_cb(100, f"Using {existing.label}.")
        return True, "already_ready", f"Using {existing.label}."

    cmd = _installer_command()
    if progress_cb is not None:
        progress_cb(2, "Starting one-time Chromium download...")

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if _is_windows():
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except OSError as e:
        return False, "browser_download_failed", f"Could not start browser download: {e}"

    lines: list[str] = []
    last_pct = 2
    deadline = time.monotonic() + timeout_s
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.strip()
            if line:
                lines.append(line)
                if len(lines) > 40:
                    lines.pop(0)
                m = _PCT_RE.search(line)
                if m:
                    pct = max(last_pct, min(99, int(m.group(1))))
                    last_pct = pct
                    if progress_cb is not None:
                        progress_cb(pct, f"Downloading Chromium... {pct}%")
                elif progress_cb is not None and any(w in line.lower() for w in ("downloading", "extracting", "chromium")):
                    progress_cb(last_pct, line[:120])
            if time.monotonic() > deadline:
                proc.kill()
                proc.wait()
                return False, "browser_download_timeout", "Chromium download timed out. Check your internet connection and try again."
        rc = proc.wait(timeout=30)
    except Exception as e:  # noqa: BLE001
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        return False, "browser_download_failed", f"Chromium download failed: {e}"

    tail = " ".join(lines[-8:])
    tail_low = tail.lower()
    if rc != 0:
        if any(pat in tail_low for pat in _OFFLINE_PATTERNS):
            return (
                False,
                "offline",
                "No supported browser is installed and Chromium cannot be downloaded while offline. Connect to the internet or install Chrome, then try again.",
            )
        detail = lines[-1][:180] if lines else f"exit code {rc}"
        return (
            False,
            "browser_download_failed",
            f"Could not download Chromium ({detail}). Install Google Chrome or try again with an internet connection.",
        )

    spec = resolve_browser()
    if spec is None:
        return (
            False,
            "browser_download_failed",
            "Chromium download finished, but the browser executable could not be found. Install Google Chrome or try again.",
        )
    if progress_cb is not None:
        progress_cb(100, f"{spec.label} ready.")
    return True, "installed", f"{spec.label} installed."


# ---------------------------------------------------------------------------------------------------
# launching browser
# ---------------------------------------------------------------------------------------------------


@contextmanager
def open_profile(
    profile_dir: Path | str, *, proxy: str | None = None, headless: bool = False, cfg: Any = None
) -> Iterator[tuple[Any, Any]]:
    """Launch resolved browser (Chrome -> Edge on Windows -> Chromium) on a persistent profile dir.

    no_viewport, no user agent, viewport, timezone or locale overrides (patchright maintainers' advice).
    The profile is signed in by the user by hand; automation never types a password.

    Takes the per-profile-dir lock before launching and releases it after the context is closed, so two
    sessions never open the same user-data dir at once. Raises ProfileBusy if it cannot get the profile in
    cfg.profile_lock_timeout_s (default 15 minutes). cfg supplies AUTOCLIP_HOME and the timeout.
    """
    pdir = Path(profile_dir).expanduser()
    home = getattr(cfg, "home", None) or Path(os.environ.get("AUTOCLIP_HOME") or (Path.home() / ".autoclip"))
    pdir.mkdir(parents=True, exist_ok=True)

    def _warn(msg: str) -> None:
        try:
            from autoclip.config import log_event

            if cfg is not None:
                log_event(cfg, "browser", "warn", msg, profile_dir=str(pdir))
        except Exception:
            pass

    with profile_lock(home, pdir, timeout_s=profile_lock_timeout(cfg), log=_warn):
        with _launch(pdir, proxy, headless) as pair:
            yield pair


MIN_WINDOW_WIDTH = 1440
MIN_WINDOW_HEIGHT = 900


@contextmanager
def _launch(pdir: Path, proxy: str | None, headless: bool) -> Iterator[tuple[Any, Any]]:
    from patchright.sync_api import sync_playwright

    spec = resolve_browser()
    if spec is None:
        raise BrowserMissingError(
            "No supported browser is installed. Install Chrome, Edge (Windows), or run `autoclip app browser-install`."
        )

    with sync_playwright() as p:
        kwargs: dict[str, Any] = dict(
            user_data_dir=str(pdir),
            headless=headless,
            no_viewport=True,
            # wide enough for Instagram's full left nav; Chrome clamps it to the screen when smaller
            args=[f"--window-size={MIN_WINDOW_WIDTH},{MIN_WINDOW_HEIGHT}"],
        )
        if not headless and sys.platform in ("win32", "darwin"):
            # People type passwords into this window: keep the browser's own protection on. Without this the
            # library starts it with --no-sandbox and Chrome shows a security warning across the page.
            kwargs["chromium_sandbox"] = True
        if spec.channel:
            kwargs["channel"] = spec.channel
        kwargs.update(own_start(spec))
        if proxy:
            kwargs["proxy"] = {"server": proxy}
        ctx = p.chromium.launch_persistent_context(**kwargs)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(30_000)
            yield ctx, page
        finally:
            try:
                ctx.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------------------------------
# human-like pacing helpers
# ---------------------------------------------------------------------------------------------------

_mouse: dict[int, tuple[float, float]] = {}


def pause(lo: float = 0.8, hi: float = 4.0) -> None:
    """Random human pause, seconds."""
    time.sleep(random.uniform(lo, hi))


def _bezier_points(p0: tuple[float, float], p2: tuple[float, float], n: int) -> list[tuple[float, float]]:
    mx, my = (p0[0] + p2[0]) / 2, (p0[1] + p2[1]) / 2
    dist = max(1.0, ((p2[0] - p0[0]) ** 2 + (p2[1] - p0[1]) ** 2) ** 0.5)
    off = random.uniform(-0.18, 0.18) * dist
    p1 = (mx + off * 0.6, my - off)
    pts = []
    for i in range(1, n + 1):
        t = i / n
        x = (1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t**2 * p2[0]
        y = (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t**2 * p2[1]
        pts.append((x, y))
    return pts


def mouse_to(page: Any, x: float, y: float, overshoot: bool = True) -> None:
    """Move the mouse along a curved path, optionally overshooting a little then settling."""
    start = _mouse.get(id(page), (random.uniform(100, 500), random.uniform(100, 400)))
    target = (x, y)
    if overshoot and random.random() < 0.4:
        ox, oy = x + random.uniform(-14, 14), y + random.uniform(-10, 10)
        for px, py in _bezier_points(start, (ox, oy), random.randint(10, 18)):
            page.mouse.move(px, py)
            time.sleep(random.uniform(0.004, 0.018))
        start = (ox, oy)
    for px, py in _bezier_points(start, target, random.randint(8, 16)):
        page.mouse.move(px, py)
        time.sleep(random.uniform(0.004, 0.02))
    _mouse[id(page)] = target


def human_click(page: Any, locator: Any, *, timeout: float = 30_000,
                before_click: Callable[[], None] | None = None) -> None:
    """Hover along a curved path to a point inside the element, short dwell, then click it.

    Run before_click after the hover and immediately before locator.click(), which checks actionability.
    """
    locator.wait_for(state="visible", timeout=timeout)
    try:
        locator.scroll_into_view_if_needed(timeout=5_000)
        box = locator.bounding_box()
    except Exception:
        box = None
    pos = None
    if box and box["width"] > 4 and box["height"] > 4:
        px = random.uniform(0.3, 0.7) * box["width"]
        py = random.uniform(0.3, 0.7) * box["height"]
        try:
            mouse_to(page, box["x"] + px, box["y"] + py)
        except Exception:
            pass
        pos = {"x": px, "y": py}
        pause(0.12, 0.5)
    if before_click is not None:
        before_click()
    if pos:
        locator.click(position=pos, timeout=timeout)
    else:
        locator.click(timeout=timeout)


def human_scroll(page: Any, times: int | None = None) -> None:
    for _ in range(times or random.randint(2, 5)):
        page.mouse.wheel(0, random.randint(250, 700))
        pause(0.6, 2.2)
    if random.random() < 0.5:
        page.mouse.wheel(0, -random.randint(150, 400))
        pause(0.4, 1.2)


def presence(page: Any, lo: float = 20.0, hi: float = 60.0) -> None:
    """Dwell on the current page for lo..hi seconds with occasional scrolls (pre-post presence)."""
    end = time.monotonic() + random.uniform(lo, hi)
    while time.monotonic() < end:
        if random.random() < 0.6:
            human_scroll(page, times=1)
        else:
            pause(1.5, 5.0)


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def human_type(page: Any, locator: Any, text: str, *, verify: bool = True, base_delay_ms: tuple[int, int] = (40, 140)) -> bool:
    """Click the (contenteditable or input) element and type text with per-key jitter and word pauses.

    Returns True when the element text matches (whitespace-insensitive). On mismatch, falls back to fill()
    once and returns whether the fallback matched. Typing a trailing space after each line closes any
    hashtag or mention typeahead so Enter never picks a suggestion.
    """
    human_click(page, locator)
    pause(0.3, 1.0)
    prev = ""
    for ch in text:
        if ch == "\n":
            if prev and not prev.isspace():
                page.keyboard.type(" ")  # closes typeahead so Enter never picks a suggestion
            page.keyboard.press("Enter")
            time.sleep(random.uniform(0.15, 0.5))
        else:
            page.keyboard.type(ch)
            time.sleep(random.uniform(*base_delay_ms) / 1000.0)
            if ch == " " and random.random() < 0.08:
                time.sleep(random.uniform(0.3, 1.0))
        prev = ch
    try:
        editable = bool(locator.evaluate("e => e.isContentEditable"))
    except Exception:
        editable = False
    if editable and text and not text.endswith((" ", "\n")):
        page.keyboard.type(" ")  # closes a hashtag or mention typeahead; plain inputs (urls) get no trailing space
    pause(0.3, 0.9)
    if not verify:
        return True

    def read() -> str:
        try:
            return locator.input_value(timeout=2000)  # input, textarea
        except Exception:
            try:
                return locator.inner_text(timeout=2000)  # contenteditable
            except Exception:
                return ""

    if _norm_ws(read()) == _norm_ws(text):
        return True
    try:
        locator.fill(text)
        pause(0.3, 0.8)
    except Exception:
        return False
    return _norm_ws(read()) == _norm_ws(text)


def fill_exact(page: Any, locator: Any, text: str) -> bool:
    """Put `text` into the element in one go, with no key presses: human_type has to add a space after a hashtag before
    each line break. True when the element then shows the same lines. How many blank lines lie between two of them
    cannot be told from the rendered text, so blank lines are not compared."""
    human_click(page, locator)
    pause(0.3, 1.0)
    locator.fill(text)
    pause(0.3, 0.9)
    try:
        page.evaluate("() => { const a = document.activeElement; if (a && a.blur) a.blur(); }")  # closes a typeahead
    except Exception:
        pass
    try:
        shown = locator.input_value(timeout=2000)
    except Exception:
        shown = locator.inner_text(timeout=2000)

    def lines(s: str) -> list[str]:
        return [ln.rstrip() for ln in (s or "").replace("\xa0", " ").split("\n") if ln.strip()]

    return lines(shown) == lines(text)


# ---------------------------------------------------------------------------------------------------
# evidence
# ---------------------------------------------------------------------------------------------------


def save_evidence(page: Any, evidence_dir: Path | str | None, name: str) -> None:
    """Screenshot plus HTML dump into evidence_dir. Never raises."""
    if not evidence_dir:
        return
    d = Path(evidence_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%H%M%S")
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
        page.screenshot(path=str(d / f"{stamp}-{safe}.png"))
        (d / f"{stamp}-{safe}.html").write_text(page.content(), encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------------------------------------------
# block detection
# ---------------------------------------------------------------------------------------------------


@dataclass
class Block:
    kind: str  # login_required | challenge | captcha | action_block
    detail: str


# URL patterns (lowercased URL). First match wins, so order from most to least specific.
_URL_RULES: list[tuple[str, str]] = [
    ("captcha", r"/recaptcha|/captcha"),
    ("challenge", r"instagram\.com/challenge/"),  # SELECTOR-UNVERIFIED: path observed in community reports
    ("challenge", r"instagram\.com/accounts/(suspended|disabled|confirm_email|login/two_factor)"),  # SELECTOR-UNVERIFIED
    ("challenge", r"accounts\.google\.com/.*(/challenge/|/signin/v2/challenge|/speedbump)"),  # SELECTOR-UNVERIFIED
    ("login_required", r"instagram\.com/accounts/login"),
    ("login_required", r"accounts\.google\.com/"),  # VENDOR-VERIFIED (sau treats accounts.google.com as logged out)
    ("login_required", r"youtube\.com/.*/signin|youtube\.com/signin"),  # VENDOR-VERIFIED ("signin" substring check in sau)
]

# Phrases looked for only in titles, headings, dialogs and alert regions, never in feed or caption text.
_TEXT_RULES: list[tuple[str, str]] = [
    ("captcha", r"i'?m not a robot|confirm you'?re not a robot|prove you'?re (a )?human|type the characters|security check|are you a robot"),
    ("action_block", r"action blocked|try again later|we restrict certain activity|temporarily blocked|you'?ve reached your daily upload limit|daily upload limit|upload limit reached|upload limit|please wait a few minutes before you try again|too many requests|rate limit exceeded|access denied|request blocked|403 forbidden|service unavailable|empty response"),
    ("challenge", r"confirm you'?re human|help us confirm|suspicious (login|activity)|unusual activity|automated behavior|verify (it'?s|that it'?s) you|verify your (account|identity)|your account has been (temporarily )?(locked|suspended|disabled)|this browser or app may not be secure|unusual traffic|enter the (confirmation )?code we sent|2-step verification|add a phone number"),
    ("login_required", r"^log in$|log in to instagram|sign in to continue|sign in to youtube"),
]  # all SELECTOR-UNVERIFIED wording, tune on first live run

_CAPTCHA_FRAMES = 'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="arkoselabs"], iframe[src*="funcaptcha"]'  # SELECTOR-UNVERIFIED

# TikTok-only block rules: applied ONLY when platform == "tiktok" or the URL is TikTok.
# Instagram and YouTube detection stays identical to 9ee6498.
_TIKTOK_URL_RULES: list[tuple[str, str]] = [
    ("captcha", r"verify\.tiktok\.com|tiktok\.com/.*/verify"),  # SELECTOR-UNVERIFIED
    ("challenge", r"tiktok\.com/(?:account/)?(?:suspended|banned|locked|checkpoint|security)"),  # SELECTOR-UNVERIFIED
    ("login_required", r"tiktok\.com/login|/tiktokstudio/login"),  # SELECTOR-UNVERIFIED
]

_TIKTOK_TEXT_RULES: list[tuple[str, str]] = [
    ("captcha", r"drag the slider|slide to complete|fit the puzzle|verify to continue|select two objects"),
    ("action_block", r"too many attempts|maximum number of|posting too fast|account (is )?(restricted|suspended|banned)|temporarily (banned|restricted)|violat(es|ed|ing) (our )?community guidelines|content warning|copyright warning|your video (has been|may be) restricted|ineligible for the for you feed"),
    ("challenge", r"security verification"),
    ("login_required", r"log in to tiktok|sign in to tiktok|use phone / email / username|use qr code"),
]  # all SELECTOR-UNVERIFIED wording

_TIKTOK_CAPTCHA_FRAMES = (
    'iframe[src*="tiktok"][src*="captcha"], iframe[src*="bytedance"][src*="captcha"], '
    '#captcha_container, .captcha_verify_container, .secsdk-captcha-wrapper, [id*="captcha-verify"], [data-testid*="captcha"]'
)  # SELECTOR-UNVERIFIED


def _probe_texts(page: Any) -> str:
    """Title plus text of headings, dialogs and alert regions only (keeps feed and captions out)."""
    parts: list[str] = []
    try:
        parts.append(page.title() or "")
    except Exception:
        pass
    for sel in ('[role="dialog"]', '[role="alertdialog"]', '[role="alert"]', "h1", "h2", "ytcp-dialog", "tp-yt-paper-dialog"):
        try:
            loc = page.locator(sel)
            n = min(loc.count(), 6)
            for i in range(n):
                t = loc.nth(i).inner_text(timeout=1500)
                if t:
                    parts.append(t[:600])
        except Exception:
            continue
    return "\n".join(parts).lower()


def detect_block(page: Any, platform: str = "") -> Block | None:
    """Return a Block if the current page is a login, checkpoint, challenge, action block or CAPTCHA page."""
    try:
        url = (page.url or "").lower()
    except Exception:
        return None
    is_tiktok = (platform or "").strip().lower() == "tiktok" or "tiktok.com" in url or "/tiktokstudio" in url
    url_rules = (*_URL_RULES, *_TIKTOK_URL_RULES) if is_tiktok else _URL_RULES
    for kind, pat in url_rules:
        if re.search(pat, url):
            return Block(kind, f"url={url[:200]}")
    try:
        if page.locator(_CAPTCHA_FRAMES).count() > 0:
            return Block("captcha", "captcha iframe present")
    except Exception:
        pass
    if is_tiktok:
        try:
            if page.locator(_TIKTOK_CAPTCHA_FRAMES).count() > 0:
                return Block("captcha", "tiktok captcha widget present")
        except Exception:
            pass
    if "instagram" in url or platform == "instagram":
        try:
            if page.locator('input[name="username"]').count() > 0 and page.locator('input[name="password"]').count() > 0:
                return Block("login_required", "instagram login form present")  # VENDOR-VERIFIED field name
        except Exception:
            pass
    try:  # the newer Instagram login page (live 2026-12-13): form#login_form with email and pass inputs, no inbox link
        if page.locator('form#login_form input[type="password"]').count() > 0 \
                and page.locator('a[href^="/direct/inbox/"]').count() == 0:
            return Block("login_required", "login form present")
    except Exception:
        pass
    if is_tiktok:
        try:
            if page.locator('[data-e2e="login-modal"], form[data-e2e="login-form"], input[type="password"]').count() > 0:
                return Block("login_required", "tiktok login form present")  # SELECTOR-UNVERIFIED
        except Exception:
            pass
    text = _probe_texts(page)
    text_rules = (*_TEXT_RULES, *_TIKTOK_TEXT_RULES) if is_tiktok else _TEXT_RULES
    for kind, pat in text_rules:
        m = re.search(pat, text, re.M)
        if m:
            return Block(kind, f"text match: {m.group(0)[:80]}")
    return None


def detect_empty_page(page: Any, platform: str = "") -> Block | None:
    """Return a Block when the site returned a blank page with no text and no interactive controls.

    Only fires when DOM probes succeed cleanly and show an empty document, so minimal test fakes that do not
    implement body text or CSS locators never false-trigger.
    """
    try:
        body = page.locator("body")
        if body.count() <= 0:
            return None
        text = (body.inner_text(timeout=1500) or "").strip()
    except Exception:
        return None
    if text:
        return None
    try:
        controls = page.locator('input, button, a, [role="button"], [role="textbox"], [contenteditable="true"], video, iframe').count()
    except Exception:
        return None
    if controls > 0:
        return None
    name = (platform or "site").strip() or "site"
    return Block("action_block", f"{name} returned an empty answer")


def plain_block_sentence(platform: str, kind: str, detail: str = "") -> str:
    """One plain owner-facing sentence explaining why the bot stopped and is waiting (WU7)."""
    names = {"youtube": "YouTube", "tiktok": "TikTok", "instagram": "Instagram"}
    site = names.get((platform or "").strip().lower(), (platform or "The site").strip() or "The site")
    low = (detail or "").lower()
    if kind == "captcha":
        return f"{site} showed a bot check or CAPTCHA, so posting stopped on this account to wait."
    if kind == "login_required":
        return f"{site} asked to sign in again, so posting stopped on this account to wait."
    if kind == "challenge":
        return f"{site} asked for an account check or verification, so posting stopped on this account to wait."
    if "empty" in low:
        return f"{site} returned an empty answer, so posting stopped on this account to wait."
    return f"{site} refused the request or limited this account, so posting stopped on this account to wait."


def ensure_clear(page: Any, platform: str, evidence_dir: Path | str | None = None, label: str = "") -> None:
    """Raise BlockedError (after saving evidence) if the page is a block page."""
    b = detect_block(page, platform)
    if b:
        save_evidence(page, evidence_dir, f"blocked-{b.kind}-{label}")
        raise BlockedError(b.kind, b.detail)


def ensure_not_empty(page: Any, platform: str, evidence_dir: Path | str | None = None, label: str = "") -> None:
    """Raise BlockedError when the site returned an empty page instead of retrying or evading (WU7)."""
    b = detect_empty_page(page, platform)
    if b:
        save_evidence(page, evidence_dir, f"empty-{b.kind}-{label}")
        raise BlockedError(b.kind, b.detail)


def ensure_warmup_page(
    page: Any, platform: str, evidence_dir: Path | str | None, label: str, response: Any = None,
) -> None:
    """Stop a warm-up on a refusal before retrying navigation or looking for upload controls."""
    status = getattr(response, "status", None)
    if isinstance(status, int) and status >= 400:
        save_evidence(page, evidence_dir, f"blocked-http-{label}")
        raise BlockedError("action_block", f"http {status}")
    ensure_clear(page, platform, evidence_dir, label)
    ensure_not_empty(page, platform, evidence_dir, label)
    text = _probe_texts(page)
    if re.search(r"verify (?:that )?you (?:are|'re) human|\bcaptcha\b", text):
        save_evidence(page, evidence_dir, f"blocked-captcha-{label}")
        raise BlockedError("captcha", "upload page showed a bot check")
    if re.search(r"^sign in(?:\s*[-|]\s*google accounts)?$", text, re.M):
        save_evidence(page, evidence_dir, f"blocked-login-{label}")
        raise BlockedError("login_required", "upload page asked to sign in")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Outcome:
    """What a platform driver returns on a confirmed publish."""

    post_url: str
    post_id: str
    notes: list[str]
