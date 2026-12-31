"""The director: ASD scores + diarization turns + events → a per-frame crop
trajectory with cuts, pans, and punch-ins.

A speech clip has a still camera (docs/INVARIANTS.md, HS3 to HS5): see still.py. The follow camera below is
kept for gameplay and action clips and for the explicit 'pan' setting.

Follow camera philosophy (decision #7; every constant user-tunable):
  - HARD CUT on speaker change and shot boundary (a cut has no nausea cost)
  - eased pan only for within-shot drift beyond a deadzone
  - zoom locked per scene (continuous zoom is looming optical flow — the
    top nausea trigger; a zoom change across a cut reads as a new shot)
  - punch-ins fired by laughter/gasp/scream events and vocal-energy peaks,
    rendered as a multiplicative envelope (openshorts's tuned
    rise 0.25 s / hold 1.3 s / fall 0.55 s)

Switch machine (clip-forge speaker.ts design): a challenger track must beat
the incumbent by RATIO_MARGIN for CONFIRM_FRAMES consecutive frames, with a
COOLDOWN_SEC lockout after each switch. During cross-talk (both speaking)
the margin becomes absolute and the camera may take the union box instead.
Diarization fusion (opensource-clipping's two-pass canonical-position): pass
one learns each diarized speaker's canonical screen position from the frames
where ASD is confident; pass two uses turn boundaries to place cuts even
where ASD wavers.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from ..vendor.clippyme.reframe_ops import build_smoothed_trajectory
from . import layouts, marks as marks_mod, still, tiles
from .asd import ASD_FPS, AsdAnalysis

RATIO_MARGIN = 1.5
CONFIRM_FRAMES = 2
COOLDOWN_SEC = 1.0
CROSSTALK_ABS_MARGIN = 0.8   # logit units, when both tracks are speaking
SPEAKING_THRESHOLD = 0.0     # logit > 0 = speaking (reference convention)
PUNCH_RISE = 0.20
PUNCH_HOLD = 1.25
PUNCH_FALL = 0.50
PUNCH_ZOOM = 1.14
SAVGOL_WINDOW_SEC = 0.8
SAVGOL_POLY = 2
UNION_LOCK_MARGIN_FRAC = 0.05


@dataclass
class Punch:
    start: float   # seconds relative to clip start
    trigger: str   # 'laugh' | 'gasp' | 'scream' | 'energy'

    @property
    def end(self) -> float:
        return self.start + PUNCH_RISE + PUNCH_HOLD + PUNCH_FALL


@dataclass
class Trajectory:
    fps: int
    frames: list           # per frame [x, y, w, h] in source px (crop rect)
    cuts: list[int]        # frame indices where a hard cut lands
    punches: list[dict]
    meta: dict = field(default_factory=dict)
    union_locked: list[list[int]] = field(default_factory=list)


def active_speaker_timeline(analysis: AsdAnalysis, fps: int = ASD_FPS) -> list[int | None]:
    """Per-frame winning track index via the hysteresis switch machine."""
    n = analysis.frame_count
    if not analysis.tracks:
        return [None] * n

    score_grid = np.full((len(analysis.tracks), n), -1e9)
    for ti, track in enumerate(analysis.tracks):
        end = min(n, track.start + len(track.scores))
        score_grid[ti, track.start : end] = track.scores[: end - track.start]

    cooldown = round(COOLDOWN_SEC * fps)
    current: int | None = None
    confirm = 0
    challenger: int | None = None
    last_switch = -cooldown
    out: list[int | None] = []

    for f in range(n):
        scores = score_grid[:, f]
        present = scores > -1e8
        if not present.any():
            out.append(current if current is not None else None)
            confirm, challenger = 0, None
            continue
        best = int(np.argmax(np.where(present, scores, -1e9)))
        if current is None or not present[current]:
            current = best  # cold start / incumbent left frame: snap, no hysteresis
            out.append(current)
            confirm, challenger = 0, None
            last_switch = f
            continue

        cur_score = scores[current]
        best_score = scores[best]
        crosstalk = (
            best != current
            and cur_score > SPEAKING_THRESHOLD
            and best_score > SPEAKING_THRESHOLD
        )
        if best != current and f - last_switch >= cooldown:
            beats = (
                best_score - cur_score >= CROSSTALK_ABS_MARGIN
                if crosstalk
                else best_score > SPEAKING_THRESHOLD
                and (cur_score <= 0 or best_score >= cur_score * RATIO_MARGIN)
            )
            if beats:
                if challenger == best:
                    confirm += 1
                else:
                    challenger, confirm = best, 1
                if confirm >= CONFIRM_FRAMES:
                    current = best
                    last_switch = f
                    confirm, challenger = 0, None
            else:
                confirm, challenger = 0, None
        else:
            confirm, challenger = 0, None
        out.append(current)
    return out


def canonical_positions(
    analysis: AsdAnalysis,
    speaker_frames: list[int | None],
    turns: list[dict],
    clip_start: float,
    fps: int = ASD_FPS,
) -> dict[int, tuple[float, float]]:
    """Pass one of the diarization fusion: each diarized speaker's canonical
    (cx, cy) — the median position of the ASD-winning track during that
    speaker's turns (opensource-clipping render_camera_switch.py pattern)."""
    votes: dict[int, list[tuple[float, float]]] = {}
    for turn in turns:
        t0 = int((turn["start"] - clip_start) * fps)
        t1 = int((turn["end"] - clip_start) * fps)
        for f in range(max(0, t0), min(len(speaker_frames), t1)):
            ti = speaker_frames[f]
            if ti is None:
                continue
            track = analysis.tracks[ti]
            i = f - track.start
            if 0 <= i < len(track.centres):
                votes.setdefault(turn["speaker"], []).append(
                    (track.centres[i], track.centres_y[i])
                )
    return {
        spk: (float(np.median([p[0] for p in pts])), float(np.median([p[1] for p in pts])))
        for spk, pts in votes.items()
        if len(pts) >= fps // 2  # at least half a second of evidence
    }


