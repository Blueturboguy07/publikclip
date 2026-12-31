"""Photographs of named things (docs/INVARIANTS.md, HS7): the set, and where its things are spoken of.

The set is `photographs/photos.json` with one row per thing. A row holds
  name     what it shows
  place    true for a place (it then counts by the rules of the flags)
  words    words with one plain meaning: each counts by itself
  unsure   {word with several meanings: [words nearby that settle it]}
  brands   makes and models that are of this kind: a general picture is not for them
  blocked  set phrases in which such a word means something else
  agrees   other things or places that may be named beside the picture (HS14)
  file, source, author, licence
  more     further pictures of it, for other clips of a source, each with these four
`photographs/SOURCES.md` lists the files for people."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
import re

from . import accents

FOLDER = Path(__file__).resolve().parent.parent / "photographs"
MODEL_NEAR = 3             # so near a make or model says what a general word means
NEAR = 12                  # so many words to both sides settle what a word with several meanings means

UNSURE = "the word has several meanings"
A_NAME = "looks like a name"
MODEL = "a make or model is named, only its true picture would do"
TRUE_ONLY = "the campaign or the headline names it, only a true picture would do"
NOT_IN_SET = "no picture in the set"

# Things without a photograph, only known so that a photograph is gone when they are named (HS14).
_WITHOUT = tuple(tuple(w.split("_")) for w in """
truck trucks lorry van vans bus buses tram taxi jet_ski jet_skis yacht submarine tank tanks bull bulls goose
mouse rat rats fox gorilla alligator whale whales lobster bee bees hot_dog hot_dogs burrito bacon sausage ham
butter chocolate candy cookie cookies milk soda coke vodka rum drum drums trumpet saxophone flute harp keyboard
tablet printer silver hockey boxing rugby cricket volleyball swimming poker hotel apartment
""".split())
_ALSO = {("football",): "soccer"}      # one word for two games

# written with a capital letter wherever they stand
_CAPITAL = frozenset("january february march april may june july august september october november december christmas".split())

_EDGE = re.compile(r"^[^\w]+|[^\w]+$")
_ENDS_SENTENCE = re.compile(r"[.?!][\"')\]]*$")
_ENDS_PART = re.compile(r"[,;:.?!][\"')\]]*$")
_WITH_COMMAS = ("paper", "scissors")   # "rock, paper, scissors"

Phrase = tuple[str, ...]


@dataclass(frozen=True)
class Picture:
    path: Path
    source: str
    author: str
    licence: str


@dataclass(frozen=True)
class Thing:
    name: str
    words: tuple[Phrase, ...]
    blocked: tuple[Phrase, ...]          # these keep their "'s"
    path: Path
    source: str
    author: str
    licence: str
    unsure: dict[Phrase, frozenset[Phrase]]
    brands: tuple[Phrase, ...] = ()
    agrees: frozenset[str] = frozenset()
    place: bool = False
    more: tuple[Picture, ...] = ()

    @property
    def plain(self) -> tuple[Phrase, ...]:
        return (*self.words, *(b for b in self.brands if b not in self.unsure))

    @property
    def pictures(self) -> tuple[Picture, ...]:
        """Those whose file is there."""
        return tuple(p for p in (Picture(self.path, self.source, self.author, self.licence), *self.more) if p.path.is_file())


@dataclass(frozen=True)
class Said:
    """A thing that is named. `why_not`: why it cannot have a picture, whatever else is in the clip."""
    thing: Thing | None
    start: float
    words: str
    at: int = 0            # index of its first word
    last: int = 0          # and of the last one
    why_not: str = ""


@dataclass(frozen=True)
class Photo(accents.Graphic):
    source: str = ""
    author: str = ""
    licence: str = ""
    file: str = ""             # its name in the set

    def to_json(self) -> dict:
        return {**super().to_json(), "kind": "photograph", "file": self.file, "source": self.source, "author": self.author, "licence": self.licence}


def _blocked(rows: Sequence[str]) -> tuple[Phrase, ...]:
    return tuple(tuple(_whole(t) for t in w.split()) for w in rows)


def _phrases(rows: Sequence[str]) -> tuple[Phrase, ...]:
    return tuple(tuple(_bare(t) for t in w.split()) for w in rows)     # as spoken words are compared: "person's" is "person"


@lru_cache(maxsize=1)
def _whole_set() -> dict[str, Thing]:
    rows = json.loads((FOLDER / "photos.json").read_text(encoding="utf-8"))
    return {r["name"]: Thing(
        r["name"], _phrases(r["words"]), _blocked(r["blocked"]), FOLDER / r["file"], r["source"], r["author"], r["licence"],
        {tuple(w.split()): frozenset(_phrases(near)) for w, near in r.get("unsure", {}).items()},
        _phrases(r.get("brands", ())), frozenset(r.get("agrees", ())), bool(r.get("place")),
        tuple(Picture(FOLDER / m["file"], m["source"], m["author"], m["licence"]) for m in r.get("more", ()))) for r in rows}


def everything() -> dict[str, Thing]:
    """The whole set, things and places. A set that cannot be read is no set; the next clip reads it again (HS8)."""
    try:
        return _whole_set()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def things() -> dict[str, Thing]:
    return {name: t for name, t in everything().items() if not t.place}


def places() -> dict[str, Thing]:
    return {name: t for name, t in everything().items() if t.place}


def names() -> list[str]:
    """The things that there is a photograph of."""
    return [name for name, thing in things().items() if thing.pictures]


def _whole(text: str) -> str:
    return _EDGE.sub("", str(text).strip().lower().replace("\u2019", "'"))


def _bare(text: str) -> str:
    text = _whole(text)
    return text[:-2] if text.endswith("'s") else text


def _find(low: Sequence[str], phrases: Sequence[Phrase]) -> list[tuple[int, Phrase]]:
    """(index of the first word, phrase) wherever one of the phrases stands, the longest first, none inside another."""
    out: list[tuple[int, Phrase]] = []
    by_first: dict[str, list[Phrase]] = {}
    for p in phrases:
        by_first.setdefault(p[0], []).append(p)
    i = 0
    while i < len(low):
        hit = max((p for p in by_first.get(low[i], ()) if tuple(low[i : i + len(p)]) == p), key=len, default=None)
        if hit:
            out.append((i, hit))
        i += len(hit) if hit else 1
    return out


def _shut(texts: Sequence[str], thing: Thing) -> set[int]:
    """The words that stand in a set phrase. Its "'s" must be spoken: "ocean" is not the film "Ocean's". And it is said in one
    go: "a hammer. The house" is not "hammer the"."""
    said = [_whole(t) for t in texts]

    def one_go(i: int, p: Phrase) -> bool:
        end = _ENDS_SENTENCE if p[-2:] == _WITH_COMMAS else _ENDS_PART
        return not any(end.search(str(t).strip()) for t in texts[i : i + len(p) - 1])

    return {j for p in thing.blocked for i in range(len(said) - len(p) + 1)
            if all(q == s or ("'" not in q and q == _bare(s)) for q, s in zip(p, said[i : i + len(p)])) and one_go(i, p)
            for j in range(i, i + len(p))}


def _spans(texts: Sequence[str]) -> list[tuple[Thing, int, Phrase]]:
    """Every place where a word of a thing stands, without set phrases; where two overlap, the longer one."""
    low = [_bare(t) for t in texts]
    found: list[tuple[Thing, int, Phrase]] = []
    for thing in things().values():
        shut = _shut(texts, thing)
        found += [(thing, i, p) for i, p in _find(low, (*thing.plain, *thing.unsure)) if not shut & set(range(i, i + len(p)))]
    return [(t, i, p) for t, i, p in found
            if not any(len(q) > len(p) and j < i + len(p) and i < j + len(q) for _, j, q in found)]


def _settled(low: Sequence[str], spans: Sequence[tuple[Thing, int, Phrase]], title: Sequence[str], about: Sequence[str]) -> list[bool]:
    """For each span: is it clear that the word means the thing?"""
    sure = {t.name for t, _, p in spans if p in t.plain} | {t.name for t in things().values() if _find(title, t.plain)} | set(about)
    first = []
    for thing, i, p in spans:
        if p in thing.plain:
            first.append(True)
            continue
        a, b = max(0, i - NEAR), i + len(p) + NEAR
        near = _find([*low[a:i], "", *low[i + len(p) : b]], tuple(thing.unsure[p]))
        first.append(thing.name in sure or bool(near))
    out = []
    for n, (thing, i, p) in enumerate(spans):
        rival = any(m != n and first[m] and t.name != thing.name and (j, q) == (i, p) and thing.name not in t.agrees
                    for m, (t, j, q) in enumerate(spans))
        out.append(first[n] and not rival)
    return out


def _models(raw: Sequence[str], spans: Sequence[tuple[Thing, int, Phrase]]) -> list[bool]:
    """For each span: is it a make or model, or a general word with one of the same thing beside it in its sentence (HS7)?"""
    def beside(a: tuple[int, Phrase], b: tuple[int, Phrase]) -> bool:
        (i, p), (j, _) = sorted((a, b), key=lambda s: s[0])
        end = i + len(p) - 1
        return j - end <= MODEL_NEAR and not any(_ENDS_SENTENCE.search(t) for t in raw[end:j])

    return [p in thing.brands or any(t.name == thing.name and q in t.brands and beside((i, p), (j, q)) for t, j, q in spans)
            for thing, i, p in spans]


def topics(words: Sequence[dict], headline: str = "", about: Sequence[str] = (), products: Sequence[str] = ()) -> list[Said]:
    """Every place where a thing of the lists is named, in time order. `about`: what the check of the headline named as the
    subject of the clip; `products`: the names that the campaign gave."""
    raw = [str(w["text"]).strip() for w in words]
    low = [_bare(t) for t in raw]
    title = [_bare(t) for t in headline.split()]
    paid = [[_bare(t) for t in str(p).split()] for p in products]
    spans = _spans(raw)
    settled = _settled(low, spans, title, about)
    own = {t.name for t in things().values()
           if _find(title, t.brands) or any(_find(p, (*t.plain, *t.unsure)) for p in paid)}

    def why(thing: Thing, i: int, p: Phrase, sure: bool, model: bool) -> str:
        if not sure:
            return UNSURE
        if thing.name in own:
            return TRUE_ONLY
        if model:
            return MODEL
        if p not in thing.brands and p[0] not in _CAPITAL and raw[i][:1].isupper() and i > 0 and not _ENDS_SENTENCE.search(raw[i - 1]) and not raw[i].isupper():
            return A_NAME                # "Jordan Steak", "Mr. Golf"
        return "" if thing.pictures else NOT_IN_SET

    out: list[Said] = []
    for (thing, i, p), sure, model in zip(spans, settled, _models(raw, spans)):
        if not sure and any(ok and (j, q) == (i, p) for (_, j, q), ok in zip(spans, settled)):
            continue                     # "bike" is the motorcycle here, so nothing is to be said about the bicycle
        out.append(Said(thing, float(words[i]["start"]), " ".join(p), i, i + len(p) - 1, why(thing, i, p, sure, model)))
    taken = {j for _, i, p in spans for j in range(i, i + len(p))}
    out += [Said(None, float(words[i]["start"]), " ".join(p), i, i + len(p) - 1, NOT_IN_SET)
            for i, p in _find(low, _WITHOUT) if not taken & set(range(i, i + len(p)))]
    return sorted(out, key=lambda s: (s.at, s.thing.name if s.thing else ""))


def namings(words: Sequence[dict], headline: str = "", about: Sequence[str] = ()) -> list[tuple[set[str], int, int]]:
    """Every naming of a thing (HS14): (the photographs that fit, index of its first word, of its last)."""
    low = [_bare(w["text"]) for w in words]
    spans = _spans([str(w["text"]) for w in words])
    models = _models([str(w["text"]).strip() for w in words], spans)
    settled = _settled(low, spans, [_bare(t) for t in headline.split()], about)
    found: dict[tuple[int, int], set[str]] = {}
    for n, (thing, i, p) in enumerate(spans):
        shared = any(m != n and (j, q) == (i, p) for m, (_, j, q) in enumerate(spans))
        if models[n]:                    # no picture of the kind is a picture of it
            found.setdefault((i, i + len(p) - 1), set())
        elif settled[n] or shared:
            fits = {thing.name, *(t.name for t in things().values() if thing.name in t.agrees), *([_ALSO[p]] if p in _ALSO else [])}
            found.setdefault((i, i + len(p) - 1), set()).update(fits)
    taken = {j for _, i, p in spans for j in range(i, i + len(p))}
    for i, p in _find(low, _WITHOUT):
        if not taken & set(range(i, i + len(p))):
            found.setdefault((i, i + len(p) - 1), set())
    return [(fits, a, b) for (a, b), fits in sorted(found.items(), key=lambda f: f[0])]
