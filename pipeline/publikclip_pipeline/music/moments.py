"""Music moments: where a song is most intense, for footage with no dialogue.

Music-promotion campaigns hand out footage that is a song over visuals. The
speech-based candidate search has nothing to hold on to there, so this module
picks windows from the audio itself: where the music is loud, busy and
sustained, preferring a window that opens right before a sharp rise (a drop or
a chorus entry), snapped to the nearest onset just before that rise.

Pure numpy plus librosa onset strength; deterministic for the same input.
"""

from __future__ import annotations

import numpy as np

HOP_SEC = 0.05            # analysis grid
SILENCE_DBFS = -45.0      # peak short-term RMS below this is treated as silence
SMOOTH_SEC = 0.5          # smoothing of the intensity curve
RISE_SPAN_SEC = 1.5       # mean after vs mean before a point
SNAP_BEFORE_SEC = 0.5     # onset snap window ahead of the rise
START_STEP_SEC = 0.5      # grid of fallback window starts
LENGTH_STEPS = 9          # candidate window lengths between min_len and max_len
RELATIVE_FLOOR = 0.3      # windows scoring under this share of the best are dropped
LEN_MARGIN_SEC = 0.002    # keeps rounded windows strictly inside [min_len, max_len]

W_MEAN, W_SUSTAIN, W_RISE = 0.5, 0.3, 0.2


def _to_mono(samples) -> np.ndarray:
    y = np.asarray(samples, dtype=np.float64)
    if y.ndim == 2:
        # (channels, n) from librosa or (n, channels) from soundfile: the short axis is channels
        y = y.mean(axis=0) if y.shape[0] <= y.shape[1] else y.mean(axis=1)
    y = np.nan_to_num(y.reshape(-1), nan=0.0, posinf=0.0, neginf=0.0)
    return y


def _smooth(x: np.ndarray, width: int) -> np.ndarray:
    if width <= 1 or len(x) == 0:
        return x
    kernel = np.ones(width) / width
    padded = np.pad(x, (width // 2, width - 1 - width // 2), mode="edge")
    return np.convolve(padded, kernel, mode="valid")


def _mean_between(csum: np.ndarray, a: int, b: int) -> float:
    """Mean of x[a:b] from its cumulative sum; 0 for an empty range."""
    a, b = max(0, a), min(len(csum) - 1, b)
    if b <= a:
        return 0.0
    return float((csum[b] - csum[a]) / (b - a))


def _curves(y: np.ndarray, sr: int):
    """(rms, intensity) on the HOP_SEC grid. Intensity is 0..1: loudness and onset
    strength combined, smoothed."""
    import librosa

    hop = max(1, int(round(sr * HOP_SEC)))
    frame = hop * 2
    rms = librosa.feature.rms(y=y, frame_length=frame, hop_length=hop)[0].astype(np.float64)
    onset = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop).astype(np.float64)
    n = min(len(rms), len(onset))
    rms, onset = rms[:n], onset[:n]
    width = max(1, int(round(SMOOTH_SEC / HOP_SEC)))
    e = _smooth(rms, width)
    o = _smooth(onset, width)
    e = e / (float(e.max()) or 1.0)
    o = o / (float(np.percentile(o, 99)) or 1.0)
    o = np.clip(o, 0.0, 1.0)
    return rms, np.clip(0.65 * e + 0.35 * o, 0.0, 1.0), hop


def _onset_times(y: np.ndarray, sr: int, hop: int) -> np.ndarray:
    import librosa

    frames = librosa.onset.onset_detect(y=y, sr=sr, hop_length=hop)
    return np.asarray(librosa.frames_to_time(frames, sr=sr, hop_length=hop), dtype=np.float64)


def detect_beats(samples: np.ndarray, sr: int, *, hop_length: int = 512) -> list[float]:
    """Return sorted musical beat timestamps (seconds) via librosa beat tracking with onset fallback."""
    y = _to_mono(samples)
    if sr <= 0 or len(y) == 0:
        return []
    try:
        import librosa

        onset_env = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop_length)
        if len(onset_env) == 0 or float(onset_env.max()) <= 0.0:
            return []
        _tempo, beat_frames = librosa.beat.beat_track(onset_envelope=onset_env, sr=sr, hop_length=hop_length)
        beats = librosa.frames_to_time(beat_frames, sr=sr, hop_length=hop_length)
        if len(beats) >= 2:
            return [round(float(t), 3) for t in sorted(set(beats)) if np.isfinite(t) and t >= 0.0]
    except Exception:
        pass
    onsets = _onset_times(y, sr, max(1, int(round(sr * HOP_SEC))))
    return [round(float(t), 3) for t in onsets if np.isfinite(t) and t >= 0.0]


