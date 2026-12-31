"""Mask slurs and strong swear words in generated text before drawing or posting.

Slurs are always masked. Strong swear words are masked by default and can be turned off
through the engine option `mask_swears=False`. Mild words (damn, hell, crap) stay as is.
Ordinary words, proper names such as Dick, @handles, URLs, ASS tags, and required exact
campaign lines or tags are never touched.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import is_dataclass, replace
import re
from functools import lru_cache
from typing import Any

# Canonical slur stems (always masked; cannot be turned off).
SLURS: frozenset[str] = frozenset({
    "beaner",
    "cameljockey",
    "chink",
    "coon",
    "dago",
    "darkie",
    "darky",
    "dyke",
    "fag",
    "faggot",
    "gook",
    "heeb",
    "injun",
    "jigaboo",
    "kike",
    "kraut",
    "kyke",
    "mongoloid",
    "nigga",
    "nigger",
    "nigguh",
    "niglet",
    "nigs",
    "paki",
    "polack",
    "porchmonkey",
    "raghead",
    "redskin",
    "retard",
    "sandnigger",
    "shemale",
    "spic",
    "towelhead",
    "tranny",
    "wetback",
    "wop",
    "zipperhead",
})

# Canonical strong swear stems (masked by default; toggleable via mask_swears=False).
STRONG_SWEARS: frozenset[str] = frozenset({
    "arse",
    "ass",
    "bastard",
    "bitch",
    "blowjob",
    "bollocks",
    "cock",
    "cum",
    "cunt",
    "dick",
    "douche",
    "fuck",
    "handjob",
    "jizz",
    "pussy",
    "rimjob",
    "shit",
    "slut",
    "tits",
    "titty",
    "twat",
    "wank",
    "whore",
})

# Exported canonical word lists for cross-repo equality checks (engine vs bot).
WORD_LISTS: tuple[frozenset[str], frozenset[str]] = (SLURS, STRONG_SWEARS)

# Entry spec: (prefix, stem, suffix, group, mask_style)
# mask_style:
#   "first_last"  -> keep first char and last char, mask middle (f**k, n****r, b***h)
#   "sh_last"     -> keep first two chars and last char, mask middle (sh*t)
#   "first_only"  -> keep first char only, mask rest of stem (n****, a**, w****)
_Spec = tuple[str, str, str, str, str]

_VOWELS = frozenset("aeiouy")


def _stem_style(stem: str, *, has_plural_s: bool = False, is_slur: bool = False) -> str:
    if stem in ("shit", "shyt"):
        return "sh_last"
    if stem in ("ass", "arse"):
        return "first_only"
    if is_slur and has_plural_s and len(stem) >= 5:
        return "first_only"
    if stem[-1] in _VOWELS:
        return "first_only"
    return "first_last"


def _build_specs() -> list[_Spec]:
    specs: list[_Spec] = []

    def add(prefix: str, stem: str, suffixes: Sequence[str], group: str, style: str | None = None) -> None:
        is_slur = group == "slur"
        for suf in suffixes:
            st = style or _stem_style(stem, has_plural_s=(suf in ("s", "z", "es")), is_slur=is_slur)
            specs.append((prefix, stem, suf, group, st))

    # --- Slurs ---
    add("", "nigger", ("", "s", "ish", "y", "ed", "ing"), "slur")
    add("sand", "nigger", ("", "s"), "slur")
    add("", "niggerfaggot", ("", "s"), "slur", "first_only")
    add("", "nigga", ("", "s", "z"), "slur", "first_only")
    add("", "nigguh", ("", "s", "z"), "slur", "first_only")
    add("", "niglet", ("", "s"), "slur")
    add("", "nigs", ("",), "slur", "first_last")
    add("", "faggot", ("", "s", "ry", "y", "ed", "ing"), "slur")
    add("", "fag", ("", "s", "gy"), "slur", "first_last")
    add("", "kike", ("", "s"), "slur", "first_only")
    add("", "kyke", ("", "s"), "slur", "first_only")
    add("", "chink", ("", "s", "y"), "slur")
    add("", "spic", ("", "s"), "slur", "first_last")
    add("", "coon", ("", "s"), "slur", "first_last")
    add("", "wetback", ("", "s"), "slur")
    add("", "beaner", ("", "s"), "slur")
    add("", "gook", ("", "s"), "slur", "first_last")
    add("", "raghead", ("", "s"), "slur")
    add("", "towelhead", ("", "s"), "slur")
    add("", "cameljockey", ("", "s"), "slur")
    add("", "porchmonkey", ("", "s"), "slur")
    add("", "zipperhead", ("", "s"), "slur")
    add("", "darkie", ("", "s"), "slur", "first_only")
    add("", "darky", ("", "s"), "slur", "first_only")
    add("", "jigaboo", ("", "s"), "slur", "first_only")
    add("", "paki", ("", "s"), "slur", "first_only")
    add("", "wop", ("", "s"), "slur", "first_last")
    add("", "dago", ("", "s", "es"), "slur", "first_only")
    add("", "polack", ("", "s"), "slur")
    add("", "kraut", ("", "s"), "slur")
    add("", "heeb", ("", "s"), "slur", "first_last")
    add("", "redskin", ("", "s"), "slur")
    add("", "injun", ("", "s"), "slur")
    add("", "dyke", ("", "s"), "slur", "first_only")
    add("", "tranny", ("", "s"), "slur", "first_only")
    add("", "trannie", ("s",), "slur", "first_only")
    add("", "shemale", ("", "s"), "slur")
    add("", "retard", ("", "s", "ed", "ing"), "slur")
    add("", "mongoloid", ("", "s"), "slur")

    # --- Strong swears ---
    fuck_sufs = (
        "", "s", "ed", "er", "ers", "ing", "in", "a", "as", "ery", "able",
        "head", "heads", "face", "faces", "boy", "boys", "boi", "bois",
        "wit", "wits", "tard", "tards", "up", "ups", "wad", "wads",
        "stick", "nut", "off", "sake",
    )
    for stem in ("fuck", "fvck", "fuk"):
        add("", stem, fuck_sufs, "swear", "first_last")
    for pref in ("mother", "mutha", "cluster", "mind", "brain", "butt", "un", "dumb", "fat", "rat", "shit", "whatthe"):
        add(pref, "fuck", ("", "s", "ed", "er", "ers", "ing", "in", "a", "as"), "swear", "first_last")
    add("mother", "fvck", ("", "er", "ers", "ing", "in"), "swear", "first_last")

    shit_sufs = (
        "", "s", "ted", "ting", "tin", "ty", "tier", "tiest", "ter", "ters",
        "head", "heads", "show", "shows", "hole", "holes", "storm", "storms",
        "post", "posts", "posting", "stain", "stains", "bag", "bags",
        "face", "faced", "less", "load", "loads", "talk", "talking", "box",
    )
    add("", "shit", shit_sufs, "swear", "sh_last")
    add("", "shyt", ("", "s"), "swear", "sh_last")
    for pref in ("bull", "horse", "bat", "ape", "dip", "chicken", "dog", "dumb", "jack", "pieceof"):
        add(pref, "shit", ("", "s", "ted", "ting", "tin", "ter", "ters"), "swear", "sh_last")

    add("", "bitch", ("", "es", "ed", "ing", "in", "y", "ier", "iest", "ass", "made", "slap", "slapped"), "swear", "first_last")
    add("sonofa", "bitch", ("", "es"), "swear", "first_last")
    add("bad", "bitch", ("", "es"), "swear", "first_last")

    add("", "cunt", ("", "s", "y", "ing"), "swear", "first_last")

    ass_sufs = (
        "", "es", "hole", "holes", "hat", "hats", "wipe", "wipes", "crack",
        "clown", "clowns", "kiss", "kisser", "kissing", "lick", "licker",
    )
    add("", "ass", ass_sufs, "swear", "first_only")
    for pref in (
        "dumb", "jack", "smart", "fat", "lazy", "broke", "bad", "kick", "half",
        "dead", "lame", "punk", "weak", "weird", "crazy", "big", "little",
        "old", "hard", "tight", "wise", "sore",
    ):
        add(pref, "ass", ("", "es", "ed"), "swear", "first_only")

    add("", "arse", ("", "s", "hole", "holes"), "swear", "first_only")
    add("", "cock", ("", "s", "sucker", "suckers", "sucking", "head", "heads", "block", "blocked", "blocking", "bite", "ring"), "swear", "first_last")
    add("", "dick", ("", "s", "head", "heads", "wad", "wads", "weed", "less", "face", "bag", "bags", "ride", "rider", "riding", "sucker", "suckers"), "swear", "first_last")
    add("", "pussy", ("", "s"), "swear", "first_only")
    add("", "pussie", ("s",), "swear", "first_only")
    add("", "whore", ("", "s", "d"), "swear", "first_only")
    add("", "whor", ("ing",), "swear", "first_only")
    add("man", "whore", ("", "s"), "swear", "first_only")
    add("", "slut", ("", "s", "ty", "tier", "tiest"), "swear", "first_last")
    add("man", "slut", ("", "s"), "swear", "first_last")
    add("", "twat", ("", "s", "waffle"), "swear", "first_last")
    add("", "wank", ("", "s", "ed", "ing", "er", "ers"), "swear", "first_last")
    add("", "bastard", ("", "s"), "swear", "first_last")
    add("", "douche", ("", "s", "bag", "bags", "canoe"), "swear", "first_only")
    add("", "bollocks", ("",), "swear", "first_last")
    add("", "tits", ("",), "swear", "first_last")
    add("", "titty", ("",), "swear", "first_only")
    add("", "tittie", ("s",), "swear", "first_only")
    add("", "cum", ("", "s", "ming", "shot", "shots"), "swear", "first_last")
    add("", "jizz", ("", "ed", "ing"), "swear", "first_last")
    add("", "blowjob", ("", "s"), "swear", "first_last")
    add("", "handjob", ("", "s"), "swear", "first_last")
    add("", "rimjob", ("", "s"), "swear", "first_last")

    return specs


def _rle(word: str) -> tuple[tuple[str, int], ...]:
    """Run-length encode a lowercase string as ((char, count), ...)."""
    if not word:
        return ()
    out: list[tuple[str, int]] = []
    ch = word[0]
    n = 1
    for c in word[1:]:
        if c == ch:
            n += 1
        else:
            out.append((ch, n))
            ch, n = c, 1
    out.append((ch, n))
    return tuple(out)


def _rle_spans(word: str) -> list[tuple[str, int, int]]:
    """Run-length encode `word` with exact character slice spans [(char, start, end), ...]."""
    if not word:
        return []
    out: list[tuple[str, int, int]] = []
    ch = word[0]
    start = 0
    for idx in range(1, len(word)):
        if word[idx] != ch:
            out.append((ch, start, idx))
            ch = word[idx]
            start = idx
    out.append((ch, start, len(word)))
    return out


class _CompiledSpec:
    __slots__ = ("prefix", "stem", "suffix", "group", "style", "rle", "stem_run_start", "stem_run_end")

    def __init__(self, prefix: str, stem: str, suffix: str, group: str, style: str) -> None:
        self.prefix = prefix
        self.stem = stem
        self.suffix = suffix
        self.group = group
        self.style = style
        full = prefix + stem + suffix
        self.rle = _rle(full)
        # Map character positions in `full` to run indices in `self.rle`.
        spans = _rle_spans(full)
        s0 = len(prefix)
        s1 = len(prefix) + len(stem)
        r0 = next(i for i, (_, a, b) in enumerate(spans) if a <= s0 < b)
        r1 = next(i for i, (_, a, b) in enumerate(spans) if a < s1 <= b)
        self.stem_run_start = r0
        self.stem_run_end = r1


def _build_index() -> dict[str, list[_CompiledSpec]]:
    index: dict[str, list[_CompiledSpec]] = {}
    for pref, stem, suf, group, style in _build_specs():
        cs = _CompiledSpec(pref, stem, suf, group, style)
        skeleton = "".join(ch for ch, _ in cs.rle)
        index.setdefault(skeleton, []).append(cs)
    return index


_INDEX: dict[str, list[_CompiledSpec]] = _build_index()

# Primary and secondary leet maps (digits and symbols used in place of letters).
_LEET_PRIMARY = str.maketrans({
    "0": "o",
    "1": "i",
    "3": "e",
    "4": "a",
    "5": "s",
    "7": "t",
    "8": "b",
    "@": "a",
    "$": "s",
    "!": "i",
})
_LEET_ALT_L = str.maketrans({
    "0": "o",
    "1": "l",
    "3": "e",
    "4": "a",
    "5": "s",
    "7": "t",
    "8": "b",
    "@": "a",
    "$": "s",
    "!": "l",
})
_LEET_ALT_U = str.maketrans({
    "0": "u",
    "1": "i",
    "3": "e",
    "4": "u",
    "5": "s",
    "7": "t",
    "8": "b",
    "@": "u",
    "$": "s",
    "!": "i",
})
_LEET_CHARS = frozenset("0134578@$!")

# Context rules for proper names and Latin phrases.
_DICK_NAME_BEFORE = frozenset({
    "mr", "mr.", "dr", "dr.", "uncle", "cousin", "coach", "officer", "detective",
    "senator", "rep", "rep.", "vp", "moby", "spotted", "tom", "sir", "lord", "king",
    "saint", "st", "st.", "captain", "capt", "capt.", "general", "gen", "gen.",
    "president", "governor", "gov", "gov.", "judge", "mayor", "professor", "prof",
})
_DICK_NAME_AFTER = frozenset({
    "cheney", "clark", "wolf", "van", "vitale", "gregory", "tracy", "grayson",
    "cavett", "durbin", "armey", "butkus", "francis", "lugar", "morris", "sargent",
    "shawn", "smothers", "vermeil", "york", "advocaat", "turpin", "whittington",
    "button", "bavetta", "enberg", "gordon", "kemp", "lebeau", "liddy", "nixon",
    "pope", "proenneke", "schaap", "stockton", "winters", "and",
})
_DICK_SWEAR_BEFORE = frozenset({
    "a", "an", "the", "my", "your", "his", "her", "this", "that", "big", "small",
    "little", "tiny", "huge", "giant", "massive", "total", "complete", "absolute",
    "real", "such", "suck", "sucks", "sucking", "eat", "eating", "ride", "riding",
    "take", "taking", "get", "getting", "give", "giving", "be", "being", "like",
    "what", "no", "some", "any", "every", "hard", "soft", "long", "short",
})
_DICK_SWEAR_AFTER = frozenset({
    "move", "moves", "energy", "pic", "pics", "joke", "jokes", "size", "cheese",
    "measuring", "riding", "rider", "sucker", "head", "wad", "weed", "bag", "face",
})

# Common standalone English words that should not be accidentally glued across a token boundary
# when checking for a word split across two caption chunks (unless explicitly hyphenated).
_COMMON_STANDALONE = frozenset({
    "a", "an", "and", "as", "at", "back", "bad", "bat", "big", "blow", "bull",
    "butt", "can", "chicken", "come", "dog", "dumb", "fat", "for", "get", "hand",
    "hard", "he", "her", "his", "horse", "in", "is", "it", "jack", "job", "kick",
    "king", "lazy", "little", "male", "man", "mind", "mother", "no", "not", "of",
    "old", "on", "or", "out", "porch", "rag", "rat", "red", "rim", "sand", "she",
    "skin", "smart", "so", "the", "this", "tight", "to", "towel", "up", "we",
    "weak", "wet", "what", "wise", "you",
})

# Protected spans that are never modified: ASS tags, ASS escapes, HTML tags, emails, URLs, @handles.
_PROTECTED_RE = re.compile(
    r"\{[^}]*\}"
    r"|\\[Nnh]"
    r"|<[^>\s][^>]*>"
    r"|\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
    r"|https?://\S+"
    r"|www\.\S+"
    r"|\b[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.(?:com|net|org|io|gg|tv|co|app|ai|xyz|me|ly|shop|store|edu|gov|uk|de|fr|jp|ca|au|dev|info|biz)(?:/[^\s)\],.!?;:\"]*)?\b"
    r"|(?<![A-Za-z0-9_])@[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?",
    re.I,
)

# Token scanner inside unprotected text: hashtags or word-like runs (including inner leet/apostrophe).
_TOKEN_RE = re.compile(r"#[A-Za-z0-9_]+|[A-Za-z0-9@$!][A-Za-z0-9@$!'*_-]*")
_HAS_ALPHA_RE = re.compile(r"[A-Za-z]")
_EDGE_JUNK = "*_~\"'()[]{}.,!?;:-"
_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+")


def _apply_stem_mask(raw: str, start: int, end: int, style: str) -> str:
    """Replace middle/vowels of raw[start:end] with '*' preserving exact length and kept letters."""
    seg = raw[start:end]
    n = len(seg)
    if n <= 1:
        return raw
    if style == "sh_last" and n >= 4:
        masked = seg[:2] + ("*" * (n - 3)) + seg[-1]
    elif style == "first_only" or n == 2:
        masked = seg[0] + ("*" * (n - 1))
    else:
        masked = seg[0] + ("*" * (n - 2)) + seg[-1]
    return raw[:start] + masked + raw[end:]


def _match_core(core: str, *, mask_swears: bool) -> tuple[_CompiledSpec, int, int] | None:
    """Return (spec, stem_char_start, stem_char_end) if `core` matches a target word."""
    if not core or "*" in core or not _HAS_ALPHA_RE.search(core):
        return None
    low = core.lower()
    has_leet = any(c in _LEET_CHARS for c in low)
    candidates = [low]
    if has_leet:
        for table in (_LEET_PRIMARY, _LEET_ALT_L, _LEET_ALT_U):
            norm = low.translate(table)
            if norm not in candidates:
                candidates.append(norm)
    for norm in candidates:
        if not norm.isalpha():
            continue
        spans = _rle_spans(norm)
        skeleton = "".join(ch for ch, _, _ in spans)
        bucket = _INDEX.get(skeleton)
        if not bucket:
            continue
        for spec in bucket:
            if spec.group == "swear" and not mask_swears:
                continue
            if len(spans) != len(spec.rle):
                continue
            if all((b - a) >= min_cnt for (_, a, b), (_, min_cnt) in zip(spans, spec.rle)):
                # Exact character bounds of the stem in `core`.
                # If prefix and stem share the boundary char (rare), split proportionally; else run bounds.
                r0, r1 = spec.stem_run_start, spec.stem_run_end
                c_start = spans[r0][1]
                c_end = spans[r1][2]
                if spec.prefix and spec.prefix[-1] == spec.stem[0]:
                    c_start += len(spec.prefix) - len(spec.prefix.rstrip(spec.prefix[-1]))
                if spec.suffix and spec.stem[-1] == spec.suffix[0]:
                    c_end -= len(spec.suffix) - len(spec.suffix.lstrip(spec.suffix[0]))
                if c_end > c_start:
                    return spec, c_start, c_end
    return None


def _is_dick_as_name(core: str, prev_word: str, next_word: str, at_start: bool) -> bool:
    """True when `Dick` is used as a personal/proper name rather than a swear word."""
    if core.lower() != "dick":
        return False
    prev_l = prev_word.lower().strip(".,!?;:\"'()")
    next_l = next_word.lower().strip(".,!?;:\"'()")
    # Known proper-name collocations work in any casing (including ALL-CAPS captions).
    if prev_l in _DICK_NAME_BEFORE or next_l in _DICK_NAME_AFTER:
        return True
    # Lowercase "dick" is always a swear unless preceded by a title above.
    if core.islower():
        return False
    # ALL-CAPS "DICK" without known proper-name context is treated as a swear.
    if core.isupper():
        return False
    # Title-case "Dick": keep as a name unless surrounded by swear context.
    if prev_l in _DICK_SWEAR_BEFORE or next_l in _DICK_SWEAR_AFTER:
        return False
    if at_start and next_word and next_word[0].islower() and next_l in _DICK_SWEAR_AFTER:
        return False
    return True


def _is_safe_in_context(spec: _CompiledSpec, core: str, prev_word: str, next_word: str, at_start: bool) -> bool:
    if spec.stem == "dick" and not spec.prefix and not spec.suffix:
        return _is_dick_as_name(core, prev_word, next_word, at_start)
    if spec.stem == "cum" and not spec.prefix and not spec.suffix:
        prev_l = prev_word.lower().strip(".,!?;:\"'()")
        next_l = next_word.lower().strip(".,!?;:\"'()")
        if next_l == "laude" or prev_l in ("magna", "summa"):
            return True
    if spec.stem == "dyke" and not spec.prefix and not spec.suffix:
        prev_l = prev_word.lower().strip(".,!?;:\"'()")
        if prev_l == "van":
            return True
    return False


def _peel_word(token: str) -> tuple[str, str, str]:
    """Split `token` into (leading_punct, core, trailing_punct_or_apostrophe_suffix)."""
    n = len(token)
    i = 0
    while i < n and token[i] in _EDGE_JUNK:
        i += 1
    j = n
    while j > i and token[j - 1] in _EDGE_JUNK:
        j -= 1
    lead = token[:i]
    mid = token[i:j]
    trail = token[j:]
    # Preserve possessive 's / 'S or trailing apostrophe contraction (fuckin').
    if len(mid) > 2 and mid[-2:] in ("'s", "'S"):
        trail = mid[-2:] + trail
        mid = mid[:-2]
    elif len(mid) > 1 and mid.endswith("'"):
        trail = "'" + trail
        mid = mid[:-1]
    return lead, mid, trail


def _mask_single_token(
    token: str,
    *,
    mask_swears: bool,
    prev_word: str = "",
    next_word: str = "",
    at_start: bool = True,
) -> str:
    if not token:
        return token
    if token.startswith("#"):
        body = token[1:]
        hit = _match_core(body, mask_swears=mask_swears)
        if hit is not None:
            spec, c0, c1 = hit
            if not _is_safe_in_context(spec, body, prev_word, next_word, at_start):
                return "#" + _apply_stem_mask(body, c0, c1, spec.style)
        # Check underscore- or CamelCase-separated parts inside hashtags (#FuckYou, #Fucking_Wild).
        if "_" in body:
            parts = body.split("_")
            masked_parts = [
                _mask_single_token(p, mask_swears=mask_swears, prev_word="", next_word="", at_start=True)
                for p in parts
            ]
            return "#" + "_".join(masked_parts)
        camel = _CAMEL_RE.findall(body)
        if len(camel) > 1 and "".join(camel) == body:
            out_parts: list[str] = []
            for idx, part in enumerate(camel):
                p_prev = camel[idx - 1] if idx > 0 else ""
                p_next = camel[idx + 1] if idx + 1 < len(camel) else ""
                hit_p = _match_core(part, mask_swears=mask_swears)
                if hit_p is not None:
                    sp, c0, c1 = hit_p
                    if not _is_safe_in_context(sp, part, p_prev, p_next, idx == 0):
                        part = _apply_stem_mask(part, c0, c1, sp.style)
                out_parts.append(part)
            return "#" + "".join(out_parts)
        return token

    lead, core, trail = _peel_word(token)
    if not core:
        return token

    # Try full core first (handles solid words and compounds like motherfucker).
    hit = _match_core(core, mask_swears=mask_swears)
    if hit is not None:
        spec, c0, c1 = hit
        if not _is_safe_in_context(spec, core, prev_word, next_word, at_start):
            return lead + _apply_stem_mask(core, c0, c1, spec.style) + trail
        return token

    # Handle hyphenated words: either a split word (nig-gas) or compound (bull-shit).
    if "-" in core:
        parts = core.split("-")
        if len(parts) == 2 and parts[0] and parts[1]:
            joined = parts[0] + parts[1]
            hit_j = _match_core(joined, mask_swears=mask_swears)
            if hit_j is not None:
                spec, c0, c1 = hit_j
                if not _is_safe_in_context(spec, joined, prev_word, next_word, at_start):
                    masked_j = _apply_stem_mask(joined, c0, c1, spec.style)
                    cut = len(parts[0])
                    return lead + masked_j[:cut] + "-" + masked_j[cut:] + trail
        masked_parts = []
        changed = False
        for idx, part in enumerate(parts):
            p_prev = parts[idx - 1] if idx > 0 else prev_word
            p_next = parts[idx + 1] if idx + 1 < len(parts) else next_word
            mp = _mask_single_token(part, mask_swears=mask_swears, prev_word=p_prev, next_word=p_next, at_start=(at_start and idx == 0))
            if mp != part:
                changed = True
            masked_parts.append(mp)
        if changed:
            return lead + "-".join(masked_parts) + trail

    return token


def _protected_intervals(text: str, keep_exact: Sequence[str]) -> list[tuple[int, int]]:
    intervals: list[tuple[int, int]] = []
    for m in _PROTECTED_RE.finditer(text):
        intervals.append((m.start(), m.end()))
    for raw in sorted((str(x).strip() for x in (keep_exact or ()) if str(x or "").strip()), key=len, reverse=True):
        esc = re.escape(raw)
        if raw.startswith(("#", "@")):
            pat = re.compile(rf"(?:(?<![A-Za-z0-9_])|(?<=\\[Nnh])){esc}(?![A-Za-z0-9_])", re.I)
        elif re.fullmatch(r"[A-Za-z0-9_]+", raw):
            pat = re.compile(rf"(?:(?<![A-Za-z0-9_])|(?<=\\[Nnh])){esc}(?![A-Za-z0-9_])", re.I)
        else:
            pat = re.compile(esc, re.I)
        for m in pat.finditer(text):
            intervals.append((m.start(), m.end()))
    if not intervals:
        return []
    intervals.sort()
    merged = [intervals[0]]
    for a, b in intervals[1:]:
        if a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


# Hyphenated word split across a newline or ASS \N line break (e.g. "nig-\Ngas", "fuc-\nking").
_LINE_SPLIT_RE = re.compile(r"([A-Za-z0-9@$!]+)(-(?:\\N|\r?\n))([A-Za-z0-9@$!]+)")


def _mask_line_splits(text: str, *, mask_swears: bool, skip: Sequence[tuple[int, int]] = ()) -> str:
    def repl(m: re.Match[str]) -> str:
        ms, me = m.start(), m.end()
        if any(a < me and ms < b for a, b in skip):
            return m.group(0)
        left, sep, right = m.group(1), m.group(2), m.group(3)
        joined = left + right
        hit = _match_core(joined, mask_swears=mask_swears)
        if hit is None:
            return m.group(0)
        spec, c0, c1 = hit
        masked = _apply_stem_mask(joined, c0, c1, spec.style)
        return masked[:len(left)] + sep + masked[len(left):]

    return _LINE_SPLIT_RE.sub(repl, text)


def mask_text(
    text: str,
    *,
    mask_swears: bool = True,
    keep_exact: Sequence[str] = (),
) -> str:
    """Mask slurs (always) and strong swear words (when `mask_swears` is True) in `text`.

    Preserves ASS tags, HTML tags, URLs, @handles, ordinary words, proper names such as Dick,
    and any strings listed in `keep_exact`. Idempotent: mask_text(mask_text(s)) == mask_text(s).
    """
    if not text or not isinstance(text, str):
        return text
    return _mask_text(text, bool(mask_swears), tuple(str(x) for x in (keep_exact or ()) if x is not None))


@lru_cache(maxsize=8192)  # same text in, same answer out: the loop asks this for every clip on every pass
def _mask_text(text: str, mask_swears: bool, keep_exact: tuple[str, ...]) -> str:
    protected = _protected_intervals(text, keep_exact)

    # First handle hyphenated splits across \N / \n outside protected exact spans.
    # (Skip \N inside _protected_intervals only when part of an explicit hyphen split.)
    if "-\\N" in text or "-\n" in text or "-\r\n" in text:
        exact_only: list[tuple[int, int]] = []
        for raw in sorted((str(x).strip() for x in (keep_exact or ()) if str(x or "").strip()), key=len, reverse=True):
            for m in re.finditer(re.escape(raw), text, re.I):
                exact_only.append((m.start(), m.end()))
        text = _mask_line_splits(text, mask_swears=mask_swears, skip=exact_only)
        protected = _protected_intervals(text, keep_exact)

    # Collect unprotected segments and all tokens across them so context (prev/next word) works cleanly.
    pieces: list[str] = []
    pos = 0
    for a, b in protected:
        if pos < a:
            pieces.append(text[pos:a])
        pieces.append(text[a:b])
        pos = b
    if pos < len(text):
        pieces.append(text[pos:])

    # Mark which pieces are protected.
    is_prot: list[bool] = []
    pos = 0
    for a, b in protected:
        if pos < a:
            is_prot.append(False)
        is_prot.append(True)
        pos = b
    if pos < len(text):
        is_prot.append(False)

    # Flatten tokens from unprotected pieces with their piece/match coordinates so prev/next words cross ASS tags.
    tok_refs: list[tuple[int, int, int, str, bool]] = []  # (piece_idx, start, end, raw, at_sentence_start)
    for pi, (seg, prot) in enumerate(zip(pieces, is_prot)):
        if prot:
            continue
        for m in _TOKEN_RE.finditer(seg):
            before = seg[:m.start()]
            # Sentence start if nothing or terminal punctuation before this token.
            at_start = not tok_refs or bool(re.search(r"[.!?\n]\s*$", before))
            tok_refs.append((pi, m.start(), m.end(), m.group(0), at_start))

    if not tok_refs:
        return text

    replacements: dict[tuple[int, int, int], str] = {}
    total = len(tok_refs)
    for idx, (pi, a, b, raw, at_start) in enumerate(tok_refs):
        prev_w = tok_refs[idx - 1][3] if idx > 0 else ""
        next_w = tok_refs[idx + 1][3] if idx + 1 < total else ""
        masked = _mask_single_token(
            raw,
            mask_swears=mask_swears,
            prev_word=prev_w,
            next_word=next_w,
            at_start=at_start,
        )
        if masked != raw:
            replacements[(pi, a, b)] = masked

    if not replacements:
        return text

    # Rebuild modified unprotected pieces.
    by_piece: dict[int, list[tuple[int, int, str]]] = {}
    for (pi, a, b), val in replacements.items():
        by_piece.setdefault(pi, []).append((a, b, val))
    for pi, edits in by_piece.items():
        seg = pieces[pi]
        out: list[str] = []
        cursor = 0
        for a, b, val in sorted(edits):
            out.append(seg[cursor:a])
            out.append(val)
            cursor = b
        out.append(seg[cursor:])
        pieces[pi] = "".join(out)
    return "".join(pieces)


def _word_text(item: Any) -> tuple[str, str]:
    """Return (text, field_name) for a word dict, Word dataclass, or str."""
    if isinstance(item, str):
        return item, ""
    if isinstance(item, dict):
        if "word" in item:
            return str(item["word"]), "word"
        if "text" in item:
            return str(item["text"]), "text"
        return "", ""
    if hasattr(item, "word"):
        return str(item.word), "word"
    if hasattr(item, "text"):
        return str(item.text), "text"
    return "", ""


def _word_time(item: Any) -> tuple[float | None, float | None]:
    if isinstance(item, dict):
        s = item.get("start")
        e = item.get("end")
        return (float(s) if s is not None else None, float(e) if e is not None else None)
    s = getattr(item, "start", None)
    e = getattr(item, "end", None)
    return (float(s) if s is not None else None, float(e) if e is not None else None)


def _with_word_text(item: Any, new_text: str, field_name: str) -> Any:
    if isinstance(item, str):
        return new_text
    if isinstance(item, dict):
        return {**item, field_name: new_text}
    if is_dataclass(item):
        return replace(item, **{field_name: new_text})
    return item


def mask_words(
    words: Sequence[Any],
    *,
    mask_swears: bool = True,
    keep_exact: Sequence[str] = (),
) -> list[Any]:
    """Mask a sequence of caption words/chunks, including words split across two adjacent tokens.

    Preserves exact token count, timestamps, speakers, and other metadata on every element.
    """
    items = list(words)
    if not items:
        return []
    orig_texts: list[str] = []
    fields: list[str] = []
    times: list[tuple[float | None, float | None]] = []
    for item in items:
        t, fn = _word_text(item)
        orig_texts.append(t)
        fields.append(fn)
        times.append(_word_time(item))
    texts = list(orig_texts)

    # Protect indices belonging to any multi-word exact campaign phrase in keep_exact.
    protected_idx: set[int] = set()
    if keep_exact:
        norm_words = [re.sub(r"^[^A-Za-z0-9@#]+|[^A-Za-z0-9]+$", "", t).lower() for t in orig_texts]
        for raw in keep_exact:
            parts = [re.sub(r"^[^A-Za-z0-9@#]+|[^A-Za-z0-9]+$", "", x).lower() for x in str(raw or "").split()]
            parts = [x for x in parts if x]
            m = len(parts)
            if m >= 2:
                for k in range(len(norm_words) - m + 1):
                    if norm_words[k : k + m] == parts:
                        protected_idx.update(range(k, k + m))

    # Pass 1: detect single words split across two adjacent tokens or caption chunks
    # (e.g. ["nig", "gas"] -> ["n**", "**s"], ["fuc", "king"] -> ["f**", "king"],
    # ["TAP NIG", "GAS NOW"] -> ["TAP N**", "**S NOW"]).
    n = len(texts)
    i = 0
    while i < n - 1:
        if i in protected_idx or (i + 1) in protected_idx:
            i += 1
            continue
        t0, t1 = texts[i], texts[i + 1]
        _, e0 = times[i]
        s1, _ = times[i + 1]
        gap_ok = (e0 is None or s1 is None or (s1 - e0) <= 0.35)
        if gap_ok and t0.strip() and t1.strip():
            m0 = list(_TOKEN_RE.finditer(t0))
            m1 = _TOKEN_RE.search(t1)
            # Only consider last token of t0 and first token of t1 when nothing substantive separates them.
            if m0 and m1 and not t0[m0[-1].end():].strip(" -") and not t1[:m1.start()].strip():
                last_m = m0[-1]
                first_m = m1
                raw0 = last_m.group(0)
                raw1 = first_m.group(0)
                # Do not merge across terminal punctuation or @handles / #tags.
                if (
                    not raw0.startswith(("#", "@"))
                    and not raw1.startswith(("#", "@"))
                    and not re.search(r"[.!?,;:]$", t0.rstrip())
                ):
                    explicit_hyphen = raw0.endswith("-") or t0.rstrip().endswith("-")
                    lead0, core0, trail0 = _peel_word(raw0.rstrip("-"))
                    lead1, core1, trail1 = _peel_word(raw1)
                    if (
                        core0 and core1 and not trail0 and not lead1
                        and "*" not in core0 and "*" not in core1
                    ):
                        # Avoid merging two ordinary standalone words unless explicitly hyphenated.
                        both_common = (
                            core0.lower() in _COMMON_STANDALONE
                            and core1.lower() in _COMMON_STANDALONE
                        )
                        if explicit_hyphen or not both_common:
                            joined = core0 + core1
                            hit = _match_core(joined, mask_swears=mask_swears)
                            if hit is not None:
                                spec, c0, c1 = hit
                                prev_w = m0[-2].group(0) if len(m0) >= 2 else (texts[i - 1] if i > 0 else "")
                                next_w = texts[i + 2] if i + 2 < n else ""
                                if not _is_safe_in_context(spec, joined, prev_w, next_w, i == 0):
                                    masked_j = _apply_stem_mask(joined, c0, c1, spec.style)
                                    cut = len(core0)
                                    suffix_hyphen = "-" if raw0.endswith("-") else ""
                                    new0 = lead0 + masked_j[:cut] + suffix_hyphen
                                    new1 = masked_j[cut:] + trail1
                                    texts[i] = t0[:last_m.start()] + new0 + t0[last_m.end():]
                                    texts[i + 1] = t1[:first_m.start()] + new1 + t1[first_m.end():]
                                    i += 2
                                    continue
        i += 1

    # Pass 2: mask every token with cross-token prev/next context (for Dick-as-name, cum laude, Van Dyke).
    out: list[Any] = []
    for idx, (item, txt, fn) in enumerate(zip(items, texts, fields)):
        if not txt or idx in protected_idx:
            out.append(item)
            continue
        # If the item is a single word without spaces, pass neighboring words for context.
        if " " not in txt.strip() and not keep_exact and "{" not in txt and "<" not in txt and not _PROTECTED_RE.search(txt):
            prev_w = texts[idx - 1].strip().split()[-1] if idx > 0 and texts[idx - 1].strip() else ""
            next_w = texts[idx + 1].strip().split()[0] if idx + 1 < n and texts[idx + 1].strip() else ""
            at_start = idx == 0 or bool(re.search(r"[.!?][\"')]*$", prev_w))
            new_txt = _mask_single_token(
                txt.strip(),
                mask_swears=mask_swears,
                prev_word=prev_w,
                next_word=next_w,
                at_start=at_start,
            )
            # Preserve any original leading/trailing whitespace on the word string.
            if new_txt != txt.strip():
                ls = len(txt) - len(txt.lstrip())
                rs = len(txt) - len(txt.rstrip())
                new_txt = txt[:ls] + new_txt + (txt[len(txt) - rs:] if rs else "")
            else:
                new_txt = txt
        else:
            new_txt = mask_text(txt, mask_swears=mask_swears, keep_exact=keep_exact)
        out.append(_with_word_text(item, new_txt, fn) if new_txt != orig_texts[idx] else item)
    return out


def has_masked_word(
    text: str,
    *,
    mask_swears: bool = True,
    keep_exact: Sequence[str] = (),
) -> bool:
    """True when `text` contains at least one slur or (when `mask_swears`) strong swear word."""
    if not text or not isinstance(text, str):
        return False
    return mask_text(text, mask_swears=mask_swears, keep_exact=keep_exact) != text


def mostly_masked(
    text: str,
    *,
    mask_swears: bool = True,
    keep_exact: Sequence[str] = (),
) -> bool:
    """True when masking `text` would turn at least half its words or 40% of its word letters into asterisks."""
    if not text or not isinstance(text, str):
        return False
    masked = mask_text(text, mask_swears=mask_swears, keep_exact=keep_exact)
    if masked == text:
        return False
    raw_tokens = [m.group(0) for m in _TOKEN_RE.finditer(text) if _HAS_ALPHA_RE.search(m.group(0))]
    masked_tokens = [m.group(0) for m in _TOKEN_RE.finditer(masked) if _HAS_ALPHA_RE.search(m.group(0))]
    if not raw_tokens:
        return False
    changed_words = sum(1 for a, b in zip(raw_tokens, masked_tokens) if a != b)
    total_chars = sum(len(_peel_word(t)[1]) for t in raw_tokens)
    added_stars = max(0, masked.count("*") - text.count("*"))
    if changed_words * 2 >= len(raw_tokens):
        return True
    if total_chars > 0 and added_stars * 5 >= total_chars * 2:
        return True
    return False


def pick_clean_variant(
    candidates: Sequence[Any],
    text_of: Callable[[Any], str],
    best: Any,
    *,
    rank: Callable[[Any], Any] | None = None,
    mask_swears: bool = True,
    keep_exact: Sequence[str] = (),
) -> Any:
    """If `best` would be mostly masked, return the best candidate without any masked word when one exists."""
    if best is None or not mostly_masked(text_of(best), mask_swears=mask_swears, keep_exact=keep_exact):
        return best
    clean = [
        c for c in candidates
        if not has_masked_word(text_of(c), mask_swears=mask_swears, keep_exact=keep_exact)
    ]
    if not clean:
        return best
    return max(clean, key=rank) if rank is not None else clean[0]
