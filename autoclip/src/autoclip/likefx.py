"""Like-reminder finishing overlay for short vertical clips (Instagram Reels and YouTube Shorts).

Applies a brief, polished, hand-drawn like interaction animation (transparent RGBA overlay
composited with ffmpeg) and an optional short sound effect mixed under the original audio
without clipping above 0 dBFS.

Invariants: autoclip/docs/INVARIANTS.md (LF1..LF7).
"""

from __future__ import annotations

import json
import math
import shutil
import sqlite3
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from . import clipsterbrief, disclosure, picture_rules, requirements
from .config import Config, log_event
from .types import Campaign

STAGE = "likefx"

MAX_EFFECT_DURATION_S = 1.6
DEFAULT_EFFECT_DURATION_S = 1.25
MIN_EFFECT_DURATION_S = 0.60
MIN_START_SECONDS = 3.0
END_TAIL_MARGIN_S = 0.45
DEFAULT_TRIAL_LIMIT = 5

SUPPORTED_PLATFORMS: tuple[str, ...] = ("instagram", "youtube")
TIMING_MODES: tuple[str, ...] = ("end", "mid")

SFX_RELATIVE_PATH = Path("sfx") / "like.mp3"
METADATA_TAG = "autoclip_likefx"

# Video encoding settings matching campaignlogo.py for visual fidelity outside the window.
FFMPEG_CRF = 16
FFMPEG_PRESET = "fast"
FFMPEG_TIMEOUT_S = 300
FPS_TOLERANCE_RATIO = 0.01

# Audio mixing settings: mix short SFX cleanly underneath dialogue with brickwall limiter < 0 dBFS.
SFX_GAIN_LINEAR = 0.28  # ~ -11.0 dB relative to SFX level
AUDIO_LIMITER_CEILING = 0.891  # -1.0 dBFS ceiling so decoded AAC stays strictly <= 0 dBFS
AUDIO_BITRATE = "192k"

# Normalized forbidden vertical/horizontal regions matching platform chrome, captions, and ad labels.
TOP_CHROME_AD_BAND = (0.00, 0.16)
DEFAULT_CAPTION_BAND = (0.58, 0.79)
BOTTOM_CHROME_AD_BAND = (0.78, 1.00)
RIGHT_RAIL_BOX = (0.84, 0.40, 1.00, 1.00)

# Overlay sizing relative to frame short side (min(width, height)).
# 0.52 * W canvas holds a ~30% W heart (with overshoot + soft shadow + ripples)
# and a ~24% W thumb-up inside a frosted badge while staying clear of captions and right rail.
DEFAULT_OVERLAY_SIZE_RATIO = 0.52
MIN_OVERLAY_SIZE_RATIO = 0.16
DEFAULT_CENTER_X_RATIO = 0.50
DEFAULT_CENTER_Y_RATIO = 0.42


@dataclass(frozen=True)
class EffectWindow:
    start_s: float
    duration_s: float
    end_s: float
    n_frames: int
    fps: float


@dataclass(frozen=True)
class Box:
    x0: int
    y0: int
    x1: int
    y1: int

    @property
    def width(self) -> int:
        return max(0, self.x1 - self.x0)

    @property
    def height(self) -> int:
        return max(0, self.y1 - self.y0)

    def intersects(self, other: "Box") -> bool:
        return self.x0 < other.x1 and self.x1 > other.x0 and self.y0 < other.y1 and self.y1 > other.y0


@dataclass(frozen=True)
class LikeFxResult:
    input_path: Path
    output_path: Path
    platform: str
    timing: str
    window: EffectWindow
    box: Box
    used_sound: bool
    sound_path: Path | None
    width: int
    height: int
    fps: float
    input_duration_s: float
    output_duration_s: float
    input_peak_db: float | None
    output_peak_db: float | None


def normalize_platform(platform: str | None) -> str:
    p = str(platform or "").strip().lower()
    if p in ("ig", "reels", "instagram"):
        return "instagram"
    if p in ("yt", "shorts", "youtube"):
        return "youtube"
    return p


def normalize_timing(timing: str | None) -> str:
    t = str(timing or "").strip().lower()
    if t in TIMING_MODES:
        return t
    raise ValueError(f"unsupported timing mode: {timing!r} (expected 'end' or 'mid')")


def _even(n: float, minimum: int = 2) -> int:
    v = int(round(n))
    v = max(minimum, v)
    return v if v % 2 == 0 else v + 1


def _parse_fps(rate_str: str | None) -> float:
    s = str(rate_str or "").strip()
    if not s or s == "0/0":
        return 0.0
    if "/" in s:
        a, b = s.split("/", 1)
        try:
            num, den = float(a), float(b)
            return num / den if den > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def probe_video(video_path: Path | str, *, ffprobe_bin: str = "ffprobe") -> dict[str, Any]:
    """Read width, height, duration, fps, audio stream details, and format tags via ffprobe."""
    p = Path(video_path)
    if not p.is_file():
        raise FileNotFoundError(f"video file not found: {p}")
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_entries",
        "format=duration,size:format_tags:stream=codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,sample_rate,channels,channel_layout,duration",
        "-of",
        "json",
        str(p),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {p}: {res.stderr.strip()[:300]}")
    data = json.loads(res.stdout or "{}")
    streams = data.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if vstream is None:
        raise RuntimeError(f"no video stream found in {p}")
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = data.get("format") or {}
    tags = {str(k).lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}
    fps = _parse_fps(vstream.get("avg_frame_rate")) or _parse_fps(vstream.get("r_frame_rate")) or 30.0
    raw_dur = fmt.get("duration") or vstream.get("duration") or 0.0
    try:
        dur = float(raw_dur)
    except (TypeError, ValueError):
        dur = 0.0
    width = int(vstream.get("width") or 0)
    height = int(vstream.get("height") or 0)
    if width <= 0 or height <= 0:
        raise RuntimeError(f"invalid video dimensions {width}x{height} in {p}")
    sr = 48000
    channels = 2
    if astream is not None:
        try:
            sr = int(astream.get("sample_rate") or 48000)
        except (TypeError, ValueError):
            sr = 48000
        try:
            channels = int(astream.get("channels") or 2)
        except (TypeError, ValueError):
            channels = 2
    return {
        "width": width,
        "height": height,
        "duration_s": dur,
        "fps": fps,
        "r_frame_rate": str(vstream.get("r_frame_rate") or ""),
        "avg_frame_rate": str(vstream.get("avg_frame_rate") or ""),
        "has_audio": astream is not None,
        "audio_sample_rate": sr,
        "audio_channels": channels,
        "size_bytes": int(fmt.get("size") or p.stat().st_size),
        "tags": tags,
        "has_like_fx_tag": METADATA_TAG in tags or "autoclip:likefx" in tags.get("comment", ""),
    }