def fuse_with_turns(
    speaker_frames: list[int | None],
    analysis: AsdAnalysis,
    canon: dict[int, tuple[float, float]],
    turns: list[dict],
    clip_start: float,
    fps: int = ASD_FPS,
) -> list[tuple[float, float] | None]:
    """Pass two: per-frame camera target (normalized coords). ASD-tracked
    positions where available; the diarized speaker's canonical position
    where ASD lost the plot but diarization knows who is talking."""
    n = len(speaker_frames)
    targets: list[tuple[float, float] | None] = [None] * n

    turn_at = np.full(n, -1, dtype=int)
    for turn in turns:
        t0 = max(0, int((turn["start"] - clip_start) * fps))
        t1 = min(n, int((turn["end"] - clip_start) * fps))
        turn_at[t0:t1] = turn["speaker"]

    for f in range(n):
        ti = speaker_frames[f]
        if ti is not None:
            track = analysis.tracks[ti]
            i = f - track.start
            if 0 <= i < len(track.centres):
                targets[f] = (track.centres[i], track.centres_y[i])
                continue
        spk = int(turn_at[f])
        if spk >= 0 and spk in canon:
            targets[f] = canon[spk]
    return targets


def switch_cut_frames(targets: list, threshold: float = 0.12) -> list[int]:
    """Frames where the target jumps far enough to read as a different person
    — these become hard cuts (virtual scene boundaries), so the smoother
    never pans across them."""
    cuts = []
    for f in range(1, len(targets)):
        a, b = targets[f - 1], targets[f]
        if a is not None and b is not None and abs(b[0] - a[0]) > threshold:
            cuts.append(f)
    return cuts


