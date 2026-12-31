"""What a context card may say (docs/INVARIANTS.md, CARD6 to CARD12): the checks code can make without a model.

`said` is the clip's own transcript. `seen` means the writer was given frames, so its `proof` may be something visible.
`names` is campaign and source text, good for names only."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable


PROOF_MIN_WORDS = 3
HOOK_REPEAT_MAX = 0.6
_SPACED = re.compile(r"(?<![\w.,])\d{1,3}(?: \d{3})+(?!\w|,\d)")  # a transcript also writes 200,000 as "200 000"
_BARE_POINT = re.compile(r"(?<![\w.])(?=\.\d)")  # ".5" is 0.5
_BIG_M = re.compile(r"\d+(?:\.\d+)?M")  # kept apart from "100m", which can be metres or minutes
_NUM_COMMA = re.compile(r"(?<=\d),(?=(?:\d{2},)*\d{3}(?!\d))")
_NUM_TOK = re.compile(
    r"(\d+(?:,\d{2,3})*,\d{3}(?:\.\d+)?|\d+(?:\.\d+)?)([a-zA-Z]*)"
    r"|[^\W\d_][^\W_]*(?:'[^\W_]+)*"
    r"|--+|[^\s-]"
)
_UNITS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9}
_TEENS = {
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_LARGE = {"thousand": 1e3, "million": 1e6, "billion": 1e9, "trillion": 1e12}
_SHORT_SCALE = {"k": 1e3, "m": 1e6, "b": 1e9}
_CAMPAIGN = re.compile(r"\b(campaign|clipping|clipper|payout|cpm|brief|submission)s?\b", re.I)
# Pay per views (CARD10): money, or a word for paying or earning with an amount, per view or per a number of views.
_NUM_WORD = (
    r"(?:a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|"
    r"seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|"
    r"billion|couple|few)"
)
_AMOUNT = rf"(?:\d[\d.,]*\+?(?:\s*(?:[kmb]|grand)\b)?|\b{_NUM_WORD}\b)"
_COUNT = rf"(?:{_AMOUNT}(?:[\s-]+(?:(?:of|and)\s+)?{_AMOUNT})*)"
_CURRENCY = r"(?:dollars?|bucks?|cents?|euros?|pounds?|grand|usd|eur|gbp)\b"
_MONEY = rf"(?:[$€£¥₹₩₽]\s*{_COUNT}|{_COUNT}[\s-]*(?:[$€£¥₹₩₽]|{_CURRENCY})|\b(?:usd|eur|gbp)\s*{_COUNT})"
_PAY = r"\b(?:pay(?:s|ing|ments?)?|paid|earn(?:s|ed|ings?|ing)?|makes?|made|making)\b"
_VIEWS = rf"(?:{_COUNT}[\s-]*(?:[a-z]+\s+){{0,2}}?views?\b|view\b)"
_RATE = (
    rf"(?:(?:/|\bper\b)\s*(?:{_VIEWS}|views\b)"
    rf"|\b(?:for\s+every|for\s+each|(?:for\s+)?every\s+time(?:\s+\w+){{1,4}}|every|each|a|an)\b\s*{_VIEWS}"
    rf"|\bfor\b\s*{_COUNT}[\s-]*(?:[a-z]+\s+){{0,2}}?views\b)"
)
_PAY_PER_VIEWS = re.compile(
    rf"{_MONEY}(?:(?:\s+[a-z']+){{0,3}}?\s*(?=/|\bper\b))?\s*(?:\b(?:on|at)\s+)?{_RATE}"
    rf"|{_PAY}(?:\s+[a-z']+){{0,3}}?\s+{_COUNT}\s*{_RATE}"
    # the rate first: "every 1,000 views is $2"
    rf"|(?:(?:/|\bper\b)\s*(?:{_COUNT}[\s-]*)?|\b(?:every|each)\s+{_COUNT}[\s-]*)views?\b,?(?:\s+[a-z']+){{0,3}}?\s*"
    rf"(?:{_MONEY}|\b(?:pays?|paid|earns?|earned)\b(?:\s+[a-z']+){{0,2}}?\s+\d)"
    # "1,000 views pays $2", "1000 views for $2"
    rf"|{_COUNT}[\s-]*views?\b,?\s*(?:=|\b(?:pays?|earns?|makes?|gets?|for|is|are)\b)(?:\s+(?:you|us|me))?\s*{_MONEY}",
    re.I,
)
_FIRST_PERSON = {"i", "i'm", "i'll", "i've", "i'd"}


def _plain(text: object) -> str:
    """One spelling for comparing. Anything that is no text is no text at all (CARD14)."""
    t = unicodedata.normalize("NFC", text if isinstance(text, str) else "").replace("\u2019", "'").replace("\u2018", "'")
    return _BARE_POINT.sub("0", t)


def _is_word_ch(ch: str) -> bool:
    return ch.isalnum() or unicodedata.category(ch)[0] == "M"


def _tokens(text: str) -> list[str]:
    out: list[str] = []
    buf: list[str] = []
    n = len(text)
    for i, ch in enumerate(text):
        if _is_word_ch(ch):
            buf.append(ch)
        elif ch in ("'", "\u200c", "\u200d") and buf and i + 1 < n and _is_word_ch(text[i + 1]):
            buf.append(ch)
        elif ch == "." and buf and buf[-1].isdigit() and i + 1 < n and text[i + 1].isdigit():
            buf.append(ch)
        elif buf:
            out.append("".join(buf))
            buf.clear()
    if buf:
        out.append("".join(buf))
    return out


def _norm_nums(text: str) -> str:
    t = _NUM_COMMA.sub("", text)
    return _SPACED.sub(lambda m: m[0].replace(" ", ""), t)


def words(text: object) -> list[str]:
    return [w if _BIG_M.fullmatch(w) else w.lower() for w in _tokens(_norm_nums(_plain(text)))]


def _bare(word: str) -> str:
    return word[:-2] if word.endswith("'s") else word


def numbers(text: object) -> set[float | tuple[str, float]]:
    """Values of the numbers in a text: digits (with optional scale or attached letters like 200mph, 1st)
    and spelled cardinal numbers (zero, two to ninety-nine, hundred, thousand, million, billion, "a hundred").
    Standalone "one" is not taken as a number, and a digit inside a letter-first name ("S9", "MW4") belongs to the name."""
    t = _SPACED.sub(lambda m: m[0].replace(" ", ""), _plain(text))
    toks = [(m[1], m[2], m[0].lower()) for m in _NUM_TOK.finditer(t)]
    out: set[float | tuple[str, float]] = set()
    total = 0.0
    group = 0.0
    last_scale = float("inf")
    state = ""

    def flush() -> None:
        nonlocal total, group, last_scale, state
        if state and state not in ("article", "one"):
            out.add(round(total + group, 6))
        total = group = 0.0
        last_scale = float("inf")
        state = ""

    n = len(toks)
    for i, (num, suf, raw) in enumerate(toks):
        if num is not None:
            flush()
            val = float(num.replace(",", ""))
            if suf == "m":
                out.add(("m", round(val, 6)))  # equal only to the same number with a small "m"
            elif suf:
                out.add(round(val * _SHORT_SCALE.get(suf.lower(), 1.0), 6))
            else:
                group, state = val, "digit"
            continue
        if raw == "zero":
            flush()
            out.add(0.0)
            continue
        if raw in ("a", "an"):
            flush()
            group, state = 1.0, "article"
            continue
        if raw == "and":
            nxt = toks[i + 1][2] if i + 1 < n and toks[i + 1][0] is None else ""
            if state in ("hundred", "large") and (nxt in _UNITS or nxt in _TEENS or nxt in _TENS):
                continue
            flush()
            continue
        if raw == "hundred":
            if state in ("article", "one", "unit", "teen", "tens") or (state == "digit" and group < 100):
                group *= 100.0
                state = "hundred"
            else:
                flush()
                group, state = 100.0, "hundred"
            continue
        if raw in _LARGE:
            scale = _LARGE[raw]
            if state in ("article", "one", "unit", "teen", "tens", "hundred", "digit"):
                if total and scale >= last_scale:
                    out.add(round(total, 6))
                    total = 0.0
                total += group * scale
                group = 0.0
                last_scale = scale
                state = "large"
            else:
                flush()
            continue
        if raw in _UNITS:
            if state in ("tens", "hundred", "large"):
                group += _UNITS[raw]
                state = "unit"
            elif raw == "one":
                flush()
                group, state = 1.0, "one"
            else:
                flush()
                group, state = float(_UNITS[raw]), "unit"
            continue
        if raw in _TEENS:
            if state in ("hundred", "large"):
                group += _TEENS[raw]
                state = "teen"
            else:
                flush()
                group, state = float(_TEENS[raw]), "teen"
            continue
        if raw in _TENS:
            if state in ("hundred", "large"):
                group += _TENS[raw]
                state = "tens"
            else:
                flush()
                group, state = float(_TENS[raw]), "tens"
            continue
        flush()
    flush()
    return out


def capitalised(text: object) -> list[str]:
    """Words after the card's first word that start with a capital, lower case, without a possessive 's (CARD9)."""
    return [_bare(w.lower()) for w in _tokens(_plain(text))[1:] if w[0].isupper() and w.lower() not in _FIRST_PERSON]


def _stands_in(part: list[str], whole: list[str]) -> bool:
    n = len(part)
    return any(whole[k : k + n] == part for k in range(len(whole) - n + 1))


def refusal(card: str, said: str, *, proof: object = "", seen: bool = False, names: str = "",
            hooks: Iterable[str] = ()) -> str:
    """Why this card may not be shown, or ''."""
    card = _plain(card)
    spoken = words(said)
    spoken_set = {_bare(w) for w in spoken} | set(spoken)
    if _PAY_PER_VIEWS.search(card) or any(not {m[0].lower(), m[1].lower()} & spoken_set for m in _CAMPAIGN.finditer(card)):
        return "campaign_talk"
    quote = words(proof)
    if not (_plain(proof).strip() if seen else len(quote) >= PROOF_MIN_WORDS and _stands_in(quote, spoken)):
        return "no_proof"
    if numbers(card) - numbers(said) - (numbers(proof) if seen else set()):
        return "number_not_in_clip"
    known = spoken_set | {_bare(w) for w in words(names)} | ({_bare(w) for w in quote} if seen else set())
    if any(w not in known for w in capitalised(card)):
        return "name_not_in_clip"
    return "repeats_hook" if repeats_hook(card, hooks) else ""


def repeats_hook(card: object, hooks: Iterable[str]) -> bool:
    """CARD11: more than HOOK_REPEAT_MAX of the card's longer words are in one hook text."""
    long_words = lambda text: {w.lower() for w in words(text) if len(w) >= 4}  # noqa: E731
    mine = long_words(card)
    return len(mine) >= 3 and any(len(mine & long_words(h)) / len(mine) > HOOK_REPEAT_MAX for h in hooks)