def probe_peak_db(video_path: Path | str, *, ffmpeg_bin: str = "ffmpeg") -> float | None:
    """Measure audio max_volume in dBFS via ffmpeg volumedetect, or None if no audio."""
    cmd = [
        ffmpeg_bin,
        "-nostats",
        "-i",
        str(video_path),
        "-vn",
        "-af",
        "volumedetect",
        "-f",
        "null",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    for line in (res.stderr or "").splitlines():
        if "max_volume:" in line:
            part = line.split("max_volume:", 1)[1].strip()
            token = part.split()[0] if part.split() else ""
            try:
                val = float(token)
                if math.isfinite(val):
                    return val
            except ValueError:
                pass
    return None


def compute_window(
    duration_s: float,
    timing: str = "end",
    *,
    fps: float = 30.0,
    effect_duration_s: float = DEFAULT_EFFECT_DURATION_S,
) -> EffectWindow | None:
    """Compute a valid effect time window [start_s, end_s] satisfying LF2.

    Invariants enforced:
      - start_s >= MIN_START_SECONDS (3.0 s)
      - 0 < duration_s <= MAX_EFFECT_DURATION_S (1.6 s)
      - end_s = start_s + duration_s <= clip duration_s
    Returns None when the clip is too short to fit the effect after 3.0 s.
    """
    mode = normalize_timing(timing)
    try:
        clip_dur = float(duration_s)
        fps_val = float(fps)
        req_eff = float(effect_duration_s)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(clip_dur) and math.isfinite(fps_val) and math.isfinite(req_eff)):
        return None
    if fps_val <= 0 or clip_dur <= MIN_START_SECONDS:
        return None

    # Snap minimum allowed start to the next frame boundary >= 3.0 s.
    min_start_frame = int(math.ceil(MIN_START_SECONDS * fps_val - 1e-9))
    min_start = min_start_frame / fps_val
    avail = clip_dur - min_start
    if avail < MIN_EFFECT_DURATION_S:
        return None

    eff = min(MAX_EFFECT_DURATION_S, max(MIN_EFFECT_DURATION_S, req_eff))
    # Cap frame count strictly <= floor(MAX_EFFECT_DURATION_S * fps) so duration <= 1.6 s.
    max_frames_cap = max(1, int(math.floor(MAX_EFFECT_DURATION_S * fps_val + 1e-9)))
    max_frames_avail = max(1, int(math.floor(avail * fps_val + 1e-9)))
    n_frames = min(max_frames_cap, max_frames_avail, max(1, int(round(eff * fps_val))))
    eff_actual = n_frames / fps_val
    if eff_actual < MIN_EFFECT_DURATION_S - 1e-6 or eff_actual > MAX_EFFECT_DURATION_S + 1e-9:
        return None

    tail_margin = END_TAIL_MARGIN_S if avail >= eff_actual + END_TAIL_MARGIN_S else max(0.0, (avail - eff_actual) * 0.5)
    latest_start = clip_dur - eff_actual - tail_margin
    latest_start_frame = int(math.floor(latest_start * fps_val + 1e-9))
    if latest_start_frame < min_start_frame:
        latest_start_frame = min_start_frame

    if mode == "end":
        start_frame = latest_start_frame
    else:
        target_mid = 0.48 * clip_dur - (eff_actual / 2.0)
        mid_frame = int(round(target_mid * fps_val))
        start_frame = max(min_start_frame, min(latest_start_frame, mid_frame))

    start_s = start_frame / fps_val
    end_s = start_s + eff_actual
    if start_s < MIN_START_SECONDS - 1e-9 or end_s > clip_dur + 1e-6 or eff_actual > MAX_EFFECT_DURATION_S + 1e-9:
        return None
    return EffectWindow(
        start_s=start_s,
        duration_s=eff_actual,
        end_s=end_s,
        n_frames=n_frames,
        fps=fps_val,
    )


def _norm_box(raw: Any, width: int, height: int) -> Box | None:
    if isinstance(raw, Box):
        return raw
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            x0, y0, x1, y1 = [float(v) for v in raw]
        except (TypeError, ValueError):
            return None
        if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
            return None
        if max(abs(x0), abs(y0), abs(x1), abs(y1)) <= 1.0 + 1e-6:
            return Box(
                int(math.floor(x0 * width)),
                int(math.floor(y0 * height)),
                int(math.ceil(x1 * width)),
                int(math.ceil(y1 * height)),
            )
        return Box(int(math.floor(x0)), int(math.floor(y0)), int(math.ceil(x1)), int(math.ceil(y1)))
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        # Vertical band (y0, y1) spanning full width.
        try:
            y0, y1 = float(raw[0]), float(raw[1])
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(y0) and math.isfinite(y1)):
            return None
        if max(abs(y0), abs(y1)) <= 1.0 + 1e-6:
            return Box(0, int(math.floor(y0 * height)), width, int(math.ceil(y1 * height)))
        return Box(0, int(math.floor(y0)), width, int(math.ceil(y1)))
    return None


def default_forbidden_boxes(
    width: int,
    height: int,
    *,
    clip_meta: dict[str, Any] | None = None,
) -> list[Box]:
    """Forbidden pixel regions: top chrome/ad band, caption/subtitle band, bottom UI/ad band, right rail, and clip_meta boxes."""
    boxes: list[Box] = [
        Box(0, int(math.floor(TOP_CHROME_AD_BAND[0] * height)), width, int(math.ceil(TOP_CHROME_AD_BAND[1] * height))),
        Box(0, int(math.floor(DEFAULT_CAPTION_BAND[0] * height)), width, int(math.ceil(DEFAULT_CAPTION_BAND[1] * height))),
        Box(0, int(math.floor(BOTTOM_CHROME_AD_BAND[0] * height)), width, int(math.ceil(BOTTOM_CHROME_AD_BAND[1] * height))),
        Box(
            int(math.floor(RIGHT_RAIL_BOX[0] * width)),
            int(math.floor(RIGHT_RAIL_BOX[1] * height)),
            int(math.ceil(RIGHT_RAIL_BOX[2] * width)),
            int(math.ceil(RIGHT_RAIL_BOX[3] * height)),
        ),
    ]
    meta = clip_meta if isinstance(clip_meta, dict) else {}
    for key in ("caption_band", "caption_box", "subtitle_band", "subtitle_box", "ad_label_box", "ad_label_band"):
        if key in meta and meta[key] is not None:
            b = _norm_box(meta[key], width, height)
            if b is not None and b.width > 0 and b.height > 0:
                boxes.append(b)
    extra = meta.get("forbidden_boxes")
    if isinstance(extra, (list, tuple)):
        for item in extra:
            b = _norm_box(item, width, height)
            if b is not None and b.width > 0 and b.height > 0:
                boxes.append(b)
    return boxes


