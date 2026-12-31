"""Cross-platform burned-in source caption detector (ffmpeg + numpy + cv2).

Works identically on Windows and macOS with zero OS-specific dependencies
(never imports pyobjc). Samples 10-16 cropped 1080x1920 frames across speech
timestamps of a candidate clip and checks the subtitle zones for:

  1. Dynamic burned-in subtitles (y = 0.52..0.92, x = 0.10..0.90):
     high-contrast outlined/shadowed glyph strokes in compact horizontal text
     rows (h ~ 1.8%..8.8% of frame height) with multi-letter horizontal edge
     alternations, connected-component glyph uniformity (>= 4 horizontal
     letter-like components, aspect 0.18..1.35, consistent height & baseline),
     and temporal change across speech timestamps at a consistent y band.
  2. Horizontally sliced source subtitles (y = 0.78..0.96 running right into
     x < 0.03 or x > 0.97 when a 16:9 video with bottom subtitles was
     center-cropped to 9:16), also validated with glyph uniformity.

Only reports `has_burned_captions = True` when `confidence >= 0.85`.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import subprocess
from typing import Sequence

import cv2
import numpy as np

from ..camera import layouts, tiles
from ..render import ffmpeg_bin, renderer

OUT_W = renderer.OUT_W  # 1080
OUT_H = renderer.OUT_H  # 1920

MIN_SAMPLES = 10
MAX_SAMPLES = 16
BURNED_CONFIDENCE_THRESHOLD = 0.85


@dataclass(frozen=True)
class BurnedCaptionResult:
    has_burned_captions: bool
    reason: str | None = None
    band_y: tuple[float, float] | None = None
    sliced_edge: bool = False
    matched_frames: int = 0
    sampled_frames: int = 0
    temporal_change: float = 0.0
    confidence: float = 0.0

    def to_json(self) -> dict:
        return {
            "has_burned_captions": bool(self.has_burned_captions),
            "reason": self.reason,
            "band_y": [round(self.band_y[0], 4), round(self.band_y[1], 4)] if self.band_y else None,
            "sliced_edge": bool(self.sliced_edge),
            "matched_frames": int(self.matched_frames),
            "sampled_frames": int(self.sampled_frames),
            "temporal_change": round(float(self.temporal_change), 4),
            "confidence": round(float(self.confidence), 4),
        }


@dataclass(frozen=True)
class _TextBand:
    y0: int
    y1: int
    x0: int
    x1: int
    transitions: float
    density: float
    touches_left: bool
    touches_right: bool
    glyph_count: int = 0
    uniformity: float = 0.0

    @property
    def center_y(self) -> float:
        return 0.5 * (self.y0 + self.y1)

    @property
    def height(self) -> int:
        return self.y1 - self.y0


def _pick_sample_clip_times(
    total_duration: float,
    seg_words: Sequence[Sequence[dict]] | Sequence[dict],
    seg_durations: Sequence[float],
    target_samples: int = 14,
) -> list[float]:
    """Choose 10-16 clip-local timestamps aligned to distinct speech words."""
    if total_duration <= 0.05:
        return []
    target = max(MIN_SAMPLES, min(MAX_SAMPLES, int(target_samples)))

    # Flatten seg_words into clip-local word midpoints.
    flat_mids: list[float] = []
    if seg_words and isinstance(seg_words[0], dict):
        # Single flat word list (already clip-local 0..dur).
        for w in seg_words:  # type: ignore[assignment]
            try:
                s = float(w["start"])
                e = float(w["end"])
            except (KeyError, TypeError, ValueError):
                continue
            mid = 0.5 * (s + e)
            if 0.02 <= mid <= total_duration - 0.02:
                flat_mids.append(mid)
    else:
        offset = 0.0
        for idx, words in enumerate(seg_words):
            seg_dur = float(seg_durations[idx]) if idx < len(seg_durations) else total_duration
            for w in words or ():
                try:
                    s = float(w["start"])
                    e = float(w["end"])
                except (KeyError, TypeError, ValueError):
                    continue
                mid = offset + 0.5 * (s + e)
                if 0.02 <= mid <= total_duration - 0.02:
                    flat_mids.append(mid)
            offset += seg_dur

    flat_mids.sort()
    chosen: list[float] = []
    min_gap = max(0.12, min(0.28, total_duration / (target * 2.0)))
    if len(flat_mids) >= 4:
        if len(flat_mids) <= target:
            candidates = flat_mids
        else:
            idxs = np.linspace(0, len(flat_mids) - 1, target).round().astype(int)
            candidates = [flat_mids[int(i)] for i in idxs]
        for t in candidates:
            if not chosen or abs(t - chosen[-1]) >= min_gap:
                chosen.append(t)

    # Top up with uniform points across the clip if speech words were few/clustered
    # so temporal comparison has 10-16 distinct frames whenever clip length allows.
    max_possible = max(4, min(target, int(total_duration / 0.15)))
    if len(chosen) < min(MIN_SAMPLES, max_possible):
        uniform = np.linspace(
            min(0.15, total_duration * 0.1),
            max(0.15, total_duration - min(0.15, total_duration * 0.1)),
            max_possible,
        )
        for t in uniform:
            tf = float(t)
            if all(abs(tf - c) >= min_gap * 0.8 for c in chosen):
                chosen.append(tf)
            if len(chosen) >= target:
                break

    chosen.sort()
    return chosen[:MAX_SAMPLES]


def _decode_cropped_frame(
    media_path: str,
    source_t: float,
    crop_box: tuple[int, int, int, int],
    timeout: float = 15.0,
    layout: str = layouts.FULL,
    whole: bool = False,
) -> np.ndarray | None:
    """Decode one source frame at `source_t`, cropped to `crop_box`, as it lies on the 1080x1920 screen (BGR). The bands of
    the layout `bands` stay black. `whole`: the whole width of the source, in the middle of the picture."""
    w, h, x, y = crop_box
    top, height = layouts.picture(layout)
    vf = f"crop={w}:{h}:{x}:{y},scale={OUT_W}:{height}:flags=bilinear"
    if whole:
        vf = f"scale={OUT_W}:-2:flags=bilinear,pad={OUT_W}:{OUT_H}:0:{top + height // 2}-ih/2:black"
    elif height != OUT_H:
        vf += f",pad={OUT_W}:{OUT_H}:0:{top}:black"
    cmd = [
        ffmpeg_bin.ffmpeg(),
        "-nostdin",
        "-v", "error",
        "-ss", f"{max(0.0, source_t):.3f}",
        "-i", str(media_path),
        "-frames:v", "1",
        "-vf", vf,
        "-f", "rawvideo",
        "-pix_fmt", "bgr24",
        "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    expected = OUT_W * OUT_H * 3
    if proc.returncode != 0 or len(proc.stdout) < expected:
        return None
    arr = np.frombuffer(proc.stdout[:expected], dtype=np.uint8)
    return arr.reshape((OUT_H, OUT_W, 3)).copy()


def sample_cropped_frames(
    media_path: str,
    segments: Sequence[dict],
    trajectories: Sequence[dict],
    seg_words: Sequence[Sequence[dict]] | Sequence[dict],
    src_w: int,
    src_h: int,
    *,
    target_samples: int = 14,
) -> list[np.ndarray]:
    """Sample 10-16 cropped 1080x1920 BGR frames across the clip's speech timestamps."""
    if not segments or src_w <= 0 or src_h <= 0:
        return []
    seg_durs = [max(0.0, float(s["end"]) - float(s["start"])) for s in segments]
    total_dur = sum(seg_durs)
    clip_times = _pick_sample_clip_times(total_dur, seg_words, seg_durs, target_samples=target_samples)
    if not clip_times:
        return []

    per_seg_boxes: list[tuple[float, list[tuple[int, int, int, int]], str, list]] = []
    for idx, seg in enumerate(segments):
        traj = trajectories[idx] if idx < len(trajectories) else {}
        fps = float(traj.get("fps", 25.0) or 25.0)
        boxes = renderer.crop_boxes(traj.get("frames") or [], src_w, src_h)
        if not boxes:
            boxes = [renderer.default_crop_box(src_w, src_h, layouts.aspect(layouts.of(traj)))]
        per_seg_boxes.append((fps, boxes, layouts.of(traj), traj.get("frames") or []))

    frames: list[np.ndarray] = []
    for ct in clip_times:
        rem = ct
        seg_idx = len(segments) - 1
        for i, dur in enumerate(seg_durs):
            if rem <= dur or i == len(segments) - 1:
                seg_idx = i
                rem = min(max(0.0, rem), max(0.0, dur - 0.01))
                break
            rem -= dur
        source_t = float(segments[seg_idx]["start"]) + rem
        fps, boxes, layout, crops = per_seg_boxes[seg_idx]
        f_idx = max(0, min(len(boxes) - 1, int(round(rem * fps))))
        more = {} if layout == layouts.FULL else {"layout": layout}
        if f_idx < len(crops) and tiles.is_whole(crops[f_idx], src_h):
            more["whole"] = True
        frame = _decode_cropped_frame(media_path, source_t, boxes[f_idx], **more)
        if frame is not None:
            frames.append(frame)
    return frames


