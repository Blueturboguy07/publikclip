"""ffmpeg binary resolution.

Caption burning needs an ffmpeg built with libass, and (as this very
machine demonstrates) Homebrew's slimmed `ffmpeg` formula ships without it.
Resolution order: PUBLIKCLIP_FFMPEG env → bundled sidecar binary (packaged
app) → Homebrew ffmpeg-full keg → PATH. The first candidate that actually
has the `subtitles` filter wins; if none do, the plain PATH binary is
returned with `has_subtitles=False` so the caller can degrade (render
without burned captions) with an honest message instead of a crash.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import threading
import time
import zipfile
from functools import lru_cache
from pathlib import Path

from .. import config
from ..jobs.queue import whole_file


class Stuck(RuntimeError):
    """ffmpeg did not come to an end in its time and was stopped."""


def run(args: list[str], limit_s: float, what: str, **more) -> subprocess.CompletedProcess:
    """`subprocess.run` with a time limit that ends with an error in plain words. (ffmpeg 9.1 never ends when it encodes a pure
    tone to mono AAC at 192 kb/s.)"""
    more.setdefault("stdin", subprocess.DEVNULL)
    if more.get("text"):
        more.setdefault("encoding", "utf-8")
        more.setdefault("errors", "replace")
    if "input" in more:
        more.pop("stdin")
    try:
        return subprocess.run(args, timeout=limit_s, **more)
    except subprocess.TimeoutExpired as err:
        raise Stuck(f"{what}: ffmpeg did not finish within {limit_s:.0f} s and was stopped.") from err


class ReadLimit:
    """Stops a process that gives nothing for `limit_s` while somebody waits for its output. The time that the reader takes
    for its own work does not count."""

    def __init__(self, proc: subprocess.Popen, limit_s: float, what: str):
        self.proc, self.limit_s, self.what = proc, limit_s, what
        self.stuck = False
        self._since: float | None = None
        self._end = threading.Event()
        threading.Thread(target=self._watch, daemon=True).start()

    def _watch(self) -> None:
        while not self._end.wait(min(1.0, self.limit_s / 4)):
            since = self._since
            if since is not None and time.monotonic() - since > self.limit_s:
                self.stuck = True
                self.proc.kill()
                return

    def read(self, size: int) -> bytes:
        self._since = time.monotonic()
        try:
            got = self.proc.stdout.read(size)
        finally:
            self._since = None
        if self.stuck:
            raise Stuck(f"{self.what}: ffmpeg gave nothing for {self.limit_s:.0f} s and was stopped.")
        return got

    def close(self) -> None:
        self._end.set()
        self.proc.stdout.close()
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


_KEG_CANDIDATES = [
    "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
    "/usr/local/opt/ffmpeg-full/bin/ffmpeg",
]

# Static macOS builds with libass (ffmpeg.martin-riedl.de). Used only when
# no capable ffmpeg exists on the machine — downloaded once into
# PUBLIKCLIP_HOME/bin so end users never touch Homebrew.
_STATIC_BASE = "https://ffmpeg.martin-riedl.de/redirect/latest/macos/{arch}/release/{tool}.zip"

# Static Windows builds with libass, asked in this order. Each zip ships
# ffmpeg.exe and ffprobe.exe (with the subtitles filter), ~100 to 200 MB once,
# into PUBLIKCLIP_HOME/bin. The first address is BtbN's fixed "latest" tag:
# "releases/latest/download" points at the newest daily build, whose files
# carry other names, so it answers 404 for part of every day. The fixed tag is
# refilled once a day, and the second site covers those minutes.
_STATIC_WINDOWS = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
    "ffmpeg-master-latest-win64-gpl.zip",
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
)

_EXE = ".exe" if platform.system() == "Windows" else ""


class _Unsure(Exception):
    """What was found while an ffmpeg could not be asked. An error is not kept: the next clip asks again (HS8)."""


def _has_subtitles_filter(binary: str) -> bool | None:
    """None: it could not be asked."""
    try:
        proc = subprocess.run(
            [binary, "-hide_banner", "-filters"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return " subtitles " in proc.stdout if proc.returncode >= 0 else None


def resolve() -> tuple[str, bool]:
    """(ffmpeg_path, has_subtitles)."""
    try:
        return _resolve()
    except _Unsure as found:
        return found.args[0]


@lru_cache(maxsize=1)
def _resolve() -> tuple[str, bool]:
    candidates: list[str] = []
    env = os.environ.get("PUBLIKCLIP_FFMPEG")
    if env:
        candidates.append(env)
    # Our downloaded static. A stop between the two downloads leaves ffmpeg
    # alone; it counts only with its ffprobe, so ensure_capable fetches that.
    if (config.bin_dir() / f"ffprobe{_EXE}").exists():
        candidates.append(str(config.bin_dir() / f"ffmpeg{_EXE}"))
    bundled = os.environ.get("PUBLIKCLIP_BUNDLED_FFMPEG")  # set by the app shell
    if bundled:
        candidates.append(bundled)
    if platform.system() == "Darwin":
        candidates.extend(_KEG_CANDIDATES)
    path_ffmpeg = shutil.which("ffmpeg")
    if path_ffmpeg:
        candidates.append(path_ffmpeg)

    fallback: str | None = None
    unsure = False
    for cand in candidates:
        if not os.path.exists(cand):
            continue
        fallback = fallback or cand
        has = _has_subtitles_filter(cand)
        if has:
            found = (_export_to_path(cand), True)
            if unsure:
                raise _Unsure(found)
            return found
        unsure = unsure or has is None
    if unsure and fallback:
        raise _Unsure((_export_to_path(fallback), False))
    if fallback:
        return _export_to_path(fallback), False
    return "ffmpeg", False


resolve.cache_clear = _resolve.cache_clear


def _export_to_path(binary: str) -> str:
    """Put the chosen binary's directory at the front of this process's PATH.

    Third-party code that shells out to a bare ``ffmpeg``/``ffprobe``
    (whisperx's audio loader, librosa's audioread fallback for mp3 imports,
    …) then finds the same binary publikclip picked. Under the packaged
    app's Finder PATH (/usr/bin:/bin:/usr/sbin:/sbin) it found nothing and
    died with FileNotFoundError, even though ingest had just used a
    perfectly good ffmpeg one resolver call earlier. Idempotent."""
    directory = os.path.dirname(os.path.abspath(binary))
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    if parts[:1] != [directory]:
        rest = [p for p in parts if p != directory]
        os.environ["PATH"] = os.pathsep.join([directory, *rest])
    return binary


def ffmpeg() -> str:
    return resolve()[0]


def ffprobe() -> str:
    """ffprobe next to the resolved ffmpeg when present, else PATH."""
    sibling = Path(ffmpeg()).parent / f"ffprobe{_EXE}"
    if sibling.exists():
        return str(sibling)
    return shutil.which("ffprobe") or "ffprobe"


def supports_captions() -> bool:
    return resolve()[1]


def available() -> bool:
    """Whether any ffmpeg (captions or not) can be run. resolve() falls back
    to the bare name "ffmpeg" when nothing was found, so check that it is a
    real file or on PATH rather than trusting the string."""
    path = ffmpeg()
    return os.path.exists(path) or shutil.which(path) is not None


def _download(url: str, dest: Path) -> bool:
    import httpx

    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=300.0) as res:
            if res.status_code != 200:
                return False
            with open(dest, "wb") as fh:
                for chunk in res.iter_bytes():
                    fh.write(chunk)
        return True
    except (httpx.HTTPError, OSError):
        return False


def _ensure_capable_macos(progress) -> bool:
    arch = "arm64" if platform.machine() == "arm64" else "amd64"
    for tool in ("ffmpeg", "ffprobe"):
        dest = config.bin_dir() / tool
        if dest.exists() and (_has_subtitles_filter(str(dest)) if tool == "ffmpeg" else True):
            continue
        if progress:
            progress(-1, f"Downloading {tool} (one-time, caption support)…")
        zpath = dest.with_suffix(".zip")
        try:
            if not _download(_STATIC_BASE.format(arch=arch, tool=tool), zpath):
                return False
            with zipfile.ZipFile(zpath) as zf:
                for name in zf.namelist():
                    if name.rstrip("/").endswith(tool):
                        with whole_file(dest) as tmp:
                            tmp.write_bytes(zf.read(name))
                        break
            dest.chmod(0o755)
        except (OSError, zipfile.BadZipFile):
            return False
        finally:
            zpath.unlink(missing_ok=True)
    return True


def _ensure_capable_windows(progress) -> bool:
    """One zip carries both tools (BtbN GPL build, libass included)."""
    wanted = {
        "ffmpeg.exe": config.bin_dir() / "ffmpeg.exe",
        "ffprobe.exe": config.bin_dir() / "ffprobe.exe",
    }
    if all(dest.exists() for dest in wanted.values()) and _has_subtitles_filter(
        str(wanted["ffmpeg.exe"])
    ):
        return True
    if progress:
        progress(-1, "Downloading ffmpeg (one-time, caption support)…")
    return any(_fetch_windows(url, wanted) for url in _STATIC_WINDOWS)


def _fetch_windows(url: str, wanted: dict[str, Path]) -> bool:
    zpath = config.bin_dir() / "ffmpeg-static.zip"
    try:
        if not _download(url, zpath):
            return False
        with zipfile.ZipFile(zpath) as zf:
            for name in zf.namelist():
                base = name.rsplit("/", 1)[-1]
                if base in wanted and "/bin/" in name:
                    with whole_file(wanted[base]) as tmp:
                        tmp.write_bytes(zf.read(name))
    except (OSError, zipfile.BadZipFile):
        return False
    finally:
        zpath.unlink(missing_ok=True)
    return all(dest.exists() for dest in wanted.values())


def ensure_capable(progress=None) -> bool:
    """If no libass ffmpeg exists anywhere, download a static build once
    into PUBLIKCLIP_HOME/bin (macOS arm64/x86_64, Windows x64), then
    re-resolve. Returns whether caption burning is available afterwards."""
    if supports_captions():
        return True
    system = platform.system()
    config.ensure_home()
    if system == "Darwin":
        ok = _ensure_capable_macos(progress)
    elif system == "Windows":
        ok = _ensure_capable_windows(progress)
    else:
        return False
    if not ok:
        return False
    resolve.cache_clear()
    return supports_captions()
