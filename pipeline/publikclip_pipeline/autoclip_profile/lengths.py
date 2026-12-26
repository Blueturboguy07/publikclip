"""Length targets and experiment bucket selection (SPEC 3b, research R7 to R9).

Target 20 to 45 s, hard cap 90 s unless the brief says otherwise. Three
experiment buckets (15-25, 25-45, 45-75 s) are handed out by a deterministic
smooth weighted round robin, so the track stage can compare them and re-fit the
weights. The bucket is a preference, never a reason to cut a payoff: a clip
that cannot reach its assigned bucket ships in the bucket it does fit, and
`requested_bucket` / `bucket_met` record the difference.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .options import DEFAULT_BUCKETS
from .text import Sentence

TAIL_PAD_S = 0.35
SHORT_TAIL_PAD_S = 0.25
START_VETOES_MAX = 12


def bucket_of(duration: float) -> str:
    """Name of the experiment bucket a length falls into ('<15' below the first)."""
    for name, (lo, hi) in DEFAULT_BUCKETS.items():
        if lo <= duration < hi:
            return name
    last_name, (_, last_hi) = list(DEFAULT_BUCKETS.items())[-1]
    if duration >= last_hi:
        return last_name
    return "<15"


def assign_buckets(
    n: int,
    offset: int,
    weights: dict[str, float],
    forced: str = "auto",
    max_length_s: float = 90.0,
) -> list[str]:
    """`n` bucket names, continuing the weighted rotation after `offset` earlier clips.

    Smooth weighted round robin (the nginx scheme): every step each bucket gains
    its weight, the leader is picked and pays back the total. Deterministic, and
    the picks are spread evenly instead of clumped. Buckets entirely above the
    hard cap are dropped. `forced` pins one bucket name.
    """
    if forced and forced != "auto" and forced in DEFAULT_BUCKETS:
        return [forced] * n
    usable = {
        name: float(weights.get(name, 0.0))
        for name, (lo, _) in DEFAULT_BUCKETS.items()
        if lo < max_length_s and float(weights.get(name, 0.0)) > 0
    }
    if not usable:
        usable = {"25-45": 1.0}
    total = sum(usable.values())
    current = {k: 0.0 for k in usable}
    picks: list[str] = []
    for step in range(offset + n):
        for k, w in usable.items():
            current[k] += w
        leader = max(usable, key=lambda k: (current[k], -list(DEFAULT_BUCKETS).index(k)))
        current[leader] -= total
        if step >= offset:
            picks.append(leader)
    return picks


@dataclass
class Fit:
    ok: bool
    start: float = 0.0
    end: float = 0.0
    bucket: str = ""
    requested_bucket: str = ""
    bucket_met: bool = False
    first_sentence: int = 0
    last_sentence: int = 0
    reason: str = ""
    start_vetoes: list[dict] = field(default_factory=list)
    _duration: float | None = field(default=None, repr=False, compare=False)

    @property
    def duration(self) -> float:
        return self._duration if self._duration is not None else (self.end - self.start)

    def to_json(self) -> dict:
        return {
            "start": round(self.start, 3),
            "end": round(self.end, 3),
            "duration": round(self.duration, 2),
            "bucket": self.bucket,
            "requested_bucket": self.requested_bucket,
            "bucket_met": self.bucket_met,
            "first_sentence": self.first_sentence,
            "last_sentence": self.last_sentence,
            "start_vetoes": [
                {"sentence": int(v["sentence"]), "why": str(v["why"])}
                for v in self.start_vetoes[:START_VETOES_MAX]
            ],
        }


def end_time_for(sents: list[Sentence], idx: int, short: bool = False) -> float:
    """End of sentence `idx` plus a small tail pad that never runs into the next sentence."""
    pad = SHORT_TAIL_PAD_S if short else TAIL_PAD_S
    end = sents[idx].end + pad
    if idx + 1 < len(sents):
        end = min(end, sents[idx + 1].start - 0.05)
    return max(end, sents[idx].end)


def fit_window(
    sents: list[Sentence],
    *,
    hook_start: float,
    end_idx: int,
    bucket: str,
    min_s: float,
    max_s: float,
    start_ok=None,
    duration_of=None,
) -> Fit:
    """Pick the final [start, end] inside `sents` (time ordered, sentence 0 opens at
    `hook_start` after the hook trim). The end is fixed at sentence `end_idx` (the
    payoff, so the clip ends within 2 s of it); only the start can move later, to
    drop setup when the clip is longer than its bucket allows.

    `start_ok(k) -> bool` lets the caller veto a start sentence (for example one
    that fails the hook rules). `duration_of(start, end)` overrides raw `end - start`
    when gap tightening is active."""
    if not sents:
        return Fit(False, reason="no_sentences")
    end_idx = max(0, min(end_idx, len(sents) - 1))
    lo, hi = DEFAULT_BUCKETS.get(bucket, (min_s, max_s))
    lo, hi = max(lo, min_s), min(hi, max_s)
    dur_fn = duration_of or (lambda a, b: b - a)

    def span(k: int) -> tuple[float, float]:
        s = hook_start if k == 0 else sents[k].start
        short = dur_fn(s, end_time_for(sents, end_idx)) < 20.0
        return s, end_time_for(sents, end_idx, short=short)

    s0, e0 = span(0)
    chosen = 0
    vetoes: list[dict] = []
    if dur_fn(s0, e0) > hi:
        for k in range(1, end_idx + 1):
            sk, ek = span(k)
            dk = dur_fn(sk, ek)
            if not (max(min_s, 3.0) <= dk <= hi):
                continue
            if start_ok is not None:
                verdict = start_ok(k)
                if not verdict or isinstance(verdict, str):
                    why = verdict if isinstance(verdict, str) and verdict else "hook_rejected"
                    if len(vetoes) < START_VETOES_MAX:
                        vetoes.append({"sentence": k, "why": why})
                    continue
            chosen = k
            break
    s, e = span(chosen)
    dur = dur_fn(s, e)
    opt_dur = dur if duration_of is not None else None
    if dur > max_s:
        return Fit(False, s, e, bucket_of(dur), bucket, False, chosen, end_idx, "over_hard_cap", vetoes, _duration=opt_dur)
    if dur < min_s:
        return Fit(False, s, e, bucket_of(dur), bucket, False, chosen, end_idx, "under_min_length", vetoes, _duration=opt_dur)
    met = lo <= dur <= hi
    return Fit(True, s, e, bucket if met else bucket_of(dur), bucket, met, chosen, end_idx, start_vetoes=vetoes, _duration=opt_dur)