def _glyph_stroke_mask(frame_bgr: np.ndarray) -> np.ndarray:
    """Binary uint8 (0/1) mask of high-contrast outlined/shadowed glyph strokes."""
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2HSV)
    sat = hsv[:, :, 1]
    val = hsv[:, :, 2]

    # Bright white or vivid coloured (yellow/cyan/green/orange) caption glyph interiors
    bright_white = (gray >= 200) & (sat <= 95)
    vivid_fill = (val >= 205) & (sat >= 110)
    bright_fg = (bright_white | vivid_fill).astype(np.uint8)

    # Dark outline / drop-shadow / pill box pixels immediately bordering glyphs
    dark_bg = (gray <= 82).astype(np.uint8)
    k_border = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    near_dark = cv2.dilate(dark_bg, k_border, iterations=1) > 0

    # Also support dark-text-on-white-pill subtitles (e.g. editorial white box captions):
    # dark glyph stems (gray <= 55) tightly surrounded by crisp white pill interior (gray >= 225)
    # where the white region itself is compact, not a full white background.
    very_bright_white = ((gray >= 225) & (sat <= 45)).astype(np.uint8)
    near_white = cv2.dilate(very_bright_white, k_border, iterations=1) > 0
    dark_fg_candidate = (gray <= 55) & near_white

    # Vertical letter stems produce strong horizontal gradient |dI/dx|
    grad_x = np.abs(cv2.Sobel(gray, cv2.CV_16S, 1, 0, ksize=3))
    strong_stem = (grad_x >= 85).astype(np.uint8)
    k_stem = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 3))
    near_stem = cv2.dilate(strong_stem, k_stem, iterations=1) > 0

    light_glyph = (bright_fg > 0) & near_dark & near_stem

    # Only keep dark-on-white candidates on rows that aren't globally bright sky/wall
    row_white_frac = very_bright_white.mean(axis=1, keepdims=True)
    dark_glyph = dark_fg_candidate & near_stem & (row_white_frac >= 0.08) & (row_white_frac <= 0.72)

    return (light_glyph | dark_glyph).astype(np.uint8)


