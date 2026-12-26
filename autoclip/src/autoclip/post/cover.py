"""Cover frame for a clip: one JPEG taken from the video, handed to the uploaders as the chosen thumbnail.

A failed cover never blocks a post: make_cover returns None on any problem and never raises.
"""

from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path
from typing import Callable

COVER_AT_SECONDS = 1.0  # a frame this far in carries the hook text; shorter clips use their middle
COVER_TIMEOUT_SECONDS = 60


def cover_time(duration_seconds: float) -> float:
    """min(COVER_AT_SECONDS, duration/2) for a finite duration above 0; 0.0 otherwise (also NaN, infinity)."""
    try:
        d = float(duration_seconds)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(d) or d <= 0:
        return 0.0
    return min(COVER_AT_SECONDS, d / 2.0)


def cover_path_for(video_path: str | Path) -> Path:
    """The video path with its suffix replaced by .cover.jpg, in the same folder."""
    return Path(video_path).with_suffix(".cover.jpg")


def _default_run(argv: list[str]) -> int:
    return subprocess.run(argv, capture_output=True, timeout=COVER_TIMEOUT_SECONDS).returncode


def _non_empty(p: Path) -> bool:
    try:
        return p.is_file() and p.stat().st_size > 0
    except OSError:
        return False


def make_cover(video_path: str | Path, duration_seconds: float,
               run: Callable[[list[str]], int] | None = None) -> Path | None:
    """Write one JPEG frame at cover_time(duration) next to the video. Path when a non-empty file exists, else None.

    An existing non-empty cover is returned without running anything. Never raises.
    """
    try:
        out = cover_path_for(video_path)
        if _non_empty(out):
            return out
        exe = shutil.which("ffmpeg") or "ffmpeg"
        argv = [exe, "-y", "-v", "error", "-ss", f"{cover_time(duration_seconds):.3f}", "-i", str(video_path),
                "-frames:v", "1", "-q:v", "2", str(out)]
        code = (run or _default_run)(argv)
        if code != 0:
            return None
        return out if _non_empty(out) else None
    except Exception:  # noqa: BLE001  a cover is optional, nothing here may stop a post
        return None
