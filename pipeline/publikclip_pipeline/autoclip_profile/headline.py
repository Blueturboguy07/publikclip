"""The one headline of a clip (docs/INVARIANTS.md, HS2): what it may say, and what is used when the writer's are refused.

A headline is a dict {text, emoji, who, basis, source, ...}. Pure functions: the model calls are handed in, nothing is ever
invented here."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
import json
import math
from pathlib import Path
import re
import unicodedata
from typing import Any

from .. import mild_words
from . import card_facts
from .frame1 import contains_meta_leak
from .originality import clean_overlay_text
from .text import plain_text, sentences_of

MIN_WORDS, MAX_WORDS, MAX_EMOJI = 3, 12, 2
NONE, CAMPAIGN = "headline_none", "headline_campaign_rules"
REQUIRED_HOOK_NONE, HOOK_MUST_CONTAIN = "required_hook_none", "hook_must_contain"
NOT_FILLED, FILLED = "not_filled", "ok"
CUTOUTS = Path(__file__).resolve().parent.parent / "cutouts"

# (b) Grave or checkable events: a word of a family needs a word of the same family in the clip.
_EVENTS = [re.compile(rf"\b(?:{p})\b") for p in (
    r"dies?|died|dying|dead|deaths?|deadly|pass(?:es|ed|ing)? away|funerals?",
    r"kill(?:s|ed|ing|ers?)?",
    r"arrest(?:s|ed|ing)?|handcuff(?:s|ed)?",
    r"jail(?:s|ed)?|prisons?|imprison(?:s|ed)?|behind bars|locked up",
    r"convict(?:s|ed|ion)?|sentenced|indict(?:s|ed|ment)?|guilty|on trial",
    r"fired|fires|firing|fire (?:him|her|them|me|you|us)|sacked|laid off|layoffs?",
    r"quit(?:s|ting)?|resign(?:s|ed|ing|ation)?",
    r"retir(?:es?|ed|ing|ement)",
    r"ban(?:s|ned|ning)?",
    r"su(?:es?|ed|ing)|lawsuits?|taken to court",
    r"divorc(?:es?|ed|ing|ee)",
    r"br(?:eak|eaks|oke|oken|eaking) up|breakups?|dump(?:s|ed|ing)?|split(?:s|ting)? up",
    r"pregnan(?:t|cy|cies)|expecting a (?:baby|child)|miscarr(?:y|ies|ied|iage|iages)",
    r"marr(?:y|ies|ied|ying|iage)|weddings?|engaged|engagement|propos(?:es?|ed|al)",
    r"crash(?:es|ed|ing)?|car wrecks?",
    r"cr(?:y|ies|ied|ying)|tears|sob(?:s|bed|bing)?|weep(?:s|ing)?|wept",
    r"br(?:eak|eaks|oke|oken|eaking) down(?! (?:why|how|what|when|where|who|which|the|every|each|all|his|her|their|my|our|your)\b)|"
    r"breakdowns?|meltdowns?",  # who "breaks down why ..." only explains it
    r"hospital(?:s|ised|ized|isation|ization)?|ambulances?|emergency room",
    r"surger(?:y|ies)|comas?|cancer|tumou?rs?|heart attacks?|seizures?",
    r"overdos(?:es?|ed|ing)|relaps(?:es?|ed)|rehab",
    r"suicid(?:e|es|al)",
    r"(?:gets?|got|getting|was|were|been|is|are) shot|shot dead|shootings?|gunned down",
    r"stab(?:s|bed|bing)?",
    r"injur(?:es?|ed|y|ies|ing)|paraly[sz](?:es?|ed|ing)|paralysis",
    r"collaps(?:es?|ed|ing)|faint(?:s|ed|ing)?|pass(?:es|ed|ing)? out",
    r"bankrupt(?:s|ed|cy)?|evict(?:s|ed|ion)?|homeless",
    r"expel(?:s|led)?|expulsion|suspend(?:s|ed)?|suspension|deport(?:s|ed|ation)?",
    r"kidnap(?:s|ped|ping)?|robbed|hostages?",
    r"cancel(?:s|led|ed|ling|ing|lation)?",
)]

# (c) Words that charge a person with a crime or a shameful act. Refused also when the clip says them.
_ACCUSATION = re.compile(
    r"\b(?:steal(?:s|ing)?|stole|stolen|thie(?:f|ves)|theft|robs|robbing|robber(?:s|y|ies)?|scam\w*|con ?(?:man|men|artists?)|"
    r"cheat\w*|lie|lies|lied|lying|liars?|abus\w*|racis\w*|sexis\w*|fraud\w*|rape[sd]?|raping|rapists?|molest\w*|"
    r"harass\w*|assault\w*|pa?edo\w*|predators?|groomers?|groomed|grooming|murder\w*|corrupt\w*|brib\w*|blackmail\w*|"
    r"extort\w*|embezzl\w*|swindl\w*|launder\w*|plagiar\w*|homophob\w*|transphob\w*|antisemit\w*|misogyn\w*|islamophob\w*|"
    r"nazis?|bigot\w*|criminals?|crooks?|crooked|traffick\w*|stalk(?:s|ed|ing|ers?)|perverts?|terroris\w*|betray\w*|"
    r"bull(?:y|ies|ied|ying)|drug dealers?|tax evasion|forge[sd]|forger\w*|faked|fakes)\b")

# Praise and promises, not allowed next to the name of a paid product.
_EXAGGERATION = re.compile(
    r"\b(?:best|worst|most|least|never|always|forever|guarantee\w*|free|insane\w*|craz(?:y|ier|iest|ily)|unbelievabl[ey]|"
    r"incredibl[ey]|amazing\w*|awesome|perfect\w*|ultimate\w*|revolutionary|miracles?|miraculous\w*|magic\w*|instant(?:ly)?|"
    r"everyone|everybody|nobody|no one|number one|proven|proves?|promis(?:es?|ed)|risk free|unbeatable|unstoppable|"
    r"unlimited|unmatched|unreal|mind ?blow(?:n|ing)|life ?chang(?:ing|er)|game ?chang(?:ing|ers?)|epic|legendary|genius|"
    r"greatest|must have|cures?|cured|100|impossible|flawless\w*|phenomenal|extraordinary|world class|goat|goated|"
    r"wild(?:ly)?|shocking\w*|outstanding|superior|supreme|absolutely|totally|completely|literally)\b")
_EST = re.compile(r"\b[a-z]{2,}est\b")
_NOT_EST = frozenset((
    "west northwest southwest guest guests honest dishonest interest rest latest request quest forest contest harvest nest "
    "chest protest suggest invest digest arrest priest test pest zest jest vest fest conquest bequest inquest attest detest "
    "congest ingest infest manifest molest modest unrest behest crest quest wrest everest budapest blest podest reinvest "
    "backrest armrest headrest midwest oktoberfest").split())

_LINK = re.compile(r"\bwww\.|\b[\w-]+\.(?:com|net|org|io|gg|tv|co|app|ai|xyz|me|ly|shop|store)\b", re.I)
_KEYCAP = re.compile("[0-9#*]\ufe0f?\u20e3")
_TONES = re.compile("[\U0001f3fb-\U0001f3ff]")
_SPLIT_UNIT = re.compile(r"(\d)\s+([KkMmXx])\b")  # a transcript writes "30 K" where a headline has "30K"
_KEEP_SO = "°©®™"


@lru_cache(maxsize=1)
def _emoji_list() -> dict[str, str]:
    data = json.loads((CUTOUTS / "emoji.json").read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in data.items()}


def emoji_pictures() -> dict[str, str]:
    """Emoji character (without its variation mark) to the name of its picture. Empty when the list cannot be read; the next
    clip reads it again (HS8)."""
    try:
        return _emoji_list()
    except (OSError, ValueError, AttributeError):
        return {}


def emoji_file(char: object) -> Path | None:
    name = emoji_pictures().get(str(char).replace("\ufe0f", ""))
    path = CUTOUTS / f"{name}.webp" if name else None
    return path if path is not None and path.is_file() else None


EMOJI_MIN_MEAN_CONTRAST = 2.25
EMOJI_MIN_STRONG_SHARE = 0.20


def emoji_contrast_on_white(img: Any) -> tuple[float, float]:
    """Return `(mean_wcag_contrast, share_ge_3)` of an RGBA emoji image composited on `#FFFFFF`."""
    import numpy as np

    arr = np.asarray(img.convert("RGBA"), dtype=np.float32) / 255.0
    alpha = arr[:, :, 3]
    mask = alpha >= 0.25
    if not mask.any():
        return 1.0, 0.0
    rgb_w = arr[:, :, :3] * alpha[:, :, None] + (1.0 - alpha[:, :, None])
    lin = np.where(rgb_w <= 0.03928, rgb_w / 12.92, ((rgb_w + 0.055) / 1.055) ** 2.4)
    lum = 0.2126 * lin[:, :, 0] + 0.7152 * lin[:, :, 1] + 0.0722 * lin[:, :, 2]
    contrast = 1.05 / (lum + 0.05)
    return float(contrast[mask].mean()), float((contrast[mask] >= 3.0).mean())


def style_emoji_for_white(img: Any, size: int) -> tuple[Any, bool]:
    """Pure image transform: when an emoji cutout has low WCAG contrast on a white label, deepen pale midtones and add a
    crisp dark rim around its silhouette so it stays clearly legible at `size` x `size`. Otherwise return `img` untouched
    (HS22)."""
    from PIL import Image, ImageFilter
    import numpy as np

    mean_c, strong_share = emoji_contrast_on_white(img)
    if mean_c >= EMOJI_MIN_MEAN_CONTRAST and strong_share >= EMOJI_MIN_STRONG_SHARE:
        return img, False
    rgba = img.convert("RGBA")
    work = max(32, int(size) * 2)
    pad = max(4, round(work * 0.07))
    inner = max(16, work - 2 * pad)
    glyph = rgba.resize((inner, inner), Image.Resampling.LANCZOS)
    g_arr = np.asarray(glyph, dtype=np.float32) / 255.0
    gamma = 1.50 if mean_c < 1.9 else 1.25
    g_arr[:, :, :3] = np.clip(np.power(np.clip(g_arr[:, :, :3], 0.0, 1.0), gamma), 0.0, 1.0)
    glyph = Image.fromarray((g_arr * 255.0).round().astype(np.uint8), "RGBA")
    canvas = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    canvas.paste(glyph, (pad, pad), glyph)
    alpha = canvas.split()[3]
    stroke_r = max(2, round(work * 0.028))
    dilated = alpha.filter(ImageFilter.MaxFilter(stroke_r * 2 + 1)).filter(ImageFilter.GaussianBlur(0.8))
    outline = Image.new("RGBA", (work, work), (24, 28, 36, 0))
    o_a = np.clip(np.asarray(dilated, dtype=np.float32) * 0.88, 0, 255).astype(np.uint8)
    outline.putalpha(Image.fromarray(o_a, "L"))
    out = Image.alpha_composite(outline, canvas)
    return out.resize((int(size), int(size)), Image.Resampling.LANCZOS), True


def ensure_emoji_contrast(path: Path, size: int, dest: Path) -> Path:
    """Return `path` when the emoji already reads cleanly on white, or write a high-contrast copy to `dest` and return it."""
    try:
        from PIL import Image

        with Image.open(path) as img:
            styled, changed = style_emoji_for_white(img, size)
        if not changed:
            return path
        styled.save(dest, format="PNG")
        return dest
    except Exception:  # noqa: BLE001 - never lose a clip or emoji over contrast styling (HS8)
        return path


def split_emoji(text: object) -> tuple[str, list[str]]:
    """(the text without any emoji, the first two emoji that are in our set)."""
    t = unicodedata.normalize("NFC", text if isinstance(text, str) else "")
    t = _TONES.sub("", _KEYCAP.sub(" ", t))
    known = sorted(emoji_pictures(), key=len, reverse=True)
    found: list[str] = []
    out: list[str] = []
    i = 0
    while i < len(t):
        hit = next((k for k in known if t.startswith(k, i)), None) if ord(t[i]) > 0x2000 else None
        if hit:
            i += len(hit)
            joined = i < len(t) and t[i] == "\u200d"  # part of a joined emoji that we do not have
            if not joined and not (out and out[-1] == "\u200d"):
                found.append(hit)
            out.append(" ")
            while i < len(t) and t[i] in "\ufe0f\u200d":
                out.append(t[i])
                i += 1
            continue
        out.append(t[i])
        i += 1
    rest = re.sub(".\ufe0f", " ", "".join(out))
    rest = "".join(" " if unicodedata.category(c) == "So" and c not in _KEEP_SO else c for c in rest)
    rest = re.sub("[\u200d\ufe0f\ufe0e\U000e0020-\U000e007f]", " ", rest)
    usable = [e for e in found if emoji_file(e)]
    return re.sub(r"\s+", " ", rest).strip(), usable[:MAX_EMOJI]


def _count(text: str) -> int:
    return sum(1 for w in text.split() if any(c.isalnum() for c in w))


def _flat(text: object) -> str:
    return " ".join(card_facts.words(text)).replace("'s ", " ").removesuffix("'s")


def _has(phrase: object, text: object) -> bool:
    part = [card_facts._bare(w) for w in card_facts.words(phrase)]
    return bool(part) and card_facts._stands_in(part, [card_facts._bare(w) for w in card_facts.words(text)])


_TITLE_SPLIT = re.compile(r"\s+[-\u2013\u2014]\s+|[|:,\u00b7()\[\]\"\u201c\u201d\n]")
_SMALL_WORDS = frozenset("a an and at by for from in of on or the to with".split())
# an event told by a verb: a title with it is a statement ("Rider dies in the last lap"), not a name
_EVENT_TOLD = re.compile(
    r"\b(?:dies|died|dying|pass(?:es|ed) away|kill(?:s|ed)|arrested|arrests|handcuffed|jailed|imprisoned|convicted|sentenced|indicted|fired|fires"
    r"|sacked|laid off|quits?|quitting|resign(?:s|ed)|retir(?:es|ed)|bann?(?:s|ed)|su(?:es|ed)|divorc(?:es|ed)|br(?:eaks|oke) (?:up|down)|dump(?:s|ed)"
    r"|marr(?:ies|ied)|crash(?:es|ed)|cr(?:ies|ied)|sob(?:s|bed)|weeps|wept|overdosed|relapsed|stabbed|stabs|injured|injures|paraly[sz]ed"
    r"|(?:gets?|got|was|were|is|are) \w+)\b")


def events_in(text: object) -> list[int]:
    flat = _flat(text)
    return [k for k, rx in enumerate(_EVENTS) if rx.search(flat)]


def accuses(text: object) -> bool:
    return bool(_ACCUSATION.search(_flat(text)))


def exaggerations(text: object) -> set[str]:
    flat = _flat(text)
    return {m[0] for m in _EXAGGERATION.finditer(flat)} | {m[0] for m in _EST.finditer(flat) if m[0] not in _NOT_EST}


def _phrases(value: Any) -> tuple[str, ...]:
    return tuple(v.strip() for v in value if isinstance(v, str) and v.strip()) if isinstance(value, (list, tuple)) else ()


@dataclass(frozen=True)
class Campaign:
    """The wording rules of a paid campaign."""

    products: tuple[str, ...] = ()
    must: tuple[str, ...] = ()
    never: tuple[str, ...] = ()
    filled: bool = True

    @property
    def check(self) -> str:
        return FILLED if self.filled else NOT_FILLED


def campaign_of(opts: Any) -> Campaign | None:
    """None when the clip is not paid for. Left out, `paid_campaign` follows from the brief."""
    paid = getattr(opts, "paid_campaign", None)
    if not (bool(str(getattr(opts, "brief_text", "") or "").strip()) if paid is None else paid):
        return None
    products, must, never = (getattr(opts, k, None) for k in ("product_names", "wording_must", "wording_never"))
    return Campaign(_phrases(products), _phrases(must), _phrases(never),
                    bool(_phrases(products)) and isinstance(must, (list, tuple)) and isinstance(never, (list, tuple)))


def missing_of(opts: Any) -> list[str]:
    """The options that a paid campaign still has to fill in."""
    return [k for k in ("product_names", "wording_must", "wording_never")
            if (not _phrases(getattr(opts, k, None)) if k == "product_names" else not isinstance(getattr(opts, k, None), (list, tuple)))]


@dataclass(frozen=True)
class Facts:
    """What a headline is judged against. `said`: every word of the finished cut. `seen`: the writer was given frames."""

    said: str = ""
    title: str = ""
    brief: str = ""
    seen: bool = False
    campaign: Campaign | None = None
    channel: str = ""
    names: tuple[str, ...] = ()       # sourced names of works and artists: the song and the artist of a music job
    must_contain: str = ""            # phrase the headline must contain verbatim (HS24)

    @property
    def named_by(self) -> tuple[str, ...]:
        """The texts that say whose clip it is (HS2, "The name of a known person")."""
        return tuple(t for t in (
            self.title, self.channel, self.must_contain,
            *(self.campaign.products if self.campaign else ()),
        ) if t.strip())


def known_person(name: object, facts: Facts) -> str:
    """The name the check gave for the person the clip is about, or '' when it stands in none of those texts or may not be said."""
    name = clean_overlay_text(name) if isinstance(name, str) else ""
    if not name or not any(_has(name, t) for t in facts.named_by):
        return ""
    return "" if facts.campaign and any(_has(p, name) for p in facts.campaign.never) else name


# What the speaker asks, guesses or hopes is not stated (HS2, "A question is no proof").
_TAG = re.compile(r"\b(?:right|you know|huh|okay|ok|yeah|correct|isn't it|you know what i mean|know what i mean)\s*\?+[\"')!]*$", re.I)
_LEAD = r"(?:(?:oh|wait|so|but|and|well|okay|ok|like|yo|bro|dude|man|hey|um|uh|or|then|now|my|god|gosh) )*"
_SUBJ = r"(?:i|you|he|she|it|we|they|this|that|there|these|those|the|a|an|my|your|his|her|our|their|anyone|anybody|someone|somebody|everyone)"
_AUX = (r"(?:do|does|did|is|are|am|was|were|can|could|will|would|should|shall|has|have|had|may|isn't|aren't|wasn't|weren't|don't|doesn't|"
        r"didn't|can't|couldn't|won't|wouldn't|shouldn't|haven't|hasn't)")
_OPENS_ASKING = re.compile(rf"^{_LEAD}(?:(?!(?:do|have) (?!i |you |we |they )){_AUX} {_SUBJ}\b|does |did |(?:why|how|what|where|who|when|which)(?: \w+)? {_AUX} {_SUBJ}\b(?! (?:is|was|are|were)\b)|how come )")
# "You have to say, how's it going?": the question belongs to the words that are told, the speaker states the rest.
_REPORTED = re.compile(r"\b(?:say|says|saying|said|ask|asks|asked|asking)\b(?: [\w']+){0,4}? (?:how|how's|what|what's|why|where|where's|who|who's|when|is|are|do|does|did|can|will)\b")
_UNSURE = re.compile(
    r"\b(?:maybe|perhaps|probably|possibly|might|supposedly|hopefully|(?:i|we) (?:just |really |kind of |always |still )?(?:think|guess|bet|assume|suppose|hope|wish|"
    r"want to|wanna)|i would (?:love|like) to|i'd (?:love|like) to|i'm (?:guessing|hoping|assuming)|i'm not sure|not sure (?:if|whether))\b")
_NO_STATEMENT = frozenset("oh my gosh god goodness wow hey bro dude man wait what okay ok um uh so well like please damn yo whoa no way huh".split())
_LINE_ASKS = re.compile(r"\b(?:ask|asks|asking|asked|wonder|wonders|wondering|guess|guesses|guessing|think|thinks|believe|believes|suspect|suspects|"
                        r"hope|hopes|hoping|want|wants|wish|wishes|dreams of|might|maybe|probably)\b(.*)$")


def _asks(sentence: str) -> bool:
    flat = " ".join(card_facts.words(sentence))
    if _OPENS_ASKING.search(flat):
        return True
    tail = re.sub(r"[\"'\u201d)\s]+$", "", sentence)
    return re.search(r"\?[!?]*$", tail) is not None and not _TAG.search(tail) and not _REPORTED.search(flat)


def is_asked(quote: str, sentences: Sequence[str]) -> bool:
    """Does the speaker only ask, guess or hope what the quote says, wherever it stands in the finished cut? `sentences`: those of
    the cut, with their marks. False for words that are not in it."""
    part = card_facts.words(quote)
    own = [card_facts.words(s) for s in sentences]
    flat = [(w, k, j) for k, s in enumerate(own) for j, w in enumerate(s)]
    found = False
    for at in range(len(flat) - len(part) + 1 if part else 0):
        if [f[0] for f in flat[at : at + len(part)]] != part:
            continue
        found = True
        pieces: dict[int, list[int]] = {}
        for _, k, j in flat[at : at + len(part)]:
            pieces.setdefault(k, []).append(j)
        for k, js in pieces.items():
            a, b, s = js[0], js[-1] + 1, own[k]
            if _asks(sentences[k]) or _UNSURE.search(" ".join(s[max(0, a - 4) : b])):
                continue
            after = " ".join(s[b:])
            if after and (m := _UNSURE.match(after)) and m.end() == len(after):
                continue
            if len(pieces) > 1 and (b - a < min(3, len(s)) or set(s) <= _NO_STATEMENT):
                continue
            return False
    return found


# "harder than most people celebrate birthdays": nothing in a clip proves that, unless somebody in it compares.
_COMPARES = re.compile(r"\bthan (?:most|you|your|any|anyone|anybody|everyone|everybody|every|other|others|people|all|half)\b")


def says_it_is_asked(text: str) -> bool:
    """Does the line itself say no more than that the person asks, guesses or hopes?"""
    m = _LINE_ASKS.search(" ".join(card_facts.words(text)))
    return not re.search(r"\b(?:and|but|then|so)\b", m[1]) if m else text.rstrip().endswith("?")


def campaign_refusal(text: str, facts: Facts) -> str:
    if facts.must_contain and not _has(facts.must_contain, text):
        return HOOK_MUST_CONTAIN
    c = facts.campaign
    if c is None:
        return ""
    if any(not _has(p, text) for p in c.must):
        return "wording_must"
    if any(_has(p, text) for p in c.never):
        return "wording_never"
    big = exaggerations(text)
    if not c.filled:
        return "exaggeration" if big else ""
    if any(_has(p, text) for p in c.products):
        allowed = "\n".join((*c.must, facts.brief))
        if big - exaggerations(allowed):
            return "exaggeration"
        if card_facts.numbers(text) - card_facts.numbers(allowed):
            return "product_number"
    return ""


def _title_names(title: str, text: str) -> list[str]:
    """The parts of a title that are a name and not a statement (HS2 b)."""
    out = []
    for part in _TITLE_SPLIT.split(title):
        ws = part.split()
        if not 1 <= len(ws) <= 6 or _EVENT_TOLD.search(_flat(part)):
            continue
        if any(not w[0].isupper() and not w[0].isdigit() and w.lower() not in _SMALL_WORDS for w in ws) or not ws[0][0].isupper():
            continue
        if " ".join(ws) in " ".join(text.split()):       # written the same way
            out.append(" ".join(ws))
    return out


def without_names(text: str, facts: Facts) -> str:
    """The line without the sourced names that stand in it whole and word for word: a word inside "Neon Tears" is no event.
    A name of one word must also be written as its source writes it."""
    sourced = [*facts.names, facts.channel, *(facts.campaign.products if facts.campaign else ()), *_title_names(facts.title, text)]
    for name in sorted({" ".join(str(n).split()) for n in sourced} - {""}, key=lambda n: (-len(n), n)):
        parts = [re.escape(p) for p in name.split()]
        text = re.sub(r"(?<!\w)" + r"\s+".join(parts) + r"(?!\w)", " , ", text, flags=re.I if len(parts) > 1 else 0)
    return text


def content_refusal(text: str, facts: Facts, basis: str = "") -> str:
    """HS2 (a) to (d)."""
    source = f"{facts.said}\n{basis}" if facts.seen else facts.said
    if contains_meta_leak(text):
        return "meta_leak"
    spoken = set(card_facts.words(facts.said))
    if card_facts._PAY_PER_VIEWS.search(text) or any(
            not {m[0].lower(), m[1].lower()} & spoken for m in card_facts._CAMPAIGN.finditer(text)):
        return "campaign_talk"
    if accuses(text):
        return "accusation"
    if set(events_in(without_names(text, facts))) - set(events_in(source)):
        return "event_not_in_clip"
    if _COMPARES.search(_flat(text)) and "than" not in spoken:
        return "comparison_not_in_clip"
    known = set().union(*(card_facts.numbers(t) | card_facts.numbers(_SPLIT_UNIT.sub(r"\1\2", t))
                          for t in (facts.said, facts.title, facts.channel, facts.brief, basis if facts.seen else "")))
    return "number_not_in_clip" if card_facts.numbers(text) - known else ""


# HS23: exact introductions that trigger automatic quoting (longest first).
_HS23_INTROS = (
    "made-up name",
    "made-up word",
    "stage name",
    "fake name",
    "code name",
    "pen name",
    "pet name",
    "nickname",
    "codename",
    "alias",
)
_HS23_INTRO_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(p) for p in _HS23_INTROS) + r")\b",
    re.I,
)
_HS23_PREPS = frozenset(
    "in on at to for of with by from about into onto over under after before during without through around against "
    "between among until till since despite via per like unlike as than near off out up down across along behind "
    "below beneath beside beyond inside outside toward towards upon within throughout above past mid".split()
)
_HS23_CONJS = frozenset(
    "and or but nor yet so because while when whenever where whereas if unless although though whether even "
    "that which who whom whose".split()
)
_HS23_ARTICLES = frozenset(("a", "an", "the"))
_HS23_PRONOUNS = frozenset(
    "i me my mine myself you your yours yourself yourselves he him his himself she her hers herself it its itself "
    "we us our ours ourselves they them their theirs themselves this that these those who whom whose which what "
    "someone somebody something anyone anybody anything everyone everybody everything no none nobody nothing one "
    "oneself each either neither both all some any many much few several other another others".split()
)
_HS23_CLAUSE_VERBS = frozenset(
    "is are was were be been being has have had does do did will would can could should shall may might must "
    "gets got goes went makes made takes took gives gave wins won loses lost beats beat breaks broke runs ran "
    "says said tells told shows showed finds found leaves left turns turned keeps kept comes came tries tried "
    "calls called lands landed hits hit steals stole writes wrote sells sold buys bought drops dropped pulls pulled "
    "pushes pushed jumps jumped falls fell starts started stops stopped ends ended becomes became seems seemed "
    "looks looked feels felt sounds sounded means meant needs needed wants wanted likes liked loves loved hates "
    "hated knows knew thinks thought believes believed fails failed succeeds succeeded survives survived escapes "
    "escaped dies died lives lived stays stayed waits waited walks walked talks talked speaks spoke laughs laughed "
    "cries cried screams screamed yells yelled sings sang dances danced eats ate drinks drank cooks cooked drives "
    "drove flies flew swims swam climbs climbed throws threw catches caught kicks kicked punches punched shoots "
    "shot scores scored misses missed passes passed blocks blocked saves saved hides hid opens opened closes closed "
    "fixes fixed ruins ruined destroys destroyed helps helped hurts hurt kills killed arrests arrested sues sued "
    "fires fired quits quit retires retired bans banned marries married roasts roasted reveals revealed admits "
    "admitted explains explained proves proved defends defended claims claimed shocks shocked stuns stunned "
    "refuses refused forgets forgot remembers remembered builds built creates created invents invented learns "
    "learned teaches taught plays played fights fought tops topped clears cleared chases chased owns owned uses "
    "used picks picked".split()
)
_HS23_NON_START = (
    _HS23_PREPS
    | _HS23_CONJS
    | _HS23_ARTICLES
    | _HS23_PRONOUNS
    | _HS23_CLAUSE_VERBS
    | frozenset(
        "not never still just only ever back again more most here there now then today tonight tomorrow yesterday "
        "forever once twice already always often soon later first last next actually really literally directly "
        "immediately suddenly quickly slowly loudly softly perfectly unanimously publicly privately officially "
        "unofficially originally previously formerly currently recently finally eventually accidentally mistakenly "
        "wrongly rightly falsely truly barely nearly almost mostly partly simply basically apparently supposedly "
        "allegedly reportedly famously infamously ironically jokingly playfully affectionately lovingly mockingly "
        "sarcastically casually commonly widely universally popularly locally globally internationally nationally "
        "briefly shortly long away home early late".split()
    )
)
_HS23_STOP = _HS23_PREPS | _HS23_CONJS
_HS23_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:[-'\u2019][A-Za-z0-9]+)*")
_HS23_OPEN_QUOTES = frozenset(('"', "'", "\u201c", "\u201d", "\u2018", "\u2019"))


def _cap_word(word: str) -> str:
    """Capitalize the start of each word (and hyphenated part) while keeping existing internal capitals (e.g. MVP, McLovin)."""
    return "-".join((p[0].upper() + p[1:]) if p else p for p in word.split("-"))


def quote_named_phrase(text: str) -> str:
    """HS23: put a made-up name, nickname, alias, or made-up word introduced by one of the HS23 phrases (1 to 3 words
    followed by end of text, punctuation, a preposition, a conjunction, or a verb) in quotation marks with each word
    starting with a capital. Plain `name`, `title`, `word`, `phrase`, `label` never trigger; text already containing
    quotation marks is never changed; in doubt, return unchanged."""
    if not text or any(q in text for q in ('"', "\u201c", "\u201d")):
        return text
    out: list[str] = []
    cursor = 0
    for m in _HS23_INTRO_RE.finditer(text):
        if m.start() < cursor:
            continue
        # Must be followed by plain whitespace (not punctuation).
        pos = m.end()
        if pos >= len(text) or not text[pos].isspace():
            continue
        ws_end = pos
        while ws_end < len(text) and text[ws_end].isspace():
            ws_end += 1
        if ws_end >= len(text) or text[ws_end] in _HS23_OPEN_QUOTES:
            continue

        # Collect 1 to 3 words before a preposition, conjunction, punctuation, emoji, or clause verb.
        words: list[tuple[int, int, str]] = []
        scan = ws_end
        too_many = False
        while scan < len(text):
            wm = _HS23_WORD_RE.match(text, scan)
            if not wm:
                break
            tok = wm.group(0)
            low = tok.lower()
            if not words:
                if low in _HS23_NON_START:
                    break
            else:
                if low in _HS23_STOP:
                    break
                if tok[0].islower() and low in _HS23_CLAUSE_VERBS:
                    break
                if len(words) >= 3:
                    too_many = True
                    break
            words.append((wm.start(), wm.end(), tok))
            scan = wm.end()
            # Peek past whitespace; punctuation or emoji ends the phrase cleanly.
            nxt = scan
            while nxt < len(text) and text[nxt].isspace():
                nxt += 1
            if nxt == scan or nxt >= len(text):
                break
            scan = nxt

        if not words or too_many:
            continue
        phrase_start = words[0][0]
        phrase_end = words[-1][1]
        if not any(ch.isalpha() for _, _, tok in words for ch in tok):
            continue
        if phrase_end < len(text) and text[phrase_end] in _HS23_OPEN_QUOTES:
            continue
        formatted = " ".join(_cap_word(tok) for _, _, tok in words)
        out.append(text[cursor:phrase_start])
        out.append(f'"{formatted}"')
        cursor = phrase_end
    if not out:
        return text
    out.append(text[cursor:])
    return "".join(out)


def quote_if_fits(
    text: str,
    emoji: Sequence[str] = (),
    *,
    size: int | None = None,
    rows: int | None = None,
    center_y: int | None = None,
) -> str:
    """Apply `quote_named_phrase` only if adding quotation marks still passes headline word, size, and line limits
    (HS23); otherwise return the unquoted text unchanged."""
    quoted = quote_named_phrase(text)
    if quoted == text:
        return text
    if not _size_refusal(text) and _size_refusal(quoted):
        return text
    try:
        from . import cards, places

        cy = int(center_y or cards.HOOK_CENTER_Y)
        n_em = len(emoji)
        orig_geo = cards.hook_layout(text, cy, size, rows, n_em)
        new_geo = cards.hook_layout(quoted, cy, size, rows, n_em)
        if new_geo["w"] > cards.HOOK_MAX_W:
            return text
        if len(new_geo["lines"]) > 3:
            return text
        if len(new_geo["lines"]) > 2 and len(orig_geo["lines"]) <= 2:
            return text
        if rows is not None and len(new_geo["lines"]) > int(rows):
            return text
        if size is not None and new_geo["size"] < int(size):
            return text
        if new_geo["size"] < int(cards.HOOK_SIZE * 0.6):
            return text
        orig_in_v = orig_geo["top"] >= places.TOP and orig_geo["bottom"] <= places.BOTTOM
        if orig_in_v and (new_geo["top"] < places.TOP or new_geo["bottom"] > places.BOTTOM):
            return text
        orig_in_h = all(b[0] >= places.SIDE and b[2] <= 1080 - places.SIDE for b in orig_geo["labels"])
        if orig_in_h and any(b[0] < places.SIDE or b[2] > 1080 - places.SIDE for b in new_geo["labels"]):
            return text
    except Exception:  # noqa: BLE001 - if layout cannot be measured, keep unquoted rather than risk overflow
        return text
    return quoted


def clean(text: object) -> tuple[str, list[str]]:
    """(one clean line, its emoji)."""
    plain, emoji = split_emoji(text)
    plain = plain.translate({0x2019: "'", 0x2018: "'", 0x201c: '"', 0x201d: '"'})
    t = clean_overlay_text(plain)
    t = "".join(c for c in t if c.isalnum() or c.isspace() or unicodedata.category(c)[0] == "M" or c in "'\"?!.,$€£¥%&:-+/()°*")
    t = re.sub(r"\s+", " ", t).strip(" -,:;/")
    t = (t[:-1] if t.endswith(".") and not t.endswith("..") else t).strip()
    # The cleaning takes quotation marks off both ends. That is right for a line that stands in them as a whole, but words
    # quoted at one end of the line keep their pair.
    raw = plain.strip(" .")
    if t and raw:
        whole = raw[0] in "'\"" and raw[-1] == raw[0] and raw.count(raw[0]) == 2
        if not whole:
            t = (raw[0] if raw[0] in "'\"" and t[0] != raw[0] else "") + t + (raw[-1] if raw[-1] in "'\"" and t[-1] != raw[-1] else "")
    return quote_if_fits(t, emoji), emoji


def _size_refusal(text: str) -> str:
    n = _count(text)
    return "too_short" if n < MIN_WORDS else "too_long" if n > MAX_WORDS else "link" if _LINK.search(text) else ""


def judge(raw: Any, facts: Facts) -> tuple[dict | None, str]:
    """(the headline, '') or (None, why it is refused) for one answer of the writer: {text, who, basis}."""
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) for k in ("text", "who", "basis")):
        return None, "no_basis"
    text, emoji = clean(raw["text"])
    who, basis = clean_overlay_text(raw["who"]), clean_overlay_text(raw["basis"])
    why = _size_refusal(text)
    if not why and not _has(who, text):
        why = "no_who"
    if not why:
        quote = card_facts.words(basis)
        ok = basis if facts.seen else (
            len(quote) >= card_facts.PROOF_MIN_WORDS and card_facts._stands_in(quote, card_facts.words(facts.said)))
        why = "" if ok else "no_basis"
    why = why or content_refusal(text, facts, basis) or campaign_refusal(text, facts)
    if not why and facts.campaign and not facts.campaign.filled and not (facts.seen and not facts.said.strip()):
        why = "campaign_not_filled"
    return (None, why) if why else ({"text": text, "emoji": emoji, "who": who, "basis": basis, "source": "model"}, "")


_FILLER_START_RE = re.compile(r"^(?:(?:u+m+|u+h+)(?![\w'-])[\s,.\u2026-]*|(?:e+r+m*|h+m+|a+h+)\s*[,.\u2026-]+\s*)+", re.I)


def without_filler_start(quote: str) -> str:
    """The quote without the "Um," or "Uh" a speaker began with. A quote of nothing else stays as it is."""
    rest = _FILLER_START_RE.sub("", quote).strip()
    return rest if any(c.isalnum() for c in rest) else quote


def quotes_of(raw: Any, words: Sequence[dict], facts: Facts) -> tuple[list[dict], str]:
    """(those of the writer's quotes that may stand as a headline, in quotation marks, why there are none): whole sentences
    of the finished cut, word for word."""
    only_campaign = False
    out: list[dict] = []
    sentences = [card_facts.words(plain_text(s.words)) for s in sentences_of(list(words))]
    for text in raw if isinstance(raw, list) else []:
        text = re.sub(r'["\u201c\u201d]', "", clean(text)[0]).strip()
        shown = without_filler_start(text)
        if _size_refusal(shown) or not _whole_sentences(card_facts.words(text), sentences) or content_refusal(text, facts):
            continue
        if campaign_refusal(text, facts):
            only_campaign = True
            continue
        out.append({"text": f"\u201c{shown[0].upper()}{shown[1:]}\u201d", "emoji": [], "who": "", "basis": text, "source": "quote"})
    return out, "" if out else CAMPAIGN if only_campaign else NONE


def _whole_sentences(quote: Sequence[str], sentences: Sequence[Sequence[str]]) -> bool:
    """Is it one sentence of the clip, or several in a row, from the first word to the last?"""
    for a in range(len(sentences)):
        got: list[str] = []
        for s in sentences[a:]:
            got += s
            if got == list(quote):
                return bool(got)
            if len(got) >= len(quote):
                break
    return False


def ready_made(line: object, facts: Facts) -> tuple[dict | None, str]:
    """One of our ready-made lines for a clip without speech, under the same checks."""
    text, emoji = clean(line)
    if _size_refusal(text) or content_refusal(text, facts):
        return None, NONE
    why = campaign_refusal(text, facts)
    if why == HOOK_MUST_CONTAIN:
        return None, why
    if why or (facts.campaign and not facts.campaign.filled):
        return None, CAMPAIGN
    return {"text": text, "emoji": emoji, "who": "", "basis": "", "source": "ready_made"}, ""


def ready_made_all(lines: dict[str, str], facts: Facts) -> tuple[dict[str, dict], str]:
    got = {a: ready_made(t, facts) for a, t in lines.items()}
    ok = {a: h for a, (h, _) in got.items() if h}
    if ok:
        return ok, ""
    said = {w for _, w in got.values()}
    return ok, next((w for w in (CAMPAIGN, HOOK_MUST_CONTAIN) if w in said), NONE)


_CAMPAIGN_REASONS = ("wording_must", "wording_never", "exaggeration", "product_number", "campaign_not_filled", HOOK_MUST_CONTAIN)


# ---------------------------------------------------------------------------
# The check: a second call that holds every line against the words, or the frames, of the finished clip.

NOT_CHECKED = "not_checked"
CHECK_FRAMES = 12
PULL_MIN = 4.0               # a line or a quote with less is weak and never shown
PULL_SURE = 6.0              # a line of the first round with this much, or an odd one, needs no second round
CONTEXT_S = 30.0

_LINE_PROPS: dict[str, Any] = {
    "index": {"type": "integer"},
    "claim": {"type": "string", "description": "who does what, according to the headline, in plain words"},
    "proof": {"type": "array", "items": {"type": "string"}, "description": "the exact words, copied from the transcript, that prove it"},
    "key": {"type": "string", "description": "the one quote of proof that carries the boldest part of the line; empty only if the frames alone prove it"},
    "against": {"type": "array", "items": {"type": "string"}, "description": "exact words from the transcript that contradict or weaken it, or an empty list"},
    "misheard": {"type": "string", "description": "the words of the headline that rest on a name the transcript probably heard wrong, or empty"},
    "named": {"type": "string", "description": "the name of a person that the line uses, or empty"},
    "named_right": {"type": "boolean", "description": "that very person is certainly the one who does it; true when named is empty"},
}
_FRAME_PROPS: dict[str, Any] = {
    "shown_in": {"type": "array", "items": {"type": "integer"}, "description": "numbers of the frames that show it"},
    "wrong_in": {"type": "array", "items": {"type": "integer"}, "description": "numbers of the frames in which the line is not so, or an empty list"},
    "never_seen": {"type": "string", "description": "the part of the line that no frame shows, or empty"},
}
_VERDICT_PROPS: dict[str, Any] = {
    "verdict": {"type": "string", "enum": ["true", "bent", "false"]},
    "clear": {"type": "boolean", "description": "plain speech that a stranger with the sound off understands at once"},
    "complete": {"type": "boolean", "description": "the line is a complete thought by itself"},
    "odd": {"type": "boolean", "description": "somebody who knows neither the person nor the topic gets it in one second and finds it odd or funny"},
    "pull": {"type": "number", "description": "0 to 10: how much a stranger who scrolls wants to see the clip after reading it"},
}


def check_schema(frames: bool, things: Sequence[str] = ()) -> dict[str, Any]:
    props = {**_LINE_PROPS, **(_FRAME_PROPS if frames else {}), **_VERDICT_PROPS}
    out: dict[str, Any] = {"lines": {"type": "array", "items": {"type": "object", "properties": props, "required": list(props)}}}
    if frames:
        out = {"frames": {"type": "array", "items": {"type": "string"},
                          "description": "for each frame in order: the place, the ground and what is going on, in a few words"}, **out}
    out = {"person": {"type": "string", "description": "the name of the person the clip is about, copied from the title, the channel or the "
                      "campaign, or empty"}, **out}
    if things:
        out["about"] = {"type": "array", "items": {"type": "string", "enum": list(things)}, "description": "at most two, usually none"}
    return {"type": "object", "properties": out, "required": [k for k in out if k != "about"]}


def check_prompt(texts: Sequence[str], *, said: str, before: str, after: str, title: str, brief: str, frames: int = 0,
                 things: Sequence[str] = (), channel: str = "", products: Sequence[str] = ()) -> str:
    """`said`: the words of the finished clip, one line per turn; `before`, `after`: the source around it."""
    pictures = (
        f"The {frames} attached images are frames of the clip, spread evenly from its first to its last moment, in time order; "
        "frame 1 is the start. First describe every frame by itself (frames).\n" if frames else "")
    return (
        "You check the headlines of one short clip. Each is a label that stands on the screen for the whole clip. The writer wanted "
        "attention, and some lines get the facts wrong: find out which. An absurd or exaggerated TONE is wanted and never a "
        "fault. The FACT must hold.\n"
        f"{pictures}Video title: {title or 'unknown'}\nChannel: {channel or 'unknown'}\nCampaign brief: {brief or 'none'}\n"
        f"Paid for: {', '.join(products) or 'nothing'}\n\n"
        f"=== Before the clip (context only) ===\n{before or '(nothing)'}\n\n=== The clip, every word ===\n{said or '(no speech)'}\n\n"
        f"=== After the clip (context only) ===\n{after or '(nothing)'}\n\n"
        "A machine made the transcript. A new line is probably another speaker, but it may miss a change of speaker or put it in the "
        "wrong place: a question and its answer come from two people. It also mishears names.\n\n"
        "=== Lines ===\n" + "\n".join(f"[{k}] {t}" for k, t in enumerate(texts))
        + "\n\nperson: the name of the person whom this clip is about, copied from the title, the channel or the paid names above. Only if that "
        "text itself makes this person the subject (the title names them, it is their own channel, or the campaign pays for them), it is the name of a person "
        "and not of a show, team, game, company or place, and it is certain that this is the one who does or says what the clip shows. The host or asker is not "
        "the person when somebody else tells the story. Never from a face or a voice. If the title names one person and one person is plainly the subject "
        "of the clip, that is enough. When several could be meant and nothing tells who is who: empty.\n\n"
        "For each line, in this order, short:\n"
        "claim: who does what, if the line is taken at its word. Mind the verb and the person: 'refuses' means that they say no, 'teaches' "
        "that they really show how. If it gives somebody a job or a role, add where that is said, written or plainly done; else add 'role guessed'.\n"
        "proof: the words of the transcript that prove exactly that claim about that person, copied letter by letter and in one piece, at least 3 "
        "words each, at least one from the clip itself. Words that are only near the topic are no proof. A question or a guess proves only that the person asks or guesses, not that it is so. A "
        "name or nickname proves no job ('Coach RAC' need not be a coach); a job, a role, a tie between people or a disability that is only "
        "guessed from looks is not proven, nor is a claim about the viewer ('harder than you ever did'): the line is then bent at best. None: an empty list.\n"
        "key: the one quote of proof without which the line falls: it carries the boldest part, stands in the clip itself, and is STATED by the speaker. "
        "What is only asked ('does it just kill you?'), guessed or hoped is not stated: if the boldest part rests on such words, the line is bent."
        + (" Empty if the frames alone show that part." if frames else "") + "\n"
        "against: now try to prove the line WRONG. Copy words after which a viewer would say 'so the headline is wrong': the opposite, "
        "a maybe, a condition, something taken back, somebody else, a wish, a plan, an example, a joke, another time, a number of something "
        "else, two things tied together that have nothing to do with each other. Words that only add what a short line leaves out are "
        "not against it. None: an empty list.\n"
        "(A line in quotation marks is what the person says. Against it are words that show a joke, a quote of somebody else, a question, or "
        "that it is taken back.)\n"
        "misheard: words of the line that rest on a name (brand, person, product, song, place) which was probably heard wrong, because it "
        "makes no sense there or sounds like a known name that would ('pork bun' for the company Porkbun). Names from the title or the channel are heard right. Else empty.\n"
        "named, named_right: the name of a person that the line uses, or empty; and whether that very person is certainly the one who does what the line "
        "says. Somebody else on the screen, or unsure: false.\n"
        + ("shown_in: the frames that show what the line tells. wrong_in: the frames in which a viewer sees that it is not so. A place, "
           "a state or a thing given for the whole clip must hold in every frame; one single event is enough when it is clearly seen in "
           "one frame, the others are then not wrong. never_seen: a part of the line that no frame shows and no word says; names from the "
           "title or the brief need not be seen. For a line about the pictures proof may be empty.\n" if frames else "")
        + "verdict: true only if the claim holds for a fair viewer of the whole clip, with proof and nothing against it. bent: it "
        "leaves out or turns something that matters. false: it is not so. In doubt, bent.\n"
        "clear: read the line alone, as a stranger with the sound off. True only if you know at once what is meant AND a person would say "
        "this sentence to a friend. False for phrases of the transcript patched together, a stiff or twisted sentence, a word that points to nothing "
        "('draws the line at a piece'), a name only insiders know ('Silicon Florist blogger'; the name you gave as person is always fine), a term of the trade ('a "
        "dissociative element'), and the tone of a report ('marks', 'tracks', 'connects with'). Odd content is fine, odd wording is not.\n"
        "complete: somebody does something, with nothing missing before or after ('What this actor leaves behind for work' is not).\n"
        "odd: a stranger to the person and the topic finds it odd or funny: one clash, loud or quiet, as in 'Butcher tells his "
        "customers to eat less meat'. False for what anybody does and nobody wonders about.\n"
        "pull: 0 to 10, apart from the truth: 9 is absurd, a stranger must see it; 5 is mildly interesting; 2 is a flat description, a topic, "
        "or a line one has to read twice.\n"
        + ("about: at most two names from the given list, only for a thing that the whole clip is really about, in the literal sense. Not "
           "for a comparison, a figure of speech or a mention. Usually an empty list.\n" if things else "")
        + "Return one entry per line with its index copied exactly."
    )


def _strings(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return [v.strip() for v in value if v.strip()]


def verdicts(answer: Any, count: int, said: str, around: str, frames: int = 0, *, lines: Sequence[str] = (),
             sentences: Sequence[str] = (), facts: Facts | None = None) -> list[dict]:
    """The answer of the check for each of `count` lines: {why, claim, proof, against, misheard, verdict, pull, ...}. `why` is
    empty only when the line may be shown (HS2). The code looks the quotes up; an answer that cannot be read lets no line
    through. `lines`: the texts that were checked, `sentences`: those of the finished cut, with their marks."""
    out: list[dict] = [{"why": NOT_CHECKED} for _ in range(count)]
    facts = facts or Facts(said=said)
    person = known_person(answer.get("person"), facts) if isinstance(answer, dict) else ""
    entries = answer.get("lines") if isinstance(answer, dict) else None
    seen: set[int] = set()
    for e in entries if isinstance(entries, list) else []:
        k = e.get("index") if isinstance(e, dict) else None
        if not isinstance(k, int) or isinstance(k, bool) or not 0 <= k < count:
            continue
        if k in seen:                       # two answers for one line: neither counts
            out[k] = {"why": NOT_CHECKED}
            continue
        seen.add(k)
        proof, against = _strings(e.get("proof")), _strings(e.get("against"))
        misheard, verdict, pull = e.get("misheard"), e.get("verdict"), e.get("pull")
        shown, wrong, never = e.get("shown_in", []), e.get("wrong_in", []), e.get("never_seen", "")
        key, named = e.get("key"), e.get("named")
        if (proof is None or against is None or not isinstance(misheard, str) or not isinstance(key, str) or not isinstance(named, str)
                or not isinstance(e.get("named_right"), bool) or verdict not in ("true", "bent", "false")
                or not isinstance(pull, (int, float)) or isinstance(pull, bool) or not math.isfinite(pull)
                or not isinstance(e.get("clear"), bool) or not isinstance(e.get("odd"), bool)
                or (frames and not (isinstance(shown, list) and isinstance(wrong, list) and isinstance(never, str)))):
            continue
        shown = sorted({n for n in shown if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= frames}) if frames else []
        key, named = key.strip(), named.strip()
        if person and (_has(misheard, person) or _has(person, misheard)):
            misheard = ""
        rec = {"claim": str(e.get("claim") or "").strip(), "proof": proof, "key": key, "against": against, "misheard": misheard.strip(), "named": named,
               "verdict": verdict, "clear": e["clear"], "complete": e.get("complete") is True, "odd": e["odd"],
               "pull": max(0.0, min(10.0, float(pull)))}
        if frames:
            rec |= {"shown_in": shown, "wrong_in": wrong, "never_seen": never.strip()}
        in_clip = [_stands(q, said) and len(card_facts.words(q)) >= card_facts.PROOF_MIN_WORDS for q in proof]
        text = lines[k] if k < len(lines) else ""
        free = says_it_is_asked(text) or text.startswith("\u201c")
        ours = [q for q, ok in zip(proof, in_clip) if ok]
        asked = not free and ((key and is_asked(key, sentences)) or (ours and all(is_asked(q, sentences) for q in ours)))
        rec["why"] = (
            "misheard_name" if rec["misheard"]
            else "name_not_known" if named and not any(_has(named, t) for t in (*facts.named_by, said, facts.brief))
            else "wrong_name" if named and not e["named_right"]
            else "only_asked" if asked
            else verdict if verdict != "true"
            else "contradicted" if against
            else "not_in_frames" if frames and (wrong or rec["never_seen"])
            else "proof_not_in_clip" if not all(ok or _stands(q, said) or _stands(q, around) for ok, q in zip(in_clip, proof))
            else "proof_not_in_clip" if key and not (_stands(key, said) and len(card_facts.words(key)) >= card_facts.PROOF_MIN_WORDS)
            else "no_proof" if not (any(in_clip) and key) and not shown
            else "not_clear" if not rec["clear"] else "not_complete" if not rec["complete"]
            else "weak" if rec["pull"] < PULL_MIN else "")
        out[k] = rec
    return out


def _stands(quote: str, text: str) -> bool:
    part = card_facts.words(quote)
    return bool(part) and card_facts._stands_in(part, card_facts.words(text))


def things_named(answer: Any, things: Sequence[str]) -> list[str]:
    got = answer.get("about") if isinstance(answer, dict) else None
    return list(dict.fromkeys(t for t in got if t in things))[:2] if isinstance(got, list) else []


@dataclass
class Settled:
    """The headline of a clip, by the angle it was written for, or why there is none."""

    records: dict[str, dict]
    why: str = ""
    checked: list[dict] = field(default_factory=list)      # every line that was written, with its answer
    about: list[str] = field(default_factory=list)
    person: str = ""                                       # the known person the clip is about


def settle(write: Callable[[list[dict]], Any], check: Callable[[list[str]], tuple],
           archetypes: Iterable[str], words: Sequence[dict], facts: Facts, conflict=lambda _text: False,
           *, mask_swears: bool = True) -> Settled:
    """HS2: write, check, and once more with the reasons if nothing strong came; then a quote. `write(refused lines)` gives {angle: line, "quotes":
    [...]}; `check(texts)` gives (an answer per text as from `verdicts`, what the clip is about, the known person it is about)."""
    order = list(archetypes)
    checked: list[dict] = []
    about: list[str] = []
    person = ""

    def rank(h: dict) -> tuple:
        return (not person or _has(person, h["text"]), h["odd"], h["pull"])

    quotes: dict[str, dict] = {}
    good: list[tuple[str, dict]] = []                      # the lines of both rounds that may be shown
    quote_why = NONE
    campaign_only = False
    not_filled = bool(facts.campaign and not facts.campaign.filled and facts.said.strip())
    for attempt in (1, 2):
        answer = write([c for c in checked if c["source"] == "model"])
        answer = answer if isinstance(answer, dict) else {}
        lines: list[tuple[str, dict]] = []
        for a in order:
            if a not in answer:
                continue
            h, why = judge(answer[a], facts)
            if h and conflict(h["text"]):
                h, why = None, "reference_hook"
            if h:
                lines.append((a, h))
            else:
                raw = answer[a] if isinstance(answer[a], dict) else {}
                checked.append({"text": str(raw.get("text") or "")[:200], "angle": a, "source": "model", "why": why})
        fresh, why = quotes_of(answer.get("quotes"), words, facts)
        campaign_only |= why == CAMPAIGN
        fresh = [q for q in fresh if q["text"] not in quotes and not conflict(q["text"])]
        texts = [h["text"] for _, h in lines] + [q["text"] for q in fresh]
        if texts:
            got, named, *who = check(texts)
            about = about or named
            person = person or (who[0] if who else "")
            for (a, h), v in zip(lines, got):
                checked.append({"text": h["text"], "angle": a, "source": "model", **v})
                h |= {k: x for k, x in v.items() if k in ("claim", "proof", "key", "against", "shown_in", "named", "odd", "pull")}
            for q, v in zip(fresh, got[len(lines):]):
                checked.append({"text": q["text"], "angle": "", "source": "quote", **v})
                quotes[q["text"]] = {**q, "why": v["why"], **{k: x for k, x in v.items() if k in ("claim", "proof", "key", "against", "named", "odd", "pull")}}
            good += [(a, h) for (a, h), v in zip(lines, got) if not v["why"]]
            if any(rank(h)[0] and (h["odd"] or h["pull"] >= PULL_SURE) for _, h in good):
                break
            if person:                                     # told to the writer: what was missing was the name
                for c in checked:
                    if c["source"] == "model" and c["why"] in ("", "weak") and not _has(person, c["text"]):
                        c["leaves_out"] = person
        if not_filled and any(not q["why"] for q in quotes.values()):     # nothing but a quote is allowed, and there is one
            break
    keep = tuple(facts.campaign.must if facts.campaign else ()) + ((facts.must_contain,) if facts.must_contain else ())
    usable = [q for q in quotes.values() if not q["why"]]
    if good:
        best = max(good, key=lambda ah: rank(ah[1]))
        a, h = mild_words.pick_clean_variant(good, lambda ah: ah[1]["text"], best, rank=lambda ah: rank(ah[1]),
                                             mask_swears=mask_swears, keep_exact=keep)
        if mild_words.mostly_masked(h["text"], mask_swears=mask_swears, keep_exact=keep) and usable:
            clean_q = [q for q in usable if not mild_words.has_masked_word(q["text"], mask_swears=mask_swears, keep_exact=keep)]
            if clean_q:
                q = dict(max(clean_q, key=lambda q: q["pull"]))
                q.pop("why", None)
                return Settled({(order or ["quote"])[0]: q}, "", checked, about, person)
        h = {**h, "text": mild_words.mask_text(h["text"], mask_swears=mask_swears, keep_exact=keep)}
        return Settled({a: h}, "", checked, about, person)
    if usable:
        best_q = max(usable, key=lambda q: q["pull"])
        q = dict(mild_words.pick_clean_variant(usable, lambda q: q["text"], best_q, rank=lambda q: q["pull"],
                                               mask_swears=mask_swears, keep_exact=keep))
        q.pop("why", None)
        q["text"] = mild_words.mask_text(q["text"], mask_swears=mask_swears, keep_exact=keep)
        return Settled({(order or ["quote"])[0]: q}, "", checked, about, person)
    if not quotes and (campaign_only or any(c["why"] in _CAMPAIGN_REASONS for c in checked)):
        quote_why = CAMPAIGN
    return Settled({}, quote_why, checked, about, person)


# ---------------------------------------------------------------------------
# Closed-list required on-screen hook selection (docs/INVARIANTS.md, HS24).


def pick_required_schema(count: int) -> dict[str, Any]:
    """JSON schema for picking one true verbatim line from a campaign's closed hook list."""
    hi = max(0, int(count) - 1)
    return {
        "type": "object",
        "properties": {
            "lines": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "index": {"type": "integer", "minimum": 0, "maximum": hi},
                        "true_for_clip": {"type": "boolean"},
                        "proof": {"type": "array", "items": {"type": "string"}},
                        "against": {"type": "array", "items": {"type": "string"}},
                        "fit": {"type": "number", "minimum": 0, "maximum": 10},
                    },
                    "required": ["index", "true_for_clip", "proof", "against", "fit"],
                    "additionalProperties": False,
                },
            },
            "chosen": {"type": ["integer", "null"], "minimum": 0, "maximum": hi},
        },
        "required": ["lines", "chosen"],
        "additionalProperties": False,
    }