def punch_schedule(
    timeline: list[dict],
    energy_dynamics: np.ndarray,
    dynamics_grid: float,
    clip_start: float,
    clip_end: float,
    sensitivity: float = 1.0,
) -> list[Punch]:
    """Punch-ins from events (laugh/gasp/scream at their onset) plus vocal
    energy peaks, min 3 s apart, capped at one per 8 s of clip."""
    punches: list[Punch] = []
    for event in timeline:
        if event["type"] not in ("laugh", "gasp", "scream"):
            continue
        onset = event["start"]
        if clip_start + 1.0 <= onset <= clip_end - 2.0 and event.get("confidence", 0) >= 0.5 / sensitivity:
            punches.append(Punch(start=onset - clip_start, trigger=event["type"]))

    if len(energy_dynamics):
        a = int(clip_start / dynamics_grid)
        b = min(len(energy_dynamics), int(clip_end / dynamics_grid))
        window = energy_dynamics[a:b]
        if len(window):
            pct = max(60.0, min(99.0, 100.0 - 5.5 * sensitivity))
            thresh = np.percentile(energy_dynamics, pct)
            for i in np.where(window >= thresh)[0]:
                t = i * dynamics_grid
                if 0.8 <= t <= (clip_end - clip_start) - 1.8:
                    punches.append(Punch(start=float(t), trigger="energy"))

    punches.sort(key=lambda p: p.start)
    spaced: list[Punch] = []
    for p in punches:
        if not spaced or p.start - spaced[-1].start >= 2.6:
            spaced.append(p)
    cap = max(1, int((clip_end - clip_start) / 6.5))
    return spaced[:cap]


def punch_envelope(n_frames: int, fps: int, punches: list[Punch]) -> np.ndarray:
    """Multiplicative zoom envelope: smoothstep rise, hold, smoothstep fall
    (openshorts punch_in.py's tuned asymmetric shape)."""
    env = np.ones(n_frames)
    for p in punches:
        f0 = int(p.start * fps)
        rise_f = max(1, int(PUNCH_RISE * fps))
        hold_f = int(PUNCH_HOLD * fps)
        fall_f = max(1, int(PUNCH_FALL * fps))
        for i in range(rise_f + hold_f + fall_f):
            f = f0 + i
            if not 0 <= f < n_frames:
                continue
            if i < rise_f:
                t = i / rise_f
                z = 1 + (PUNCH_ZOOM - 1) * (t * t * (3 - 2 * t))
            elif i < rise_f + hold_f:
                z = PUNCH_ZOOM
            else:
                t = (i - rise_f - hold_f) / fall_f
                z = PUNCH_ZOOM - (PUNCH_ZOOM - 1) * (t * t * (3 - 2 * t))
            env[f] = max(env[f], z)
    return env


def build_trajectory(
    analysis: AsdAnalysis,
    turns: list[dict],
    timeline: list[dict],
    energy_dynamics: np.ndarray,
    dynamics_grid: float,
    clip_start: float,
    clip_end: float,
    src_w: int,
    src_h: int,
    camera: "object",
    *,
    follow: bool = False,
    stressed: list | None = None,
    punch_line: float | None = None,
    keep_ranges: list | None = None,
    prior_change_s: float = float("inf"),
    prior_zoom_s: float = float("inf"),
    layout: str = layouts.FULL,
    voices_known: bool = True,
    marks: list | None = None,
    dark_samples: dict[int, np.ndarray] | None = None,
) -> Trajectory:
    """The full director pass for one clip -> per-frame crop rects.

    A speech clip gets the still camera. `follow` (gameplay and action clips) or the setting speaker_change 'pan' gives
    the follow camera. For the still camera, in source seconds: `stressed` (start, strength) of the stressed words and
    `punch_line`, where the punch line starts; `keep_ranges` of the tightening. `prior_*_s`: how long before this
    segment the clip had its last change that was no picture cut, and its last zoom step. `layout` gives the shape of
    the picture (HS9). `voices_known` is False when the speakers of `turns` say nothing about who talks, as when one voice
    was found in the whole source: then a short turn is judged by the mouths alone (HS10). `marks`: the boxes, in source
    pixels, of what is burned into the source; the still camera cuts none (HS19)."""
    settings = getattr(camera, "camera", camera)
    aspect = layouts.aspect(layout)
    if not follow and getattr(settings, "speaker_change", "cut") != "pan":
        return _still_trajectory(
            analysis, turns, clip_start, clip_end, src_w, src_h, settings, stressed or [], punch_line, keep_ranges,
            prior_change_s, prior_zoom_s, aspect, voices_known, marks or [], dark_samples=dark_samples,
        )
    return _follow_trajectory(
        analysis, turns, timeline, energy_dynamics, dynamics_grid, clip_start, clip_end, src_w, src_h, settings, aspect,
        dark_samples=dark_samples,
    )


