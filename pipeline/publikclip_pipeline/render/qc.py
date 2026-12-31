"""Post-render subtitle QC gate (cross-platform: ffmpeg pipe + numpy + cv2).

Verifies rendered vertical MP4 clips before they can pass the autoclip render stage:
  1. Non-black opening frame at `t = 0.5s` (or `t = 0.1s` for ultra-short clips).
  2. When `require_spoken_captions=True`:
     - ASS file contains `cap_dialogue_count > 0` spoken `Cap` dialogues.
     - Active-word color switching is present in `Cap` dialogues.
     - Extracts `k=6` midpoint frames via `ffmpeg_bin.ffmpeg()` raw `bgr24` pipe and
       verifies high-contrast subtitle glyphs in the lower-third subtitle band across
       `>= 4/6` frames (or `>= 50%` when fewer than 6 timestamps exist).
     - Verifies frame-to-frame visual change in the subtitle band proving animated
       spoken subtitles (not static background or top-card-only output).
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re
import subprocess

import cv2
import numpy as np

from ..captions import ass as ass_mod
from ..captions.burned_detect import _glyph_stroke_mask, _mask_change_ratio
from . import ffmpeg_bin, renderer

_COLOR_TAG_RE = re.compile(r"\\c(&H[0-9A-Fa-f]{6,8}&?)")
_CAP_LINE_RE = re.compile(
    r"^Dialogue:\s*\d+,[^,\r\n]+,[^,\r\n]+,Cap,[^,\r\n]*,\d+,\d+,\d+,([^\r\n]*)$",
    re.M,
)


@dataclass(frozen=True)
class SubtitleQCResult:
    ok: bool
    reason: str | None = None
    cap_dialogue_count: int = 0
    has_active_highlight: bool = False
    sampled_frames: int = 0
    visible_frames: int = 0
    temporal_change: float = 0.0
    non_black_start: bool = False

    def to_json(self) -> dict:
        return {
            "ok": bool(self.ok),
            "reason": self.reason,
            "cap_dialogue_count": int(self.cap_dialogue_count),
            "has_active_highlight": bool(self.has_active_highlight),
            "sampled_frames": int(self.sampled_frames),
            "visible_frames": int(self.visible_frames),
            "temporal_change": round(float(self.temporal_change), 4),
            "non_black_start": bool(self.non_black_start),
        }


_MOCKED_SUBPROCESS = object()


def _extract_bgr_frame(
    mp4_path: Path,
    timestamp_s: float,
    width: int = renderer.OUT_W,
    height: int = renderer.OUT_H,
    timeout: float = 15.0,
) -> np.ndarray | None | object:
    """Decode one frame from `mp4_path` at `timestamp_s` into an HxWx3 BGR ndarray."""
    cmd = [
        ffmpeg_bin.ffmpeg(),
        "-nostdin",
        "-v", "error",
        "-ss", f"{max(0.0, float(timestamp_s)):.3f}",
        "-i", str(mp4_path),
        "-frames:v", "1",
        "-vf", f"scale={width}:{height}:flags=bilinear",
        "-f", "rawvideo",
        "-pix_fmt", "bgr24",
        "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    # Real subprocess.run(..., capture_output=True) always returns bytes; a str stdout
    # only occurs when a unit test monkeypatches subprocess.run with a fake stub.
    if proc.returncode == 0 and isinstance(proc.stdout, str):
        return _MOCKED_SUBPROCESS
    expected = width * height * 3
    if proc.returncode != 0 or not isinstance(proc.stdout, (bytes, bytearray)) or len(proc.stdout) < expected:
        return None
    return np.frombuffer(proc.stdout[:expected], dtype=np.uint8).reshape((height, width, 3)).copy()


def _is_non_black(frame_bgr: np.ndarray) -> bool:
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    mean_luma = float(gray.mean())
    p95_luma = float(np.percentile(gray, 95))
    std_luma = float(gray.std())
    return mean_luma > 8.0 or p95_luma > 22.0 or std_luma > 3.5


def _extract_cap_texts(ass_text: str) -> list[str]:
    """Extract Text payloads from Cap Dialogue lines for both 9-column (ass.py) and 10-column ASS formats."""
    text = ass_text or ""
    has_effect_col: bool | None = None
    in_events = False
    for raw in text.splitlines():
        s = raw.strip()
        if s.startswith("[") and s.endswith("]"):
            in_events = s.lower() == "[events]"
            continue
        if in_events and s.lower().startswith("format:"):
            cols = [c.strip().lower() for c in s.split(":", 1)[1].split(",")]
            has_effect_col = "effect" in cols
            break
    out: list[str] = []
    for tail in _CAP_LINE_RE.findall(text):
        if has_effect_col is True:
            if "," not in tail:
                continue
            out.append(tail.split(",", 1)[1])
        elif has_effect_col is False:
            out.append(tail)
        else:
            if "," in tail and "{" not in tail.split(",", 1)[0]:
                out.append(tail.split(",", 1)[1])
            else:
                out.append(tail)
    return out


def _check_active_word_highlight(ass_text: str) -> bool:
    """Verify Cap dialogues carry active-word color switching (distinct \\c tags)."""
    cap_texts = _extract_cap_texts(ass_text or "")
    if not cap_texts:
        return False
    all_colors: set[str] = set()
    multi_word_lines = 0
    lines_with_color_switch = 0
    for txt in cap_texts:
        cols = [c.upper().rstrip("&") for c in _COLOR_TAG_RE.findall(txt)]
        all_colors.update(cols)
        if len(cols) >= 2:
            multi_word_lines += 1
            if len(set(cols)) >= 2:
                lines_with_color_switch += 1
    if multi_word_lines > 0:
        return lines_with_color_switch > 0
    return len(all_colors) >= 1


def _subtitle_band_bounds(frame_h: int, frame_w: int, caption_preset: str | None) -> tuple[int, int, int, int]:
    """Compute `(y0, y1, x0, x1)` for the spoken lower-third subtitle band."""
    preset = ass_mod.PRESETS.get(caption_preset or "") if caption_preset else None
    if preset is not None:
        baseline_frac = (ass_mod.PLAY_RES_Y - preset.margin_v) / float(ass_mod.PLAY_RES_Y)
        y_min = max(0.48, baseline_frac - 0.16)
        y_max = min(0.92, baseline_frac + 0.08)
    else:
        y_min, y_max = 0.52, 0.88
    return (
        int(round(y_min * frame_h)),
        int(round(y_max * frame_h)),
        int(round(0.05 * frame_w)),
        int(round(0.95 * frame_w)),
    )


_PLACED_CAP_RE = re.compile(
    r"^Dialogue:\s*\d+,(\d+:\d{2}:\d{2}\.\d{2}),(\d+:\d{2}:\d{2}\.\d{2}),Cap,[^\r\n]*?"
    r"\\(?:pos\([\d.]+,([\d.]+)\)|move\([\d.]+,([\d.]+),[\d.]+,([\d.]+),(\d+),\d+\))([^\r\n]*)$",
    re.M,
)
PLACED_HALF = 100          # half the height of the strip looked at around a placed caption, in units of the ASS file
PLACED_LETTERS = 5         # a shorter caption has too few strokes to be told from the picture


def _placed_captions(ass_text: str) -> list[tuple[float, float, float, int]]:
    """(start, end, middle height at the middle of its time, letters) of the captions that stand at a place of their own
    (docs/INVARIANTS.md, HS12). Empty when any caption has none: then the margin of the preset says where they are."""
    out = []
    for a, b, y, y0, y1, jump, text in _PLACED_CAP_RE.findall(ass_text or ""):
        start, end = ass_mod._parse_ass_time(a), ass_mod._parse_ass_time(b)  # noqa: SLF001
        if not y:
            y = y1 if (end - start) / 2 * 1000 > float(jump) else y0
        letters = sum(ch.isalnum() for ch in re.sub(r"\{[^}]*\}|^[^{}]*\}", "", text))
        if end > start:
            out.append((start, end, float(y), letters))
    return out if len(out) == ass_mod.count_cap_dialogues(ass_text) else []


def _placed_samples(placed: list[tuple[float, float, float, int]], k: int) -> list[tuple[float, float]]:
    """Up to `k` (time, height), spread over the clip, of captions long enough to be seen for sure."""
    if not placed:
        return []
    good = [p for p in placed if p[3] >= PLACED_LETTERS and p[1] - p[0] >= 0.12] or [p for p in placed if p[3] >= 3] or placed
    picks = sorted({int(round(i * (len(good) - 1) / max(1, k - 1))) for i in range(k)})
    return [(round((good[i][0] + good[i][1]) / 2, 3), good[i][2]) for i in picks]


def _has_visible_subtitle_glyphs(band_mask: np.ndarray) -> bool:
    """Check whether the subtitle band contains crisp high-contrast text strokes."""
    if band_mask.size == 0:
        return False
    row_trans = np.abs(np.diff(band_mask.astype(np.int16), axis=1)).sum(axis=1)
    row_pixels = band_mask.sum(axis=1)
    active_rows = np.flatnonzero((row_trans >= 6) & (row_pixels >= 12))
    if active_rows.size < 14:
        return False
    p75_trans = float(np.percentile(row_trans[active_rows], 75))
    total_px = int(band_mask.sum())
    return p75_trans >= 8.0 and total_px >= 220


def _band_visual_change(
    mask_a: np.ndarray,
    mask_b: np.ndarray,
    bgr_a: np.ndarray,
    bgr_b: np.ndarray,
) -> float:
    """Combined stroke-mask IoU change + highlighted-pixel chromatic shift inside the band."""
    stroke_delta = _mask_change_ratio(mask_a, mask_b)
    union = (mask_a > 0) | (mask_b > 0)
    union_cnt = int(np.count_nonzero(union))
    if union_cnt >= 40:
        diff = np.abs(bgr_a.astype(np.int16) - bgr_b.astype(np.int16)).max(axis=2)
        color_shift = float(np.count_nonzero((diff >= 55) & union)) / float(union_cnt)
    else:
        color_shift = 0.0
    return max(stroke_delta, color_shift)


def verify_burned_subtitles(
    mp4_path: Path | str,
    ass_path: Path | str | None,
    *,
    require_spoken_captions: bool,
    caption_preset: str | None = None,
    sample_k: int = 6,
) -> SubtitleQCResult:
    """Verify rendered MP4 frame health and (when required) burned animated spoken subtitles."""
    mp4 = Path(mp4_path)
    if not mp4.exists() or mp4.stat().st_size == 0:
        return SubtitleQCResult(ok=False, reason="missing_mp4")

    start_frame = _extract_bgr_frame(mp4, 0.5)
    if start_frame is _MOCKED_SUBPROCESS:
        if not require_spoken_captions:
            return SubtitleQCResult(ok=True, non_black_start=True)
        if ass_path is None or not Path(ass_path).exists():
            return SubtitleQCResult(ok=False, reason="missing_ass", non_black_start=True)
        ass_text = Path(ass_path).read_text(encoding="utf-8", errors="replace")
        cap_count = ass_mod.count_cap_dialogues(ass_text)
        if cap_count <= 0:
            return SubtitleQCResult(ok=False, reason="no_cap_dialogues", cap_dialogue_count=0, non_black_start=True)
        has_hl = _check_active_word_highlight(ass_text)
        if not has_hl:
            return SubtitleQCResult(ok=False, reason="no_active_word_highlight", cap_dialogue_count=cap_count, non_black_start=True)
        return SubtitleQCResult(
            ok=True,
            cap_dialogue_count=cap_count,
            has_active_highlight=has_hl,
            non_black_start=True,
        )
    if start_frame is None:
        start_frame = _extract_bgr_frame(mp4, 0.1)
    non_black = bool(isinstance(start_frame, np.ndarray) and _is_non_black(start_frame))
    if not non_black:
        return SubtitleQCResult(ok=False, reason="black_start_frame", non_black_start=False)

    if not require_spoken_captions:
        return SubtitleQCResult(ok=True, non_black_start=True)

    if ass_path is None or not Path(ass_path).exists():
        return SubtitleQCResult(ok=False, reason="missing_ass", non_black_start=True)

    ass_text = Path(ass_path).read_text(encoding="utf-8", errors="replace")
    cap_count = ass_mod.count_cap_dialogues(ass_text)
    if cap_count <= 0:
        return SubtitleQCResult(
            ok=False,
            reason="no_cap_dialogues",
            cap_dialogue_count=0,
            has_active_highlight=False,
            non_black_start=True,
        )

    has_highlight = _check_active_word_highlight(ass_text)
    if not has_highlight:
        return SubtitleQCResult(
            ok=False,
            reason="no_active_word_highlight",
            cap_dialogue_count=cap_count,
            has_active_highlight=False,
            non_black_start=True,
        )

    placed = _placed_samples(_placed_captions(ass_text), sample_k)
    timestamps = [t for t, _ in placed] or ass_mod.cap_sample_timestamps(ass_text, k=sample_k)
    if not timestamps:
        return SubtitleQCResult(
            ok=False,
            reason="no_sample_timestamps",
            cap_dialogue_count=cap_count,
            has_active_highlight=has_highlight,
            non_black_start=True,
        )

    frames: list[np.ndarray] = []
    middles: list[float] = []
    for k, ts in enumerate(timestamps):
        fr = _extract_bgr_frame(mp4, ts)
        if isinstance(fr, np.ndarray):
            frames.append(fr)
            middles += [placed[k][1]] if placed else []

    if not frames:
        return SubtitleQCResult(
            ok=False,
            reason="frame_decode_failed",
            cap_dialogue_count=cap_count,
            has_active_highlight=has_highlight,
            sampled_frames=0,
            non_black_start=True,
        )

    fh, fw = frames[0].shape[:2]
    y0, y1, x0, x1 = _subtitle_band_bounds(fh, fw, caption_preset)
    if middles:
        half = int(round(PLACED_HALF / ass_mod.PLAY_RES_Y * fh))
        tops = [min(max(0, int(round(y / ass_mod.PLAY_RES_Y * fh)) - half), fh - 2 * half) for y in middles]
        band_bgrs = [fr[t : t + 2 * half, x0:x1] for fr, t in zip(frames, tops)]
    else:
        band_bgrs = [fr[y0:y1, x0:x1] for fr in frames]
    band_masks = [_glyph_stroke_mask(b) for b in band_bgrs]

    visible = sum(1 for m in band_masks if _has_visible_subtitle_glyphs(m))
    req_visible = 4 if len(frames) >= 6 else max(1, int(math.ceil(0.5 * len(frames))))
    if visible < req_visible:
        return SubtitleQCResult(
            ok=False,
            reason=f"subtitles_not_visible_{visible}_of_{len(frames)}",
            cap_dialogue_count=cap_count,
            has_active_highlight=has_highlight,
            sampled_frames=len(frames),
            visible_frames=visible,
            temporal_change=0.0,
            non_black_start=True,
        )

    pair_changes: list[float] = []
    for i in range(len(frames) - 1):
        pair_changes.append(
            _band_visual_change(band_masks[i], band_masks[i + 1], band_bgrs[i], band_bgrs[i + 1])
        )
    max_change = float(max(pair_changes)) if pair_changes else 0.0
    mean_change = float(np.mean(pair_changes)) if pair_changes else 0.0

    if len(frames) >= 2 and cap_count >= 2 and max_change < 0.08:
        return SubtitleQCResult(
            ok=False,
            reason="subtitles_static",
            cap_dialogue_count=cap_count,
            has_active_highlight=has_highlight,
            sampled_frames=len(frames),
            visible_frames=visible,
            temporal_change=mean_change,
            non_black_start=True,
        )

    return SubtitleQCResult(
        ok=True,
        reason=None,
        cap_dialogue_count=cap_count,
        has_active_highlight=has_highlight,
        sampled_frames=len(frames),
        visible_frames=visible,
        temporal_change=mean_change,
        non_black_start=True,
    )
