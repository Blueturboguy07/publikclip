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
import re
import subprocess
from pathlib import Path

from ..jobs.queue import whole_file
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


def source_is_mono(media_path: str | Path) -> bool:
    """Whether the first sound track of a file has one channel; False when that cannot be found out."""
    try:
        proc = subprocess.run(
            [ffmpeg_bin.ffprobe(), "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels",
             "-of", "csv=p=0", str(media_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=30)
        return proc.stdout.strip().strip(",") == "1"
    except Exception:  # noqa: BLE001 - only a matter of 3 dB
        return False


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
            text=True, encoding="utf-8", errors="replace",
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
    preserve_source_fps: bool = False,
) -> float:
    """Choose smooth output frame rate in [min_fps, max_fps] (or native source rate when
    `preserve_source_fps=True`, e.g. 24 fps cinema music videos without 24->30 pulldown judder).

    Camera `sendcmd` timestamps stay driven by `traj_fps`; only the ffmpeg output
    `fps=` filter uses this resolved rate.
    """
    _ = traj_fps
    lo = max(1.0, float(min_fps))
    hi = max(lo, float(max_fps))
    raw = _parse_frame_rate(source_fps)
    if raw is None:
        return lo
    if preserve_source_fps:
        hi = max(1.0, float(max_fps))
        for std in (24.0, 25.0, 30.0, 50.0, 60.0):
            if abs(raw - std) <= 0.15:
                return min(hi, std)
        return round(min(hi, raw), 3)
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
        if proc.returncode < 0:           # stopped by the system: that says nothing about the next clip (HS8)
            return False
        _vt_checked = proc.returncode == 0
    return _vt_checked


def default_crop_box(src_w: int, src_h: int, aspect: float = 9.0 / 16.0) -> tuple[int, int, int, int]:
    """Centered (9:16 unless told otherwise) even-int (w, h, x, y) crop box clamped inside (src_w, src_h)."""
    base_h = float(src_h)
    base_w = base_h * aspect
    if base_w > src_w:
        base_w = float(src_w)
        base_h = base_w / aspect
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
        if x > 0 and x + w >= src_w - 0.5:      # at the end of the source it stays there: a face may reach up to it (HS10)
            xi = src_w - wi
        boxes.append((wi, hi, xi - xi % 2, yi - yi % 2))
    return boxes


PICTURE_CUT_NEAR = 1.5   # trajectory frames between a crop change and the picture cut it belongs to


def change_time(i: int, fps: float, picture_cuts: list[float] | None, source_fps: float | None) -> float:
    """When the crop of trajectory frame `i` starts, on the clock of the source."""
    t = i / fps
    near = min(picture_cuts or [], key=lambda s: abs(s - t), default=None)
    if i and near is not None and abs(near - t) <= PICTURE_CUT_NEAR / fps:
        return max(0.0, near - 0.5 / (source_fps or fps))   # after the last frame of the old picture
    return t


def sendcmd_lines(boxes: list[tuple[int, int, int, int]], fps: float, target: str = "crop@c",
                  picture_cuts: list[float] | None = None, source_fps: float | None = None) -> list[str]:
    """Per-frame w/h/x/y commands, deduped to change-points (openshorts). `picture_cuts`: exact times of the source's
    own cuts. A change of the crop that belongs to one of them comes with its first frame, not up to a frame later."""
    lines: list[str] = []
    prev: tuple[int, int, int, int] | None = None
    for i, box in enumerate(boxes):
        if box == prev:
            continue
        t = change_time(i, fps, picture_cuts, source_fps)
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


def _q(path: str | Path) -> str:
    """Quote a path for the filter option, then for the enclosing filtergraph."""
    value = str(path)
    if os.name == "nt" and not value.startswith(("\\\\?\\", "\\\\.\\")):
        value = value.replace("\\", "/")
    # The outer quotes protect graph punctuation. The option parser still
    # sees the inner escapes for colons, quotes, backslashes and whitespace.
    option = "".join("\\" + char if char in "\\': \t\r\n" else char for char in value)
    return "'" + option.replace("'", "'\\''") + "'"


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
    cmd_path.write_text("\n".join(sendcmd_lines(
        boxes, traj_fps, picture_cuts=(trajectory.get("meta") or {}).get("picture_cuts"), source_fps=detected_fps)) + "\n")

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
        "-af", loudness_filters(lufs, true_peak),
        *vcodec,
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-aac_tns", "0", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart",
        "-map_metadata", "-1",  # metadata scrub (openshorts ffmpeg_utils)
    ]
    # A stopped restyle must leave the finished clip of the last run whole.
    with whole_file(out_path) as tmp:
        try:
            proc = ffmpeg_bin.run(
                [*args, str(tmp)],
                min(timeout, encode_limit_s(duration)),
                "Rendering the clip",
                capture_output=True,
                text=True,
            )
        finally:
            cmd_path.unlink(missing_ok=True)
        if proc.returncode != 0:
            raise RuntimeError(f"Render failed: {(proc.stderr or '')[-800:]}")
        settle_loudness(tmp, lufs, true_peak)


