"""Looking at one public reference clip (VR8): its caption words, and measurements plus a few frames from a low
resolution copy that lives only in a temporary folder. Logged out, never cookies."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

from ..research.extract import ydl_options
from . import engine_copy

MAX_CLIP_SECONDS = 185
MAX_BYTES = 60 * 1024 * 1024
FRAME_TIMES = (0.0, 0.7, 1.5, 3.0)  # then three spread over the rest
FFMPEG_TIMEOUT_S = 120


def parse_json3(data: dict) -> list[tuple[str, float]]:
    """(word, seconds) of a YouTube json3 caption file."""
    out: list[tuple[str, float]] = []
    for event in data.get("events") or []:
        start = event.get("tStartMs")
        if start is None:
            continue
        for seg in event.get("segs") or []:
            for word in str(seg.get("utf8") or "").split():
                if not (word.startswith("[") and word.endswith("]")):
                    out.append((word, (start + (seg.get("tOffsetMs") or 0)) / 1000.0))
    return out


def _quiet(**extra) -> dict:
    opts = ydl_options()
    opts.pop("skip_download", None)
    return {**opts, "noplaylist": True, "noprogress": True, **extra}


class Media:
    def words(self, url: str) -> list[tuple[str, float]]:
        """Caption words with their times ([] when the video has none we can read). The spoken language track is
        read ("en-orig" or written English captions): YouTube refuses its machine translated tracks quickly."""
        import yt_dlp

        with yt_dlp.YoutubeDL(_quiet(skip_download=True)) as ydl:
            info = ydl.extract_info(url, download=False) or {}
            manual, auto = info.get("subtitles") or {}, info.get("automatic_captions") or {}
            written = [manual[k] for k in manual if k == "en" or k.startswith("en-")]
            spoken = auto.get("en-orig") or (auto.get("en") if str(info.get("language") or "").startswith("en") else None)
            for tracks in [*written, spoken]:
                link = next((t.get("url") for t in tracks or [] if t.get("ext") == "json3"), None)
                if link:
                    data = ydl.urlopen(link).read(MAX_BYTES)
                    return parse_json3(json.loads(data.decode("utf-8")))
        return []

    def measure(self, url: str) -> tuple[dict, bytes | None]:
        """(measured signals, a contact sheet of frames as JPEG or None). The copy is deleted before returning."""
        import yt_dlp

        if not str(url).startswith(("https://", "http://")):
            raise ValueError("url must start with http:// or https://")
        with tempfile.TemporaryDirectory(prefix="recipe_look_") as tmp:
            opts = _quiet(format="b[height<=640]/bv*[height<=640]+ba/b/w", max_filesize=MAX_BYTES,
                          match_filter=yt_dlp.utils.match_filter_func(f"duration<=?{MAX_CLIP_SECONDS}"),
                          outtmpl=os.path.join(tmp, "clip.%(ext)s"))
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.extract_info(url, download=True)
            files = [p for p in Path(tmp).iterdir() if p.name.startswith("clip.") and p.suffix != ".part"]
            if not files:
                raise RuntimeError("the clip could not be downloaded")
            path = str(files[0])
            signals = engine_copy.compact(engine_copy.extract_ffmpeg_signals(path))
            return signals, contact_sheet(path, float(signals.get("duration_seconds") or 0), tmp)


def contact_sheet(path: str, duration: float, tmp: str) -> bytes | None:
    """Seven frames in one picture, left to right: the opening seconds, then the rest of the clip."""
    if duration <= 0:
        return None
    times = [t for t in FRAME_TIMES if t < duration]
    times += [duration * f for f in (0.4, 0.65, 0.92) if duration * f > (times[-1] if times else 0)]
    frames = []
    for i, t in enumerate(times):
        frame = os.path.join(tmp, f"f{i}.jpg")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{t:.2f}", "-i", path, "-frames:v", "1",
                        "-vf", "scale=270:480:force_original_aspect_ratio=decrease,pad=270:480:(ow-iw)/2:(oh-ih)/2",
                        "-y", frame], capture_output=True, timeout=FFMPEG_TIMEOUT_S, check=False)
        if os.path.isfile(frame):
            frames.append(frame)
    if not frames:
        return None
    sheet = os.path.join(tmp, "sheet.jpg")
    inputs = [x for f in frames for x in ("-i", f)]
    join = [] if len(frames) == 1 else ["-filter_complex", f"hstack=inputs={len(frames)}"]
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *inputs, *join, "-frames:v", "1", "-q:v", "4", "-y", sheet],
                   capture_output=True, timeout=FFMPEG_TIMEOUT_S, check=False)
    return Path(sheet).read_bytes() if os.path.isfile(sheet) else None