def compute_overlay_box(
    width: int,
    height: int,
    *,
    platform: str = "instagram",
    clip_meta: dict[str, Any] | None = None,
) -> Box | None:
    """Compute a square overlay placement box inside the frame and disjoint from all forbidden regions (LF2)."""
    _ = platform
    if width <= 0 or height <= 0:
        return None
    forbidden = default_forbidden_boxes(width, height, clip_meta=clip_meta)
    short_side = min(width, height)
    min_size = _even(short_side * MIN_OVERLAY_SIZE_RATIO, minimum=32)
    preferred_size = _even(short_side * DEFAULT_OVERLAY_SIZE_RATIO, minimum=min_size)

    def _box_at(cx: float, cy: float, size: int) -> Box:
        half = size // 2
        x0 = max(0, min(width - size, int(round(cx)) - half))
        y0 = max(0, min(height - size, int(round(cy)) - half))
        return Box(x0, y0, x0 + size, y0 + size)

    def _clear(b: Box) -> bool:
        if b.x0 < 0 or b.y0 < 0 or b.x1 > width or b.y1 > height:
            return False
        return all(not b.intersects(f) for f in forbidden)

    # Try preferred center first, then scan vertical offsets inside middle safe area, shrinking only if necessary.
    candidate_sizes = [preferred_size]
    if preferred_size > min_size:
        for frac in (0.78, 0.56, 0.35):
            cand = _even(min_size + (preferred_size - min_size) * frac, minimum=min_size)
            if cand not in candidate_sizes:
                candidate_sizes.append(cand)
        candidate_sizes.append(min_size)

    cx_default = DEFAULT_CENTER_X_RATIO * width
    cy_default = DEFAULT_CENTER_Y_RATIO * height
    y_ratios = [DEFAULT_CENTER_Y_RATIO, 0.40, 0.38, 0.44, 0.36, 0.48, 0.32, 0.28, 0.24]
    x_ratios = [DEFAULT_CENTER_X_RATIO, 0.44, 0.56, 0.38, 0.62]

    for size in candidate_sizes:
        if size > width or size > height:
            continue
        b0 = _box_at(cx_default, cy_default, size)
        if _clear(b0):
            return b0
        for yr in y_ratios:
            for xr in x_ratios:
                b = _box_at(xr * width, yr * height, size)
                if _clear(b):
                    return b
    return None


# ---------------------------------------------------------------------------
# Campaign rule eligibility (LF5)
# ---------------------------------------------------------------------------

def campaign_allows_like_fx(
    campaign: Campaign | None,
    rules_text: str | None = "",
    *,
    paid: bool | None = None,
    is_warmup: bool = False,
    is_unpaid: bool = False,
) -> tuple[bool, str]:
    """Return (allowed, reason). Never allows like_fx when rules forbid graphics/overlays/edits
    or when rules are unknown for a paid campaign (LF5)."""
    if is_warmup or is_unpaid:
        return True, "non_paid"

    if campaign is None:
        return False, "unknown_campaign"

    is_paid = disclosure.paid(campaign) if paid is None else bool(paid)

    if is_paid:
        if rules_text is None:
            return False, "unknown_paid_rules"
        if clipsterbrief.applies(campaign) and not clipsterbrief.data(campaign).get("complete"):
            return False, "incomplete_clipster_brief"
        brief_clean = (campaign.brief_text or "").strip()
        extra_clean = (rules_text or "").strip()
        if not brief_clean and not extra_clean:
            return False, "unknown_paid_rules"

    combined = f"{campaign.title or ''}\n{campaign.brief_text or ''}\n{rules_text or ''}".strip()
    if not combined:
        return (False, "unknown_paid_rules") if is_paid else (True, "ok")

    # Read picture demands alongside requirements/edit prohibitions (LF5).
    _ = picture_rules.read(combined, campaign.title or "")
    if requirements.forbids_added_graphics(combined):
        return False, "rules_forbid_graphics_or_edits"

    return True, "ok"


# ---------------------------------------------------------------------------
# Hand-drawn vector-quality RGBA animation renderers (zero copied logos, zero text)
# ---------------------------------------------------------------------------

def _clamp01(x: float) -> float:
    return 0.0 if x <= 0.0 else (1.0 if x >= 1.0 else x)


def _ease_out_cubic(x: float) -> float:
    t = _clamp01(x)
    return 1.0 - (1.0 - t) ** 3


def _ease_in_out_cubic(x: float) -> float:
    t = _clamp01(x)
    return 4.0 * t * t * t if t < 0.5 else 1.0 - ((-2.0 * t + 2.0) ** 3) / 2.0


def _ease_out_back(x: float, overshoot: float = 2.4) -> float:
    t = _clamp01(x)
    c3 = overshoot + 1.0
    return 1.0 + c3 * ((t - 1.0) ** 3) + overshoot * ((t - 1.0) ** 2)


def _sample_cubic(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    steps: int = 32,
) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for i in range(steps):
        t = i / float(steps)
        mt = 1.0 - t
        x = (mt**3) * p0[0] + 3 * (mt**2) * t * p1[0] + 3 * mt * (t**2) * p2[0] + (t**3) * p3[0]
        y = (mt**3) * p0[1] + 3 * (mt**2) * t * p1[1] + 3 * mt * (t**2) * p2[1] + (t**3) * p3[1]
        pts.append((x, y))
    return pts


def _heart_polygon_norm() -> list[tuple[float, float]]:
    """Original symmetric cubic-Bezier heart contour in normalized [-1, 1] space."""
    right_segs = [
        ((0.00, 0.84), (0.34, 0.56), (0.98, 0.18), (0.98, -0.24)),
        ((0.98, -0.24), (0.98, -0.72), (0.58, -0.92), (0.26, -0.78)),
        ((0.26, -0.78), (0.11, -0.71), (0.03, -0.52), (0.00, -0.36)),
    ]
    right_pts: list[tuple[float, float]] = []
    for p0, p1, p2, p3 in right_segs:
        right_pts.extend(_sample_cubic(p0, p1, p2, p3, steps=44))
    right_pts.append((0.00, -0.36))
    left_pts = [(-x, y) for (x, y) in reversed(right_pts[1:-1])]
    return right_pts + left_pts


def _thumb_hand_polygon_norm() -> list[tuple[float, float]]:
    """Original modern rounded thumb-up hand silhouette in normalized [-1, 1] space."""
    segs = [
        # Bottom-left palm corner up to top-left wrist edge
        ((-0.34, 0.54), (-0.34, 0.26), (-0.34, 0.08), (-0.34, -0.08)),
        # Back of thumb rising smoothly to rounded thumb tip
        ((-0.34, -0.08), (-0.20, -0.22), (-0.06, -0.48), (-0.01, -0.74)),
        # Sleek rounded thumb tip
        ((-0.01, -0.74), (0.03, -0.89), (0.24, -0.88), (0.26, -0.68)),
        # Inner thumb curve dropping cleanly into palm saddle
        ((0.26, -0.68), (0.27, -0.44), (0.21, -0.26), (0.17, -0.14)),
        # Top edge of index finger extending right
        ((0.17, -0.14), (0.38, -0.14), (0.54, -0.14), (0.66, -0.14)),
        # Rounded top-right index knuckle
        ((0.66, -0.14), (0.81, -0.14), (0.85, -0.01), (0.81, 0.12)),
        # Gently tapered outer right profile of curled fingers
        ((0.81, 0.12), (0.76, 0.28), (0.71, 0.44), (0.63, 0.56)),
        # Rounded bottom-right pinky corner
        ((0.63, 0.56), (0.58, 0.65), (0.50, 0.66), (0.38, 0.66)),
        # Bottom edge of palm back to bottom-left
        ((0.38, 0.66), (0.10, 0.66), (-0.12, 0.66), (-0.24, 0.66)),
        # Rounded bottom-left palm corner
        ((-0.24, 0.66), (-0.32, 0.66), (-0.34, 0.61), (-0.34, 0.54)),
    ]
    pts: list[tuple[float, float]] = []
    for p0, p1, p2, p3 in segs:
        pts.extend(_sample_cubic(p0, p1, p2, p3, steps=24))
    return pts