def _validate_glyph_uniformity(band_crop: np.ndarray) -> tuple[bool, int, float]:
    """Validate that a candidate text band contains >= 4 horizontal letter-like
    connected components with aspect ratio in [0.18, 1.35] and consistent height
    & baseline (rejecting foliage, faces, clothing, shelves, and random edge noise).

    Returns `(is_valid, glyph_count, uniformity_score_0_to_1)`.
    """
    bh, bw = band_crop.shape[:2]
    if bh < 16 or bw < 24:
        return False, 0, 0.0

    # Light vertical closing joins split strokes within a single letter without
    # merging neighboring letters horizontally.
    k_vert = cv2.getStructuringElement(cv2.MORPH_RECT, (1, 3))
    closed = cv2.morphologyEx(band_crop.astype(np.uint8), cv2.MORPH_CLOSE, k_vert)
    num_labels, _labels, stats, _centroids = cv2.connectedComponentsWithStats(closed, connectivity=8)
    if num_labels <= 4:
        return False, 0, 0.0

    min_ch = max(10, int(round(0.45 * bh)))
    max_ch = bh
    glyphs: list[tuple[int, int, int, int]] = []  # (cx, cy, cw, ch)
    for lbl in range(1, num_labels):
        cx = int(stats[lbl, cv2.CC_STAT_LEFT])
        cy = int(stats[lbl, cv2.CC_STAT_TOP])
        cw = int(stats[lbl, cv2.CC_STAT_WIDTH])
        ch = int(stats[lbl, cv2.CC_STAT_HEIGHT])
        area = int(stats[lbl, cv2.CC_STAT_AREA])
        if ch < min_ch or ch > max_ch or cw < 3:
            continue
        aspect = cw / float(max(1, ch))
        if aspect < 0.18 or aspect > 1.35:
            continue
        if area < max(12, int(round(0.10 * cw * ch))):
            continue
        glyphs.append((cx, cy, cw, ch))

    if len(glyphs) < 4:
        return False, len(glyphs), 0.0

    # Require horizontal distribution (not 4 fragments stacked on one vertical edge).
    glyphs.sort(key=lambda g: g[0])
    horiz_distinct = 1
    last_center_x = glyphs[0][0] + 0.5 * glyphs[0][2]
    for cx, _cy, cw, _ch in glyphs[1:]:
        center_x = cx + 0.5 * cw
        if center_x - last_center_x >= max(4.0, 0.12 * bh):
            horiz_distinct += 1
            last_center_x = center_x
    if horiz_distinct < 4:
        return False, horiz_distinct, 0.0

    bots = np.array([g[1] + g[3] for g in glyphs], dtype=np.float32)
    med_bot = float(np.median(bots))
    bot_mad_norm = float(np.median(np.abs(bots - med_bot))) / float(max(1, bh))
    in_bot_mask = np.abs(bots - med_bot) <= 0.18 * bh
    in_bot_band = float(np.mean(in_bot_mask))
    if bot_mad_norm > 0.15 or in_bot_band < 0.60:
        return False, horiz_distinct, 0.0

    # Evaluate height uniformity across the baseline-aligned core letter components
    # (filters out split uppercase crossbars/loops sitting mid-band while strictly
    # requiring >= 4 horizontally distinct uniform-height letters on the baseline).
    core_glyphs = [g for g, keep in zip(glyphs, in_bot_mask) if bool(keep)]
    if len(core_glyphs) < 4:
        return False, len(core_glyphs), 0.0

    core_horiz = 1
    last_cx = core_glyphs[0][0] + 0.5 * core_glyphs[0][2]
    for cx, _cy, cw, _ch in core_glyphs[1:]:
        center_x = cx + 0.5 * cw
        if center_x - last_cx >= max(4.0, 0.12 * bh):
            core_horiz += 1
            last_cx = center_x
    if core_horiz < 4:
        return False, core_horiz, 0.0

    hs = np.array([g[3] for g in core_glyphs], dtype=np.float32)
    med_h = float(np.median(hs))
    if med_h <= 0.0:
        return False, core_horiz, 0.0
    h_iqr_norm = float(np.percentile(hs, 75) - np.percentile(hs, 25)) / med_h
    in_h_band = float(np.mean((hs >= 0.65 * med_h) & (hs <= 1.35 * med_h)))
    if h_iqr_norm > 0.34 or in_h_band < 0.70:
        return False, core_horiz, 0.0

    h_score = float(np.clip(1.0 - (h_iqr_norm / 0.42), 0.0, 1.0))
    b_score = float(np.clip(1.0 - (bot_mad_norm / 0.22), 0.0, 1.0))
    count_score = min(1.0, core_horiz / 7.0)
    uniformity = float(
        np.clip(
            0.30 * h_score + 0.30 * b_score + 0.15 * in_h_band + 0.15 * in_bot_band + 0.10 * count_score,
            0.0,
            1.0,
        )
    )
    return True, core_horiz, uniformity