def _base_crop(src_w: int, src_h: int, aspect: float = 9.0 / 16.0) -> tuple[float, float]:
    """Full-height window of this shape (width over height), or full-width when the source is narrower than that."""
    base_h = float(src_h)
    base_w = base_h * aspect
    if base_w > src_w:
        base_w = float(src_w)
        base_h = base_w / aspect
    return base_w, base_h


def _shots(scene_cuts: list[int], n: int) -> list[tuple[int, int]]:
    bounds = [0, *sorted(c for c in set(scene_cuts) if 0 < c < n), n]
    return [(a, b) for a, b in zip(bounds, bounds[1:]) if b > a]


def shots_of(analysis: AsdAnalysis) -> list[tuple[int, int]]:
    return _shots(list(analysis.scene_cuts), analysis.frame_count)


def _group_locks(analysis: AsdAnalysis, shots: list[tuple[int, int]], src_w: int, effective_w: float) -> list[tuple[int, int, float]]:
    """Shots in which two or more people fit into one crop: (start, end, centre x)."""
    locked: list[tuple[int, int, float]] = []
    for s0, s1 in shots:
        edges = []
        for track in analysis.tracks:
            lo, hi = max(s0, track.start), min(s1, track.start + min(len(track.x1s), len(track.x2s)))
            if lo < hi:
                part = slice(lo - track.start, hi - track.start)
                edges.append((min(track.x1s[part]) * src_w, max(track.x2s[part]) * src_w))
        if len(edges) < 2:
            continue
        min_x, max_x = min(e[0] for e in edges), max(e[1] for e in edges)
        if (max_x - min_x) + 2 * UNION_LOCK_MARGIN_FRAC * effective_w <= effective_w:
            locked.append((s0, s1, (min_x + max_x) / 2.0))
    return locked


def _group_beside_marks(analysis: AsdAnalysis, lock: tuple[int, int, float], marks: list, w: float, h: float, src_w: int,
                        src_h: int) -> bool:
    """Is there a crop that holds the whole group of this shot and cuts no mark?"""
    s0, s1, cx = lock
    x1, x2 = [], []
    for t in analysis.tracks:
        part = slice(max(0, s0 - t.start), max(0, s1 - t.start))
        x1 += [v * src_w for v in t.x1s[part]]
        x2 += [v * src_w for v in t.x2s[part]]
    at = min(max(0.0, cx - w / 2), max(0.0, src_w - w)), max(0.0, (src_h - h) / 2)
    return not marks_mod.cuts((*at, w, h), marks) or marks_mod.beside(
        at, w, h, marks, src_w, src_h, lambda c: c[0] <= min(x1) and max(x2) <= c[0] + w) is not None


