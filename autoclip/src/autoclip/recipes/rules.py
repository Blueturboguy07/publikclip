"""Pure rules of viral recipes (docs/INVARIANTS.md VR2 to VR12): no I/O, no clock, no model."""

from __future__ import annotations

import math
import re
import statistics
from typing import Any

MIN_BASELINE = 5
MIN_RATIO = 3.0
MIN_VIEWS = 1000
MAX_AGE_DAYS = 14.0
NGRAM = 5
NEAR_S = 3.0
FAR_S = 30.0
MIN_SHARE = 0.3
MIN_GRAMS = 3
SAME_SECONDS = 3.0
SAME_SHARE = 0.5
USE_WEIGHT = 0.75
PRIOR_N = 5
DEFAULT_MIN_LEN = 12.0
DEFAULT_MAX_LEN = 90.0
MIN_WINDOW_S = 5.0
CAPTION_PRESETS = {  # the engine's presets, best match of each measured caption style first
    "word_by_word": ["hormozi", "beast", "gaming_punch", "karaoke-pop", "viral_gold"],
    "phrase_blocks": ["viral_gold", "classic", "karaoke-pop"],
    "full_sentences": ["classic", "viral_gold"],
}
HOOK_TYPES = ("curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock")
# our own words for each kind of moment: nothing written by another account goes into the brief
KINDS = {
    "reaction": "a big spoken reaction",
    "clutch": "a tense play that comes off at the last moment",
    "fail": "something going badly wrong",
    "reveal": "a surprising reveal",
    "conflict": "an argument or a confrontation",
    "joke": "a joke that lands",
    "challenge": "a challenge with a clear goal and result",
    "story": "a short story with a turn",
    "tip": "one useful tip",
}
_WORD = re.compile(r"[^\W_]+")


def norm(text: str) -> list[str]:
    return _WORD.findall(re.sub(r"['\u2019]", "", str(text or "").lower()))