def _rounded_rect_polygon_norm(
    x0: float, y0: float, x1: float, y1: float, r: float
) -> list[tuple[float, float]]:
    k = 0.55228475 * r
    segs = [
        ((x0 + r, y0), (x1 - r, y0), (x1 - r, y0), (x1 - r, y0)),
        ((x1 - r, y0), (x1 - r + k, y0), (x1, y0 + r - k), (x1, y0 + r)),
        ((x1, y0 + r), (x1, y1 - r), (x1, y1 - r), (x1, y1 - r)),
        ((x1, y1 - r), (x1, y1 - r + k), (x1 - r + k, y1), (x1 - r, y1)),
        ((x1 - r, y1), (x0 + r, y1), (x0 + r, y1), (x0 + r, y1)),
        ((x0 + r, y1), (x0 + r - k, y1), (x0, y1 - r + k), (x0, y1 - r)),
        ((x0, y1 - r), (x0, y0 + r), (x0, y0 + r), (x0, y0 + r)),
        ((x0, y0 + r), (x0, y0 + r - k), (x0 + r - k, y0), (x0 + r, y0)),
    ]
    pts: list[tuple[float, float]] = []
    for p0, p1, p2, p3 in segs:
        pts.extend(_sample_cubic(p0, p1, p2, p3, steps=12))
    return pts


_HEART_PTS = _heart_polygon_norm()
_THUMB_HAND_PTS = _thumb_hand_polygon_norm()
_THUMB_CUFF_PTS = _rounded_rect_polygon_norm(-0.76, -0.06, -0.45, 0.62, 0.08)


def _transform_pts(
    pts: list[tuple[float, float]],
    cx: float,
    cy: float,
    radius: float,
    angle_deg: float,
) -> list[tuple[float, float]]:
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    out: list[tuple[float, float]] = []
    for x, y in pts:
        rx = (x * ca - y * sa) * radius + cx
        ry = (x * sa + y * ca) * radius + cy
        out.append((rx, ry))
    return out


def _draw_tap_ripple(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    progress: float,
    max_radius: float,
    *,
    fill_alpha_max: float = 0.34,
    ring_alpha_max: float = 0.78,
    ring_width: float = 3.0,
) -> None:
    if progress <= 0.0 or progress >= 1.0:
        return
    p = _ease_out_cubic(progress)
    fade = (1.0 - progress) ** 1.45
    # Soft inner finger-touch disc that flashes quickly and fades.
    disc_r = max(2.0, max_radius * (0.18 + 0.40 * p))
    disc_a = int(round(255 * fill_alpha_max * max(0.0, 1.0 - progress * 1.45)))
    if disc_a > 0:
        draw.ellipse(
            (cx - disc_r, cy - disc_r, cx + disc_r, cy + disc_r),
            fill=(255, 255, 255, disc_a),
        )
    # Crisp expanding touch ripple ring.
    ring_r = max(3.0, max_radius * (0.16 + 0.84 * p))
    ring_a = int(round(255 * ring_alpha_max * fade))
    if ring_a > 0:
        w = max(1, int(round(ring_width * (1.0 - 0.35 * progress))))
        draw.ellipse(
            (cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r),
            outline=(255, 255, 255, ring_a),
            width=w,
        )


def _apply_pearl_gradient(mask_l: Image.Image, alpha_scale: float) -> Image.Image:
    """Create a smooth pearl-white RGBA shape from a luminance mask with subtle top highlight."""
    arr = np.asarray(mask_l, dtype=np.float32) / 255.0
    h, w = arr.shape
    ys = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    # Pure white at top softly shifting to crisp pearl-silver at bottom for tactile depth.
    r = np.clip(255.0 - 11.0 * ys, 0.0, 255.0)
    g = np.clip(255.0 - 9.0 * ys, 0.0, 255.0)
    b = np.clip(255.0 - 4.0 * ys, 0.0, 255.0)
    a = np.clip(arr * alpha_scale * 255.0, 0.0, 255.0)
    rgba = np.empty((h, w, 4), dtype=np.uint8)
    rgba[..., 0] = r.astype(np.uint8)
    rgba[..., 1] = g.astype(np.uint8)
    rgba[..., 2] = b.astype(np.uint8)
    rgba[..., 3] = a.astype(np.uint8)
    return Image.fromarray(rgba, mode="RGBA")


def _drop_shadow_from_mask(mask_l: Image.Image, offset_xy: tuple[int, int], blur_r: float, opacity: float) -> Image.Image:
    h, w = mask_l.size[1], mask_l.size[0]
    shifted = Image.new("L", (w, h), 0)
    shifted.paste(mask_l, offset_xy)
    blurred = shifted.filter(ImageFilter.GaussianBlur(radius=blur_r))
    arr = np.asarray(blurred, dtype=np.float32) * opacity
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    rgba[..., 3] = np.clip(arr, 0.0, 255.0).astype(np.uint8)
    return Image.fromarray(rgba, mode="RGBA")


