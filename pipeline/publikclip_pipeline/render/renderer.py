"""Clip renderer: one ffmpeg filter_complex per clip.

The sendcmd architecture (vendored from mutonby/openshorts punch_in.py +
reframe_v2.py, MIT): the director's per-frame trajectory array becomes a
deduped sendcmd command file driving a labeled crop filter — hard cuts are
just discontinuities in the same array, pans are smooth regions, punch-ins
already live in the w/h values. One decode, one encode:

    sendcmd → crop@c → scale 1080x1920 → subtitles burn → loudnorm

Deduping to change-points matters: a 45 s clip at 25 fps is 1125 frames and
writing every parameter every frame slows the filter measurably (openshorts'
own comment). Even dimensions everywhere — x264/NVENC reject odd ones.

Encoder tiers follow openshorts ffmpeg_utils.py: try hardware
(h264_videotoolbox on macOS), fall back to libx264, mapping quality between
CRF and the hardware encoder's bitrate model.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
from pathlib import Path

from . import ffmpeg_bin

OUT_W = 1080
OUT_H = 1920
X264_CRF = 18
VT_BITRATE = "10M"

_vt_checked: bool | None = None


def _parse_frame_rate(raw: object) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        return val if math.isfinite(val) and val > 0.0 else None
    text = str(raw).strip()
    if not text or text in {"0/0", "0", "N/A"}:
        return None
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            d = float(den)
            if d == 0.0:
                return None
            val = float(num) / d
        else:
            val = float(text)
    except ValueError:
        return None
    return val if math.isfinite(val) and val > 0.0 else None


def probe_source_fps(media_path: str | Path) -> float | None:
    """Best-effort ffprobe lookup of source video frame rate; returns None on failure."""
    try:
        path = Path(media_path)
        if not path.exists():
            return None
        proc = subprocess.run(
            [
                ffmpeg_bin.ffprobe(),
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=avg_frame_rate,r_frame_rate",
                "-print_format", "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout or "{}")
        streams = data.get("streams") or []
        if not streams:
            return None
        video = streams[0]
        avg = _parse_frame_rate(video.get("avg_frame_rate"))
        real = _parse_frame_rate(video.get("r_frame_rate"))
        if avg and real and abs(avg - real) > 1.0 and real > 120.0:
            return avg
        return avg or real
    except Exception:
        return None


def resolve_output_fps(
    source_fps: float | None,
    traj_fps: float = 25.0,
    *,
    min_fps: float = 30.0,
    max_fps: float = 60.0,
) -> float:
    """Choose smooth output frame rate in [min_fps, max_fps] (never choppy 25 fps).

    Camera `sendcmd` timestamps stay driven by `traj_fps`; only the ffmpeg output
    `fps=` filter uses this resolved rate.
    """
    _ = traj_fps
    lo = max(1.0, float(min_fps))
    hi = max(lo, float(max_fps))
    raw = _parse_frame_rate(source_fps)
    if raw is None:
        return lo
    # Snap standard NTSC 1000/1001 rates (29.97 -> 30.0, 59.94 -> 60.0) cleanly.
    for std in (30.0, 60.0):
        if abs(raw - std) <= 0.15:
            raw = std
            break
    return max(lo, min(hi, raw))


def videotoolbox_available() -> bool:
    """Probe once: encode 0.2 s of black through h264_videotoolbox."""
    global _vt_checked
    if _vt_checked is None:
        proc = subprocess.run(
            [
                ffmpeg_bin.ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "color=black:s=320x240:d=0.2",
                "-c:v", "h264_videotoolbox", "-f", "null", "-",
            ],
            capture_output=True, timeout=60,
        )
        _vt_checked = proc.returncode == 0
    return _vt_checked


def default_crop_box(src_w: int, src_h: int) -> tuple[int, int, int, int]:
    """Centered 9:16 even-int (w, h, x, y) crop box clamped inside (src_w, src_h)."""
    base_h = float(src_h)
    base_w = base_h * 9.0 / 16.0
    if base_w > src_w:
        base_w = float(src_w)
        base_h = base_w * 16.0 / 9.0
    wi = max(2, min(int(base_w) - int(base_w) % 2, max(2, src_w - src_w % 2)))
    hi = max(2, min(int(base_h) - int(base_h) % 2, max(2, src_h - src_h % 2)))
    xi = max(0, min((src_w - wi) // 2, src_w - wi))
    yi = max(0, min((src_h - hi) // 2, src_h - hi))
    return (wi, hi, xi - xi % 2, yi - yi % 2)


def crop_boxes(frames: list[list[float]], src_w: int, src_h: int) -> list[tuple[int, int, int, int]]:
    """Director frames [x, y, w, h] → even-int (w, h, x, y) crop boxes,
    clamped in-bounds (openshorts crop_boxes rounding rules)."""
    boxes: list[tuple[int, int, int, int]] = []
    for x, y, w, h in frames:
        wi = max(2, min(int(w) - int(w) % 2, src_w))
        hi = max(2, min(int(h) - int(h) % 2, src_h))
        xi = max(0, min(int(round(x)), src_w - wi))
        yi = max(0, min(int(round(y)), src_h - hi))
        boxes.append((wi, hi, xi - xi % 2, yi - yi % 2))
    return boxes


def sendcmd_lines(boxes: list[tuple[int, int, int, int]], fps: float, target: str = "crop@c") -> list[str]:
    """Per-frame w/h/x/y commands, deduped to change-points (openshorts)."""
    lines: list[str] = []
    prev: tuple[int, int, int, int] | None = None
    for i, box in enumerate(boxes):
        if box == prev:
            continue
        t = i / fps
        w, h, x, y = box
        pw, ph, px, py = prev if prev else (None, None, None, None)
        if w != pw:
            lines.append(f"{t:.4f} {target} w {w};")
        if h != ph:
            lines.append(f"{t:.4f} {target} h {h};")
        if x != px:
            lines.append(f"{t:.4f} {target} x {x};")
        if y != py:
            lines.append(f"{t:.4f} {target} y {y};")
        prev = box
    return lines


def _q(path: str) -> str:
    """ffmpeg filter-option quoting: single quotes make the value literal;
    an embedded quote closes, escapes, reopens ('\\'').

    Windows adds two wrinkles the mac path never sees: backslash is
    ffmpeg's escape character even inside quotes (av_get_token), and the
    drive-letter colon reads as an option separator on some parse levels.
    Forward slashes (fine for libass and every filter) plus an escaped
    colon is the canonical portable form: 'C\\:/Users/…/clip.ass'."""
    text = str(path)
    if os.name == "nt":
        text = text.replace("\\", "/").replace(":", "\\:")
    return "'" + text.replace("'", "'\\''") + "'"


def render_clip(
    media_path: str,
    out_path: Path,
    clip_start: float,
    clip_end: float,
    trajectory: dict,
    ass_path: Path | None,
    fonts_dir: Path | None,
    lufs: float = -14.0,
    true_peak: float = -1.0,
    src_w: int = 1920,
    src_h: int = 1080,
    timeout: float = 1800.0,
    *,
    source_fps: float | None = None,
    max_fps: float = 60.0,
    x264_crf: int | None = None,
) -> None:
    duration = clip_end - clip_start
    boxes = crop_boxes(trajectory["frames"], src_w, src_h)
    if not boxes:
        boxes = [default_crop_box(src_w, src_h)]
    traj_fps = float(trajectory.get("fps", 25))
    detected_fps = source_fps if source_fps is not None else probe_source_fps(media_path)
    out_fps = resolve_output_fps(detected_fps, traj_fps, max_fps=max_fps)

    cmd_path = out_path.with_suffix(".cmd")
    cmd_path.write_text("\n".join(sendcmd_lines(boxes, traj_fps)) + "\n")

    w0, h0, x0, y0 = boxes[0]
    vf_parts = [
        f"sendcmd=f={_q(cmd_path)}",
        f"crop@c=w={w0}:h={h0}:x={x0}:y={y0}",
        f"scale={OUT_W}:{OUT_H}:flags=lanczos",
        "setsar=1",
        f"fps={out_fps:g}",
    ]
    if ass_path is not None:
        sub = f"subtitles=filename={_q(ass_path)}"
        if fonts_dir is not None:
            sub += f":fontsdir={_q(fonts_dir)}"
        vf_parts.append(sub)

    if videotoolbox_available():
        vcodec = ["-c:v", "h264_videotoolbox", "-b:v", VT_BITRATE, "-allow_sw", "1"]
    else:
        crf = X264_CRF if x264_crf is None else int(x264_crf)
        vcodec = [
            "-c:v", "libx264", "-preset", "medium", "-crf", str(crf),
            "-profile:v", "high", "-level", "4.2",
        ]

    args = [
        ffmpeg_bin.ffmpeg(), "-y", "-v", "error",
        "-ss", f"{clip_start:.3f}", "-t", f"{duration:.3f}",
        "-i", media_path,
        "-vf", ",".join(vf_parts),
        "-af", f"loudnorm=I={lufs}:TP={true_peak}:LRA=11",
        *vcodec,
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-movflags", "+faststart",
        "-map_metadata", "-1",  # metadata scrub (openshorts ffmpeg_utils)
        str(out_path),
    ]
    proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    cmd_path.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Render failed: {(proc.stderr or '')[-800:]}")


def verify_output(out_path: Path, expected_duration: float) -> dict:
    """Post-render sanity: exists, has both streams, duration within 1.5 s."""
    proc = subprocess.run(
        [
            ffmpeg_bin.ffprobe(), "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", str(out_path),
        ],
        capture_output=True, text=True, timeout=120,
    )
    import json

    info = json.loads(proc.stdout or "{}")
    streams = info.get("streams", [])
    has_v = any(s.get("codec_type") == "video" for s in streams)
    has_a = any(s.get("codec_type") == "audio" for s in streams)
    duration = float(info.get("format", {}).get("duration", 0.0))
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    width = video.get("width")
    height = video.get("height")
    return {
        "ok": (
            has_v
            and has_a
            and abs(duration - expected_duration) < 1.5
            and width == OUT_W
            and height == OUT_H
        ),
        "duration": duration,
        "width": width,
        "height": height,
    }