def snap_to_beat(
    t: float,
    beats: list[float],
    *,
    max_shift_s: float = 0.45,
    lo: float = 0.0,
    hi: float | None = None,
) -> float:
    """Snap timestamp t to the nearest musical beat within max_shift_s, clamped to [lo, hi]."""
    if not beats:
        return round(float(t), 3)
    best = None
    best_dist = max_shift_s + 1e-9
    for b in beats:
        if b < lo - 1e-9:
            continue
        if hi is not None and b > hi + 1e-9:
            continue
        d = abs(b - t)
        if d < best_dist:
            best_dist = d
            best = b
    return round(float(best if best is not None else t), 3)


def music_moments(
    samples: np.ndarray,
    sr: int,
    *,
    min_len: float = 12.0,
    max_len: float = 30.0,
    count: int = 3,
    focus_start_s: float | None = None,
    focus_end_s: float | None = None,
    snap_to_beats: bool = False,
) -> list[tuple[float, float, float]]:
    """Up to `count` non-overlapping (start_s, end_s, score) windows, best first.

    score is in [0, 1]. Each window is between min_len and max_len seconds long
    and inside the audio. Silence (peak short-term RMS under about -45 dBFS)
    returns []. Audio shorter than min_len returns at most one window, the whole
    audio, when it is not silent."""
    y = _to_mono(samples)
    if sr <= 0 or len(y) == 0 or count <= 0:
        return []
    full_duration = len(y) / float(sr)
    if min_len > max_len:
        min_len, max_len = max_len, min_len
    offset_s = 0.0
    if focus_start_s is not None and focus_start_s > 0.0:
        end_bound = full_duration if focus_end_s is None else min(full_duration, float(focus_end_s))
        # Slice to focus_start_s when the source is long enough (full video); pre-cut cutdowns keep full span.
        # A segment the brief names with both ends inside the source is kept even when it is short.
        both_ends = focus_end_s is not None and float(focus_start_s) < float(focus_end_s) <= full_duration
        if both_ends or end_bound - float(focus_start_s) >= min_len:
            i_a = max(0, int(round(float(focus_start_s) * sr)))
            i_b = min(len(y), int(round(end_bound * sr)))
            if i_b > i_a:
                y = y[i_a:i_b]
                offset_s = i_a / float(sr)
    elif focus_end_s is not None and 0.0 < focus_end_s < full_duration:
        y = y[: int(round(float(focus_end_s) * sr))]
    duration = len(y) / float(sr)

    rms, inten, hop = _curves(y, sr)
    peak = float(rms.max()) if len(rms) else 0.0
    if peak <= 0.0 or 20.0 * np.log10(peak) < SILENCE_DBFS:
        return []

    if duration < min_len:
        return [(round(offset_s, 3), round(offset_s + float(duration), 3), round(float(np.clip(inten.mean(), 0.0, 1.0)), 4))]

    n = len(inten)
    csum = np.concatenate([[0.0], np.cumsum(inten)])
    hi_ref = max(float(np.percentile(inten, 95)), 1e-6)
    loud = (inten >= 0.6 * hi_ref).astype(np.float64)
    lsum = np.concatenate([[0.0], np.cumsum(loud)])
    span = max(1, int(round(RISE_SPAN_SEC / HOP_SEC)))

    def rise_at(i: int) -> float:
        before = _mean_between(csum, i - span, i)
        after = _mean_between(csum, i, i + span)
        return max(0.0, after - before) if i >= 1 else 0.0

    rise = np.array([rise_at(i) for i in range(n)])
    rise_ref = max(float(rise.max()), 0.1)

    # Candidate starts: every sharp rise (snapped to an onset just before it) plus a
    # coarse grid, so a steadily loud stretch with no drop still gets considered.
    onsets = _onset_times(y, sr, hop)
    starts: set[float] = set()
    if rise.max() > 0.05:
        thr = 0.5 * float(rise.max())
        gap = max(1, int(round(2.0 / HOP_SEC)))
        for i in range(1, n - 1):
            if rise[i] >= thr and rise[i] >= rise[max(0, i - gap) : i + gap + 1].max():
                r = i * HOP_SEC
                near = onsets[(onsets >= r - SNAP_BEFORE_SEC) & (onsets <= r)]
                starts.add(round(float(near[-1]) if len(near) else max(0.0, r - 0.2), 3))
    t = 0.0
    while t <= duration - min_len + 1e-9:
        starts.add(round(t, 3))
        t += START_STEP_SEC

    margin = LEN_MARGIN_SEC if (max_len - min_len) > 4 * LEN_MARGIN_SEC else 0.0
    lo_len = min_len + margin
    hi_len = max_len - margin
    if snap_to_beats and duration <= max_len + 8.0 and duration >= max(min_len + 3.0, 16.0):
        # Pre-cut music-video cutdowns (~16-35s) play far better as 15.5-23s visual arcs than 12s stubs.
        lo_len = max(lo_len, min(15.5, duration - 1.0))
        hi_len = min(hi_len, max(lo_len, min(23.5, duration)))
    cands: list[tuple[float, float, float]] = []
    for s in sorted(starts):
        i0 = int(round(s / HOP_SEC))
        rise_norm = min(1.0, rise_at(i0) / rise_ref) if i0 >= 1 else 0.0
        room = duration - s
        if room < lo_len - 1e-9:
            if room >= min_len and room > 0:
                lengths = [room]
            else:
                continue
        else:
            top = min(hi_len, room)
            lengths = list(np.linspace(lo_len, top, LENGTH_STEPS)) if top > lo_len else [lo_len]
        best = None
        for ln in lengths:
            i1 = min(n, i0 + int(round(ln / HOP_SEC)))
            if i1 <= i0:
                continue
            mean = _mean_between(csum, i0, i1)
            sustain = float((lsum[i1] - lsum[i0]) / (i1 - i0))
            score = W_MEAN * mean + W_SUSTAIN * sustain + W_RISE * rise_norm
            # Near-equal scores resolve to the longer window, so a steady loud
            # section is not cut shorter than it needs to be.
            arc_bonus = 0.045 if snap_to_beats else 0.01
            key = score + arc_bonus * (ln - lo_len) / max(1e-9, (hi_len - lo_len) or 1.0)
            if best is None or key > best[0]:
                best = (key, score, ln)
        if best is None:
            continue
        _, score, ln = best
        end = round(min(s + float(ln), duration), 3)
        start = round(float(s), 3)
        if end - start < min_len - 1e-9 or end - start > max_len + 1e-9:
            continue
        cands.append((start, end, float(np.clip(score, 0.0, 1.0))))

    cands.sort(key=lambda c: (-c[2], c[0], c[1]))
    picked: list[tuple[float, float, float]] = []
    for start, end, score in cands:
        if any(start < e and s < end for s, e, _ in picked):
            continue
        if picked and score < RELATIVE_FLOOR * picked[0][2]:
            break
        picked.append((round(offset_s + float(start), 3), round(offset_s + float(end), 3), round(float(score), 4)))
        if len(picked) >= count:
            break
    if snap_to_beats and picked:
        beats = [round(offset_s + b, 3) for b in detect_beats(y, sr)]
        snapped: list[tuple[float, float, float]] = []
        lo_bound = offset_s
        hi_bound = offset_s + duration
        for st, en, sc in picked:
            ns = snap_to_beat(st, beats, max_shift_s=0.45, lo=lo_bound, hi=max(lo_bound, en - min_len))
            ne = snap_to_beat(en, beats, max_shift_s=0.45, lo=min(hi_bound, ns + min_len), hi=min(hi_bound, ns + max_len))
            if ne - ns >= min_len - 1e-6 and ne - ns <= max_len + 1e-6:
                snapped.append((ns, ne, sc))
            else:
                snapped.append((st, en, sc))
        return snapped
    return picked