def render_instagram_frame(size: int, progress: float, duration_s: float = DEFAULT_EFFECT_DURATION_S) -> Image.Image:
    """Render one RGBA frame of the Instagram double-tap + popping white heart animation.

    No platform logos and no text.
    """
    ss = 2
    hi = size * ss
    t = _clamp01(progress) * duration_s
    u = _clamp01(progress)
    cx = hi * 0.5
    cy = hi * 0.52

    canvas = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas, "RGBA")

    # Beat 1: First tap ripple (0.00 -> 0.22 s)
    t1_end = min(0.22, duration_s * 0.18)
    if 0.0 <= t <= t1_end:
        _draw_tap_ripple(
            draw,
            cx - 7.0 * ss,
            cy + 5.0 * ss,
            max(0.08, t / max(1e-6, t1_end)),
            max_radius=hi * 0.26,
            fill_alpha_max=0.36,
            ring_alpha_max=0.84,
            ring_width=4.2 * ss,
        )

    # Beat 2: Second tap ripple (0.11 -> 0.40 s), slightly offset like a real double-tap
    t2_start = min(0.11, duration_s * 0.09)
    t2_end = min(0.40, duration_s * 0.33)
    if t2_start <= t <= t2_end:
        _draw_tap_ripple(
            draw,
            cx + 7.0 * ss,
            cy - 5.0 * ss,
            (t - t2_start) / max(1e-6, t2_end - t2_start),
            max_radius=hi * 0.41,
            fill_alpha_max=0.42,
            ring_alpha_max=0.90,
            ring_width=4.8 * ss,
        )

    # Beat 3..5: White heart pop (~30% of frame width at rest, ~36.5% at overshoot), soft shadow, tilt, fade
    h_start = min(0.15, duration_s * 0.12)
    h_pop = min(0.31, duration_s * 0.25)
    h_settle = min(0.47, duration_s * 0.38)
    h_fade_start = duration_s * 0.74

    if t >= h_start:
        if t < h_pop:
            p = (t - h_start) / max(1e-6, h_pop - h_start)
            scale = 1.22 * _ease_out_cubic(p)
            tilt = -16.0 + 23.0 * _ease_out_cubic(p)  # -16 deg -> +7 deg
            alpha = _ease_out_cubic(min(1.0, p * 1.65))
            y_off = 0.0
        elif t < h_settle:
            p = (t - h_pop) / max(1e-6, h_settle - h_pop)
            # Damped elastic bounce from 1.22 -> 0.94 -> 1.00
            scale = 1.0 + 0.22 * math.exp(-4.3 * p) * math.cos(math.pi * 1.5 * p)
            tilt = 7.0 * (1.0 - _ease_in_out_cubic(p)) - 4.0 * _ease_in_out_cubic(p)
            alpha = 1.0
            y_off = -0.012 * hi * p
        elif t < h_fade_start:
            p = (t - h_settle) / max(1e-6, h_fade_start - h_settle)
            scale = 1.0 + 0.025 * math.sin(math.pi * p)
            tilt = -4.0 + 2.5 * p
            alpha = 1.0
            y_off = (-0.012 - 0.024 * p) * hi
        else:
            p = (t - h_fade_start) / max(1e-6, duration_s - h_fade_start)
            ep = _ease_in_out_cubic(p)
            scale = 1.0 - 0.18 * ep
            tilt = -1.5 + 5.5 * ep
            alpha = (1.0 - p) ** 1.35
            y_off = (-0.036 - 0.048 * ep) * hi

        # Delicate micro-burst dots radiating from heart peak (0.19 -> 0.64 s)
        sp_start = h_start + 0.04
        sp_end = min(duration_s * 0.58, sp_start + 0.45)
        if sp_start <= t <= sp_end:
            sp = (t - sp_start) / max(1e-6, sp_end - sp_start)
            sp_ease = _ease_out_cubic(sp)
            sp_alpha = int(round(255 * 0.88 * ((1.0 - sp) ** 1.3)))
            if sp_alpha > 0:
                angles = (-148, -110, -70, -32, 28, 152)
                for idx, deg in enumerate(angles):
                    rad = math.radians(deg)
                    r_dist = hi * (0.29 + (0.14 + 0.025 * (idx % 2)) * sp_ease)
                    sx = cx + math.cos(rad) * r_dist
                    sy = (cy + y_off) + math.sin(rad) * r_dist
                    dot_r = max(2.0, hi * (0.015 - 0.007 * sp))
                    draw.ellipse(
                        (sx - dot_r, sy - dot_r, sx + dot_r, sy + dot_r),
                        fill=(255, 255, 255, sp_alpha),
                    )

        # In a 0.52*W canvas, heart width = 1.96 * base_radius -> 0.295 * hi gives ~30.1% of W at rest.
        base_radius = hi * 0.295 * max(0.01, scale)
        pts = _transform_pts(_HEART_PTS, cx, cy + y_off, base_radius, tilt)

        mask = Image.new("L", (hi, hi), 0)
        ImageDraw.Draw(mask).polygon(pts, fill=255)

        # Soft multi-spread drop shadow for floating depth over bright or dark video
        shadow = _drop_shadow_from_mask(mask, (0, int(round(8 * ss))), blur_r=14.0 * ss, opacity=0.42 * alpha)
        canvas = Image.alpha_composite(canvas, shadow)

        heart_rgba = _apply_pearl_gradient(mask, alpha)
        canvas = Image.alpha_composite(canvas, heart_rgba)

    _ = u
    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def render_youtube_frame(size: int, progress: float, duration_s: float = DEFAULT_EFFECT_DURATION_S) -> Image.Image:
    """Render one RGBA frame of the YouTube Shorts thumb-up tapped and filling-in animation.

    No platform logos and no text.
    """
    ss = 2
    hi = size * ss
    t = _clamp01(progress) * duration_s
    cx = hi * 0.5
    cy = hi * 0.5

    canvas = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))

    # Timeline milestones across duration_s (~1.25 s):
    #   0.00..0.17: badge + outlined thumb fade/scale in
    #   0.17..0.29: finger tap press-down + touch ripple
    #   0.29..0.54: thumb fills in + overshoot pop + playful tilt + radial micro-sparks
    #   0.54..0.75*D: clean filled hold
    #   0.75*D..1.00*D: smooth scale-down + fade out
    t_in = min(0.17, duration_s * 0.14)
    t_press_end = min(0.29, duration_s * 0.24)
    t_fill_end = min(0.46, duration_s * 0.37)
    t_settle_end = min(0.56, duration_s * 0.46)
    t_fade_start = duration_s * 0.74

    if t < t_in:
        p = _ease_out_cubic(t / max(1e-6, t_in))
        badge_scale = 0.76 + 0.24 * p
        thumb_scale = 0.76 + 0.24 * p
        thumb_tilt = 0.0
        fill_p = 0.0
        alpha = 0.22 + 0.78 * p
    elif t < t_press_end:
        p = _ease_in_out_cubic((t - t_in) / max(1e-6, t_press_end - t_in))
        badge_scale = 1.0 - 0.11 * p
        thumb_scale = 1.0 - 0.15 * p
        thumb_tilt = -6.0 * p
        fill_p = 0.0
        alpha = 1.0
    elif t < t_settle_end:
        p_pop = (t - t_press_end) / max(1e-6, t_settle_end - t_press_end)
        # Badge rebounds cleanly; thumb has punchy overshoot + tilt!
        badge_scale = 0.89 + 0.11 * _ease_out_back(p_pop, overshoot=1.5)
        thumb_scale = 0.85 + 0.15 * _ease_out_back(p_pop, overshoot=3.4)
        # Tilt swings -6 -> -15 -> +5 -> 0
        if p_pop < 0.42:
            q = _ease_out_cubic(p_pop / 0.42)
            thumb_tilt = -6.0 - 9.0 * q
        elif p_pop < 0.75:
            q = _ease_in_out_cubic((p_pop - 0.42) / 0.33)
            thumb_tilt = -15.0 + 20.0 * q
        else:
            q = _ease_out_cubic((p_pop - 0.75) / 0.25)
            thumb_tilt = 5.0 * (1.0 - q)
        fill_p = _ease_out_cubic((t - t_press_end) / max(1e-6, t_fill_end - t_press_end))
        alpha = 1.0
    elif t < t_fade_start:
        badge_scale = 1.0
        thumb_scale = 1.0
        thumb_tilt = 0.0
        fill_p = 1.0
        alpha = 1.0
    else:
        p = _ease_in_out_cubic((t - t_fade_start) / max(1e-6, duration_s - t_fade_start))
        badge_scale = 1.0 - 0.14 * p
        thumb_scale = 1.0 - 0.16 * p
        thumb_tilt = 3.0 * p
        fill_p = 1.0
        alpha = 1.0 - p

    # 1. Frosted dark circular badge with soft drop shadow and subtle rim highlight
    badge_r = hi * 0.375 * max(0.01, badge_scale)
    badge_mask = Image.new("L", (hi, hi), 0)
    ImageDraw.Draw(badge_mask).ellipse(
        (cx - badge_r, cy - badge_r, cx + badge_r, cy + badge_r),
        fill=255,
    )
    badge_shadow = _drop_shadow_from_mask(badge_mask, (0, int(round(7 * ss))), blur_r=13.0 * ss, opacity=0.38 * alpha)
    canvas = Image.alpha_composite(canvas, badge_shadow)

    badge_layer = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(badge_layer, "RGBA")
    # Dark frosted fill; slightly livelier slate-blue tint once liked.
    bg_r = int(round(16 + 12 * fill_p))
    bg_g = int(round(16 + 16 * fill_p))
    bg_b = int(round(20 + 26 * fill_p))
    bg_a = int(round(255 * 0.60 * alpha))
    rim_a = int(round(255 * (0.22 + 0.24 * fill_p) * alpha))
    bdraw.ellipse(
        (cx - badge_r, cy - badge_r, cx + badge_r, cy + badge_r),
        fill=(bg_r, bg_g, bg_b, bg_a),
        outline=(255, 255, 255, rim_a),
        width=max(2, int(round(2.4 * ss))),
    )
    canvas = Image.alpha_composite(canvas, badge_layer)

    # 2. Tap ripple right on press/release (t_in .. t_press_end + 0.22 s)
    rip_start = t_in + 0.02
    rip_end = min(duration_s * 0.50, t_press_end + 0.24)
    if rip_start <= t <= rip_end:
        r_layer = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
        r_draw = ImageDraw.Draw(r_layer, "RGBA")
        _draw_tap_ripple(
            r_draw,
            cx,
            cy,
            (t - rip_start) / max(1e-6, rip_end - rip_start),
            max_radius=hi * 0.47,
            fill_alpha_max=0.30,
            ring_alpha_max=0.82,
            ring_width=3.6 * ss,
        )
        canvas = Image.alpha_composite(canvas, r_layer)

    # 3. Radial micro-tick sparks outside the badge on fill pop (bounded cleanly inside canvas)
    sp_start = t_press_end + 0.02
    sp_end = min(duration_s * 0.60, sp_start + 0.38)
    if sp_start <= t <= sp_end:
        sp = (t - sp_start) / max(1e-6, sp_end - sp_start)
        sp_ease = _ease_out_cubic(sp)
        sp_a = int(round(255 * 0.90 * ((1.0 - sp) ** 1.4) * alpha))
        if sp_a > 0:
            s_layer = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
            s_draw = ImageDraw.Draw(s_layer, "RGBA")
            for k in range(8):
                deg = k * 45.0 - 22.5
                rad = math.radians(deg)
                r0 = badge_r * (1.05 + 0.14 * sp_ease)
                r1 = min(hi * 0.485, r0 + hi * (0.042 * (1.0 - 0.60 * sp)))
                x0, y0 = cx + math.cos(rad) * r0, cy + math.sin(rad) * r0
                x1, y1 = cx + math.cos(rad) * r1, cy + math.sin(rad) * r1
                sw = max(3, int(round(4.0 * ss)))
                s_draw.line((x0, y0, x1, y1), fill=(255, 255, 255, sp_a), width=sw)
                cap_r = sw * 0.5
                s_draw.ellipse((x0 - cap_r, y0 - cap_r, x0 + cap_r, y0 + cap_r), fill=(255, 255, 255, sp_a))
                s_draw.ellipse((x1 - cap_r, y1 - cap_r, x1 + cap_r, y1 + cap_r), fill=(255, 255, 255, sp_a))
            canvas = Image.alpha_composite(canvas, s_layer)

    # 4. Hand-drawn thumbs-up (~24% of frame width at rest inside 0.52*W canvas)
    icon_r = hi * 0.287 * max(0.01, thumb_scale)
    hand_pts = _transform_pts(_THUMB_HAND_PTS, cx, cy + hi * 0.012, icon_r, thumb_tilt)
    cuff_pts = _transform_pts(_THUMB_CUFF_PTS, cx, cy + hi * 0.012, icon_r, thumb_tilt)

    solid_mask = Image.new("L", (hi, hi), 0)
    mdraw = ImageDraw.Draw(solid_mask)
    mdraw.polygon(hand_pts, fill=255)
    mdraw.polygon(cuff_pts, fill=255)

    # Build crisp uniform inner outline mask in O(perimeter) time (no O(K^2) MinFilter stall)
    stroke_px = max(4, int(round(hi * 0.044 * max(0.5, thumb_scale))))
    ring_mask = Image.new("L", (hi, hi), 0)
    rdraw = ImageDraw.Draw(ring_mask)
    rdraw.line(hand_pts + [hand_pts[0]], fill=255, width=stroke_px, joint="curve")
    rdraw.line(cuff_pts + [cuff_pts[0]], fill=255, width=stroke_px, joint="curve")

    solid_arr = np.asarray(solid_mask, dtype=np.float32) / 255.0
    ring_arr = np.asarray(ring_mask, dtype=np.float32) / 255.0
    outline_arr = np.minimum(solid_arr, ring_arr)

    if fill_p <= 0.001:
        combined_arr = outline_arr
    elif fill_p >= 0.999:
        combined_arr = solid_arr
    else:
        # Smooth radial fill-in expanding from the palm center outward!
        yy, xx = np.ogrid[:hi, :hi]
        dist = np.sqrt((xx - cx) ** 2 + (yy - (cy + hi * 0.02)) ** 2)
        max_d = icon_r * 1.15
        edge = fill_p * max_d
        feather = max(2.0, icon_r * 0.16)
        radial_fill = np.clip((edge - dist) / feather + 0.5, 0.0, 1.0)
        combined_arr = np.clip(np.maximum(outline_arr, solid_arr * radial_fill), 0.0, 1.0)

    thumb_mask = Image.fromarray(np.clip(combined_arr * 255.0, 0.0, 255.0).astype(np.uint8), mode="L")
    thumb_shadow = _drop_shadow_from_mask(thumb_mask, (0, int(round(2.5 * ss))), blur_r=4.0 * ss, opacity=0.30 * alpha)
    canvas = Image.alpha_composite(canvas, thumb_shadow)

    thumb_rgba = _apply_pearl_gradient(thumb_mask, alpha)
    canvas = Image.alpha_composite(canvas, thumb_rgba)

    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def render_overlay_frames(
    platform: str,
    size: int,
    n_frames: int,
    duration_s: float,
) -> Iterator[bytes]:
    """Yield raw RGBA byte buffers for each frame of the effect."""
    plat = normalize_platform(platform)
    if plat == "instagram":
        fn = render_instagram_frame
    elif plat == "youtube":
        fn = render_youtube_frame
    else:
        raise ValueError(f"unsupported platform for like_fx: {platform!r}")
    denom = max(1, n_frames - 1)
    for i in range(n_frames):
        progress = i / float(denom) if n_frames > 1 else 0.5
        yield fn(size, progress, duration_s).tobytes()