def _still_trajectory(
    analysis: AsdAnalysis, turns: list[dict], clip_start: float, clip_end: float, src_w: int, src_h: int, settings,
    stressed: list, punch_line: float | None, keep_ranges: list | None, prior_change_s: float, prior_zoom_s: float,
    aspect: float = 9.0 / 16.0, voices_known: bool = True, marks: list | tuple = (),
    dark_samples: dict[int, np.ndarray] | None = None,
) -> Trajectory:
    fps = ASD_FPS
    n = analysis.frame_count or int((clip_end - clip_start) * fps)
    base_w, base_h = _base_crop(src_w, src_h, aspect)
    shots = _shots(list(analysis.scene_cuts), n)
    # the shots of a video call: every tile as a window that no crop leaves
    calls = {s0: [tiles.window(t, base_w, base_h, layouts.WIDTH) for t in found.tiles]
             for s0, found in (getattr(analysis, "tilings", None) or {}).items()}
    zooms_on = bool(getattr(settings, "punch_in", True))
    locks = _group_locks(analysis, [s for s in shots if s[0] not in calls], src_w, base_w / PUNCH_ZOOM if zooms_on else base_w)
    if marks:      # a crop for a whole group that cannot leave a mark whole: then one of them at a time is framed (HS19)
        locks = [k for k in locks if _group_beside_marks(analysis, k, marks, base_w, base_h, src_w, src_h)]

    # Output time of every frame, and whether the finished clip shows it at all.
    src_t = clip_start + np.arange(n) / fps
    kept = np.ones(n, dtype=bool)
    tout = np.arange(n) / fps
    if keep_ranges and len(keep_ranges) > 1:
        from ..edits.timeline import TimeRemap

        ranges = [(float(a), float(b)) for a, b in keep_ranges]
        remap = TimeRemap(ranges)
        tout = np.asarray([remap.to_output_clamped(float(t)) for t in src_t])
        kept = np.asarray([any(a - 1e-6 <= t < b for a, b in ranges) for t in src_t], dtype=bool)

    winners = active_speaker_timeline(analysis, fps)
    canon = canonical_positions(analysis, winners, turns, clip_start, fps)
    centres: dict[int, tuple[float, float]] = {}
    for s0, s1, lock_cx in locks:
        ys = [y for t in analysis.tracks for y in t.centres_y[max(0, s0 - t.start) : max(0, s1 - t.start)]]
        centres[s0] = (lock_cx, (float(np.median(ys)) if ys else 0.5) * src_h)
    # A shot without a face shows the usual place of whoever talks most in it, else the middle.
    fallback: dict[int, tuple[float, float]] = {}
    for s0, s1 in shots:
        a, b = clip_start + s0 / fps, clip_start + s1 / fps
        said: dict[int, float] = {}
        for t in turns:
            overlap = min(b, float(t["end"])) - max(a, float(t["start"]))
            if overlap > 0 and t.get("speaker") in canon:
                said[t["speaker"]] = said.get(t["speaker"], 0.0) + overlap
        if said:
            cx, cy = canon[max(sorted(said), key=lambda k: said[k])]
            fallback[s0] = (cx * src_w, cy * src_h)

    holds, faces = still.plan_holds(
        analysis, winners, shots, centres, fallback, tout, base_w, base_h, src_w, src_h, fps,
        prior_change_s=prior_change_s, switch_people=getattr(settings, "speaker_change", "cut") != "locked", windows=calls,
        marks=marks, kept=kept,
    )
    holds = still.mend(holds, faces, shots, tout, kept, base_w, base_h, src_w, src_h, prior_change_s=prior_change_s)
    still.settle(holds, kept, base_w, base_h, src_w, src_h, tout=tout)
    named = [t for t in turns if t.get("speaker") is not None] if voices_known else []
    number = {who: k for k, who in enumerate(dict.fromkeys(t["speaker"] for t in named))}
    voices = np.full(n, -1, dtype=int) if named else None
    for t in named:
        a, b = (max(0, int(round((float(t[k]) - clip_start) * fps))) for k in ("start", "end"))
        voices[a:b] = number[t["speaker"]]
    short_turns = still.hold_short_turns(holds, faces, tout, base_w, base_h, src_w, src_h, voices, kept=kept)
    if marks:
        still.step_beside_marks(holds, faces, marks, base_w, base_h, src_w, src_h, kept=kept, tout=tout)
    if dark_samples:
        holds = still.avoid_black_holds(
            holds, dark_samples, getattr(analysis, "faces", None), marks, tout, kept, base_w, base_h, src_w, src_h,
        )
    holds = still.drop_short_holds(
        holds, getattr(analysis, "faces", None), marks, tout, kept, base_w, base_h, src_w, src_h,
        dark_samples=dark_samples,
    )
    zooms: list[still.ZoomStep] = []
    if zooms_on:
        frame_of = lambda t: int(round((float(t) - clip_start) * fps))  # noqa: E731
        zooms = still.plan_zooms(
            holds, faces, [(frame_of(t), float(s)) for t, s in stressed],
            None if punch_line is None else frame_of(punch_line), tout, kept, base_w, base_h,
            prior_zoom_s=prior_zoom_s, prior_change_s=prior_change_s, marks=marks,
        )

    frames: list[list[float]] = []
    for hold in holds:
        x, y = hold.crop
        frames += [[round(x, 2), round(y, 2), round(base_w, 2), round(base_h, 2)] for _ in range(hold.start, hold.end)]
    for z in zooms:
        hold = next(x for x in holds if x.start <= z.start < x.end)
        tight = [round(v, 2) for v in still.zoomed(hold.crop, hold.person, z.start, z.end, base_w, base_h)]
        for f in range(z.start, z.end):
            frames[f] = list(tight)
    face_cut_s = still.longest_cut(holds, frames, kept, fps, src_w, src_h)
    for hold in holds:         # the plan of a tile is in the size of its window
        for f in range(hold.start, hold.end) if hold.whole or hold.window else ():
            frames[f] = tiles.whole(src_w, src_h, aspect) if hold.whole else [round(v, 2) for v in hold.window.out(frames[f])]

    own = {why: [x.start for x in holds if x.why == why] for why in ("speaker", "leave")}
    turns_at = [f for f in range(1, len(frames)) if frames[f] != frames[f - 1]]
    end_s = float(tout[-1]) + 1.0 / fps if n else 0.0
    moves = [float(tout[f]) for f in own["speaker"] + own["leave"]]
    zoom_moves = [float(tout[f]) for z in zooms for f in (z.start, z.end) if f < n and frames[f] != frames[f - 1]]
    return Trajectory(
        fps=fps,
        frames=frames,
        cuts=sorted({*(c for c in analysis.scene_cuts if 0 < c < n), *own["speaker"], *own["leave"]}),
        punches=[
            {"start": round(z.start / fps, 3), "end": round(z.end / fps, 3), "trigger": z.trigger} for z in zooms
        ],
        meta={
            "camera": "still",
            "tracks": len(analysis.tracks),
            "followed": still.followed(holds),
            "speakers_canonical": {str(k): [round(v[0], 3), round(v[1], 3)] for k, v in canon.items()},
            "switch_cuts": len(own["speaker"]),
            "leave_cuts": len(own["leave"]),
            "shot_cuts": len(analysis.scene_cuts),
            "face_cut_s": face_cut_s,
            "video_call": [{"start": round(a / fps, 3), "end": round(b / fps, 3),
                            "tiles": [[t.x, t.y, t.w, t.h] for t in analysis.tilings[a].tiles],
                            "shown": "whole width" if any(x.whole for x in holds if a <= x.start < b) else "tile"}
                           for a, b in shots if a in calls],
            "short_turns": short_turns,
            "marks": marks_mod.record(frames, marks, kept, fps),
            "still_share": round(1.0 - len(turns_at) / (len(frames) - 1), 4) if len(frames) > 1 else 1.0,
            # for the next segment of the same clip: seconds since the last own change and the last zoom step
            "since_change_s": round(end_s - max(moves), 3) if moves else None,
            "since_zoom_s": round(end_s - max(zoom_moves), 3) if zoom_moves else None,
            "length_s": round(end_s, 3),
        },
        union_locked=[[s0, s1] for s0, s1, _ in locks],
    )