def _extract_bands_in_zone(
    mask: np.ndarray,
    *,
    y_min_frac: float,
    y_max_frac: float,
    x_min_frac: float,
    x_max_frac: float,
    min_h_frac: float = 0.016,
    max_h_frac: float = 0.095,
    min_w_frac: float = 0.08,
    min_transitions: float = 14.0,
) -> list[_TextBand]:
    """Find compact horizontal glyph rows inside the given zone with connected-component
    glyph uniformity validation."""
    h, w = mask.shape
    y0_zone = max(0, int(round(y_min_frac * h)))
    y1_zone = min(h, int(round(y_max_frac * h)))
    x0_zone = max(0, int(round(x_min_frac * w)))
    x1_zone = min(w, int(round(x_max_frac * w)))
    if y1_zone <= y0_zone or x1_zone <= x0_zone:
        return []

    sub = mask[y0_zone:y1_zone, x0_zone:x1_zone]
    # Count horizontal 0<->1 transitions per row (each letter stem adds >= 2 transitions)
    row_trans = np.abs(np.diff(sub.astype(np.int16), axis=1)).sum(axis=1)
    row_pixels = sub.sum(axis=1)
    active_rows = np.flatnonzero((row_trans >= 8) & (row_pixels >= 10))
    if active_rows.size == 0:
        return []

    # Group contiguous active rows (bridge small intra-line gaps <= 6 px)
    groups: list[tuple[int, int]] = []
    g_start = int(active_rows[0])
    g_end = int(active_rows[0])
    for r in active_rows[1:]:
        ri = int(r)
        if ri - g_end <= 6:
            g_end = ri
        else:
            groups.append((g_start, g_end + 1))
            g_start = ri
            g_end = ri
    groups.append((g_start, g_end + 1))

    min_bh = max(24, int(round(min_h_frac * h)))
    max_bh = int(round(max_h_frac * h))
    min_bw = int(round(min_w_frac * w))

    edge_pad = max(8, int(round(0.03 * w)))
    bands: list[_TextBand] = []
    for rs, re_ in groups:
        bh = re_ - rs
        if bh < min_bh or bh > max_bh:
            continue
        band_slice = mask[y0_zone + rs : y0_zone + re_, :]
        band_zone = band_slice[:, x0_zone:x1_zone]
        col_counts = band_zone.sum(axis=0)
        xs = np.flatnonzero(col_counts >= max(2, bh // 12))
        if xs.size == 0:
            continue
        bx0 = x0_zone + int(xs[0])
        bx1 = x0_zone + int(xs[-1]) + 1
        bw = bx1 - bx0
        if bw < min_bw:
            continue
        # Reject solid bars: text has rich horizontal stem transitions and moderate fill density
        trans_vals = row_trans[rs:re_]
        p75_trans = float(np.percentile(trans_vals, 75))
        if p75_trans < min_transitions:
            continue
        bbox_area = float(max(1, bh * bw))
        density = float(band_slice[:, bx0:bx1].sum()) / bbox_area
        if density < 0.04 or density > 0.72:
            continue
        ok_glyphs, glyph_count, uniformity = _validate_glyph_uniformity(band_slice[:, bx0:bx1])
        if not ok_glyphs:
            continue
        touches_left = int(band_slice[:, :edge_pad].sum()) >= max(6, bh // 3)
        touches_right = int(band_slice[:, w - edge_pad :].sum()) >= max(6, bh // 3)
        bands.append(
            _TextBand(
                y0=y0_zone + rs,
                y1=y0_zone + re_,
                x0=bx0,
                x1=bx1,
                transitions=p75_trans,
                density=density,
                touches_left=touches_left,
                touches_right=touches_right,
                glyph_count=glyph_count,
                uniformity=uniformity,
            )
        )
    return bands


def _mask_change_ratio(m_a: np.ndarray, m_b: np.ndarray) -> float:
    """1 - IoU on slightly dilated stroke masks (0.0 = identical static logo, 1.0 = completely new words)."""
    k = np.ones((3, 3), dtype=np.uint8)
    da = cv2.dilate(m_a, k, iterations=1) > 0
    db = cv2.dilate(m_b, k, iterations=1) > 0
    union = int(np.count_nonzero(da | db))
    if union < 20:
        return 0.0
    inter = int(np.count_nonzero(da & db))
    return 1.0 - (inter / union)


def detect_burned_captions_from_frames(frames_bgr: Sequence[np.ndarray]) -> BurnedCaptionResult:
    """Analyze cropped 1080x1920 BGR frames for dynamic or edge-sliced burned-in captions."""
    n = len(frames_bgr)
    if n < 4:
        return BurnedCaptionResult(has_burned_captions=False, sampled_frames=n, confidence=0.0)

    h, w = frames_bgr[0].shape[:2]
    masks = [_glyph_stroke_mask(f) for f in frames_bgr]

    # 1. Check horizontally sliced source subtitles (y = 0.78..0.96 touching x < 0.03 or x > 0.97)
    sliced_per_frame = [
        [
            b
            for b in _extract_bands_in_zone(
                m,
                y_min_frac=0.78,
                y_max_frac=0.96,
                x_min_frac=0.0,
                x_max_frac=1.0,
                min_h_frac=0.016,
                max_h_frac=0.085,
                min_w_frac=0.08,
                min_transitions=14.0,
            )
            if b.touches_left or b.touches_right
        ]
        for m in masks
    ]
    sliced_frames_idx = [i for i, bs in enumerate(sliced_per_frame) if bs]
    min_sliced_frames = max(4, int(math.ceil(0.40 * n)))
    best_subthreshold_conf = 0.0
    if len(sliced_frames_idx) >= min_sliced_frames:
        all_sliced = [b for i in sliced_frames_idx for b in sliced_per_frame[i]]
        sy0 = max(0, min(b.y0 for b in all_sliced) - 6)
        sy1 = min(h, max(b.y1 for b in all_sliced) + 6)
        changes: list[float] = []
        for i in range(n - 1):
            if sliced_per_frame[i] or sliced_per_frame[i + 1]:
                changes.append(_mask_change_ratio(masks[i][sy0:sy1, :], masks[i + 1][sy0:sy1, :]))
        mean_change = float(np.mean(changes)) if changes else 0.0
        distinct_shifts = sum(1 for c in changes if c >= 0.28)
        if mean_change >= 0.25 and distinct_shifts >= 1:
            mean_trans = float(np.mean([b.transitions for b in all_sliced]))
            mean_unif = float(np.mean([b.uniformity for b in all_sliced]))
            cov_score = min(1.0, len(sliced_frames_idx) / max(1.0, 0.55 * n))
            change_score = min(1.0, mean_change / 0.35)
            trans_score = min(1.0, mean_trans / 16.0)
            unif_score = min(1.0, mean_unif / 0.62)
            confidence = float(
                np.clip(
                    0.30 * cov_score + 0.25 * change_score + 0.20 * trans_score + 0.25 * unif_score,
                    0.0,
                    1.0,
                )
            )
            best_subthreshold_conf = max(best_subthreshold_conf, confidence)
            if confidence >= BURNED_CONFIDENCE_THRESHOLD:
                return BurnedCaptionResult(
                    has_burned_captions=True,
                    reason="sliced_horizontal_source_subtitles",
                    band_y=(sy0 / h, sy1 / h),
                    sliced_edge=True,
                    matched_frames=len(sliced_frames_idx),
                    sampled_frames=n,
                    temporal_change=mean_change,
                    confidence=confidence,
                )

    # 2. Check dynamic burned-in subtitles in y = 0.52..0.92, x = 0.10..0.90
    center_bands_per_frame = [
        _extract_bands_in_zone(
            m,
            y_min_frac=0.52,
            y_max_frac=0.92,
            x_min_frac=0.10,
            x_max_frac=0.90,
            min_h_frac=0.018,
            max_h_frac=0.088,
            min_w_frac=0.10,
            min_transitions=14.0,
        )
        for m in masks
    ]

    win_h = max(90, int(round(0.085 * h)))
    stride = max(36, int(round(0.025 * h)))
    y_start = int(round(0.52 * h))
    y_stop = int(round(0.92 * h))
    x0 = int(round(0.10 * w))
    x1 = int(round(0.90 * w))
    min_active = max(5, int(math.ceil(0.45 * n)))

    best: BurnedCaptionResult | None = None
    for wy0 in range(y_start, max(y_start + 1, y_stop - win_h + stride), stride):
        wy1 = min(y_stop, wy0 + win_h)
        matched_idxs: list[int] = []
        matched_bands: list[_TextBand] = []
        for idx, bands in enumerate(center_bands_per_frame):
            in_win = [b for b in bands if wy0 <= b.center_y <= wy1]
            if in_win:
                matched_idxs.append(idx)
                matched_bands.extend(in_win)
        if len(matched_idxs) < min_active:
            continue

        ry0 = max(y_start, min(b.y0 for b in matched_bands) - 8)
        ry1 = min(y_stop, max(b.y1 for b in matched_bands) + 8)
        active_set = set(matched_idxs)
        pair_changes: list[float] = []
        for i in range(n - 1):
            if i in active_set or (i + 1) in active_set:
                pair_changes.append(
                    _mask_change_ratio(masks[i][ry0:ry1, x0:x1], masks[i + 1][ry0:ry1, x0:x1])
                )
        if not pair_changes:
            continue
        mean_change = float(np.mean(pair_changes))
        distinct_word_changes = sum(1 for c in pair_changes if c >= 0.34)
        if mean_change >= 0.30 and distinct_word_changes >= 2:
            mean_trans = float(np.mean([b.transitions for b in matched_bands]))
            mean_unif = float(np.mean([b.uniformity for b in matched_bands]))
            cov_score = min(1.0, len(matched_idxs) / max(1.0, 0.58 * n))
            change_score = min(1.0, mean_change / 0.42)
            shift_score = min(1.0, distinct_word_changes / 3.0)
            trans_score = min(1.0, mean_trans / 16.0)
            unif_score = min(1.0, mean_unif / 0.62)
            confidence = float(
                np.clip(
                    0.28 * cov_score
                    + 0.22 * change_score
                    + 0.15 * shift_score
                    + 0.15 * trans_score
                    + 0.20 * unif_score,
                    0.0,
                    1.0,
                )
            )
            best_subthreshold_conf = max(best_subthreshold_conf, confidence)
            if confidence >= BURNED_CONFIDENCE_THRESHOLD:
                cand = BurnedCaptionResult(
                    has_burned_captions=True,
                    reason="dynamic_burned_subtitles",
                    band_y=(ry0 / h, ry1 / h),
                    sliced_edge=False,
                    matched_frames=len(matched_idxs),
                    sampled_frames=n,
                    temporal_change=mean_change,
                    confidence=confidence,
                )
                if best is None or (cand.confidence, cand.matched_frames, cand.temporal_change) > (
                    best.confidence,
                    best.matched_frames,
                    best.temporal_change,
                ):
                    best = cand

    if best is not None:
        return best

    return BurnedCaptionResult(
        has_burned_captions=False,
        sampled_frames=n,
        confidence=best_subthreshold_conf,
    )


def detect_burned_captions(
    media_path: str,
    segments: Sequence[dict],
    trajectories: Sequence[dict],
    seg_words: Sequence[Sequence[dict]] | Sequence[dict],
    *,
    src_w: int,
    src_h: int,
    target_samples: int = 14,
) -> BurnedCaptionResult:
    """End-to-end burned-in source caption check on a candidate clip before ASS burn."""
    frames = sample_cropped_frames(
        media_path,
        segments,
        trajectories,
        seg_words,
        src_w=src_w,
        src_h=src_h,
        target_samples=target_samples,
    )
    return detect_burned_captions_from_frames(frames)
