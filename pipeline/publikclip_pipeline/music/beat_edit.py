"""Beat-locked visual director for music-video clips (TS10-TS13).

General rules applied to ALL music-video edits:
  - Opening frame MUST be the strongest, sharpest, bright, clear-face shot in the source
    (never a blurred arm, never a dark/black fade).
  - Never sit on nearly-black / dark dead stretches (e.g. mean luma < 28 or >72% dark pixels):
    cut ON THE BEAT to bright, high-energy / face-forward shots from the SAME source video.
  - Every crop reframes strictly on the prominent face (whole-face containment with generous
    head/shoulder margin -> zero half-faces) or action/saliency center when faceless, snapping
    cleanly at every internal scene cut.
  - Cuts, beat punch-in zooms, and subtle downbeat flashes land strictly ON detected musical
    beats, with NO visual span longer than ~2.4s without a beat-aligned change.
  - Audio stays 100% continuous and unbroken across [clip_start, clip_end].
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import cv2
import numpy as np

from ..camera import detect as detect_mod
from ..models import registry, specs

# Luminance / visual thresholds (general across all music videos, including dark-graded cinema)
DARK_LUMA_REJECT = 19.5          # mean luma below this is nearly black / dead screen
DARK_PIXEL_VAL = 24              # grayscale value considered "black / near-black"
DARK_FRAC_REJECT = 0.84          # >= 84% black pixels -> nearly black dead stretch
BRIGHT_REPLACE_MIN_LUMA = 24.0   # replacement bright shots (broad enough to preserve shot variety!)
SAME_SHOT_FACTOR = 0.35  # a replacement from the shot already on screen must be this much better than another shot
OPENING_MIN_LUMA = 20.0          # allow moody well-lit cinema face close-ups on opening frame
OPENING_MIN_SHARP = 55.0
MOODY_LIFT_MAX_LUMA = 38.0       # gently lift shadows on moody cinema shots so faces read clearly on phones
SCENE_CUT_MAD = 18.0             # UltraFace detect.frame_difference cut threshold
FACE_CONF_MUSIC = 0.40           # catch stylized/angled performer faces reliably
PUNCH_ZOOM = 1.12                # beat-aligned punch-in zoom factor
MAX_HOLD_S = 2.35                # never longer than ~2.5s without a visual change
MIN_SPAN_S = 0.95                # avoid frantic sub-second strobe cuts


@dataclass
class FrameSample:
    t: float
    luma: float
    dark_frac: float
    sharpness: float
    cut_diff: float
    faces: list[tuple[float, float, float, float, float]]  # (x1, y1, x2, y2, score) normalized 0..1
    saliency_cx: float


@dataclass
class ShotInfo:
    start: float
    end: float
    samples: list[FrameSample]
    mean_luma: float
    min_luma: float
    dark_frac: float
    sharpness: float
    has_face: bool
    best_face_score: float
    best_face_area: float
    best_face_t: float
    opening_score: float
    visual_score: float


def _load_face_detector() -> detect_mod.FaceDetector | None:
    try:
        model_path = registry.ensure(specs.ULTRAFACE, lambda _f, _m: None)
        return detect_mod.FaceDetector(str(model_path))
    except Exception:  # noqa: BLE001
        return None


def _saliency_cx(gray: np.ndarray, prev_gray: np.ndarray | None = None) -> float:
    """Horizontal foreground/action center (0..1) combining brightness, edge energy, and motion."""
    if gray is None or gray.ndim != 2 or gray.shape[1] < 8:
        return 0.5
    g = gray.astype(np.float64)
    gx = np.abs(np.diff(g, axis=1, prepend=g[:, :1]))
    gy = np.abs(np.diff(g, axis=0, prepend=g[:1, :]))
    edge = gx + gy
    bright = np.maximum(0.0, g - float(np.percentile(g, 35)))
    weight = bright + 1.4 * edge
    if prev_gray is not None and prev_gray.shape == gray.shape:
        motion = np.abs(g - prev_gray.astype(np.float64))
        weight = weight + 1.2 * motion
    col = weight.mean(axis=0)
    tot = float(col.sum())
    if tot <= 1e-6:
        return 0.5
    xs = np.linspace(0.0, 1.0, len(col))
    return float(np.clip((xs * col).sum() / tot, 0.16, 0.84))


def analyze_source_video(
    media_path: str,
    *,
    sample_fps: float = 6.0,
    face_conf: float = FACE_CONF_MUSIC,
) -> tuple[list[FrameSample], list[ShotInfo], float]:
    """Scan source video at `sample_fps` to measure brightness, sharpness, cuts, faces, and saliency."""
    det = _load_face_detector()
    cap = cv2.VideoCapture(str(media_path))
    if not cap.isOpened():
        return [], [], 0.0
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 24.0)
    nframes = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    duration = (nframes / fps) if (nframes > 0 and fps > 0) else 0.0
    step = max(1, int(round(fps / max(1.0, sample_fps))))

    samples: list[FrameSample] = []
    prev_rgb: np.ndarray | None = None
    prev_gray: np.ndarray | None = None
    idx = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if idx % step == 0:
            t = idx / fps
            rgb = cv2.cvtColor(cv2.resize(frame, (320, 240)), cv2.COLOR_BGR2RGB)
            gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
            luma = float(gray.mean())
            dark_frac = float((gray < DARK_PIXEL_VAL).mean())
            sharp = float(cv2.Laplacian(gray, cv2.CV_64F).var())
            cut_diff = float(detect_mod.frame_difference(prev_rgb, rgb)) if prev_rgb is not None else 0.0
            sal_cx = _saliency_cx(gray, prev_gray)
            faces: list[tuple[float, float, float, float, float]] = []
            if det is not None:
                for fb in det.detect(rgb, confidence=face_conf):
                    faces.append((float(fb.x1), float(fb.y1), float(fb.x2), float(fb.y2), float(fb.score)))
            samples.append(FrameSample(
                t=round(t, 4),
                luma=luma,
                dark_frac=dark_frac,
                sharpness=sharp,
                cut_diff=cut_diff,
                faces=faces,
                saliency_cx=sal_cx,
            ))
            prev_rgb = rgb
            prev_gray = gray
        idx += 1
    cap.release()
    if duration <= 0.0 and samples:
        duration = samples[-1].t + 1.0 / max(1.0, sample_fps)

    # Segment samples into contiguous visual shots at real scene cuts
    if not samples:
        return [], [], duration
    cut_indices = [0]
    for i in range(1, len(samples)):
        if samples[i].cut_diff >= SCENE_CUT_MAD:
            cut_indices.append(i)
    cut_indices.append(len(samples))

    shots: list[ShotInfo] = []
    dt = 1.0 / max(1.0, sample_fps)
    for a_i, b_i in zip(cut_indices, cut_indices[1:]):
        chunk = samples[a_i:b_i]
        if not chunk:
            continue
        t0 = chunk[0].t
        t1 = min(duration, chunk[-1].t + dt)
        lumas = [s.luma for s in chunk]
        darks = [s.dark_frac for s in chunk]
        sharps = [s.sharpness for s in chunk]
        mean_luma = float(np.mean(lumas))
        min_luma = float(np.min(lumas))
        dark_frac = float(np.mean(darks))
        sharpness = float(np.median(sharps))

        best_face_score = 0.0
        best_face_area = 0.0
        best_face_t = t0
        best_frame_open = 0.0
        for s in chunk:
            if not s.faces:
                continue
            for x1, y1, x2, y2, sc in s.faces:
                area = max(0.0, x2 - x1) * max(0.0, y2 - y1)
                cx = 0.5 * (x1 + x2)
                centrality = max(0.4, 1.0 - 0.5 * abs(cx - 0.5))
                if sc * area > best_face_score * best_face_area:
                    best_face_score = sc
                    best_face_area = area
                # Opening frame quality requires bright, sharp, clear prominent face
                if s.luma >= OPENING_MIN_LUMA and s.sharpness >= OPENING_MIN_SHARP and s.dark_frac < 0.68:
                    f_open = (area ** 0.65) * (sc ** 1.4) * centrality * math.sqrt(max(1.0, s.luma)) * math.sqrt(max(1.0, min(s.sharpness, 1200.0)))
                    if f_open > best_frame_open:
                        best_frame_open = f_open
                        best_face_t = s.t

        has_face = best_face_score >= face_conf and best_face_area >= 0.004
        # Shot-level visual appeal: bright + crisp + face bonus, heavy penalty on dark shots
        dark_pen = 0.15 if (mean_luma < DARK_LUMA_REJECT or dark_frac > DARK_FRAC_REJECT) else 1.0
        face_bonus = 1.65 if has_face else 1.0
        visual_score = dark_pen * face_bonus * math.sqrt(max(1.0, mean_luma)) * math.sqrt(max(1.0, min(sharpness, 1200.0)))

        shots.append(ShotInfo(
            start=round(t0, 3),
            end=round(t1, 3),
            samples=chunk,
            mean_luma=round(mean_luma, 2),
            min_luma=round(min_luma, 2),
            dark_frac=round(dark_frac, 3),
            sharpness=round(sharpness, 1),
            has_face=has_face,
            best_face_score=round(best_face_score, 3),
            best_face_area=round(best_face_area, 4),
            best_face_t=round(best_face_t, 3),
            opening_score=round(best_frame_open, 3),
            visual_score=round(visual_score, 3),
        ))

    return samples, shots, duration


def _samples_in(samples: Sequence[FrameSample], t0: float, t1: float) -> list[FrameSample]:
    sub = [s for s in samples if t0 - 0.05 <= s.t <= t1 + 0.05]
    if sub:
        return sub
    if not samples:
        return []
    mid = 0.5 * (t0 + t1)
    nearest = min(samples, key=lambda s: abs(s.t - mid))
    return [nearest]


def compute_face_safe_crop(
    span_samples: Sequence[FrameSample],
    src_w: int,
    src_h: int,
    *,
    zoom: float = 1.0,
    aspect: float = 9.0 / 16.0,
) -> list[int]:
    """Compute even-pixel [w, h, x, y] 9:16 crop keeping prominent face 100% intact (zero half-faces)."""
    z = max(1.0, min(float(zoom), 1.18))
    base_h = float(src_h) / z
    base_w = base_h * aspect
    if base_w > src_w:
        base_w = float(src_w) / z
        base_h = base_w / aspect
    cw = max(64, int(round(base_w / 2.0)) * 2)
    ch = max(64, int(round(base_h / 2.0)) * 2)
    cw = min(cw, src_w - (src_w % 2))
    ch = min(ch, src_h - (src_h % 2))

    # Pick the prominent foreground face per frame (largest area * score * centrality)
    chosen_faces: list[tuple[float, float, float, float]] = []
    for s in span_samples:
        if not s.faces:
            continue
        best = None
        best_val = -1.0
        for x1, y1, x2, y2, sc in s.faces:
            area = max(0.0, x2 - x1) * max(0.0, y2 - y1)
            cx = 0.5 * (x1 + x2)
            centrality = max(0.35, 1.0 - 0.50 * abs(cx - 0.5))
            val = area * (sc ** 1.3) * centrality
            if val > best_val:
                best_val = val
                best = (x1 * src_w, y1 * src_h, x2 * src_w, y2 * src_h)
        if best is not None:
            chosen_faces.append(best)

    if chosen_faces:
        fx1 = float(np.median([f[0] for f in chosen_faces]))
        fy1 = float(np.median([f[1] for f in chosen_faces]))
        fx2 = float(np.median([f[2] for f in chosen_faces]))
        fy2 = float(np.median([f[3] for f in chosen_faces]))
        fw = max(16.0, fx2 - fx1)
        fh = max(16.0, fy2 - fy1)
        fcx = 0.5 * (fx1 + fx2)
        fcy = 0.5 * (fy1 + fy2)

        # Ideal horizontal center directly on the face
        x = fcx - cw / 2.0
        # Enforce strict whole-face containment across ALL sampled frames in this sub-shot
        # (including 35% head/shoulder margin on both sides so a face is NEVER sliced at an edge)
        all_min_x = min(f[0] for f in chosen_faces) - 0.35 * fw
        all_max_x = max(f[2] for f in chosen_faces) + 0.35 * fw
        if all_max_x - all_min_x <= cw:
            if x > all_min_x:
                x = all_min_x
            if x + cw < all_max_x:
                x = all_max_x - cw
        else:
            # Face moves slightly wider than margin; guarantee median face + margin stays 100% inside
            x = min(x, fx1 - 0.30 * fw)
            x = max(x, fx2 + 0.30 * fw - cw)
            # Re-center if clamping overshot
            if x > fx1 or x + cw < fx2:
                x = fcx - cw / 2.0

        # Vertical framing: place face eyes/center in upper-middle sweet spot (~38% down from top)
        y = fcy - ch * 0.38
        # Ensure whole head top stays inside frame
        y = min(y, fy1 - 0.25 * fh)
    else:
        sal_xs = [s.saliency_cx for s in span_samples]
        cx = float(np.median(sal_xs)) if sal_xs else 0.5
        x = cx * src_w - cw / 2.0
        y = (src_h - ch) / 2.0

    ix = int(round(max(0.0, min(float(src_w - cw), x)) / 2.0)) * 2
    iy = int(round(max(0.0, min(float(src_h - ch), y)) / 2.0)) * 2
    return [cw, ch, ix, iy]


def _beat_grid(clip_dur: float, beats_rel: Sequence[float], *, min_span: float = MIN_SPAN_S, max_hold: float = MAX_HOLD_S) -> list[float]:
    """Partition [0, clip_dur] strictly on musical beats so NO span exceeds `max_hold` (~2.4s)."""
    beats = sorted(b for b in (float(x) for x in (beats_rel or ())) if 0.25 < b < clip_dur - 0.35)
    grid = [0.0]
    cur = 0.0
    while clip_dur - cur > max_hold:
        # Prefer a beat in [cur + 1.35, cur + max_hold], fallback to [cur + min_span, cur + max_hold]
        ideal = [b for b in beats if cur + 1.35 <= b <= cur + max_hold]
        if ideal:
            # Pick beat closest to ~1.85s hold for natural musical pacing (4 beats at ~130 BPM)
            nxt = min(ideal, key=lambda b: abs((b - cur) - 1.85))
        else:
            wider = [b for b in beats if cur + min_span <= b <= cur + max_hold]
            nxt = wider[-1] if wider else min(clip_dur, cur + 1.90)
        if clip_dur - nxt < 0.75:
            # Avoid a tiny stub span at the very end: split evenly on a beat if possible
            mid = 0.5 * (cur + clip_dur)
            mid_beats = [b for b in beats if cur + min_span <= b <= clip_dur - min_span]
            nxt = min(mid_beats, key=lambda b: abs(b - mid)) if mid_beats else mid
            grid.append(round(nxt, 3))
            cur = nxt
            break
        grid.append(round(nxt, 3))
        cur = nxt
    grid.append(round(clip_dur, 3))
    return grid


def _is_span_dark(span_samples: Sequence[FrameSample]) -> bool:
    if not span_samples:
        return True
    mean_luma = float(np.mean([s.luma for s in span_samples]))
    min_luma = float(np.min([s.luma for s in span_samples]))
    mean_dark = float(np.mean([s.dark_frac for s in span_samples]))
    near_black_count = sum(1 for s in span_samples if s.luma < 18.0 or s.dark_frac > 0.86)
    near_black_ratio = near_black_count / len(span_samples)
    # Reject if average is dark, or if there is a nearly-black dip inside the span
    return (
        mean_luma < DARK_LUMA_REJECT
        or min_luma < 15.0
        or mean_dark > DARK_FRAC_REJECT
        or near_black_ratio >= 0.35
        or near_black_count >= 2
    )


def _real_opening_faces(fr: FrameSample) -> list[tuple[float, float, float, float, float]]:
    """Filter to high-confidence, realistic-geometry faces (rejects cloud/explosion false positives)."""
    out = []
    for x1, y1, x2, y2, sc in fr.faces:
        fw, fh = x2 - x1, y2 - y1
        if sc < 0.78:
            continue
        if not (0.04 <= fw <= 0.48 and 0.06 <= fh <= 0.65):
            continue
        ratio = fw / max(1e-4, fh)
        if not (0.35 <= ratio <= 1.85):
            continue
        out.append((x1, y1, x2, y2, sc))
    return out


EDGE_CUT_S = 0.18  # a source cut closer than this to a window edge reads as a flash


def _shot_at(shots: Sequence[Any], t: float) -> int:
    """Index of the shot on screen at source time t, -1 when unknown."""
    return next((i for i, sh in enumerate(shots) if sh.start <= t < sh.end), -1)


def _pick_bright_subwindow(
    samples: Sequence[FrameSample],
    shots: Sequence[ShotInfo],
    need_dur: float,
    media_dur: float,
    used_windows: list[tuple[float, float]],
    *,
    require_face: bool = False,
) -> tuple[float, float]:
    """Select the highest-scoring bright (and optionally face-forward) sub-window of length `need_dur`."""
    best_pair: tuple[float, float] | None = None
    best_score = -1.0

    # Candidate anchor timestamps: shot starts + best_face_t + every bright sample
    candidates: list[float] = []
    for sh in shots:
        if sh.end - sh.start >= 0.4:
            candidates.append(sh.start)
            if sh.has_face:
                candidates.append(max(sh.start, sh.best_face_t - 0.15))
    for s in samples:
        if s.luma >= BRIGHT_REPLACE_MIN_LUMA and s.dark_frac <= 0.65:
            candidates.append(s.t)

    scene_cuts = [sh.start for sh in shots if sh.start > 0.0]
    seen_t: set[int] = set()
    for t0 in candidates:
        bucket = int(round(t0 * 4))
        if bucket in seen_t:
            continue
        seen_t.add(bucket)
        a = max(0.0, min(t0, max(0.0, media_dur - need_dur - 0.05)))
        # A scene cut just inside either edge would show as a one or two frame flash off the beat:
        # move the window so the cut sits on its edge.
        for c in scene_cuts:
            if a < c < a + EDGE_CUT_S:
                a = c
            elif a + need_dur - EDGE_CUT_S < c < a + need_dur:
                a = max(0.0, c - need_dur)
        b = min(media_dur, a + need_dur)
        if b - a < min(0.6, need_dur * 0.7):
            continue
        if any(a + 1e-3 < c < a + EDGE_CUT_S or b - EDGE_CUT_S < c < b - 1e-3 for c in scene_cuts):
            continue
        sub = _samples_in(samples, a, b)
        if not sub:
            continue
        mean_luma = float(np.mean([s.luma for s in sub]))
        min_luma = float(np.min([s.luma for s in sub]))
        mean_dark = float(np.mean([s.dark_frac for s in sub]))
        min_req_luma = OPENING_MIN_LUMA if require_face else BRIGHT_REPLACE_MIN_LUMA
        if mean_luma < min_req_luma or min_luma < 14.0 or mean_dark > 0.82:
            continue
        # Opening frame check: first sample MUST be bright, sharp, and have a clear face when required
        first = sub[0]
        if require_face:
            # Require real, high-confidence, temporally persistent face right at opening frames (t=0..0.5s)
            head_frames = sub[:3]
            f0 = _real_opening_faces(first)
            persistent_frames = sum(1 for fr in head_frames if _real_opening_faces(fr))
            if not f0 or persistent_frames < min(2, len(head_frames)):
                continue
            if first.luma < OPENING_MIN_LUMA or first.luma > 165.0 or first.sharpness < OPENING_MIN_SHARP:
                continue
            f_max_area = max((f[2] - f[0]) * (f[3] - f[1]) * (f[4] ** 1.6) for f in f0)
            luma_w = math.sqrt(min(first.luma, 65.0)) * math.sqrt(min(mean_luma, 75.0))
            sc = (f_max_area ** 0.70) * luma_w * math.sqrt(min(first.sharpness, 1000.0))
        else:
            has_face = any(bool(s.faces) for s in sub)
            sharp = float(np.median([s.sharpness for s in sub]))
            # Cap luma weight at 80 so one white flash frame does not monopolize every replacement cut
            sc = math.sqrt(min(mean_luma, 80.0)) * math.sqrt(max(1.0, min(sharp, 1000.0))) * (1.75 if has_face else 1.0)
            if min_luma >= 26.0:
                sc *= 1.15

        # Strong anti-repeat penalty: never loop the same shot twice when other distinct shots exist!
        overlap_s = sum(max(0.0, min(b, ub) - max(a, ua)) for ua, ub in used_windows)
        if overlap_s > 0.10:
            frac = min(1.0, overlap_s / max(0.2, need_dur))
            sc *= max(0.002, (1.0 - 0.98 * frac) ** 2)
        # Extra cooldown against the immediately previous span so two adjacent spans never repeat
        if used_windows:
            la, lb = used_windows[-1]
            if min(b, lb) - max(a, la) > 0.05:
                sc *= 0.0005
            # Another stretch of the shot that is already on screen is no visible cut (TS14).
            elif not require_face and _shot_at(shots, (a + b) / 2) == _shot_at(shots, (la + lb) / 2):
                sc *= SAME_SHOT_FACTOR

        if sc > best_score:
            best_score = sc
            best_pair = (round(a, 3), round(b, 3))

    if best_pair is not None:
        return best_pair

    # Relaxed fallback: if require_face, STILL pick the best face shot before ever picking a faceless shot
    if shots:
        face_shots = [sh for sh in shots if sh.has_face and sh.mean_luma >= 14.0]
        if require_face and face_shots:
            best_sh = max(face_shots, key=lambda sh: sh.best_face_area * sh.best_face_score * math.sqrt(max(1.0, sh.mean_luma)))
            a = max(0.0, min(best_sh.best_face_t, max(0.0, media_dur - need_dur - 0.05)))
            return (round(a, 3), round(min(media_dur, a + need_dur), 3))
        # Otherwise pick best unused shot for visual variety
        def _fb_score(sh):
            ov = sum(max(0.0, min(sh.end, ub) - max(sh.start, ua)) for ua, ub in used_windows)
            return sh.visual_score * (0.05 if ov > 0.15 else 1.0)
        brightest = max(shots, key=_fb_score)
        a = max(0.0, min(brightest.start, max(0.0, media_dur - need_dur - 0.05)))
        return (round(a, 3), round(min(media_dur, a + need_dur), 3))
    return (0.0, round(min(media_dur, need_dur), 3))


def _split_at_internal_cuts(
    src_a: float,
    src_b: float,
    out_a: float,
    samples: Sequence[FrameSample],
    src_w: int,
    src_h: int,
    *,
    zoom: float,
    flash: bool,
    reason: str,
) -> list[dict[str, Any]]:
    """Split a visual beat span at any internal scene cut so each sub-shot gets its own face-safe crop."""
    sub = _samples_in(samples, src_a, src_b)
    cuts: list[float] = []
    prev_fcx: float | None = None
    for s in sub:
        fcx = None
        if s.faces:
            best_f = max(s.faces, key=lambda f: (f[2] - f[0]) * (f[3] - f[1]) * f[4])
            fcx = 0.5 * (best_f[0] + best_f[2])
        is_cut = s.cut_diff >= 15.0 or (prev_fcx is not None and fcx is not None and abs(fcx - prev_fcx) >= 0.11)
        if is_cut and src_a + 0.18 < s.t < src_b - 0.18:
            if not cuts or s.t - cuts[-1] >= 0.22:
                cuts.append(s.t)
        if fcx is not None:
            prev_fcx = fcx
    pts = [src_a, *cuts, src_b]
    pieces: list[dict[str, Any]] = []
    cur_out = out_a
    for idx_p, (pa, pb) in enumerate(zip(pts, pts[1:])):
        dur = pb - pa
        if dur <= 0.04:
            continue
        p_samples = _samples_in(samples, pa, pb)
        crop = compute_face_safe_crop(p_samples, src_w, src_h, zoom=zoom)
        mean_luma = round(float(np.mean([s.luma for s in p_samples])), 1) if p_samples else 0.0
        has_face = any(bool(s.faces) for s in p_samples)
        pieces.append({
            "out_start": round(cur_out, 3),
            "out_end": round(cur_out + dur, 3),
            "src_start": round(pa, 3),
            "src_end": round(pb, 3),
            "crop": crop,
            "zoom": round(zoom, 3),
            "flash": bool(flash and idx_p == 0),
            "shadow_lift": bool(mean_luma < MOODY_LIFT_MAX_LUMA),
            "reason": reason if idx_p == 0 else f"{reason}_subcut",
            "mean_luma": mean_luma,
            "has_face": has_face,
        })
        cur_out += dur
    return pieces


def plan_beat_visual_edit(
    media_path: str,
    clip_start: float,
    clip_end: float,
    beats_abs: Sequence[float],
    *,
    src_w: int,
    src_h: int,
    max_hold_s: float = MAX_HOLD_S,
) -> dict[str, Any]:
    """Plan a beat-locked, bright, face-centered visual edit over continuous [clip_start, clip_end] audio."""
    clip_dur = max(0.5, float(clip_end) - float(clip_start))
    samples, shots, media_dur = analyze_source_video(media_path)
    if not samples or media_dur <= 0.0:
        return {"enabled": False, "spans": [], "beats_rel": []}

    beats_rel = [round(float(b) - clip_start, 3) for b in (beats_abs or ()) if clip_start < float(b) < clip_end]
    grid = _beat_grid(clip_dur, beats_rel, max_hold=max_hold_s)

    used_windows: list[tuple[float, float]] = []
    spans: list[dict[str, Any]] = []
    prev_zoom = 1.0
    prev_src_end = -999.0

    for idx_g, (out_a, out_b) in enumerate(zip(grid, grid[1:])):
        need = out_b - out_a
        if need <= 0.04:
            continue
        native_a = max(0.0, min(media_dur - 0.1, clip_start + out_a))
        native_b = min(media_dur, native_a + need)
        native_sub = _samples_in(samples, native_a, native_b)

        if idx_g == 0:
            # Rule 5: Opening frame MUST be the strongest bright, sharp, clear-face shot (never blurred arm/dark)
            first = native_sub[0] if native_sub else None
            native_open_ok = bool(
                first is not None
                and _real_opening_faces(first)
                and sum(1 for fr in native_sub[:3] if _real_opening_faces(fr)) >= min(2, len(native_sub))
                and OPENING_MIN_LUMA <= first.luma <= 165.0
                and first.sharpness >= OPENING_MIN_SHARP
                and not _is_span_dark(native_sub)
            )
            if native_open_ok:
                src_a, src_b = native_a, native_b
                reason = "opening_native_face"
            else:
                src_a, src_b = _pick_bright_subwindow(
                    samples, shots, need, media_dur, used_windows, require_face=True,
                )
                reason = "opening_strongest_face"
            zoom = 1.0
            flash = False
        else:
            # Rule 2: Never sit on dark/nearly-black stretches; cut ON THE BEAT to bright shots from same source
            if not _is_span_dark(native_sub) and (native_b - native_a) >= need * 0.92:
                src_a, src_b = native_a, native_b
                is_continuous = abs(src_a - prev_src_end) < 0.15
                if is_continuous:
                    # Rule 4: On continuous native shot across a beat, trigger beat punch-in/out + subtle flash
                    zoom = PUNCH_ZOOM if prev_zoom <= 1.02 else 1.0
                    flash = bool(zoom > 1.02)
                    reason = "beat_punch_in" if zoom > 1.02 else "beat_punch_out"
                else:
                    zoom = 1.0 if prev_zoom > 1.02 else PUNCH_ZOOM
                    flash = True
                    reason = "beat_cut_native"
            else:
                src_a, src_b = _pick_bright_subwindow(
                    samples, shots, need, media_dur, used_windows, require_face=False,
                )
                zoom = PUNCH_ZOOM if (idx_g % 2 == 1 and prev_zoom <= 1.02) else 1.0
                flash = True
                reason = "beat_cut_bright"

        used_windows.append((src_a, src_b))
        # Ensure exact duration match for concat (clamp/adjust src_b if near end)
        actual_len = src_b - src_a
        if actual_len < need - 0.02 and src_a > (need - actual_len):
            src_a = max(0.0, src_b - need)
        pieces = _split_at_internal_cuts(
            src_a, src_b, out_a, samples, src_w, src_h,
            zoom=zoom, flash=flash, reason=reason,
        )
        spans.extend(pieces)
        prev_zoom = zoom
        prev_src_end = src_b

    # Normalize exact out_start/out_end continuity
    max_span_s = max((float(p["out_end"]) - float(p["out_start"]) for p in spans), default=0.0)
    min_luma_all = min((float(p["mean_luma"]) for p in spans), default=0.0)
    return {
        "enabled": bool(spans),
        "clip_start": round(float(clip_start), 3),
        "clip_end": round(float(clip_end), 3),
        "clip_dur": round(clip_dur, 3),
        "beats_rel": beats_rel,
        "beat_grid": grid,
        "max_span_s": round(max_span_s, 3),
        "min_span_luma": round(min_luma_all, 1),
        "opening_has_face": bool(spans[0]["has_face"]) if spans else False,
        "spans": spans,
    }