# ---------------------------------------------------------------------------
# Core finishing step: input finished mp4 + platform + timing -> output mp4
# ---------------------------------------------------------------------------

def _sound_pop_offset_s(platform: str, effect_duration_s: float) -> float:
    """Align the short tap/pop sound with the visual pop beat."""
    if platform == "instagram":
        return min(0.15, effect_duration_s * 0.12)
    return min(0.26, effect_duration_s * 0.21)


def apply_like_fx(
    input_path: Path | str,
    output_path: Path | str,
    platform: str,
    timing: str = "end",
    *,
    sound_path: Path | str | None = None,
    clip_meta: dict[str, Any] | None = None,
    effect_duration_s: float = DEFAULT_EFFECT_DURATION_S,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
) -> LikeFxResult:
    """Apply the like-reminder overlay (and optional sound) to a finished mp4, writing a new mp4.

    Never modifies input_path. Raises on invalid inputs, already-treated clips, or verification failures.
    """
    src = Path(input_path)
    dst = Path(output_path)
    if not src.is_file():
        raise FileNotFoundError(f"input clip not found: {src}")
    if src.resolve() == dst.resolve():
        raise ValueError("output_path must differ from input_path so the original clip stays untouched")

    plat = normalize_platform(platform)
    if plat not in SUPPORTED_PLATFORMS:
        raise ValueError(f"unsupported platform: {platform!r} (expected 'instagram' or 'youtube')")
    mode = normalize_timing(timing)

    if effect_duration_s <= 0 or effect_duration_s > MAX_EFFECT_DURATION_S:
        raise ValueError(f"effect_duration_s must be in (0, {MAX_EFFECT_DURATION_S}], got {effect_duration_s}")

    src_info = probe_video(src, ffprobe_bin=ffprobe_bin)
    if src_info["has_like_fx_tag"]:
        raise RuntimeError(f"clip already carries like_fx: {src}")

    window = compute_window(
        src_info["duration_s"],
        mode,
        fps=src_info["fps"],
        effect_duration_s=effect_duration_s,
    )
    if window is None:
        raise RuntimeError(
            f"clip duration {src_info['duration_s']:.3f}s is too short for like_fx after {MIN_START_SECONDS}s"
        )

    box = compute_overlay_box(
        src_info["width"],
        src_info["height"],
        platform=plat,
        clip_meta=clip_meta,
    )
    if box is None:
        raise RuntimeError(f"no safe placement box disjoint from caption/ad areas in {src_info['width']}x{src_info['height']}")

    sfx: Path | None = None
    if sound_path is not None:
        cand = Path(sound_path)
        if cand.is_file() and cand.stat().st_size > 0:
            sfx = cand

    use_sound = bool(sfx is not None and src_info["has_audio"])
    in_peak = probe_peak_db(src, ffmpeg_bin=ffmpeg_bin) if src_info["has_audio"] else None

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = dst.parent / f".{dst.stem}.likefx.tmp{dst.suffix or '.mp4'}"

    try:
        with tempfile.TemporaryDirectory(prefix="autoclip_likefx_") as tmpdir:
            raw_ov = Path(tmpdir) / "overlay.rgba"
            with raw_ov.open("wb") as fh:
                for chunk in render_overlay_frames(plat, box.width, window.n_frames, window.duration_s):
                    fh.write(chunk)

            fps_str = f"{window.fps:.6f}".rstrip("0").rstrip(".")
            v_filter = (
                f"[1:v]setpts=PTS-STARTPTS+{window.start_s:.6f}/TB[ov];"
                f"[0:v][ov]overlay=x={box.x0}:y={box.y0}:eof_action=pass:"
                f"enable='between(t,{window.start_s:.6f},{window.end_s:.6f})':format=auto[vout]"
            )

            cmd: list[str] = [
                ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-i",
                str(src),
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgba",
                "-s",
                f"{box.width}x{box.height}",
                "-r",
                fps_str,
                "-i",
                str(raw_ov),
            ]

            if use_sound and sfx is not None:
                cmd.extend(["-i", str(sfx)])
                pop_offset = _sound_pop_offset_s(plat, window.duration_s)
                sfx_delay_ms = int(round((window.start_s + pop_offset) * 1000.0))
                sfx_max_dur = max(0.05, window.duration_s - pop_offset)
                sr = int(src_info["audio_sample_rate"] or 48000)
                ch = int(src_info["audio_channels"] or 2)
                ch_layout = "mono" if ch == 1 else "stereo"
                a_filter = (
                    f"[2:a]atrim=0:{sfx_max_dur:.4f},asetpts=PTS-STARTPTS,"
                    f"aresample={sr},aformat=channel_layouts={ch_layout},"
                    f"volume={SFX_GAIN_LINEAR:.4f},adelay={sfx_delay_ms}:all=1[sfx];"
                    f"[0:a]aresample={sr},aformat=channel_layouts={ch_layout}[orig];"
                    f"[orig][sfx]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
                    f"alimiter=limit={AUDIO_LIMITER_CEILING:.4f}:attack=1:release=40:level=disabled:latency=true[aout]"
                )
                filt = f"{v_filter};{a_filter}"
                cmd.extend([
                    "-filter_complex", filt,
                    "-map", "[vout]",
                    "-map", "[aout]",
                    "-c:v", "libx264",
                    "-crf", str(FFMPEG_CRF),
                    "-preset", FFMPEG_PRESET,
                    "-pix_fmt", "yuv420p",
                    "-fps_mode", "passthrough",
                    "-c:a", "aac",
                    "-b:a", AUDIO_BITRATE,
                ])
            else:
                cmd.extend([
                    "-filter_complex", v_filter,
                    "-map", "[vout]",
                    "-map", "0:a?",
                    "-c:v", "libx264",
                    "-crf", str(FFMPEG_CRF),
                    "-preset", FFMPEG_PRESET,
                    "-pix_fmt", "yuv420p",
                    "-fps_mode", "passthrough",
                    "-c:a", "copy",
                ])

            cmd.extend([
                "-metadata", f"{METADATA_TAG}={plat}:{mode}",
                "-movflags", "+faststart+use_metadata_tags",
                str(tmp_out),
            ])

            res = subprocess.run(cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_S)
            if res.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
                raise RuntimeError(f"ffmpeg like_fx render failed: {res.stderr.strip()[:400]}")

        out_info = probe_video(tmp_out, ffprobe_bin=ffprobe_bin)
        if out_info["width"] != src_info["width"] or out_info["height"] != src_info["height"]:
            raise RuntimeError(
                f"output dimensions changed: {out_info['width']}x{out_info['height']} != "
                f"{src_info['width']}x{src_info['height']}"
            )
        one_frame_s = 1.0 / max(1.0, src_info["fps"])
        if src_info["duration_s"] > 0 and abs(out_info["duration_s"] - src_info["duration_s"]) > one_frame_s + 1e-3:
            raise RuntimeError(
                f"output duration drifted by more than one frame: {out_info['duration_s']:.4f}s vs "
                f"{src_info['duration_s']:.4f}s (limit {one_frame_s:.4f}s)"
            )
        if src_info["fps"] > 0 and out_info["fps"] > 0:
            if abs(out_info["fps"] - src_info["fps"]) / src_info["fps"] > FPS_TOLERANCE_RATIO:
                raise RuntimeError(f"output fps drifted: {out_info['fps']:.3f} vs {src_info['fps']:.3f}")

        out_peak = probe_peak_db(tmp_out, ffmpeg_bin=ffmpeg_bin) if out_info["has_audio"] else None
        if use_sound and out_peak is not None and out_peak > 0.0:
            raise RuntimeError(f"output audio clipped above 0 dBFS: {out_peak:.2f} dB")

        tmp_out.replace(dst)
    except BaseException:
        tmp_out.unlink(missing_ok=True)
        raise

    return LikeFxResult(
        input_path=src,
        output_path=dst,
        platform=plat,
        timing=mode,
        window=window,
        box=box,
        used_sound=use_sound,
        sound_path=sfx if use_sound else None,
        width=out_info["width"],
        height=out_info["height"],
        fps=out_info["fps"],
        input_duration_s=src_info["duration_s"],
        output_duration_s=out_info["duration_s"],
        input_peak_db=in_peak,
        output_peak_db=out_peak,
    )


