"""Window guards for the autoclip profile (viral round 1: R1, R2, R8).

R1  A clip must not open on more than START_MAX_S of near-black video or of silence, and must
    not hold a near-black run longer than DARK_RUN_MAX_S while no text layer is on screen. The
    start moves forward to the first point that is neither dark nor silent; a window that cannot
    be repaired is dropped.
R2  Two outputs of one job whose source windows overlap by more than half of the shorter one, or
    that share a hook text, are duplicates: the higher scoring one stays.
R8  (music) A clip must not end on a fade to near-black: the last second must keep at least half
    of the clip's median luma. The end moves back to the last audio peak that satisfies this.

Times in `guard_window` are source seconds. Without a probe (media not decodable) nothing is changed.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import probe as probe_mod

START_MAX_S = 0.3
DARK_RUN_MAX_S = 0.7
END_LOOK_S = 1.0
END_LUMA_SHARE = 0.5
END_TAIL_S = 0.4          # an end placed on a peak keeps this much of its decay
OVERLAP_MAX = 0.5


@dataclass
class GuardResult:
    ok: bool
    start: float
    end: float
    trimmed_s: float = 0.0          # how far the start moved forward
    reason: str | None = None       # why the start moved
    end_trimmed_s: float = 0.0
    end_reason: str | None = None
    reject: str = ""                # set when ok is False

    def start_guard(self) -> dict:
        return {"trimmed_s": round(self.trimmed_s, 3), "reason": self.reason}


def _run_at_start(probe: probe_mod.Probe, rel: float, test) -> float:
    """Seconds from `rel` for which `test(t)` holds without a break."""
    t = rel
    limit = max(probe.video_s, probe.audio_s)
    while t < limit and test(t):
        t += 1.0 / probe_mod.FPS
    return t - rel


def _uncovered(run: tuple[float, float], spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """The parts of `run` that no text span covers."""
    parts = [run]
    for a, b in spans:
        nxt: list[tuple[float, float]] = []
        for s, e in parts:
            if b <= s or a >= e:
                nxt.append((s, e))
                continue
            if a > s:
                nxt.append((s, a))
            if b < e:
                nxt.append((b, e))
        parts = nxt
    return [(s, e) for s, e in parts if e - s > 1e-6]


def guard_window(
    probe: probe_mod.Probe | None,
    start: float,
    end: float,
    *,
    min_len: float,
    max_len: float,
    media_end: float | None = None,
    text_spans: list[tuple[float, float]] | None = None,
    check_end: bool = False,
    end_cap: float | None = None,
    end_floor: float | None = None,
) -> GuardResult:
    """Apply R1 (and R8 when `check_end`) to the window [start, end]. `text_spans` are source-time
    spans where a text layer is on screen. `end_cap` is a preferred maximum length (the 15 to 25 s
    bucket): a longer window ends on its last peak inside the cap, not before `end_floor` seconds."""
    res = GuardResult(True, start, end)
    if probe is None or (probe.frames is None and probe.samples is None):
        return res
    base = probe.start
    covered_to = base + max(probe.video_s, probe.audio_s)
    limit_end = min(covered_to, media_end if media_end is not None else covered_to)
    spans = [(a - base, b - base) for a, b in (text_spans or [])]

    s, e = start - base, end - base
    for _ in range(5):
        before = (s, e)

        # R1 start: dark or silent opening.
        dark_run = _run_at_start(probe, s, probe.dark_at) if probe.frames is not None else 0.0
        quiet_run = _run_at_start(probe, s, probe.silent_at) if probe.samples is not None else 0.0
        if max(dark_run, quiet_run) > START_MAX_S + 1e-9:
            good = probe.first_good(s, e)
            if good is None:
                return GuardResult(False, start, end, reject="dark_or_silent_window")
            if res.reason is None:
                res.reason = (
                    "dark_and_silent_start" if dark_run > START_MAX_S and quiet_run > START_MAX_S
                    else "dark_start" if dark_run > START_MAX_S else "silent_start"
                )
            s = good
            # keep the length: the trimmed seconds come back at the end when the source has them
            if e - s < min_len:
                e = min(s + min_len, s + max_len, limit_end)
            if e - s < min_len - 1e-9:
                return GuardResult(False, start, end, reject="start_guard_too_short")

        # preferred maximum length: end on the last peak inside the cap
        if end_cap is not None and e - s > end_cap + 1e-9:
            lo = s + (end_floor if end_floor is not None else min_len)
            cands = [p + END_TAIL_S for p in probe.peaks(lo, s + end_cap - END_TAIL_S)]
            e = max(cands) if cands else s + end_cap
            e = min(e, s + end_cap)

        # R8 end: no fade to near-black
        if check_end and probe.frames is not None and e - s > END_LOOK_S:
            med = probe.median_luma(s, e)

            def end_ok(t: float, _s: float = s) -> bool:
                return probe.mean_luma(t - END_LOOK_S, t) >= END_LUMA_SHARE * probe.median_luma(_s, t)

            if probe.mean_luma(e - END_LOOK_S, e) < END_LUMA_SHARE * med:
                cands = sorted((p + END_TAIL_S for p in probe.peaks(s + min_len - END_TAIL_S, e - END_TAIL_S)), reverse=True)
                cands += [e - 0.2 * k for k in range(1, int((e - s - min_len) / 0.2) + 1)]
                found = next((c for c in cands if c - s >= min_len - 1e-9 and c < e and end_ok(c)), None)
                if found is None:
                    return GuardResult(False, start, end, reject="dark_end")
                res.end_reason = "fade_to_black_end"
                e = found

        # R1 dark run: more than DARK_RUN_MAX_S of near-black with no text on screen
        if probe.frames is not None:
            for run in probe.dark_runs(s, e):
                for a, b in _uncovered(run, spans):
                    if b - a > DARK_RUN_MAX_S + 1e-9:
                        before_len, after_len = a - s, e - b
                        if before_len >= after_len and before_len >= min_len:
                            e = a
                        elif after_len >= min_len:
                            s = b
                            res.reason = res.reason or "dark_run"
                        elif before_len >= min_len:
                            e = a
                        else:
                            return GuardResult(False, start, end, reject="dark_run")
                        break
                else:
                    continue
                break

        if (s, e) == before:
            break
    if e - s < min_len - 1e-9 or e - s > max_len + 1e-9:
        return GuardResult(False, start, end, reject="start_guard_too_short" if e - s < min_len else "too_long")
    res.start, res.end = round(base + s, 3), round(base + e, 3)
    res.trimmed_s = max(0.0, res.start - start)
    res.end_trimmed_s = max(0.0, end - res.end)
    return res


# ---------------------------------------------------------------------------
# R2


def _spans(unit: dict) -> list[tuple[float, float]]:
    return [(float(s["start"]), float(s["end"])) for s in unit.get("segments") or []]


def overlap_share(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> float:
    """Overlapping seconds of two span lists as a share of the shorter list's total length."""
    inter = 0.0
    for s1, e1 in a:
        for s2, e2 in b:
            inter += max(0.0, min(e1, e2) - max(s1, s2))
    shorter = min(sum(e - s for s, e in a), sum(e - s for s, e in b))
    return inter / shorter if shorter > 0 else 0.0


def norm_text(text: str | None) -> str:
    import re

    return re.sub(r"[^a-z0-9 ]", "", (text or "").lower()).strip()


def duplicate_of(unit: dict, kept: list[dict]) -> tuple[int, str] | None:
    """(index of the kept unit it duplicates, reason) or None. `kept` holds higher scoring units."""
    spans = _spans(unit)
    text = norm_text((unit.get("hook_overlay") or {}).get("text"))
    for other in kept:
        if overlap_share(spans, _spans(other)) > OVERLAP_MAX:
            return int(other["index"]), "duplicate_moment"
        other_text = norm_text((other.get("hook_overlay") or {}).get("text"))
        if text and text == other_text:
            return int(other["index"]), "duplicate_hook"
    return None
