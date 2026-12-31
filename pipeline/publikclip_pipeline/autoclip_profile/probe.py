"""Measure a stretch of the source before it is rendered: luma frames and audio levels.

Everything the viral-round rules need to know about a window comes from one
low-resolution decode of its video (64x36 gray at 25 fps) and one of its audio
(16 kHz mono):

  * dark stretches (mean luma below DARK_LUMA) and silent stretches (below
    SILENCE_DBFS), for the start guard and the near-black end check;
  * single-frame flashes (a frame or two that differ strongly from both
    neighbours while the neighbours match each other), which are never cuts;
  * true cuts and their rate per 10 s (source cuts play through without frame
    holds; only flashes are dropped at render time);
  * the loudest rise inside a 0.5 s span, in loudness and below 150 Hz.

The pure functions work on numpy arrays so they can be checked without ffmpeg.
`Probe.load` returns None when the media cannot be decoded; callers then skip the
guards instead of failing the job.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

FPS = 25
LUMA_W, LUMA_H = 64, 36
AUDIO_SR = 16000
AUDIO_HOP_S = 0.05

DARK_LUMA = 20.0            # mean luma on 0..255 below this is near black
SILENCE_DBFS = -40.0        # short-term level below this is silence
CUT_DIFF = 22.0             # mean abs luma difference between neighbours that reads as a cut
FLASH_MAX_FRAMES = 2        # a flash lasts one or two frames
MIN_SHOT_S = 0.8
MAX_CUTS_PER_10S = 10
HOLD_MAX_S = 1.0  # the longest the last frame of a shot may stay on screen
STEP_SPAN_S = 0.5           # a rise counts when it happens inside this span
LOW_BAND_HZ = 150.0
LEVEL_FLOOR_DB = -70.0
STEP_PEAK_MIN_DBFS = -45.0  # a rise that peaks below this is noise, not a drop
DECODE_TIMEOUT_S = 300


# ---------------------------------------------------------------------------
# decoding


def _run_ffmpeg(args: list[str]) -> bytes | None:
    from ..render import ffmpeg_bin

    try:
        proc = subprocess.run(
            [ffmpeg_bin.ffmpeg(), "-nostdin", "-v", "error", *args],
            capture_output=True, timeout=DECODE_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 and proc.stdout else None


def decode_luma(media: str, start: float, end: float) -> np.ndarray | None:
    """(n, LUMA_H, LUMA_W) uint8 frames at FPS for [start, end), or None."""
    if not media or not Path(media).exists() or end - start <= 0:
        return None
    raw = _run_ffmpeg(
        ["-ss", f"{max(0.0, start):.3f}", "-t", f"{end - start:.3f}", "-i", media, "-an",
         "-vf", f"fps={FPS},scale={LUMA_W}:{LUMA_H}:flags=area", "-pix_fmt", "gray", "-f", "rawvideo", "-"]
    )
    if raw is None:
        return None
    size = LUMA_W * LUMA_H
    n = len(raw) // size
    if n < 2:
        return None
    return np.frombuffer(raw[: n * size], dtype=np.uint8).reshape(n, LUMA_H, LUMA_W)


def decode_audio(media: str, start: float, end: float) -> np.ndarray | None:
    """Mono float32 samples at AUDIO_SR for [start, end), or None (no audio stream included)."""
    if not media or not Path(media).exists() or end - start <= 0:
        return None
    raw = _run_ffmpeg(
        ["-ss", f"{max(0.0, start):.3f}", "-t", f"{end - start:.3f}", "-i", media, "-vn",
         "-ac", "1", "-ar", str(AUDIO_SR), "-f", "s16le", "-"]
    )
    if raw is None or len(raw) < 2 * AUDIO_SR // 10:
        return None
    return np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0


# ---------------------------------------------------------------------------
# video measurements (pure)


def frame_means(frames: np.ndarray) -> np.ndarray:
    return frames.reshape(len(frames), -1).mean(axis=1)


def _diff(frames: np.ndarray, a: int, b: int) -> float:
    return float(np.abs(frames[a].astype(np.int16) - frames[b].astype(np.int16)).mean())


def step_diffs(frames: np.ndarray) -> np.ndarray:
    """d[i] = mean abs difference between frame i-1 and frame i (d[0] = 0)."""
    n = len(frames)
    d = np.zeros(n)
    if n > 1:
        d[1:] = np.abs(frames[1:].astype(np.int16) - frames[:-1].astype(np.int16)).reshape(n - 1, -1).mean(axis=1)
    return d


def find_flashes(frames: np.ndarray, threshold: float = CUT_DIFF) -> list[tuple[int, int]]:
    """(first_frame, length) of every flash: one or two frames that differ strongly from the
    frame before and the frame after while those two match each other. A flash at the very
    start (the shot that follows is stable) counts too. Runs never overlap."""
    n = len(frames)
    d = step_diffs(frames)
    out: list[tuple[int, int]] = []
    i = 0
    while i < n:
        hit = 0
        for length in range(1, FLASH_MAX_FRAMES + 1):
            after = i + length
            if after >= n:
                break
            if i == 0:
                # start edge: the opening frames differ from a shot that then stays put
                if d[after] >= threshold and (after + 1 >= n or d[after + 1] < threshold * 0.5):
                    hit = length
                    break
                continue
            if d[i] >= threshold and d[after] >= threshold and _diff(frames, i - 1, after) < threshold * 0.5:
                hit = length
                break
        if hit:
            out.append((i, hit))
            i += hit
        else:
            i += 1
    return out


def deflashed(values: np.ndarray, flashes: list[tuple[int, int]]) -> np.ndarray:
    """A copy of a per-frame series with every flash frame replaced by the frame before
    (the frame after, for a flash at the start)."""
    out = np.array(values, dtype=float, copy=True)
    for first, length in flashes:
        src = first - 1 if first > 0 else min(len(out) - 1, first + length)
        out[first : first + length] = out[src]
    return out


def true_cut_times(frames: np.ndarray, flashes: list[tuple[int, int]], threshold: float = CUT_DIFF) -> list[float]:
    """Seconds of every real cut: a strong step between neighbours that is not the edge of a flash."""
    d = step_diffs(frames)
    edge: set[int] = set()
    for first, length in flashes:
        edge.update(range(first, first + length + 1))
    cuts: list[float] = []
    for i in range(1, len(d)):
        if d[i] >= threshold and i not in edge:
            t = i / FPS
            if cuts and t - cuts[-1] < 0.1:
                continue
            cuts.append(t)
    return cuts


def plan_holds(cuts: list[float], duration: float, min_shot: float = MIN_SHOT_S,
               max_per_10s: int = MAX_CUTS_PER_10S) -> tuple[list[float], list[tuple[float, float]]]:
    """(kept times, hold intervals). A cut is kept only when the shot before it lasted at least
    `min_shot` and fewer than `max_per_10s` times were kept in the 10 s before it. A cut that is
    not kept starts a hold: the previous shot's last frame stays on screen until the RELEASE time,
    the earliest moment a change of picture is allowed, but never longer than HOLD_MAX_S (the hold
    never waits for a later source cut). The live source returns at the release time, which is then
    a kept time (it need not be a source cut); source cuts inside the hold, and within `min_shot`
    after it, are ignored. When the tail after the release is too short for a new shot, the hold runs to `duration` instead."""
    kept: list[float] = []
    holds: list[tuple[float, float]] = []
    last = 0.0
    quiet_until = 0.0  # after a release, the live picture plays through every cut before this time
    for c in sorted(cuts):
        if c <= last + 1e-9 or c >= duration - 1e-9 or c < quiet_until:
            continue  # at the clip start or end, a duplicate, or inside or just after a hold: nothing to change
        gap_ok = c - last >= min_shot - 1e-9
        # fewer than `max_per_10s` kept times lie in (c - 10, c]
        rate_ok = len(kept) < max_per_10s or c >= kept[-max_per_10s] + 10.0 - 1e-9
        # every shot, the first and the last included, lasts at least `min_shot` (the last gets a
        # little margin: the rendered cut can land a frame or two off the planned one)
        if gap_ok and rate_ok and duration - c >= min_shot + 0.1:
            kept.append(c)
            last = c
            continue
        # earliest time at or after c where a change of picture is allowed
        allowed = c
        if not gap_ok:
            allowed = max(allowed, last + min_shot)
        if not rate_ok:
            allowed = max(allowed, kept[-max_per_10s] + 10.0)
        release = min(allowed, c + HOLD_MAX_S)
        if duration - release < min_shot + 0.1:
            if duration - c > 1e-6:
                holds.append((c, duration))
            break
        holds.append((c, release))
        kept.append(release)
        last = release
        quiet_until = release + min_shot  # no flash of live picture between two holds
    return kept, holds


def longest_hold(holds: list[tuple[float, float]]) -> float:
    """Length in seconds of the longest hold (0.0 for none)."""
    return max((b - a for a, b in holds), default=0.0)


def held_seconds(holds: list[tuple[float, float]]) -> float:
    """Total seconds of picture held."""
    return sum(b - a for a, b in holds)


def runs_below(values: np.ndarray, limit: float, fps: float = FPS) -> list[tuple[float, float]]:
    """(start_s, end_s) of every stretch of consecutive samples below `limit`."""
    out: list[tuple[float, float]] = []
    start: int | None = None
    for i, v in enumerate(values):
        if v < limit:
            if start is None:
                start = i
        elif start is not None:
            out.append((start / fps, i / fps))
            start = None
    if start is not None:
        out.append((start / fps, len(values) / fps))
    return out


# ---------------------------------------------------------------------------
# audio measurements (pure)


def level_db(samples: np.ndarray, hop_s: float = AUDIO_HOP_S, sr: int = AUDIO_SR) -> np.ndarray:
    """Short-term RMS level in dBFS per hop (frame = hop)."""
    hop = max(1, int(round(hop_s * sr)))
    n = len(samples) // hop
    if n == 0:
        return np.zeros(0)
    x = samples[: n * hop].astype(np.float64).reshape(n, hop)
    rms = np.sqrt((x * x).mean(axis=1))
    return np.maximum(20.0 * np.log10(np.maximum(rms, 1e-9)), LEVEL_FLOOR_DB - 30.0)


def low_band(samples: np.ndarray, cutoff: float = LOW_BAND_HZ, sr: int = AUDIO_SR) -> np.ndarray:
    """The samples below `cutoff` Hz (FFT brick wall, fine for an energy curve)."""
    if len(samples) < 16:
        return np.zeros_like(samples)
    spec = np.fft.rfft(samples.astype(np.float64))
    freqs = np.fft.rfftfreq(len(samples), 1.0 / sr)
    spec[freqs > cutoff] = 0.0
    return np.fft.irfft(spec, n=len(samples))


def smooth(x: np.ndarray, width: int) -> np.ndarray:
    if width <= 1 or len(x) == 0:
        return x
    kernel = np.ones(width) / width
    padded = np.pad(x, (width // 2, width - 1 - width // 2), mode="edge")
    return np.convolve(padded, kernel, mode="valid")


def max_rise_db(samples: np.ndarray, hop_s: float = AUDIO_HOP_S, span_s: float = STEP_SPAN_S, sr: int = AUDIO_SR) -> float:
    """Largest step up in energy: the mean power of the `span_s` after a point against the mean
    power of the `span_s` before it, in dB, over every point. Averaging over the span keeps a
    steady beat (kicks that decay between hits) from reading as a rise; a drop or a chorus entry
    does. Steps that land below STEP_PEAK_MIN_DBFS are ignored (a rise out of silence into noise)."""
    hop = max(1, int(round(hop_s * sr)))
    span = max(1, int(round(span_s * sr)))
    n = len(samples)
    if n < 2 * span + hop:
        return 0.0
    power = np.concatenate([[0.0], np.cumsum(samples.astype(np.float64) ** 2)])
    best = 0.0
    for t in range(span, n - span + 1, hop):
        before = (power[t] - power[t - span]) / span
        after = (power[t + span] - power[t]) / span
        after_db = 10.0 * np.log10(max(after, 1e-12))
        if after_db < STEP_PEAK_MIN_DBFS:
            continue
        rise = after_db - 10.0 * np.log10(max(before, 1e-12))
        best = max(best, rise)
    return float(best)


def energy_steps(samples: np.ndarray | None) -> tuple[float, float] | None:
    """(loudness rise, low band rise) in dB: the largest rise within 0.5 s of the short-term
    loudness and of the energy below 150 Hz. None when there is too little audio."""
    if samples is None or len(samples) < AUDIO_SR:
        return None
    return round(max_rise_db(samples), 2), round(max_rise_db(low_band(samples)), 2)


def energy_step_db(samples: np.ndarray | None) -> float | None:
    """Largest 0.5 s rise, in dB, of the short-term loudness or of the energy below 150 Hz."""
    steps = energy_steps(samples)
    return None if steps is None else max(steps)


def energy_peaks(samples: np.ndarray, hop_s: float = AUDIO_HOP_S) -> list[float]:
    """Seconds of local loudness peaks (the highest point within 0.5 s each side) that stand at
    least 1.5 dB above the quietest point of the surrounding second."""
    lv = smooth(level_db(samples, hop_s), 5)
    n = len(lv)
    reach = int(round(0.5 / hop_s))
    out: list[float] = []
    for i in range(reach, n - 1):
        lo, hi = max(0, i - reach), min(n, i + reach + 1)
        if lv[i] >= lv[lo:hi].max() - 1e-9 and lv[i] - lv[lo:hi].min() >= 1.5:
            out.append(i * hop_s)
    return out


# ---------------------------------------------------------------------------
# one probed stretch


@dataclass
class Probe:
    """Measurements of the source from `start`; every time below is seconds from `start`."""

    media: str
    start: float
    frames: np.ndarray | None = None
    samples: np.ndarray | None = None
    flashes: list[tuple[int, int]] = field(default_factory=list)
    luma: np.ndarray = field(default_factory=lambda: np.zeros(0))       # per frame, flashes removed
    level: np.ndarray = field(default_factory=lambda: np.zeros(0))      # dBFS per AUDIO_HOP_S

    @classmethod
    def load(cls, media: str, start: float, end: float) -> "Probe | None":
        frames = decode_luma(media, start, end)
        samples = decode_audio(media, start, end)
        if frames is None and samples is None:
            return None
        p = cls(media=media, start=start, frames=frames, samples=samples)
        if frames is not None:
            p.flashes = find_flashes(frames)
            p.luma = deflashed(frame_means(frames), p.flashes)
        if samples is not None:
            p.level = level_db(samples)
        return p

    # -- sizes
    @property
    def video_s(self) -> float:
        return len(self.luma) / FPS

    @property
    def audio_s(self) -> float:
        return len(self.level) * AUDIO_HOP_S

    # -- point queries
    def dark_at(self, t: float) -> bool:
        i = int(t * FPS)
        return 0 <= i < len(self.luma) and bool(self.luma[i] < DARK_LUMA)

    def silent_at(self, t: float) -> bool:
        j = int(t / AUDIO_HOP_S)
        return 0 <= j < len(self.level) and bool(self.level[j] < SILENCE_DBFS)

    def first_good(self, t0: float, t1: float) -> float | None:
        """First time in [t0, t1) that is neither dark nor silent (None when there is none)."""
        t = t0
        while t < t1 - 1e-9:
            if not self.dark_at(t) and not self.silent_at(t):
                return round(t, 3)
            t += 1.0 / FPS
        return None

    def dark_runs(self, t0: float, t1: float) -> list[tuple[float, float]]:
        a, b = int(t0 * FPS), int(np.ceil(t1 * FPS))
        return [(s + a / FPS, e + a / FPS) for s, e in runs_below(self.luma[a:b], DARK_LUMA)]

    def median_luma(self, t0: float, t1: float) -> float:
        a, b = int(t0 * FPS), int(np.ceil(t1 * FPS))
        seg = self.luma[a:b]
        return float(np.median(seg)) if len(seg) else 0.0

    def mean_luma(self, t0: float, t1: float) -> float:
        a, b = int(t0 * FPS), int(np.ceil(t1 * FPS))
        seg = self.luma[a:b]
        return float(seg.mean()) if len(seg) else 0.0

    def peaks(self, t0: float, t1: float) -> list[float]:
        if self.samples is None:
            return []
        return [p for p in energy_peaks(self.samples) if t0 <= p <= t1]

    def steps(self, t0: float, t1: float) -> tuple[float, float] | None:
        """(loudness rise, low band rise) in dB inside [t0, t1)."""
        if self.samples is None:
            return None
        a, b = int(t0 * AUDIO_SR), int(t1 * AUDIO_SR)
        return energy_steps(self.samples[a:b])

    def cut_plan(self, t0: float, t1: float) -> dict | None:
        """Flashes to remove and source cut stats between t0 and t1 (times from t0). None without video."""
        if self.frames is None:
            return None
        a, b = int(round(t0 * FPS)), int(round(t1 * FPS))
        seg = self.frames[a:b]
        if len(seg) < 2:
            return None
        flashes = find_flashes(seg)
        cuts = true_cut_times(seg, flashes)
        duration = len(seg) / FPS
        max_drop = FLASH_MAX_FRAMES / FPS + 1e-9
        merged = merge_intervals([(f / FPS, (f + ln) / FPS) for f, ln in flashes])
        drop = [(s, e) for s, e in merged if e - s <= max_drop]
        return {
            "flashes": len(flashes),
            "source_cuts": len(cuts),
            "kept_cuts": len(cuts),
            "source_cuts_per_10s": round(len(cuts) / duration * 10.0, 2) if duration else 0.0,
            "held_s": 0.0,
            "longest_hold_s": 0.0,
            "drop": drop,
        }


def merge_intervals(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1] + 1e-9:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def select_expression(drop: list[tuple[float, float]], fps: float = FPS) -> str:
    """An ffmpeg `select` expression that removes the frames inside the drop intervals
    (times from the segment start). A following `fps` filter repeats the frame before each gap."""
    half = 0.5 / fps
    terms = [f"between(t,{max(0.0, a - half):.4f},{max(0.0, b - half - 0.0005):.4f})" for a, b in drop]
    return "not(" + "+".join(terms) + ")"


def pixel_change_stats(video: str) -> dict | None:
    """What the viewer sees in a rendered file: pixel cuts (flashes excluded) and their rate."""
    frames = decode_luma(video, 0.0, 600.0)
    if frames is None:
        return None
    flashes = find_flashes(frames)
    cuts = true_cut_times(frames, flashes)
    duration = len(frames) / FPS
    changes = len(cuts) + len(flashes)  # a flash that survives the render is still a pixel change
    return {
        "cuts": len(cuts),
        "flashes": len(flashes),
        "cuts_per_10s": round(changes / duration * 10.0, 2) if duration else 0.0,
        "visual_change_interval_s": round(duration / (changes + 1), 2) if duration else None,
    }