# ---------------------------------------------------------------------------
# Trial accounting in SQLite and fail-safe post-pipeline integration (LF4..LF6)
# ---------------------------------------------------------------------------

def trial_count(conn: sqlite3.Connection) -> int:
    """Count posts that currently carry or have reserved like_fx (excluding failed_safe)."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM posts "
        "WHERE like_fx_timing IS NOT NULL AND like_fx_timing != '' "
        "AND COALESCE(status, '') != 'failed_safe'"
    ).fetchone()
    return int(row["n"] if row is not None else 0)


def clip_has_like_fx(conn: sqlite3.Connection, clip_id: str | None) -> bool:
    """True when clip_id already has a non-failed_safe post with like_fx recorded (LF4)."""
    if not clip_id:
        return False
    row = conn.execute(
        "SELECT 1 FROM posts WHERE clip_id=? "
        "AND like_fx_timing IS NOT NULL AND like_fx_timing != '' "
        "AND COALESCE(status, '') != 'failed_safe' LIMIT 1",
        (clip_id,),
    ).fetchone()
    return row is not None


def choose_trial_timing(cfg: Config, used_count: int) -> str:
    """Choose 'end' or 'mid' from config (supports 'end', 'mid', or 'alternate')."""
    pref = str(getattr(cfg, "like_fx_timing", "end") or "end").strip().lower()
    if pref == "alternate":
        return "end" if (int(used_count) % 2 == 0) else "mid"
    return "mid" if pref == "mid" else "end"


def reserve_trial_slot(
    conn: sqlite3.Connection,
    *,
    idempotency_key: str,
    clip_id: str | None,
    timing: str,
    limit: int = DEFAULT_TRIAL_LIMIT,
) -> bool:
    """Atomically reserve one of the N trial slots on the posts row for idempotency_key (LF4)."""
    mode = normalize_timing(timing)
    cap = max(0, int(limit))
    if cap <= 0:
        return False

    def _do() -> bool:
        row = conn.execute(
            "SELECT clip_id, like_fx_timing, status FROM posts WHERE idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        if row is None:
            return False
        effective_clip = clip_id or row["clip_id"]
        if row["like_fx_timing"]:
            return False
        if trial_count(conn) >= cap:
            return False
        if effective_clip and clip_has_like_fx(conn, effective_clip):
            return False
        conn.execute(
            "UPDATE posts SET like_fx_timing=? WHERE idempotency_key=?",
            (mode, idempotency_key),
        )
        return True

    if conn.in_transaction:
        return _do()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        return _do()


def release_trial_slot(conn: sqlite3.Connection, idempotency_key: str) -> None:
    """Release a reserved like_fx_timing slot on render failure or failed_safe post."""
    sql = (
        "UPDATE posts SET like_fx_timing=NULL WHERE idempotency_key=? "
        "AND COALESCE(status, '') IN ('', 'pending', 'failed_safe')"
    )
    if conn.in_transaction:
        conn.execute(sql, (idempotency_key,))
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(sql, (idempotency_key,))


def likefx_path_for(video_path: Path | str, platform: str, timing: str) -> Path:
    """Derived sibling output path for the finished clip, leaving video_path untouched."""
    p = Path(video_path)
    plat = normalize_platform(platform)
    mode = normalize_timing(timing)
    return p.with_name(f"{p.stem}.likefx.{plat}.{mode}{p.suffix or '.mp4'}")


def sound_path_for(cfg: Config) -> Path | None:
    """Return <autoclip home>/sfx/like.mp3 if present and non-empty, else None (LF7)."""
    cand = cfg.home / SFX_RELATIVE_PATH
    try:
        if cand.is_file() and cand.stat().st_size > 0:
            return cand
    except OSError:
        return None
    return None


def prepare_for_post(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    video_path: Path | str,
    platform: str,
    idempotency_key: str,
    clip_id: str | None = None,
    campaign: Campaign | None = None,
    rules_text: str | None = "",
    paid: bool | None = None,
    is_warmup: bool = False,
    is_unpaid: bool = False,
    clip_meta: dict[str, Any] | None = None,
) -> Path:
    """Optionally apply like_fx right before uploading a finished clip.

    Never raises and never modifies video_path. On any skip or failure, returns Path(video_path)
    so posting continues with the original clip untouched (LF6).
    """
    orig = Path(video_path)
    if not getattr(cfg, "like_fx_enabled", False):
        return orig

    plat = normalize_platform(platform)
    if plat not in SUPPORTED_PLATFORMS:
        return orig

    limit = max(0, int(getattr(cfg, "like_fx_trial_limit", DEFAULT_TRIAL_LIMIT)))
    if limit <= 0:
        return orig

    reserved = False
    out_path: Path | None = None
    try:
        allowed, why = campaign_allows_like_fx(
            campaign,
            rules_text,
            paid=paid,
            is_warmup=is_warmup,
            is_unpaid=is_unpaid,
        )
        if not allowed:
            log_event(cfg, STAGE, "info", "like_fx skipped by campaign rules", key=idempotency_key, reason=why)
            return orig

        used = trial_count(conn)
        if used >= limit:
            return orig
        if clip_id and clip_has_like_fx(conn, clip_id):
            return orig

        timing = choose_trial_timing(cfg, used)
        if not reserve_trial_slot(
            conn,
            idempotency_key=idempotency_key,
            clip_id=clip_id,
            timing=timing,
            limit=limit,
        ):
            return orig
        reserved = True

        out_path = likefx_path_for(orig, plat, timing)
        sfx = sound_path_for(cfg)
        result = apply_like_fx(
            orig,
            out_path,
            plat,
            timing,
            sound_path=sfx,
            clip_meta=clip_meta,
        )
        log_event(
            cfg,
            STAGE,
            "info",
            "like_fx applied",
            key=idempotency_key,
            platform=plat,
            timing=timing,
            used_sound=result.used_sound,
            start_s=round(result.window.start_s, 3),
            duration_s=round(result.window.duration_s, 3),
        )
        return result.output_path
    except Exception as exc:  # noqa: BLE001  LF6: any failure leaves original clip untouched
        if reserved:
            try:
                release_trial_slot(conn, idempotency_key)
            except Exception:  # noqa: BLE001
                pass
        if out_path is not None:
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass
        log_event(
            cfg,
            STAGE,
            "warn",
            "like_fx failed, continuing with original clip",
            key=idempotency_key,
            platform=plat,
            error=f"{type(exc).__name__}: {exc}"[:300],
        )
        return orig