def pick_required_prompt(
    choices: Sequence[str],
    *,
    said: str,
    before: str = "",
    after: str = "",
    title: str = "",
    brief: str = "",
    frames: int = 0,
    channel: str = "",
) -> str:
    """Prompt asking the model to judge each allowed hook line against this clip and choose one true line or null."""
    numbered = "\n".join(f"[{idx}] {line}" for idx, line in enumerate(choices))
    frame_note = (
        f"You are also given {frames} sampled frames from the finished clip. "
        if frames else ""
    )
    return (
        "This campaign allows ONLY one of the exact on-screen hook lines listed below. "
        "Do not rewrite or invent a line.\n"
        f"{frame_note}Read the transcript and context of this clip carefully, then judge EVERY line in the list.\n"
        f"Video title: {title or 'unknown'}\nChannel: {channel or 'unknown'}\nCampaign brief: {brief or 'none'}\n\n"
        f"=== Allowed hook lines ===\n{numbered}\n\n"
        f"=== Before the clip (context only, NOT in the clip) ===\n{before or '(nothing)'}\n\n"
        f"=== The clip, every word ===\n{said or '(no speech)'}\n\n"
        f"=== After the clip (context only, NOT in the clip) ===\n{after or '(nothing)'}\n\n"
        "For each line return: index, true_for_clip (true ONLY if every claim and event in that line actually holds "
        "for this clip; false if it names an event that does not happen in this clip, such as a room search when "
        "there is no room search), proof (exact short quotes or facts from the clip, frames or brief that prove it), "
        "against (facts from the clip or missing events that contradict it, empty list when true), and fit (0 to 10).\n"
        "Set chosen to the integer index of the single best line with true_for_clip = true and against = []. "
        "If NONE of the allowed lines is true for this clip, set chosen to null. Never guess or force a false line."
    )