def _known(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


FORMAT_WORDS = frozenset("1v1 2v2 3v3 4v4 clip clips highlights moments funny shorts gameplay montage tournament".split())


def _names(text: str, forms: list[list[str]]) -> bool:
    words = f" {' '.join(norm(re.sub(r'#\w+|[\'\u2019]s\b', ' ', str(text or ''), flags=re.I)))} "
    return any(f" {' '.join(f)} " in words for f in forms)


def subject_forms(aliases: list[str]) -> list[str]:
    """VR18's set F: each alias, and the alias without its trailing format words (the game of a niche query)."""
    forms = []
    for alias in aliases:
        words = norm(alias)
        head = list(words)
        while head and head[-1] in FORMAT_WORDS:
            head.pop()
        forms += [" ".join(f) for f in (words, head) if f]
    return list(dict.fromkeys(forms))


def about_subject(title: str, channel: str, aliases: list[str], own: bool, recent_titles: list[str]) -> bool:
    """VR18: does something other than a hashtag say that this video is about the subject?"""
    forms = [f.split() for f in subject_forms(aliases)]
    recent = recent_titles[:20]
    return (own or _names(title, forms) or _names(channel, forms)
            or (len(recent) >= 5 and 2 * sum(_names(t, forms) for t in recent) > len(recent)))


def usual_views(others: list[int | None]) -> tuple[float | None, int]:
    known = [float(v) for v in others if _known(v) and v >= 0]
    n = len(known)
    return (float(statistics.median(known)) if n >= MIN_BASELINE else None), n


def breakout_ratio(views: Any, usual: Any) -> float | None:
    if not _known(views) or not _known(usual) or usual <= 0:
        return None
    return float(views) / float(usual)


def is_breakout(views: Any, ratio: Any, age_days: Any) -> bool:
    return (_known(views) and _known(ratio) and _known(age_days) and ratio >= MIN_RATIO and views >= MIN_VIEWS
            and 0 <= age_days <= MAX_AGE_DAYS)


def outcome_score(ratio: float) -> float:
    return math.log2(min(8.0, max(1.0 / 8.0, float(ratio)))) / 3.0


def weight(scores: list[float]) -> float:
    return 1.0 + 0.5 * sum(scores) / (len(scores) + PRIOR_N)


def rank_key(ratio: float, w: float) -> float:
    return math.log2(ratio) * w


def _grams(words: list[tuple[str, float]]) -> list[tuple[tuple[str, ...], float]]:
    flat = [(tok, float(t)) for text, t in words for tok in norm(text)]
    return [(tuple(w for w, _ in flat[i:i + NGRAM]), flat[i][1]) for i in range(len(flat) - NGRAM + 1)]


def _cluster(pairs: list[tuple[float, tuple[str, ...]]]) -> tuple[set, list[float]]:
    """The largest set of distinct grams whose offsets lie within NEAR_S of one another, and those offsets."""
    best: tuple[set, list[float]] = (set(), [])
    j = 0
    for i in range(len(pairs)):
        while pairs[i][0] - pairs[j][0] > NEAR_S:
            j += 1
        grams = {g for _, g in pairs[j:i + 1]}
        if len(grams) > len(best[0]):
            best = (grams, [d for d, _ in pairs[j:i + 1]])
    return best


def match_words(short: list[tuple[str, float]], long: list[tuple[str, float]],
                duration_s: float) -> tuple[float, float, float] | None:
    mine = _grams(short)
    if not mine or not _known(duration_s) or duration_s <= 0:
        return None
    where: dict[tuple[str, ...], list[float]] = {}
    for g, t in _grams(long):
        where.setdefault(g, []).append(t)
    pairs = sorted((tl - ts, g) for g, ts in mine for tl in where.get(g, []))
    if not pairs:
        return None
    grams, offsets = _cluster(pairs)
    total = len({g for g, _ in mine})
    share = len(grams) / total
    if len(grams) < MIN_GRAMS or share < MIN_SHARE:
        return None
    middle = statistics.median(offsets)
    rival, _ = _cluster([p for p in pairs if abs(p[0] - middle) > FAR_S])
    if len(rival) >= len(grams):
        return None
    start = max(0.0, float(middle))
    return start, start + float(duration_s), share


def same_moment(a: tuple[float, float], b: tuple[float, float]) -> bool:
    o = max(0.0, min(a[1], b[1]) - max(a[0], b[0]))
    return o > 0 and (o >= SAME_SECONDS or o >= SAME_SHARE * min(a[1] - a[0], b[1] - b[0]))


def copies_words(ours: str, theirs: list[str]) -> bool:
    mine = norm(ours)
    runs = {tuple(mine[i:i + 5]) for i in range(len(mine) - 4)}
    for text in theirs or []:
        t = norm(text)
        if any(tuple(t[i:i + 5]) in runs for i in range(len(t) - 4)):
            return True
        if 3 <= len(t) <= 4 and any(mine[i:i + len(t)] == t for i in range(len(mine) - len(t) + 1)):
            return True
    return False


def apply_recipe(options: dict, recipe: dict | None, hints: list[dict], theirs: list[str]) -> dict:
    """VR9. Only narrows lengths, reorders, switches extras off and adds preferences."""
    out = dict(options)
    if (recipe is None and not hints) or options.get("music_video") or options.get("finished_edit"):
        return out
    if hints:
        out["moment_hints"] = [*(options.get("moment_hints") or []), *hints]
    if theirs:
        kept = list(options.get("reference_hooks") or [])
        out["reference_hooks"] = kept + [t for t in dict.fromkeys(theirs) if t not in kept]
    if recipe is None:
        return out
    d = recipe.get("duration_s")
    lo, hi = options.get("min_length_s"), options.get("max_length_s")
    lo, hi = float(DEFAULT_MIN_LEN if lo is None else lo), float(DEFAULT_MAX_LEN if hi is None else hi)
    if _known(d) and d > 0:
        a, b = max(lo, 0.75 * d), min(hi, 1.25 * d)
        if b - a >= MIN_WINDOW_S:
            out["min_length_s"], out["max_length_s"] = a, b
    wanted = CAPTION_PRESETS.get(str(recipe.get("caption_style") or ""))
    presets = options.get("caption_presets")
    if wanted and presets:
        out["caption_presets"] = sorted(presets, key=lambda p: wanted.index(p) if p in wanted else len(wanted))
    if recipe.get("hook_type") in HOOK_TYPES:
        out["hook_archetypes"] = [recipe["hook_type"]]
    if recipe.get("sfx") is False and "sfx" in options:
        out["sfx"] = False
    silence = recipe.get("silence_ratio")
    if _known(silence) and silence <= 0.05:
        out["tighten"] = True  # these edits leave no pauses
    kind = KINDS.get(str(recipe.get("moment_kind") or ""))
    if kind:
        line = (f"When there is a choice between moments, prefer {kind}. This is a preference only; every rule "
                "above comes first.")
        brief = str(options.get("brief_text") or "")
        out["brief_text"] = f"{brief}\n\n{line}" if brief else line
    return out
