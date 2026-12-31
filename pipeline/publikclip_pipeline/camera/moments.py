"""Which spoken moments may move the still camera: the stressed words and the start of the punch line (HS5)."""

from __future__ import annotations

PUNCH_LINE_MAX_S = 4.0    # of a longer last sentence only the last stressed word is the punch


def spoken_words(segments: list[dict], curves: dict, *, tighten: bool) -> list[dict]:
    """The words as the captions show them: with tightening on, drawn-out words are shortened the same way."""
    from ..autoclip_profile import tighten as tighten_mod
    from ..autoclip_profile.text import flatten_words
    from ..captions import ass as ass_mod

    words = ass_mod.clean_word_dicts(flatten_words(segments))
    if tighten:
        words = tighten_mod.clamp_long_words(words, {"grid_sec": float(curves["grid_sec"]), "rms": curves["rms"]})
    return words


def stressed(words: list[dict], start: float, end: float, curves: dict) -> list[tuple[float, float]]:
    """(start in the source, loudness) of the words the captions mark as stressed."""
    from ..captions import ass as ass_mod

    grid, rms = float(curves["grid_sec"]), curves["rms"]
    inside = [w for w in words if start <= float(w["start"]) < end]
    marked = [
        ass_mod.Word(text=w["word"], start=float(w["start"]) - start, end=min(float(w["end"]), end) - start) for w in inside
    ]
    ass_mod.mark_emphasis(marked, rms, grid, clip_start=start)
    out = []
    for w, m in zip(inside, marked):
        if m.emphasized:
            a = int(float(w["start"]) / grid)
            part = rms[a : max(a + 1, int(float(w["end"]) / grid))]
            out.append((float(w["start"]), sum(map(float, part)) / len(part) if len(part) else 0.0))
    return out


def punch_line(words: list[dict], start: float, end: float, payoff_end: float | None, curves: dict) -> float | None:
    """Where the punch line starts in the source: the sentence that ends at the payoff. None when it is not known or
    not in this part of the clip."""
    from ..autoclip_profile.text import sentences_of

    if payoff_end is None or not start < payoff_end <= end + 0.05:
        return None
    said = [s for s in sentences_of([w for w in words if start <= float(w["start"]) < end]) if s.start < payoff_end]
    if not said:
        return None
    last = said[-1]
    if last.end - last.start <= PUNCH_LINE_MAX_S:
        return last.start
    loud = [t for t, _ in stressed(words, start, end, curves) if last.start <= t < last.end]
    return loud[-1] if loud else None