def parse_required_choice(
    answer: Any,
    choices: Sequence[str],
) -> tuple[dict[str, Any] | None, str, list[dict[str, Any]]]:
    """Validate the model's closed-list choice. Never alters the chosen string; returns (record, '', checked) or (None, REQUIRED_HOOK_NONE, checked)."""
    lines = [str(c) for c in choices if str(c).strip()]
    if not lines or not isinstance(answer, dict):
        return None, REQUIRED_HOOK_NONE, []
    raw_entries = answer.get("lines") if isinstance(answer.get("lines"), list) else []
    by_idx: dict[int, dict[str, Any]] = {}
    checked: list[dict[str, Any]] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        idx = item.get("index")
        if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < len(lines)):
            continue
        true_ok = item.get("true_for_clip") is True
        proof = [str(x).strip() for x in (item.get("proof") or []) if str(x).strip()] if isinstance(item.get("proof"), list) else []
        against = [str(x).strip() for x in (item.get("against") or []) if str(x).strip()] if isinstance(item.get("against"), list) else []
        try:
            fit = max(0.0, min(10.0, float(item.get("fit", 0.0))))
        except (TypeError, ValueError):
            fit = 0.0
        why = ""
        if not true_ok:
            why = "not_true_for_clip"
        elif against:
            why = "contradicted"
        elif not proof:
            why = "no_proof"
        entry = {
            "index": idx,
            "text": lines[idx],
            "source": "required_hook",
            "true_for_clip": true_ok,
            "proof": proof,
            "against": against,
            "fit": fit,
            "why": why,
        }
        by_idx[idx] = entry
        checked.append(entry)

    chosen = answer.get("chosen")
    if isinstance(chosen, bool) or not isinstance(chosen, int) or not (0 <= chosen < len(lines)):
        return None, REQUIRED_HOOK_NONE, checked
    picked = by_idx.get(chosen)
    if picked is None or picked["why"]:
        return None, REQUIRED_HOOK_NONE, checked
    record = {
        "text": lines[chosen],
        "emoji": [],
        "who": "",
        "basis": "; ".join(picked["proof"]),
        "source": "required_hook",
        "exact": True,
        "odd": False,
        "pull": picked["fit"],
    }
    return record, "", checked


def select_required(
    choices: Sequence[str],
    pick: Callable[[], Any] | None,
    archetypes: Sequence[str],
) -> Settled:
    """Pick one exact verbatim line from `choices` via `pick()`. Refuses with REQUIRED_HOOK_NONE when none is true."""
    lines = [str(c) for c in choices if str(c).strip()]
    if not lines or pick is None:
        return Settled({}, REQUIRED_HOOK_NONE)
    answer = pick()
    record, why, checked = parse_required_choice(answer, lines)
    if record is None:
        return Settled({}, why or REQUIRED_HOOK_NONE, checked)
    arche = archetypes[0] if archetypes else "curiosity_gap"
    return Settled({arche: record}, "", checked)