PEAK_ROOM_DB = 0.5         # the audio encoder makes peaks a little higher than they were
# Every encode here has `-aac_tns 0`: with it on, ffmpeg's AAC encoder can make a click more than 10 dB over the peak of the
# sound it was given (measured on speech, version 9.1). The correction of the loudness then threw away every louder try.


def encode_limit_s(duration_s: float) -> float:
    """How long the encoding of a clip of this length may take: 30 times its length, 10 to 30 minutes."""
    return min(1800.0, max(600.0, 30.0 * duration_s))


SOUND_LIMIT_S = 300.0      # for the sound alone, which takes a few seconds


def loudness_filters(lufs: float, true_peak: float) -> str:
    """To the loudness target, then a limiter. `loudnorm` alone lets short peaks through that are over its own limit. It is
    asked at four times the sample rate, so that the limiter sees the true peak."""
    limit = 10 ** ((true_peak - PEAK_ROOM_DB) / 20)
    return (f"loudnorm=I={lufs}:TP={true_peak}:LRA=11,aresample=192000,"
            f"alimiter=limit={limit:.4f}:attack=2:release=60:level=disabled,aresample=48000")


LOUDNESS_TOL_LU = 0.7      # farther from the target than this is corrected; HS6 asks for 1.0 at most
RAISE_MAX_DB = 6.0         # for a clip that is mostly near silence: more would crush its few loud moments
RAISE_SPEECH_MAX_DB = 20.0 # for every other clip: hard peaks take much of what is raised, so 2 LU can cost 6 dB and more
SETTLE_TRIES = 8
NEAR_SILENCE_DB = 30.0     # so far under the loudest 100 ms ...
NEAR_SILENCE_SHARE = 0.8   # ... for so much of the time: "mostly near silence"


def loudness_of(path: Path) -> tuple[float | None, float | None]:
    """(integrated loudness in LUFS, true peak in dBTP) of the sound of a file, None for what cannot be measured."""
    proc = ffmpeg_bin.run(
        [ffmpeg_bin.ffmpeg(), "-hide_banner", "-nostats", "-i", str(path), "-map", "0:a:0", "-af", "ebur128=peak=true:framelog=quiet",
         "-f", "null", "-"], SOUND_LIMIT_S, "Measuring the loudness", capture_output=True, text=True)
    whole = re.findall(r"I:\s*(-?[\d.]+) LUFS", proc.stderr or "")
    peak = re.findall(r"Peak:\s*(-?[\d.]+) dBFS", proc.stderr or "")
    lufs = float(whole[-1]) if whole else None
    return (None if lufs is not None and lufs <= -69.0 else lufs), float(peak[-1]) if peak else None


def settle_loudness(path: Path, lufs: float, true_peak: float) -> dict:
    """`_settle`; when ffmpeg hangs in it, the clip stays as it was rendered and the record says so."""
    try:
        return _settle(path, lufs, true_peak)
    except ffmpeg_bin.Stuck as err:
        for word in ("loud", "best"):
            path.with_name(f"{path.stem}.{word}{path.suffix}").unlink(missing_ok=True)
        return {"lufs": None, "true_peak_db": None, "raised_db": 0.0, "ok": False, "stopped": str(err)}


def _has_sound(path: Path) -> bool:
    """False when nothing can be heard in the file: no sound at all, or silence."""
    proc = ffmpeg_bin.run(
        [ffmpeg_bin.ffmpeg(), "-hide_banner", "-nostats", "-i", str(path), "-map", "0:a?", "-af", "volumedetect", "-f", "null", "-"],
        SOUND_LIMIT_S, "Measuring the loudness", capture_output=True, text=True)
    loudest = re.findall(r"max_volume:\s*(-?[\d.]+|-inf) dB", proc.stderr or "")
    return bool(loudest) and loudest[-1] != "-inf" and float(loudest[-1]) > -70.0


