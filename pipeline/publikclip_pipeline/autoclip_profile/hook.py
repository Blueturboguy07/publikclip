"""Hook trim and hook rejection (SPEC 3a, research R10 to R15).

`evaluate_hook` takes the words of one candidate window and returns the
trimmed start together with every rule that fired. Rules, in order:

  1. Trim leading greetings and filler so the first word starts within
     LEAD_PAD_S of the clip start (limit: FIRST_WORD_MAX_S, 0.7 s).
  2. Reject a clip whose first word does not open a sentence (mid-sentence).
  3. Reject more than DEAD_AIR_MAX_S (0.4 s) of silence in the first 2 s,
     unless a non-speech event (laugh, applause, ...) fills the gap.
  3b. With tightening on, reject a start whose tightened clip has more than WORDLESS_MAX_S of
      output time without a word in its opening (`wordless_opening`), unless an event fills it.
  4. Reject sponsor reads (unless the campaign is the sponsor).
  5. frame1.py adds the last rule: no face and no motion in frame 1.

The first sentence is also scored for hook features (R12), 0 to 1 each,
and flagged `needs_context` when it leans on an unseen referent (R11), which
forces a context card instead of a rejection.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from . import tighten as tighten_mod
from .text import is_sentence_start, norm_token, plain_text, sentences_of

FIRST_WORD_MAX_S = 0.7
LEAD_PAD_S = 0.12
DEAD_AIR_MAX_S = 0.4
IN_SENTENCE_PAUSE_MAX_S = 0.7
HOOK_WINDOW_S = 2.0
MIN_WORDS_AFTER_TRIM = 8
MIN_LEN_AFTER_TRIM_S = 4.0
REANCHOR_MAX_SHIFT_S = 5.0
REANCHOR_CHECK_WINDOW_S = 5.0
REANCHOR_MAX_GAP_S = 0.8
REANCHOR_MAX_SKIPS = 12
REANCHOR_REASONS = frozenset({"dead_air_first_2s", "wordless_opening", "choppy_opening"})
_EPS = 1e-9

CONNECTIVE_OPENERS = frozenset({"and", "but", "so", "or", "because", "which", "also", "then", "yet", "plus"})
BACKREF_PHRASES = frozenset({
    ("as", "you", "said"),
    ("like", "i", "said"),
    ("as", "i", "said"),
    ("like", "you", "said"),
    ("as", "we", "said"),
})

FILLER_UNIGRAMS = {"um", "umm", "uh", "uhh", "er", "erm", "ah", "hmm", "mm", "so", "like", "and", "well", "okay", "ok"}
FILLER_BIGRAMS = {("you", "know"), ("i", "mean"), ("you", "see"), ("kind", "of")}
GREETING_PHRASES = [
    "hey guys", "hey everyone", "hey everybody", "hey folks", "hey y'all", "hi guys", "hi everyone",
    "hi everybody", "hello everyone", "hello guys", "hello everybody", "welcome back",
    "welcome back to the show", "welcome back to the channel", "welcome back to the podcast",
    "welcome to the show", "welcome to the channel", "welcome to the podcast", "welcome to",
    "what's up guys", "what's up everyone", "what's up", "whats up", "what is up guys",
    "good morning", "good afternoon", "good evening", "how's it going", "how are you guys",
    "hey", "hi", "hello", "yo",
]
# Trailing address words that belong to a greeting ("hey ... guys").
_ADDRESS = {"guys", "everyone", "everybody", "folks", "y'all", "team", "friends", "gang", "chat"}

STRONG_CLAIM = {
    "nobody", "never", "everyone", "everybody", "wrong", "truth", "always", "impossible", "secret",
    "lie", "lied", "worst", "best", "stop", "mistake", "biggest", "only", "myth", "scam", "fake",
}
QUESTION_STARTERS = {"who", "what", "why", "how", "when", "where", "did", "do", "does", "is", "are", "can", "would", "should", "have", "has"}
NUMBER_WORDS = {"million", "billion", "thousand", "hundred", "percent", "trillion", "dollars", "bucks"}
CONFLICT_WORDS = {
    "vs", "versus", "fight", "fired", "sued", "lawsuit", "lost", "lose", "risk", "bankrupt", "divorce", "arrested",
    "banned", "attack", "war", "against", "failed", "dead", "died", "kill", "killed", "cheated", "betrayed",
}
REVEAL_PHRASES = ["turns out", "the truth is", "here's the thing", "guess what", "you won't believe", "revealed", "admitted", "confessed", "breaking"]
OUTBURST_EVENTS = {"laugh", "gasp", "scream", "shout", "applause", "cheer"}
ANAPHORA_STARTERS = {"that", "this", "he", "she", "they", "it", "those", "these", "him", "her", "them", "his", "their", "its"}
INTRO_PHRASES = [
    "welcome to", "welcome back", "my name is", "i'm your host", "i am your host", "subscribe", "before we start",
    "before we begin", "today we're going to", "today we are going to", "in this video", "in this episode", "brought to you",
]
SPONSOR_PHRASES = [
    "sponsored by", "brought to you by", "this video is sponsored", "this episode is sponsored", "use code",
    "promo code", "discount code", "link in the description", "link in the bio", "thanks to our sponsor",
]


@dataclass
class HookResult:
    start: float
    end: float
    first_word_offset: float = 0.0
    trimmed: list[str] = field(default_factory=list)
    rejected: bool = False
    reasons: list[str] = field(default_factory=list)
    features: dict[str, float] = field(default_factory=dict)
    feature_score: float = 0.0
    needs_context: bool = False
    dead_air_s: float = 0.0
    reanchored: bool = False
    original_start: float | None = None
    reanchored_s: float = 0.0
    reanchor_reason: str = ""
    reanchor_skips: list[dict] = field(default_factory=list)
    opening_tightened: bool | None = None
    wordless_opening_s: float | None = None
    opening_cuts: int | None = None

    def to_json(self) -> dict:
        out = {
            "start": round(self.start, 3),
            "end": round(self.end, 3),
            "first_word_offset": round(self.first_word_offset, 3),
            "trimmed": self.trimmed,
            "rejected": self.rejected,
            "reasons": self.reasons,
            "features": {k: round(v, 2) for k, v in self.features.items()},
            "feature_score": round(self.feature_score, 3),
            "needs_context": self.needs_context,
            "dead_air_s": round(self.dead_air_s, 3),
            "reanchored": bool(self.reanchored),
            "reanchor_skips": (
                []
                if self.reanchored or not (set(self.reasons) & REANCHOR_REASONS)
                else [
                    (
                        {
                            "start": round(float(s["start"]), 3),
                            "why": "rejected",
                            "reasons": [str(r) for r in s.get("reasons", [])],
                        }
                        if str(s["why"]) == "rejected"
                        else {"start": round(float(s["start"]), 3), "why": str(s["why"])}
                    )
                    for s in self.reanchor_skips[:REANCHOR_MAX_SKIPS]
                ]
            ),
        }
        if self.opening_tightened is not None:
            out["opening_tightened"] = bool(self.opening_tightened)
        if self.wordless_opening_s is not None:
            out["wordless_opening_s"] = round(float(self.wordless_opening_s), 3)
        if self.opening_cuts is not None:
            out["opening_cuts"] = int(self.opening_cuts)
        if self.reanchored:
            out["original_start"] = round(float(self.original_start), 3) if self.original_start is not None else None
            out["reanchored_s"] = round(float(self.reanchored_s), 3)
            out["reanchor_reason"] = self.reanchor_reason
        return out


def _tokens(words: list[dict]) -> list[str]:
    return [norm_token(w["word"]) for w in words]


def count_leading_junk(words: list[dict]) -> int:
    """How many leading words are greeting or filler (to be cut)."""
    toks = _tokens(words)
    n = 0
    while n < len(toks):
        advanced = False
        # greeting phrases, longest first
        for phrase in sorted(GREETING_PHRASES, key=lambda p: -len(p.split())):
            parts = [norm_token(p) for p in phrase.split()]
            if toks[n : n + len(parts)] == parts:
                n += len(parts)
                while n < len(toks) and toks[n] in _ADDRESS:
                    n += 1
                advanced = True
                break
        if advanced:
            continue
        if tuple(toks[n : n + 2]) in FILLER_BIGRAMS:
            n += 2
            continue
        if toks[n] in FILLER_UNIGRAMS:
            n += 1
            continue
        break
    return n


def hook_features(words: list[dict], events: list[dict], start: float) -> tuple[dict[str, float], float]:
    """R12: 0 to 1 per feature on the first sentence (and events in the first 2 s)."""
    first: list[dict] = []
    for w in words:
        first.append(w)
        if re.search(r"[.!?]$", str(w["word"]).strip()) or len(first) >= 16 or float(w["start"]) - start > 4.0:
            break
    text = plain_text(first)
    low = text.lower()
    toks = [norm_token(w["word"]) for w in first]
    feats: dict[str, float] = {}
    feats["claim"] = 1.0 if any(t in STRONG_CLAIM for t in toks) else 0.0
    if "?" in text:
        feats["question"] = 1.0
    elif toks and toks[0] in QUESTION_STARTERS and len(toks) <= 14:
        feats["question"] = 0.6
    else:
        feats["question"] = 0.0
    feats["number_or_money"] = 1.0 if (re.search(r"\d|\$|%", text) or any(t in NUMBER_WORDS for t in toks)) else 0.0
    feats["conflict_or_stakes"] = 0.8 if any(t in CONFLICT_WORDS for t in toks) else 0.0
    feats["reveal"] = 0.8 if any(p in low for p in REVEAL_PHRASES) else 0.0
    out = 0.0
    for e in events:
        if e.get("type") in OUTBURST_EVENTS and float(e["start"]) < start + HOOK_WINDOW_S and float(e["end"]) > start:
            out = 1.0
            break
    feats["outburst"] = out
    vals = sorted(feats.values(), reverse=True)
    score = min(1.0, vals[0] + 0.2 * sum(1 for v in vals[1:] if v > 0)) if vals else 0.0
    return feats, score


def needs_context(words: list[dict]) -> bool:
    """R11: the opening leans on a referent the viewer has not seen."""
    toks = _tokens(words[:8])
    if not toks:
        return False
    if toks[0] in ANAPHORA_STARTERS:
        return True
    return any(toks[i] in {"he", "she", "they"} and toks[i + 1 : i + 2] == ["said"] for i in range(min(len(toks), 4)))


def _ends_sentence(words: list[dict], i: int) -> bool:
    if i + 1 < len(words):
        return is_sentence_start(words, i + 1)
    w = words[i]
    probe = {"word": "x", "start": w["end"], "end": w["end"], "_seg": w.get("_seg")}
    return is_sentence_start([w, probe], 1)


def _silent_gap(a: float, b: float, events: list[dict]) -> float:
    if b - a <= 0:
        return 0.0
    covered = 0.0
    for e in events:
        if e.get("type") == "pause":
            continue
        lo, hi = max(a, float(e["start"])), min(b, float(e["end"]))
        if hi > lo:
            covered += hi - lo
    return 0.0 if covered > 0.5 * (b - a) else (b - a)


def _opening_dead_air(
    words: list[dict], events: list[dict], start: float, window: float = HOOK_WINDOW_S
) -> tuple[float, bool]:
    stop = start + window
    cursor = start
    longest = 0.0
    exceeded = False
    prev_i: int | None = None
    for i, w in enumerate(words):
        ws, we = float(w["start"]), float(w["end"])
        if we <= start:
            continue
        if ws >= stop:
            break
        g = _silent_gap(cursor, min(ws, stop), events)
        in_sentence = (
            prev_i is not None
            and prev_i == i - 1
            and not _ends_sentence(words, prev_i)
            and not _ends_sentence(words, i)
        )
        limit = IN_SENTENCE_PAUSE_MAX_S if in_sentence else DEAD_AIR_MAX_S
        if g > limit + _EPS:
            exceeded = True
        longest = max(longest, g)
        cursor = max(cursor, we)
        prev_i = i
    tail = _silent_gap(cursor, stop, events)
    if tail > DEAD_AIR_MAX_S + _EPS:
        exceeded = True
    longest = max(longest, tail)
    return longest, exceeded


def dead_air_in_window(words: list[dict], events: list[dict], start: float, window: float = HOOK_WINDOW_S) -> float:
    """Longest silent gap inside [start, start + window]; gaps mostly covered by a
    non-speech event do not count (a laugh is not dead air)."""
    longest, _ = _opening_dead_air(words, events, start, window)
    return longest


def has_connective_opener(words: list[dict]) -> bool:
    toks: list[str] = []
    for w in words:
        for part in str(w["word"]).split():
            t = re.sub(r"^[^a-z0-9]+|[^a-z0-9]+$", "", part.lower())
            if t:
                toks.append(t)
        if len(toks) >= 3:
            break
    if not toks:
        return False
    return toks[0] in CONNECTIVE_OPENERS or tuple(toks[:3]) in BACKREF_PHRASES


_has_connective_opener = has_connective_opener


def later_start_veto(sent_words: list[dict], cand: HookResult, baseline_score: float) -> str | None:
    """Why a later sentence may not replace an opening (None when allowed)."""
    if cand.rejected:
        return "hook_rejected"
    if has_connective_opener(sent_words):
        return "connective_opener"
    if cand.needs_context:
        return "needs_context"
    if cand.feature_score + _EPS < baseline_score:
        return "weaker_hook"
    return None


def has_intro(words: list[dict], start: float, window: float = HOOK_WINDOW_S) -> bool:
    """Intro, greeting or channel plug inside the first 2 s (faceless.md R4)."""
    low = plain_text([w for w in words if start <= float(w["start"]) < start + window]).lower()
    return any(p in low for p in INTRO_PHRASES)


def has_sponsor_read(words: list[dict]) -> bool:
    low = plain_text(words).lower()
    return any(p in low for p in SPONSOR_PHRASES)


def _tighten_window(
    words: list[dict],
    events: list[dict],
    start: float,
    end: float,
    loudness=None,
    keep_ids: Iterable[str] = (),
    curve: dict | None = None,
) -> tuple[tighten_mod.TightenPlan, list[dict], list[dict]]:
    pauses = tighten_mod.find_pauses(words, start, end)
    tplan = tighten_mod.plan_cuts(
        pauses, start, end, events=events, loudness=loudness, keep_ids=keep_ids, curve=curve
    )
    words_out = [
        {
            **w,
            "start": tighten_mod.to_output_time(float(w["start"]), tplan),
            "end": tighten_mod.to_output_time(min(float(w["end"]), float(end)), tplan),
        }
        for w in words
    ]
    events_out: list[dict] = []
    for ev in events:
        ea = tighten_mod.to_output_time(max(float(start), float(ev["start"])), tplan)
        eb = tighten_mod.to_output_time(min(float(end), float(ev["end"])), tplan)
        if eb > ea:
            events_out.append({**ev, "start": ea, "end": eb})
    return tplan, words_out, events_out


def evaluate_hook(
    all_words: list[dict],
    start: float,
    end: float,
    events: list[dict] | None = None,
    *,
    allow_sponsor_read: bool = False,
    already_trimmed: bool = False,
    min_length_s: float | None = None,
    tighten: bool = False,
    loudness=None,
    keep_ids: Iterable[str] = (),
    curve: dict | None = None,
) -> HookResult:
    """Apply SPEC 3a to the window [start, end).

    `all_words` is the full time-ordered transcript (text.flatten_words), so the
    word before the window is known. `already_trimmed` skips step 1 (used when a
    caller moved the start to a sentence it already knows is clean). When
    `min_length_s` is given and `dead_air_first_2s` fires, re-anchors to the
    earliest later sentence in the window that passes cleanly and stays at least
    `min_length_s` long. When `tighten` is True, opening rules are judged on the
    tightened timeline.
    """
    events = events or []
    idx = [i for i, w in enumerate(all_words) if start <= float(w["start"]) < end]
    res = HookResult(
        start=start,
        end=end,
        opening_tightened=False if tighten else None,
        opening_cuts=0 if tighten else None,
    )
    if len(idx) < 3:
        res.rejected = True
        res.reasons.append("no_speech")
        return res
    window = [all_words[i] for i in idx]
    first_i = idx[0]

    # Rule 2 is judged on the word the window opens with, before any trimming:
    # a window that opens in the middle of a sentence stays rejected.
    if not is_sentence_start(all_words, first_i):
        res.rejected = True
        res.reasons.append("starts_mid_sentence")

    cut = 0 if already_trimmed else count_leading_junk(window)
    if cut and (len(window) - cut < MIN_WORDS_AFTER_TRIM or float(window[-1]["end"]) - float(window[cut]["start"]) < MIN_LEN_AFTER_TRIM_S):
        cut = 0
    res.trimmed = [str(w["word"]).strip() for w in window[:cut]]
    kept = window[cut:]
    first = kept[0]
    prev_end = float(all_words[idx[cut] - 1]["end"]) if idx[cut] > 0 else 0.0
    new_start = max(start, float(first["start"]) - LEAD_PAD_S, prev_end + 0.02)
    new_start = min(new_start, float(first["start"]))
    res.start = new_start
    res.first_word_offset = float(first["start"]) - new_start

    if tighten:
        tplan, eval_words, eval_events = _tighten_window(
            kept, events, new_start, end, loudness=loudness, keep_ids=keep_ids, curve=curve
        )
        eval_start = 0.0
        res.opening_tightened = any(
            (c[0] - new_start) < tighten_mod.OPENING_S - _EPS for c in tplan.cuts
        )
        res.wordless_opening_s = tighten_mod.wordless_opening(kept, tplan, events)
        res.opening_cuts = tighten_mod.opening_cut_count(tplan)
    else:
        eval_words, eval_events, eval_start = kept, events, new_start

    feats, score = hook_features(eval_words, eval_events, eval_start)
    res.features, res.feature_score = feats, score
    res.needs_context = needs_context(eval_words)

    res.dead_air_s, dead_air_exceeded = _opening_dead_air(eval_words, eval_events, eval_start)
    if dead_air_exceeded:
        res.rejected = True
        res.reasons.append("dead_air_first_2s")
    if res.wordless_opening_s is not None and res.wordless_opening_s > tighten_mod.WORDLESS_MAX_S + _EPS:
        res.rejected = True
        res.reasons.append("wordless_opening")
    if res.opening_cuts is not None and res.opening_cuts > tighten_mod.OPENING_MAX_CUTS:
        res.rejected = True
        res.reasons.append("choppy_opening")
    if res.first_word_offset > FIRST_WORD_MAX_S:  # cannot happen after the trim; kept as a guard
        res.rejected = True
        res.reasons.append("first_word_late")
    if has_intro(eval_words, eval_start):
        res.rejected = True
        res.reasons.append("intro_in_first_2s")
    if not allow_sponsor_read and has_sponsor_read(eval_words):
        res.rejected = True
        res.reasons.append("sponsor_read")
    if min_length_s is not None and set(res.reasons) & REANCHOR_REASONS:
        skips: list[dict] = []
        for sent in sentences_of(window)[1:]:
            s = sent.start
            if end - s < min_length_s - _EPS:
                skips.append({"start": round(float(s), 3), "why": "too_short"})
                continue
            cand = evaluate_hook(
                all_words,
                s,
                end,
                events,
                allow_sponsor_read=allow_sponsor_read,
                tighten=tighten,
                loudness=loudness,
                curve=curve,
            )
            cand_kept = [w for w in window if float(w["start"]) >= s][len(cand.trimmed) :]
            if tighten:
                cand_tplan, cand_eval_words, cand_eval_events = _tighten_window(
                    cand_kept, events, cand.start, end, loudness=loudness, curve=curve
                )
                cand_len = cand_tplan.duration
                cand_eval_start = 0.0
            else:
                cand_len = end - cand.start
                cand_eval_words, cand_eval_events, cand_eval_start = cand_kept, events, cand.start
            check_window = min(REANCHOR_CHECK_WINDOW_S, cand_len)
            if cand_len < min_length_s - _EPS:
                why = "too_short"
            elif cand.rejected:
                why = "rejected"
            elif has_connective_opener(sent.words):
                why = "connective_opener"
            elif cand.needs_context:
                why = "needs_context"
            elif cand.feature_score + _EPS < res.feature_score:
                why = "weaker_hook"
            elif cand.start - float(start) > REANCHOR_MAX_SHIFT_S + _EPS:
                why = "shift_too_long"
            elif dead_air_in_window(cand_eval_words, cand_eval_events, cand_eval_start, check_window) > REANCHOR_MAX_GAP_S + _EPS:
                why = "later_dead_air"
            else:
                cand.reanchored = True
                cand.original_start = float(start)
                cand.reanchored_s = cand.start - float(start)
                cand.reanchor_reason = next(r for r in res.reasons if r in REANCHOR_REASONS)
                cand.reanchor_skips = []
                return cand
            entry: dict = {"start": round(float(s), 3), "why": why}
            if why == "rejected":
                entry["reasons"] = list(cand.reasons)
            skips.append(entry)
        res.reanchor_skips = skips[:REANCHOR_MAX_SKIPS]
    return res


# Reference hooks (RESEARCH.md 7.3, phase 3): titles of clips that worked. A final overlay may
# not repeat one of them.
REFERENCE_HOOK_MAX_SHARE = 0.60


def _hook_words(text: str) -> list[str]:
    return [t for t in (norm_token(w) for w in str(text).split()) if t]


def reference_hook_conflict(text: str, hooks: list[str] | None) -> bool:
    """True when `text` equals a reference hook after normalisation, or more than 60 percent
    of the text's distinct words also occur in one reference hook."""
    words = _hook_words(text)
    if not words or not hooks:
        return False
    mine = set(words)
    for hook in hooks:
        theirs = _hook_words(hook)
        if not theirs:
            continue
        if words == theirs:
            return True
        if len(mine & set(theirs)) / len(mine) > REFERENCE_HOOK_MAX_SHARE:
            return True
    return False