def _followed(analysis: AsdAnalysis, speaker_frames: list, src_w: int, src_h: int) -> dict[int, list[int]]:
    """The face box, in source pixels, of whoever the camera follows, for every frame in which it is known."""
    out: dict[int, list[int]] = {}
    for f, ti in enumerate(speaker_frames):
        if ti is None:
            continue
        t = analysis.tracks[ti]
        i = f - t.start
        if 0 <= i < min(len(t.x1s), len(t.x2s), len(t.centres_y), len(t.areas)):
            half = t.areas[i] / max(t.x2s[i] - t.x1s[i], 1e-6) / 2
            out[f] = [round(t.x1s[i] * src_w), round((t.centres_y[i] - half) * src_h),
                      round(t.x2s[i] * src_w), round((t.centres_y[i] + half) * src_h)]
    return out


def _prominent_face_center(faces_at_frame: list[list[int]], src_w: int, src_h: int) -> tuple[float, float] | None:
    """Pick the largest foreground face in a frame (for performers in music videos even with sunglasses)."""
    if not faces_at_frame or src_w <= 0 or src_h <= 0:
        return None
    best = None
    best_score = -1.0
    for box in faces_at_frame:
        if len(box) < 4:
            continue
        x1, y1, x2, y2 = float(box[0]), float(box[1]), float(box[2]), float(box[3])
        area = max(0.0, x2 - x1) * max(0.0, y2 - y1)
        if area <= 0.0:
            continue
        cx = 0.5 * (x1 + x2) / src_w
        cy = 0.5 * (y1 + y2) / src_h
        centrality = max(0.35, 1.0 - 0.55 * abs(cx - 0.5))
        score = area * centrality
        if score > best_score:
            best_score = score
            best = (cx, cy)
    return best