def mostly_near_silence(path: Path) -> bool:
    """HS6: more than 30 dB under its loudest 100 ms for at least 80 % of the time. Speech with pauses is not."""
    import numpy as np

    rate = 16000
    raw = ffmpeg_bin.run([ffmpeg_bin.ffmpeg(), "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(rate), "-f", "f32le", "-"],
                         SOUND_LIMIT_S, "Measuring the loudness", capture_output=True).stdout
    x, n = np.frombuffer(raw, dtype=np.float32).astype(float), rate // 10
    if len(x) < n:
        return False
    power = (x[: len(x) // n * n].reshape(-1, n) ** 2).mean(axis=1)
    return float((power < power.max() * 10 ** (-NEAR_SILENCE_DB / 10)).mean()) >= NEAR_SILENCE_SHARE


def _settle(path: Path, lufs: float, true_peak: float) -> dict:
    """Measure the finished file and bring its sound to the target (HS6). `loudnorm` in one pass steers by what it has heard so far
    and ends too low on speech with hard peaks or many pauses. Every try starts from the sound as it was rendered, so it is encoded
    once more at most; the picture is copied. Returns the record {lufs, true_peak_db, raised_db, ok}; `ok` is None when there is
    nothing to hear."""
    got, peak = loudness_of(path)
    if got is None and not _has_sound(path):
        return {"lufs": None, "true_peak_db": peak, "raised_db": 0.0, "ok": None}
    best, gain = (got, peak, 0.0), 0.0
    room = true_peak - PEAK_ROOM_DB
    most: float | None = None
    yields = 1.0               # LU for each dB of gain: the limiter takes the rest back
    tried = path.with_name(f"{path.stem}.loud{path.suffix}")
    done = path.with_name(f"{path.stem}.best{path.suffix}")
    for _ in range(SETTLE_TRIES):
        if got is None or (abs(got - lufs) <= LOUDNESS_TOL_LU and (peak is None or peak <= true_peak)):
            break
        want = gain + (lufs - got) / yields if abs(got - lufs) > 0.2 else gain
        if want > RAISE_MAX_DB:
            if most is None:
                most = RAISE_MAX_DB if mostly_near_silence(path) else RAISE_SPEECH_MAX_DB
            want = min(most, want)
        if peak is not None and peak > true_peak:
            room -= peak - true_peak + 0.1
        elif abs(want - gain) < 0.05:
            break                                          # as loud as it may be made
        before, step, gain = got, want - gain, want
        limit = 10 ** (room / 20)
        proc = ffmpeg_bin.run(
            [ffmpeg_bin.ffmpeg(), "-y", "-v", "error", "-i", str(path), "-map", "0:v?", "-map", "0:a", "-c:v", "copy", "-af",
             f"volume={gain:.2f}dB,aresample=192000,alimiter=limit={limit:.4f}:attack=2:release=60:level=disabled,aresample=48000",
             "-c:a", "aac", "-aac_tns", "0", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-movflags", "+faststart", "-map_metadata", "-1", str(tried)],
            SOUND_LIMIT_S, "Correcting the loudness", capture_output=True, text=True)
        if proc.returncode != 0:
            break
        got, peak = loudness_of(tried)
        if got is not None and abs(step) >= 0.3:
            yields = min(1.0, max(0.25, (got - before) / step))
        if got is not None and _closer((got, peak), best, lufs, true_peak):
            tried.replace(done)
            best = (got, peak, gain)
    tried.unlink(missing_ok=True)
    if done.exists():
        done.replace(path)
    got, peak, gain = best
    return {"lufs": got, "true_peak_db": peak, "raised_db": round(gain, 2),
            "ok": got is not None and abs(got - lufs) <= 1.0 and (peak is None or peak <= true_peak)}


def _closer(a: tuple, b: tuple, lufs: float, true_peak: float) -> bool:
    """Is (loudness, peak) `a` better than `b`? The peak comes first."""
    over = [max(0.0, (x[1] if x[1] is not None else -99.0) - true_peak) for x in (a, b)]
    return over[0] < over[1] if over[0] != over[1] else abs(a[0] - lufs) < abs(b[0] - lufs)


def verify_output(out_path: Path, expected_duration: float) -> dict:
    """Post-render sanity: exists, has both streams, duration within 1.5 s."""
    proc = subprocess.run(
        [
            ffmpeg_bin.ffprobe(), "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", str(out_path),
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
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
        "streams": has_v and has_a,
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