def _saliency_center_x(gray: np.ndarray) -> float | None:
    """Horizontal focal center (0..1) from brightness + horizontal gradient energy for faceless cinematic shots."""
    if gray is None or getattr(gray, "ndim", 0) != 2 or gray.shape[1] < 8:
        return None
    g = gray.astype(np.float64)
    gx = np.abs(np.diff(g, axis=1, prepend=g[:, :1]))
    weight = np.maximum(0.0, g - float(np.percentile(g, 35))) + 1.5 * gx
    col = weight.mean(axis=0)
    total = float(col.sum())
    if total <= 1e-6:
        return None
    xs = np.linspace(0.0, 1.0, len(col))
    cx = float((xs * col).sum() / total)
    return float(np.clip(cx, 0.18, 0.82))


def _follow_trajectory(
    analysis: AsdAnalysis,
    turns: list[dict],
    timeline: list[dict],
    energy_dynamics: np.ndarray,
    dynamics_grid: float,
    clip_start: float,
    clip_end: float,
    src_w: int,
    src_h: int,
    settings,
    aspect: float = 9.0 / 16.0,
    *,
    dark_samples: dict[int, np.ndarray] | None = None,
) -> Trajectory:
    fps = ASD_FPS
    n = analysis.frame_count or int((clip_end - clip_start) * fps)

    base_w, base_h = _base_crop(src_w, src_h, aspect)

    punch_in_enabled = bool(getattr(settings, "punch_in", True))
    effective_w = base_w / PUNCH_ZOOM if punch_in_enabled else base_w

    shot_cuts = list(analysis.scene_cuts)
    locked_scenes = _group_locks(analysis, _shots(shot_cuts, n), src_w, effective_w)

    speaker_frames = active_speaker_timeline(analysis, fps)
    canon = canonical_positions(analysis, speaker_frames, turns, clip_start, fps)
    targets = fuse_with_turns(speaker_frames, analysis, canon, turns, clip_start, fps)

    # On no-speech / music-video shots, keep the prominent performer face framed even when LR-ASD
    # sees no active lip movement (e.g. sunglasses/profile), and use shot-level visual saliency when faceless.
    no_turns = not turns
    if no_turns and n > 0:
        cuts_set = sorted({c for c in analysis.scene_cuts if 0 < c < n})
        shot_bounds = list(zip([0, *cuts_set], [*cuts_set, n]))
        filled_list: list[tuple[float, float]] = [(0.5, 0.5)] * n
        for s0, s1 in shot_bounds:
            face_pts: list[tuple[float, float]] = []
            for f in range(s0, s1):
                if f < len(targets) and targets[f] is not None:
                    face_pts.append(targets[f])  # type: ignore[arg-type]
                    continue
                pf = _prominent_face_center(analysis.faces.get(f) or [], src_w, src_h)
                if pf is not None:
                    face_pts.append(pf)
            if face_pts:
                cx = float(np.median([p[0] for p in face_pts]))
                cy = float(np.median([p[1] for p in face_pts]))
                # Whole-face safety: tighten crop center if face boxes span close to 9:16 edge
                half_crop_n = 0.5 * (base_w / max(1.0, float(src_w)))
                cx = float(np.clip(cx, half_crop_n, max(half_crop_n, 1.0 - half_crop_n)))
                xs = [p[0] for p in face_pts]
                if max(xs) - min(xs) > 0.14 and len(face_pts) >= 3:
                    last_pt = (cx, cy)
                    for f in range(s0, s1):
                        pt = targets[f] if (f < len(targets) and targets[f] is not None) else _prominent_face_center(analysis.faces.get(f) or [], src_w, src_h)
                        if pt is not None:
                            last_pt = pt
                        filled_list[f] = last_pt
                else:
                    for f in range(s0, s1):
                        filled_list[f] = (cx, cy)
            else:
                sal_xs: list[float] = []
                if dark_samples:
                    for f in range(s0, s1):
                        if f in dark_samples:
                            sx = _saliency_center_x(dark_samples[f])
                            if sx is not None:
                                sal_xs.append(sx)
                cx = float(np.median(sal_xs)) if sal_xs else 0.5
                for f in range(s0, s1):
                    filled_list[f] = (cx, 0.5)
        filled = filled_list
    else:
        # Fallback for faceless spans: centre crop.
        filled = [(t if t is not None else (0.5, 0.5)) for t in targets] or [(0.5, 0.5)] * n

    mode = getattr(settings, "speaker_change", "cut")
    if mode == "locked":
        valid_x = [t[0] for t in targets if t is not None]
        lock_cx = (float(np.median(valid_x)) if valid_x else 0.5) * src_w
        lock_cy = src_h / 2.0
        x = min(max(0.0, lock_cx - base_w / 2), src_w - base_w)
        y = min(max(0.0, lock_cy - base_h / 2), src_h - base_h)
        box = [round(x, 2), round(y, 2), round(base_w, 2), round(base_h, 2)]
        return Trajectory(
            fps=fps,
            frames=[box[:] for _ in range(n)],
            cuts=[],
            punches=[],
            meta={
                "tracks": len(analysis.tracks),
                "speakers_canonical": {str(k): [round(v[0], 3), round(v[1], 3)] for k, v in canon.items()},
                "switch_cuts": 0,
                "shot_cuts": len(shot_cuts),
            },
            union_locked=[],
        )

    cut_mode = mode == "cut"
    switch_cuts = switch_cut_frames(filled) if cut_mode else []
    if locked_scenes:
        switch_cuts = [
            f for f in switch_cuts if not any(s0 <= f <= s1 for s0, s1, _ in locked_scenes)
        ]
    all_cuts = sorted(set(switch_cuts + shot_cuts))

    # Virtual scene ids: a new id after every cut → the smoother never pans
    # across a cut (clippyme's per-scene segmentation contract).
    scene_ids = np.zeros(n, dtype=int)
    for ci, f in enumerate(all_cuts):
        scene_ids[f:] = ci + 1

    raw = [(t[0] * src_w, t[1] * src_h, 1.0) for t in filled[:n]]
    window = max(5, int(SAVGOL_WINDOW_SEC * fps)) | 1
    smoothed = build_smoothed_trajectory(
        raw, list(scene_ids), window, SAVGOL_POLY,
        float(src_w), float(src_h),
        min_zoom=1.0, max_zoom=1.6,
        method="savgol",
        stationary_threshold=0.15,   # AutoFlip tripod lock on near-static scenes
        lock_zoom=getattr(settings, "zoom_lock_per_scene", True),
    )
    for s0, s1, lock_cx in locked_scenes:
        for f in range(s0, s1):
            _, cy, zoom = smoothed[f] if smoothed[f] is not None else (src_w / 2, src_h / 2, 1.0)
            smoothed[f] = (lock_cx, cy, zoom)

    # Avoid synthetic 1.12x zoom crops on no-speech music videos so widescreen performer framing stays sharp.
    punches = (
        punch_schedule(
            timeline, energy_dynamics, dynamics_grid, clip_start, clip_end,
            sensitivity=getattr(settings, "punch_in_sensitivity", 1.0),
        )
        if (punch_in_enabled and not no_turns)
        else []
    )
    env = punch_envelope(n, fps, punches)

    frames = []
    for f in range(n):
        cx, cy, zoom = smoothed[f] if smoothed[f] is not None else (src_w / 2, src_h / 2, 1.0)
        z = zoom * env[f]
        w = base_w / z
        h = base_h / z
        x = min(max(0.0, cx - w / 2), src_w - w)
        y = min(max(0.0, cy - h / 2), src_h - h)
        frames.append([round(x, 2), round(y, 2), round(w, 2), round(h, 2)])

    return Trajectory(
        fps=fps,
        frames=frames,
        cuts=all_cuts,
        punches=[{"start": round(p.start, 3), "end": round(p.end, 3), "trigger": p.trigger} for p in punches],
        meta={
            "tracks": len(analysis.tracks),
            "followed": _followed(analysis, speaker_frames, src_w, src_h),
            "speakers_canonical": {str(k): [round(v[0], 3), round(v[1], 3)] for k, v in canon.items()},
            "switch_cuts": len(switch_cuts),
            "shot_cuts": len(shot_cuts),
        },
        union_locked=[[s0, s1] for s0, s1, _ in locked_scenes],
    )
