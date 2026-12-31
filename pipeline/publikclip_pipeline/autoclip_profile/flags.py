"""Which country or other place is spoken of (docs/INVARIANTS.md, HS7, HS14), and how a flag is drawn. When it shows is
planned in inserts.py.

A flag is drawn here from its published construction. One whose emblem cannot be drawn simply comes from a public domain
file (`flag_files`). Left out on purpose: parties to a current war and disputed states."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
import json
import math
from pathlib import Path
import re

from . import accents, photos

WIDTH, HEIGHT = 1080, 720  # as a flag is drawn by our code: as wide as the screen
FILES = Path(__file__).resolve().parent.parent / "flag_files"

# --- the topic --------------------------------------------------------------------------------------------------------

# country: name, people and adjective, in small letters
COUNTRIES: dict[str, tuple[str, ...]] = {
    "ireland": ("ireland", "irish", "irishman", "irishmen", "irishwoman"),
    "france": ("france", "french", "frenchman", "frenchmen", "frenchwoman"),
    "italy": ("italy", "italian", "italians"),
    "germany": ("germany", "german", "germans"),
    "spain": ("spain", "spanish", "spaniard", "spaniards"),
    "belgium": ("belgium", "belgian", "belgians"),
    "netherlands": ("netherlands", "holland", "dutch", "dutchman"),
    "austria": ("austria", "austrian", "austrians"),
    "poland": ("poland", "polish"),
    "czechia": ("czechia", "czech republic", "czech", "czechs"),
    "hungary": ("hungary", "hungarian", "hungarians"),
    "bulgaria": ("bulgaria", "bulgarian", "bulgarians"),
    "romania": ("romania", "romanian", "romanians"),
    "estonia": ("estonia", "estonian", "estonians"),
    "latvia": ("latvia", "latvian", "latvians"),
    "lithuania": ("lithuania", "lithuanian", "lithuanians"),
    "luxembourg": ("luxembourg", "luxembourger", "luxembourgish"),
    "sweden": ("sweden", "swedish", "swede", "swedes"),
    "denmark": ("denmark", "danish", "danes"),
    "finland": ("finland", "finnish", "finns"),
    "norway": ("norway", "norwegian", "norwegians"),
    "iceland": ("iceland", "icelandic", "icelander", "icelanders"),
    "switzerland": ("switzerland", "swiss"),
    "greece": ("greece", "greek", "greeks"),
    "united_kingdom": ("united kingdom", "great britain", "britain", "uk", "u.k.", "british", "brit", "brits"),
    "england": ("england", "englishman", "englishmen", "englishwoman"),
    "scotland": ("scotland", "scottish", "scotsman", "scots"),
    "united_states": ("united states", "america", "usa", "u.s.a.", "us", "u.s.", "american", "americans"),
    "canada": ("canada", "canadian", "canadians"),
    "jamaica": ("jamaica", "jamaican", "jamaicans"),
    "cuba": ("cuba", "cuban", "cubans"),
    "bahamas": ("bahamas", "bahamian", "bahamians"),
    "colombia": ("colombia", "colombian", "colombians"),
    "chile": ("chile", "chilean", "chileans"),
    "peru": ("peru", "peruvian", "peruvians"),
    "japan": ("japan", "japanese"),
    "south_korea": ("south korea", "korea", "south korean", "south koreans", "korean", "koreans"),
    "china": ("china", "chinese"),
    "india": ("india", "indian", "indians"),
    "bangladesh": ("bangladesh", "bangladeshi", "bangladeshis"),
    "indonesia": ("indonesia", "indonesian", "indonesians"),
    "vietnam": ("vietnam", "vietnamese"),
    "turkey": ("turkey", "turkish", "turks"),
    "united_arab_emirates": ("united arab emirates", "uae", "u.a.e.", "emirati", "emiratis"),
    "kuwait": ("kuwait", "kuwaiti", "kuwaitis"),
    "nigeria": ("nigeria", "nigerian", "nigerians"),
    "kenya": ("kenya", "kenyan", "kenyans"),
    "ghana": ("ghana", "ghanaian", "ghanaians"),
    "senegal": ("senegal", "senegalese"),
    "ivory_coast": ("ivory coast", "ivorian", "ivorians"),
    "south_africa": ("south africa", "south african", "south africans"),
    "australia": ("australia", "australian", "australians"),
    "argentina": ("argentina", "argentinian", "argentinians", "argentine", "argentines"),
    "brazil": ("brazil", "brazilian", "brazilians"),
    "costa_rica": ("costa rica", "costa rican", "costa ricans"),
    "croatia": ("croatia", "croatian", "croatians"),
    "dominican_republic": ("dominican republic", "dominican", "dominicans"),
    "ecuador": ("ecuador", "ecuadorian", "ecuadorians"),
    "egypt": ("egypt", "egyptian", "egyptians"),
    "malaysia": ("malaysia", "malaysian", "malaysians"),
    "mexico": ("mexico", "mexican", "mexicans"),
    "morocco": ("morocco", "moroccan", "moroccans"),
    "namibia": ("namibia", "namibian", "namibians"),
    "new_zealand": ("new zealand", "new zealander", "new zealanders"),
    "panama": ("panama", "panamanian", "panamanians"),
    "philippines": ("philippines", "filipino", "filipinos", "filipina"),
    "portugal": ("portugal", "portuguese"),
    "singapore": ("singapore", "singaporean", "singaporeans"),
    "slovakia": ("slovakia", "slovakian", "slovak", "slovaks"),
    "slovenia": ("slovenia", "slovenian", "slovenians"),
    "sri_lanka": ("sri lanka", "sri lankan", "sri lankans"),
    "tanzania": ("tanzania", "tanzanian", "tanzanians"),
    "uganda": ("uganda", "ugandan", "ugandans"),
    "uruguay": ("uruguay", "uruguayan", "uruguayans"),
    "zambia": ("zambia", "zambian", "zambians"),
}
# Places without a flag here, only known so that a flag is gone when they are named (HS14): which flags are not wrong
# beside them. A place agrees with the flag of the country, or part of the world, that it lies in or holds.
_ELSEWHERE = """
russia russian russians ukraine ukrainian ukrainians belarus belarusian israel israeli israelis palestine palestinian
palestinians gaza iran iranian iranians iraq iraqi syria syrian lebanon lebanese jordan jordanian saudi saudis
saudi_arabia qatar qatari bahrain oman yemen algeria algerian tunisia tunisian libya libyan sudan ethiopia ethiopian
rwanda congo congolese cameroon angola zimbabwe botswana mozambique madagascar mali chad somalia somali afghanistan
afghan pakistan pakistani pakistanis nepal nepalese bhutan myanmar burma thailand thai laos cambodia cambodian taiwan
taiwanese mongolia mongolian kazakhstan uzbekistan azerbaijan armenia armenian north_korea north_korean north_koreans
hong_kong macau dubai abu_dhabi tibet fiji samoa hawaii papua_new_guinea venezuela venezuelan bolivia paraguay guyana
nicaragua honduras guatemala el_salvador belize haiti haitian puerto_rico puerto_rican trinidad barbados serbia serbian
bosnia bosnian montenegro albania albanian kosovo macedonia moldova cyprus malta monaco andorra liechtenstein
san_marino vatican greenland wales welsh doha riyadh kyiv kiev moscow tehran baghdad beirut jerusalem tel_aviv bangkok
phuket taipei belgrade sarajevo budva
"""
_WITHIN = {
    "ireland": "dublin cork galway limerick", "france": "paris lyon marseille bordeaux normandy brittany provence corsica cannes",
    "italy": "rome milan venice naples florence turin sicily sardinia tuscany bologna", "germany": "berlin munich hamburg frankfurt cologne bavaria",
    "spain": "madrid barcelona seville valencia ibiza mallorca majorca catalonia", "belgium": "brussels antwerp bruges",
    "netherlands": "amsterdam rotterdam", "austria": "vienna salzburg", "poland": "warsaw krakow", "czechia": "prague",
    "hungary": "budapest", "bulgaria": "sofia", "romania": "bucharest transylvania", "estonia": "tallinn", "latvia": "riga",
    "lithuania": "vilnius", "sweden": "stockholm gothenburg", "denmark": "copenhagen", "finland": "helsinki lapland",
    "norway": "oslo bergen", "iceland": "reykjavik", "switzerland": "zurich geneva", "greece": "athens crete santorini mykonos",
    "england united_kingdom": "england english englishman englishmen englishwoman london manchester liverpool birmingham leeds cornwall",
    "united_kingdom england scotland": "britain great_britain uk british",
    "scotland united_kingdom": "scotland scottish scotsman scots edinburgh glasgow", "united_kingdom": "northern_ireland northern_irish belfast wales welsh cardiff",
    "united_states": "new_york brooklyn manhattan los_angeles hollywood san_francisco chicago miami boston houston dallas austin "
                     "seattle las_vegas vegas detroit philadelphia atlanta denver phoenix new_orleans nashville san_diego washington "
                     "texas california florida alaska hawaii arizona nevada utah colorado oregon ohio michigan alabama tennessee kentucky "
                     "louisiana oklahoma kansas missouri montana wyoming idaho minnesota wisconsin illinois indiana pennsylvania "
                     "new_jersey new_mexico new_england massachusetts maryland virginia north_carolina south_carolina georgia mississippi",
    "canada": "toronto vancouver montreal quebec ontario alberta", "jamaica": "kingston", "cuba": "havana", "colombia": "bogota medellin",
    "chile": "santiago", "peru": "lima machu_picchu", "japan": "tokyo osaka kyoto", "south_korea": "seoul busan",
    "china": "beijing shanghai shenzhen", "india": "mumbai delhi new_delhi bangalore goa", "bangladesh": "dhaka",
    "indonesia": "bali jakarta", "vietnam": "hanoi saigon", "turkey": "istanbul ankara antalya", "united_arab_emirates": "dubai abu_dhabi",
    "nigeria": "lagos", "kenya": "nairobi mombasa", "ghana": "accra", "senegal": "dakar", "south_africa": "cape_town johannesburg", "australia": "sydney melbourne brisbane perth",
    "argentina": "buenos_aires",
    "brazil": "rio rio_de_janeiro sao_paulo",
    "croatia": "zagreb dubrovnik",
    "egypt": "cairo",
    "malaysia": "kuala_lumpur",
    "mexico": "mexico_city cancun tijuana",
    "morocco": "marrakesh casablanca",
    "new_zealand": "auckland",
    "philippines": "manila",
    "portugal": "lisbon porto",
    "slovakia": "bratislava",
    "portugal croatia slovakia slovenia ireland france italy germany spain belgium netherlands austria poland czechia hungary bulgaria romania estonia latvia lithuania "
    "luxembourg sweden denmark finland norway iceland switzerland greece united_kingdom england scotland turkey": "europe european europeans",
    "japan south_korea china india bangladesh indonesia vietnam turkey united_arab_emirates kuwait "
    "singapore malaysia philippines sri_lanka": "asia asian asians",
    "nigeria ghana senegal ivory_coast south_africa kenya egypt morocco tanzania uganda zambia namibia": "africa african africans",
    "colombia chile peru brazil argentina uruguay ecuador": "south_america south_american south_americans",
    "colombia chile peru brazil argentina uruguay ecuador mexico costa_rica panama dominican_republic cuba": "latin_america",
    "costa_rica panama": "central_america",
    "united_states canada mexico jamaica cuba bahamas costa_rica panama dominican_republic": "north_america north_american",
}
AGREES: dict[tuple[str, ...], frozenset[str]] = {tuple(w.split("_")): frozenset() for w in _ELSEWHERE.split()}
for _flags, _places in _WITHIN.items():
    for _place in _places.split():
        AGREES[tuple(_place.split("_"))] = frozenset(_flags.split())
# These mean something else in small letters.
CAPITAL_ONLY = frozenset({"turkey", "polish", "china", "chile", "danish", "swede", "swedes", "brit", "brits", "scots",
                          "jordan", "chad", "cork", "phoenix", "lima", "cologne", "kingston"})
ALL_CAPITALS = frozenset({"us"})
# Phrases that hold such a word and do not speak of the country.
BLOCKED = tuple(tuple(p.split()) for p in (
    "french fries", "french fry", "french toast", "french press", "french kiss", "french kissing", "french bulldog",
    "french bulldogs", "french braid", "french vanilla", "french horn", "french doors", "my french",
    "turkey sandwich", "turkey sandwiches", "turkey club", "turkey bacon", "turkey burger", "turkey burgers", "turkey leg",
    "turkey legs", "turkey breast", "turkey day", "turkey dinner", "turkey jerky", "cold turkey", "a turkey", "the turkey",
    "ground turkey", "roast turkey", "turkey baster", "turkey trot", "turkey meat", "turkey neck", "turkish delight",
    "polish the", "polish it", "polish up", "polish your", "polish my", "polish that", "polish this", "polish off",
    "polish his", "polish her", "polish their", "polish our", "nail polish", "shoe polish",
    "china cabinet", "china shop", "china plate", "china plates", "china set", "fine china", "bone china", "china doll",
    "china white", "chinese checkers", "chinese takeout", "chinese food",
    "a danish", "cheese danish", "swiss cheese", "swiss army", "swiss roll", "german shepherd", "german shepherds",
    "going dutch", "go dutch", "went dutch", "double dutch", "dutch oven", "dutch bros", "belgian waffle",
    "belgian waffles", "greek yogurt", "greek life", "greek row", "greek salad", "greek god", "greek gods",
    "italian sub", "italian beef", "canadian bacon", "irish goodbye", "irish coffee", "cuban sandwich", "cuban link",
    "cuban links", "mark cuban", "scots free", "spanish fly", "brazilian wax", "indian summer", "indian giver",
    "american indian", "american indians", "red indian", "cowboys and indians", "cleveland indians",
    "african american", "african americans", "native american", "native americans", "latin american", "latin americans",
    "south american", "south americans", "central american", "asian american", "asian americans", "mexican american",
    "south america", "north america", "central america", "latin america", "captain america", "bank of america",
    "miss america", "american express", "american airlines", "american idol", "american eagle", "american psycho",
    "american pie", "american dream", "american history", "american girl", "british airways", "air canada", "canada goose",
    "italian restaurant", "mexican restaurant", "chinese restaurant", "american cheese", "american football", "north korea", "north korean", "north koreans",
    "northern ireland", "northern irish", "new england", "boston scottish", "south china", "indo china", "africa twin",
    "new mexico", "gulf of mexico", "mexican food", "mexican standoff", "brazilian butt", "brazil nut", "brazil nuts", "egyptian cotton",
    "moroccan oil", "panama hat", "panama papers", "panama city", "singapore sling", "portuguese man", "filipino american",
))
# As a language, not as a topic: "she speaks French", "say it in Spanish".
LANGUAGE_AFTER = frozenset("speak speaks speaking spoke spoken learn learning learned teach teaches in".split())
LANGUAGES = frozenset("irish french italian german spanish dutch polish czech hungarian bulgarian romanian estonian latvian "
                      "lithuanian swedish danish finnish norwegian icelandic greek japanese korean chinese indonesian "
                      "vietnamese turkish portuguese croatian slovak slovenian".split())

_COUNTRY_WORDS = {tuple(w.split()): country for country, words in COUNTRIES.items() for w in words}


@lru_cache(maxsize=2)
def _named(places: tuple[tuple[tuple[str, ...], str], ...]) -> tuple[dict[tuple[str, ...], str], int]:
    words = {**_COUNTRY_WORDS, **dict(places)}
    return words, max(len(k) for k in [*words, *BLOCKED, *AGREES])


def _known() -> tuple[dict[tuple[str, ...], str], int]:
    """({words: the country or the photographed place they name}, the length of the longest phrase)."""
    return _named(tuple((p, name) for name, place in photos.places().items() for p in place.words))


_BLOCKED = frozenset(BLOCKED)
_TRIM = re.compile(r"^[^\w]+|[^\w.]+$")
_ENDS_PART = re.compile(r"[,;:!?][\"')\]]*$")
_ENDS_SENTENCE = re.compile(r"[.?!][\"')\]]*$")
_FILLERS = frozenset("uh um like well yeah so oh okay".split())
LIST_FROM, LIST_WORDS = 3, 3       # a list has three items or more, each of three words at most


@dataclass(frozen=True)
class Mention:
    country: str            # or the name of another place
    start: float
    words: str
    at: int = 0            # index of its word
    last: int = 0          # and of the last one


def _bare(text: str) -> str:
    text = _TRIM.sub("", str(text).strip().replace("\u2019", "'"))
    if text.lower().endswith("'s"):
        text = text[:-2]
    return text if re.fullmatch(r"(?:\w\.){2,}", text) else text.rstrip(".")


def mentions(words: Sequence[dict], every: bool = False) -> list[Mention]:
    """Every place where a country of the list is spoken of. `words` hold `text` and `start`. `every`: the languages and the
    places without a flag too (HS14)."""
    known, longest = _known()
    # "Irish-American" is two words, both said when it starts
    parts = [(p, float(w["start"]), k) for k, w in enumerate(words) for p in str(w["text"]).split("-") if _bare(p)]
    bare = [_bare(p) for p, _, _ in parts]
    low = [t.lower() for t in bare]
    n = len(parts)
    used = [False] * n
    for i in range(n):
        for size in range(2, min(longest, n - i) + 1):
            phrase = tuple(low[i : i + size])
            if phrase in _BLOCKED and not (every and phrase in AGREES) and not any(_ENDS_PART.search(parts[j][0]) for j in range(i, i + size - 1)):
                used[i : i + size] = [True] * size
    cuban_is_a_name = any(low[i : i + 2] == ["mark", "cuban"] for i in range(n))
    out: list[Mention] = []
    i = 0
    while i < n:
        step = 1
        for size in range(min(longest, n - i), 0, -1):
            phrase = tuple(low[i : i + size])
            country = known.get(phrase) or ("_".join(phrase) if every and phrase in AGREES else None)
            if country is None or any(used[i : i + size]):
                continue
            word = low[i]
            if size == 1 and (
                (word in CAPITAL_ONLY and not bare[i][:1].isupper())
                or (word in ALL_CAPITALS and bare[i] != word.upper())
                or (not every and word in LANGUAGES and i and low[i - 1] in LANGUAGE_AFTER and _alone(low, i, parts))
                or (word == "cuban" and cuban_is_a_name)
            ):
                continue
            out.append(Mention(country, parts[i][1], " ".join(bare[i : i + size]), parts[i][2], parts[i + size - 1][2]))
            step = size
            break
        i += step
    return out


def _alone(low: Sequence[str], i: int, parts: Sequence[tuple]) -> bool:
    """"in French." is the language, "in Irish pubs" is not: the word ends the phrase."""
    return (i + 1 == len(low) or bool(re.search(r"[.,;:!?][\"')\]]*$", parts[i][0]))
            or low[i + 1] in frozenset("and or but to with so because like at when if i you he she we they".split()))


def _passing(words: Sequence[dict], found: Sequence[Mention], m: Mention) -> bool:
    """Only one item of a list: three or more countries in the sentence, or a row of three or more short items."""
    texts = [str(w["text"]).strip() for w in words]
    a = b = m.at
    while a > 0 and not _ENDS_SENTENCE.search(texts[a - 1]):
        a -= 1
    while b < len(texts) - 1 and not _ENDS_SENTENCE.search(texts[b]):
        b += 1
    if len({f.country for f in found if a <= f.at <= b}) >= LIST_FROM:
        return True
    items: list[list[int]] = [[]]
    for i in range(a, b + 1):
        if texts[i].lower().strip(",") in ("and", "or"):
            items.append([])
            continue
        if _bare(texts[i]).lower() not in _FILLERS:
            items[-1].append(i)
        if _ENDS_PART.search(texts[i]):
            items.append([])
    items = [item for item in items if item]
    here = next((k for k, item in enumerate(items) if m.at in item), None)
    if here is None or len(items[here]) > LIST_WORDS:
        return False
    first = last = here
    while first > 0 and len(items[first - 1]) <= LIST_WORDS:
        first -= 1
    while last < len(items) - 1 and len(items[last + 1]) <= LIST_WORDS:
        last += 1
    return last - first + 1 >= LIST_FROM


def topics(words: Sequence[dict]) -> list[tuple[Mention, str]]:
    """Every place that is named, and why it cannot have a picture ("" when it can). One naming is enough."""
    found = mentions(words)
    known = {m.at for m in found}
    out = [(m, "only one item of a list" if _passing(words, found, m) else "") for m in found]
    out += [(m, photos.NOT_IN_SET) for m in mentions(words, every=True) if m.at not in known]
    return sorted(out, key=lambda f: f[0].at)


def namings(words: Sequence[dict]) -> list[tuple[set[str], int, int]]:
    """Every naming of a place (HS14): (the places whose picture fits, index of its first word, of its last)."""
    out = []
    for m in mentions(words, every=True):
        phrase = " ".join(m.words.lower().split())
        fits = {m.country, *AGREES.get(tuple(phrase.split()), ())}
        fits |= {name for name, place in photos.places().items() if place.agrees & {phrase, *fits}}
        out.append((fits, m.at, m.last))
    return out


@dataclass(frozen=True)
class Flag(accents.Graphic):
    country: str = ""

    def to_json(self) -> dict:
        source, licence = _from_file().get(self.country, {}).get("source"), _from_file().get(self.country, {}).get("licence")
        return {**super().to_json(), "kind": "flag", "source": source or "drawn by our code", "licence": licence or "our own"}


# --- drawing ----------------------------------------------------------------------------------------------------------
# Lengths are shares of the height of the flag. It is 3 to 2: stripes and fields are drawn that long, stars, discs
# and other charges keep their shape.

LONG = WIDTH / HEIGHT
_FINE = 4                  # drawn this much larger and then reduced: smooth edges


def _bgr(code: str) -> tuple[int, int, int]:
    return int(code[4:6], 16), int(code[2:4], 16), int(code[0:2], 16)


class _Sheet:
    def __init__(self, ground: str = "FFFFFF"):
        import numpy as np

        self.unit = HEIGHT * _FINE
        self.img = np.zeros((self.unit, WIDTH * _FINE, 3), dtype=np.uint8)
        self.img[:] = _bgr(ground)

    def box(self, x0: float, y0: float, x1: float, y1: float, color: str) -> None:
        u = self.unit
        self.img[max(0, round(y0 * u)) : max(0, round(y1 * u)), max(0, round(x0 * u)) : max(0, round(x1 * u))] = _bgr(color)

    def shape(self, points, color: str) -> None:
        import cv2
        import numpy as np

        cv2.fillPoly(self.img, [np.round(np.asarray(points, dtype=float) * self.unit).astype(np.int32)], _bgr(color))

    def disc(self, x: float, y: float, r: float, color: str) -> None:
        self.shape([(x + r * math.cos(a / 180 * math.pi), y + r * math.sin(a / 180 * math.pi)) for a in range(360)], color)

    def star(self, x: float, y: float, r: float, color: str, points: int = 5, turn: float = 0.0, inner: float | None = None) -> None:
        """`turn` in degrees from "one point up", clockwise. `inner`: radius of the inner corners over r."""
        if inner is None:
            inner = math.cos(2 * math.pi / points) / math.cos(math.pi / points)
        corners = []
        for k in range(2 * points):
            a = math.radians(turn - 90 + 180.0 * k / points)
            rr = r if k % 2 == 0 else r * inner
            corners.append((x + rr * math.cos(a), y + rr * math.sin(a)))
        self.shape(corners, color)

    def line(self, a, b, width: float, color: str) -> None:
        """A bar with straight ends from a to b."""
        dx, dy = b[0] - a[0], b[1] - a[1]
        n = math.hypot(dx, dy)
        ox, oy = -dy / n * width / 2, dx / n * width / 2
        self.shape([(a[0] + ox, a[1] + oy), (b[0] + ox, b[1] + oy), (b[0] - ox, b[1] - oy), (a[0] - ox, a[1] - oy)], color)


def _rows(colors: str, weights: Sequence[float] | None = None) -> _Sheet:
    s, at = _Sheet(), 0.0
    parts = colors.split()
    weights = weights or [1.0] * len(parts)
    for c, w in zip(parts, weights):
        s.box(0, at / sum(weights), LONG, (at + w) / sum(weights), c)
        at += w
    return s


def _columns(colors: str) -> _Sheet:
    s, parts = _Sheet(), colors.split()
    for k, c in enumerate(parts):
        s.box(LONG * k / len(parts), 0, LONG * (k + 1) / len(parts), 1, c)
    return s


def _nordic(ground: str, bars: Sequence[tuple[str, float]], left: float, high: float) -> _Sheet:
    """`bars`: (colour, width) from the widest to the narrowest; `left`: middle of the upright bar, in units of `high`."""
    s = _Sheet(ground)
    for color, w in bars:
        s.box(0, 0.5 - w / high / 2, LONG, 0.5 + w / high / 2, color)
        s.box(left / high - w / high / 2, 0, left / high + w / high / 2, 1, color)
    return s


def _union(s: _Sheet, long: float, high: float) -> None:
    """The Union flag into the upper hoist corner, `long` x `high`. It is constructed 2 to 1 and then stretched."""
    import cv2
    import numpy as np

    u = 1200
    t = np.zeros((u, 2 * u, 3), dtype=np.uint8)
    t[:] = _bgr("012169")

    def bar(a, b, w, color, shift=0.0):
        """`shift`: across the bar, to its left as it runs."""
        dx, dy = b[0] - a[0], b[1] - a[1]
        n = math.hypot(dx, dy)
        px, py = -dy / n, dx / n
        ends = [(a[0] + px * (shift + w / 2), a[1] + py * (shift + w / 2)), (b[0] + px * (shift + w / 2), b[1] + py * (shift + w / 2)),
                (b[0] + px * (shift - w / 2), b[1] + py * (shift - w / 2)), (a[0] + px * (shift - w / 2), a[1] + py * (shift - w / 2))]
        cv2.fillPoly(t, [np.round(np.asarray(ends) * u).astype(np.int32)], _bgr(color))

    mid = (1.0, 0.5)
    far = [(-1.0, -0.5), (3.0, -0.5), (3.0, 1.5), (-1.0, 1.5)]
    bar(far[0], far[2], 0.2, "FFFFFF")
    bar(far[1], far[3], 0.2, "FFFFFF")
    for corner in far:       # the red arms lie on one side of the middle line, turned like a pinwheel
        bar(mid, corner, 1 / 15, "C8102E", 1 / 30)
    white = _bgr("FFFFFF")
    t[round((0.5 - 1 / 6) * u) : round((0.5 + 1 / 6) * u)] = white
    t[:, round((1 - 1 / 6) * u) : round((1 + 1 / 6) * u)] = white
    red = _bgr("C8102E")
    t[round(0.4 * u) : round(0.6 * u)] = red
    t[:, round(0.9 * u) : round(1.1 * u)] = red
    w, h = round(long * s.unit), round(high * s.unit)
    s.img[:h, :w] = cv2.resize(t, (w, h), interpolation=cv2.INTER_AREA)


_LEAF = ("l-45 -863 a95 1 111 -98 l859 151 l-116 -320 a65 1 20 -73 l941 -762 l-212 -99 a65 1 -34 -79 l186 -572 l-542 115 "
         "a65 1 -73 -38 l-105 -247 l-423 454 a65 1 -111 -57 l204 -1052 l-327 189 a65 1 -91 -27 l-332 -652")


def _leaf() -> list[tuple[float, float]]:
    """The maple leaf of the flag of Canada, right half and its mirror image, around its own middle; height of the flag 1."""
    at, points = (90.0, 2030.0), [(90.0, 2030.0)]
    tokens = _LEAF.split()
    k = 0
    while k < len(tokens):
        if tokens[k][0] == "l":
            at = (at[0] + float(tokens[k][1:]), at[1] + float(tokens[k + 1]))
            points.append(at)
            k += 2
            continue
        r, sweep = float(tokens[k][1:]), tokens[k + 1] == "1"
        to = (at[0] + float(tokens[k + 2]), at[1] + float(tokens[k + 3]))
        k += 4
        dx, dy = to[0] - at[0], to[1] - at[1]
        d = math.hypot(dx, dy)
        r = max(r, d / 2)
        h = math.sqrt(max(0.0, r * r - d * d / 4)) * (1 if sweep else -1)
        cx, cy = at[0] + dx / 2 - dy / d * h, at[1] + dy / 2 + dx / d * h
        a0, a1 = math.atan2(at[1] - cy, at[0] - cx), math.atan2(to[1] - cy, to[0] - cx)
        if sweep and a1 < a0:
            a1 += 2 * math.pi
        points += [(cx + r * math.cos(a0 + (a1 - a0) * j / 12), cy + r * math.sin(a0 + (a1 - a0) * j / 12)) for j in range(1, 13)]
        at = to
    whole = points + [(-x, y) for x, y in reversed(points)]
    return [(x / 4800.0, y / 4800.0) for x, y in whole]


def _czechia() -> _Sheet:
    s = _rows("FFFFFF D7141A")
    s.shape([(0, 0), (LONG / 2, 0.5), (0, 1)], "11457E")
    return s


def _greece() -> _Sheet:
    s = _rows(" ".join("0D5EAF" if k % 2 == 0 else "FFFFFF" for k in range(9)))
    s.box(0, 0, 5 / 9, 5 / 9, "0D5EAF")
    s.box(2 / 9, 0, 3 / 9, 5 / 9, "FFFFFF")
    s.box(0, 2 / 9, 5 / 9, 3 / 9, "FFFFFF")
    return s


def _switzerland() -> _Sheet:
    s = _Sheet("DA291C")
    m = LONG / 2
    s.box(m - 10 / 32, 0.5 - 3 / 32, m + 10 / 32, 0.5 + 3 / 32, "FFFFFF")
    s.box(m - 3 / 32, 0.5 - 10 / 32, m + 3 / 32, 0.5 + 10 / 32, "FFFFFF")
    return s


def _united_kingdom() -> _Sheet:
    s = _Sheet()
    _union(s, LONG, 1.0)
    return s


def _england() -> _Sheet:
    s = _Sheet("FFFFFF")
    s.box(0, 0.4, LONG, 0.6, "CE1124")
    s.box(LONG / 2 - 0.1, 0, LONG / 2 + 0.1, 1, "CE1124")
    return s


def _scotland() -> _Sheet:
    s = _Sheet("005EB8")
    s.line((-LONG, -1), (2 * LONG, 2), 0.2, "FFFFFF")
    s.line((2 * LONG, -1), (-LONG, 2), 0.2, "FFFFFF")
    return s


def _united_states() -> _Sheet:
    s = _rows(" ".join("B22234" if k % 2 == 0 else "FFFFFF" for k in range(13)))
    high, long = 7 / 13, 0.76
    s.box(0, 0, long, high, "3C3B6E")
    for row in range(9):
        for col in range(6 if row % 2 == 0 else 5):
            s.star(long / 12 * (1 + 2 * col + row % 2), high / 10 * (1 + row), 0.0308, "FFFFFF")
    return s


def _canada() -> _Sheet:
    s = _Sheet("FFFFFF")
    side = LONG / 4
    s.box(0, 0, side, 1, "D80621")
    s.box(LONG - side, 0, LONG, 1, "D80621")
    s.shape([(x + LONG / 2, y + 0.5) for x, y in _leaf()], "D80621")
    return s


def _jamaica() -> _Sheet:
    s = _Sheet("007749")
    m = (LONG / 2, 0.5)
    s.shape([(0, 0), m, (0, 1)], "000000")
    s.shape([(LONG, 0), m, (LONG, 1)], "000000")
    s.line((-LONG, -1), (2 * LONG, 2), 0.2, "FFB81C")
    s.line((2 * LONG, -1), (-LONG, 2), 0.2, "FFB81C")
    return s


def _cuba() -> _Sheet:
    s = _rows("002A8F FFFFFF 002A8F FFFFFF 002A8F")
    tip = math.sqrt(3) / 2
    s.shape([(0, 0), (tip, 0.5), (0, 1)], "CF142B")
    s.star(tip / 3, 0.5, 1 / 6, "FFFFFF")
    return s


def _bahamas() -> _Sheet:
    s = _rows("00778B FFC72C 00778B")
    s.shape([(0, 0), (math.sqrt(3) / 2, 0.5), (0, 1)], "000000")
    return s


def _chile() -> _Sheet:
    s = _rows("FFFFFF DA291C")
    s.box(0, 0, 0.5, 0.5, "0032A0")
    s.star(0.25, 0.25, 0.125, "FFFFFF")
    return s


def _japan() -> _Sheet:
    s = _Sheet("FFFFFF")
    s.disc(LONG / 2, 0.5, 0.3, "BC002D")
    return s


def _south_korea() -> _Sheet:
    s = _Sheet("FFFFFF")
    mx, my, r = LONG / 2, 0.5, 0.25
    tilt = math.atan2(2, 3)

    def at(along: float, across: float, angle: float) -> tuple[float, float]:
        return (mx + along * math.cos(angle) - across * math.sin(angle), my + along * math.sin(angle) + across * math.cos(angle))

    s.disc(mx, my, r, "CD2E3A")
    s.shape([at(r * math.cos(math.pi * k / 90), r * math.sin(math.pi * k / 90), tilt) for k in range(91)], "0047A0")
    s.disc(*at(-r / 2, 0, tilt), r / 2, "CD2E3A")
    s.disc(*at(r / 2, 0, tilt), r / 2, "0047A0")
    # bars from the inside out, True: broken. Upper hoist, lower fly, lower hoist, upper fly
    for angle, bars in ((tilt + math.pi, (0, 0, 0)), (tilt, (1, 1, 1)), (math.pi - tilt, (0, 1, 0)), (-tilt, (1, 0, 1))):
        for k, broken in enumerate(bars):
            middle = r + 0.125 + 1 / 48 + k / 16
            a, b = at(middle, -0.125, angle), at(middle, 0.125, angle)
            s.line(a, b, 1 / 24, "000000")
            if broken:
                s.line(at(middle, -1 / 96, angle), at(middle, 1 / 96, angle), 1 / 24 + 0.004, "FFFFFF")
    return s


def _china() -> _Sheet:
    s = _Sheet("EE1C25")
    s.star(0.25, 0.25, 0.15, "FFFF00")
    for x, y in ((0.5, 0.1), (0.6, 0.2), (0.6, 0.35), (0.5, 0.45)):
        s.star(x, y, 0.05, "FFFF00", turn=math.degrees(math.atan2(0.25 - y, 0.25 - x)) + 90)
    return s


def _india() -> _Sheet:
    s = _rows("FF9933 FFFFFF 138808")
    x, y, k, blue = LONG / 2, 0.5, 1 / 150, "000080"
    s.disc(x, y, 20 * k, blue)
    s.disc(x, y, 17.5 * k, "FFFFFF")
    for n in range(24):
        a = math.radians(15 * n)
        d = math.radians(7.5)
        s.disc(x + 17.5 * k * math.cos(a + d), y + 17.5 * k * math.sin(a + d), 0.875 * k, blue)
        side = 0.6 * k
        px, py = -math.sin(a) * side, math.cos(a) * side
        bx, by = x + 8.5 * k * math.cos(a), y + 8.5 * k * math.sin(a)
        s.shape([(x, y), (bx + px, by + py), (x + 17.5 * k * math.cos(a), y + 17.5 * k * math.sin(a)), (bx - px, by - py)], blue)
    s.disc(x, y, 3.5 * k, blue)
    return s


def _bangladesh() -> _Sheet:
    s = _Sheet("006A4E")
    s.disc(LONG * 0.45, 0.5, 1 / 3, "F42A41")
    return s


def _vietnam() -> _Sheet:
    s = _Sheet("DA251D")
    s.star(LONG / 2, 0.5, 0.3, "FFFF00")
    return s


def _turkey() -> _Sheet:
    s = _Sheet("E30A17")
    # the group stands as far from the hoist as in the 3 to 2 flag, stretched with the field
    x = LONG / 3
    s.disc(x, 0.5, 0.25, "FFFFFF")
    s.disc(x + 1 / 16, 0.5, 0.2, "E30A17")
    s.star(x + 1 / 16 - 0.2 + 1 / 3 + 0.125, 0.5, 0.125, "FFFFFF", turn=-90)
    return s


def _emirates() -> _Sheet:
    s = _rows("00732F FFFFFF 000000")
    s.box(0, 0, LONG / 4, 1, "FF0000")
    return s


def _kuwait() -> _Sheet:
    s = _rows("007A3D FFFFFF CE1126")
    s.shape([(0, 0), (LONG / 4, 1 / 3), (LONG / 4, 2 / 3), (0, 1)], "000000")
    return s


def _ghana() -> _Sheet:
    s = _rows("CE1126 FCD116 006B3F")
    r = 1 / 3 / (1 + math.cos(math.pi / 5))
    s.star(LONG / 2, 1 / 3 + r, r, "000000")
    return s


def _senegal() -> _Sheet:
    s = _columns("00853F FDEF42 E31B23")
    s.star(LONG / 2, 0.5, 1 / 6, "00853F")
    return s


def _south_africa() -> _Sheet:
    s = _rows("E03C31 001489")
    m = (0.75, 0.5)
    arms = [(-0.75, -0.5), (-0.75, 1.5)]
    for a in arms:
        s.line(a, m, 1 / 3, "FFFFFF")
    s.box(m[0], 1 / 3, LONG, 2 / 3, "FFFFFF")
    s.shape([(0, 0), m, (0, 1)], "FFB81C")
    # what is left of the triangle inside the golden edge
    edge = (1 / 6) / math.cos(math.atan2(0.5, 0.75))
    s.shape([(0, edge), (m[0] - edge * 1.5, 0.5), (0, 1 - edge)], "000000")
    for a in arms:
        s.line(a, m, 0.2, "007749")
    s.disc(*m, 0.0, "007749")
    s.box(m[0] - 0.02, 0.4, LONG, 0.6, "007749")
    return s


def _australia() -> _Sheet:
    s = _Sheet("012169")
    _union(s, 1.0, 0.5)
    s.star(0.5, 0.75, 0.15, "FFFFFF", 7, inner=4 / 9)
    x = LONG * 0.75
    for dx, y, r, n in ((0, 5 / 6, 1 / 14, 7), (-1 / 4, 7 / 16, 1 / 14, 7), (0, 1 / 6, 1 / 14, 7), (2 / 9, 0.5 - 31 / 240, 1 / 14, 7),
                        (1 / 10, 0.5 + 1 / 24, 1 / 24, 5)):
        s.star(x + dx, y, r, "FFFFFF", n, inner=4 / 9)
    return s


_DRAW: dict[str, Callable[[], _Sheet]] = {
    "ireland": lambda: _columns("169B62 FFFFFF FF883E"),
    "france": lambda: _columns("0055A4 FFFFFF EF4135"),
    "italy": lambda: _columns("008C45 F4F9FF CD212A"),
    "belgium": lambda: _columns("000000 FDDA24 EF3340"),
    "romania": lambda: _columns("002B7F FCD116 CE1126"),
    "nigeria": lambda: _columns("008751 FFFFFF 008751"),
    "ivory_coast": lambda: _columns("FF8200 FFFFFF 009A44"),
    "peru": lambda: _columns("D91023 FFFFFF D91023"),
    "germany": lambda: _rows("000000 DD0000 FFCC00"),
    "spain": lambda: _rows("AD1519 FABD00 AD1519", (1, 2, 1)),
    "netherlands": lambda: _rows("AE1C28 FFFFFF 21468B"),
    "austria": lambda: _rows("C8102E FFFFFF C8102E"),
    "poland": lambda: _rows("FFFFFF DC143C"),
    "hungary": lambda: _rows("CE2939 FFFFFF 477050"),
    "bulgaria": lambda: _rows("FFFFFF 00966E D62612"),
    "estonia": lambda: _rows("0072CE 000000 FFFFFF"),
    "latvia": lambda: _rows("9D2235 FFFFFF 9D2235", (2, 1, 2)),
    "lithuania": lambda: _rows("FDB913 006A44 C1272D"),
    "luxembourg": lambda: _rows("EF3340 FFFFFF 00A3E0"),
    "indonesia": lambda: _rows("CE1126 FFFFFF"),
    "colombia": lambda: _rows("FCD116 003893 CE1126", (2, 1, 1)),
    "sweden": lambda: _nordic("006AA7", [("FECC02", 2)], 6, 10),
    "denmark": lambda: _nordic("C8102E", [("FFFFFF", 4)], 14, 28),
    "finland": lambda: _nordic("FFFFFF", [("003580", 3)], 6.5, 11),
    "norway": lambda: _nordic("BA0C2F", [("FFFFFF", 4), ("00205B", 2)], 8, 16),
    "iceland": lambda: _nordic("02529C", [("FFFFFF", 4), ("DC1E35", 2)], 9, 18),
    "czechia": _czechia, "greece": _greece, "switzerland": _switzerland, "united_kingdom": _united_kingdom,
    "england": _england, "scotland": _scotland, "united_states": _united_states, "canada": _canada, "jamaica": _jamaica,
    "cuba": _cuba, "bahamas": _bahamas, "chile": _chile, "japan": _japan, "south_korea": _south_korea, "china": _china,
    "india": _india, "bangladesh": _bangladesh, "vietnam": _vietnam, "turkey": _turkey, "united_arab_emirates": _emirates,
    "kuwait": _kuwait, "ghana": _ghana, "senegal": _senegal, "south_africa": _south_africa, "australia": _australia,
}


@lru_cache(maxsize=1)
def _file_list() -> dict[str, dict]:
    return {r["country"]: r for r in json.loads((FILES / "flags.json").read_text(encoding="utf-8"))}


def _from_file() -> dict[str, dict]:
    """{country: file, source, licence} of the flags that are not drawn by our code."""
    try:
        return _file_list()
    except (OSError, ValueError, KeyError, TypeError):     # HS8: these countries then have no flag in this clip
        return {}


def has_flag(country: str) -> bool:
    return country in _DRAW or (country in _from_file() and (FILES / _from_file()[country]["file"]).is_file())


# Where the picture lies in the flag when only a part of it shows: 0 is the side at the pole, 1 the far side, 0.5 the middle.
_ANCHOR = {**dict.fromkeys("""united_states china greece australia new_zealand cuba bahamas chile czechia united_arab_emirates kuwait slovenia slovakia
                               malaysia uruguay singapore philippines south_africa namibia""".split(), 0.0),
           "portugal": 0.3, "zambia": 1.0, "sri_lanka": 0.8}
NEAR_BLACK, DARK_SHARE = 0.25, 0.20


@lru_cache(maxsize=None)
def is_dark(country: str) -> bool:
    """Is more than a fifth of the flag near-black? A photograph of the country then goes first (HS7)."""
    return bool((draw(country).max(axis=2) < NEAR_BLACK * 255).mean() > DARK_SHARE)


def window(country: str, wide: int, high: int):
    """The part of the flag that fills wide x high (HS7)."""
    import cv2

    flat = draw(country)
    whole = max(wide, math.ceil(high * flat.shape[1] / flat.shape[0]))
    flat = cv2.resize(draw(country, whole), (whole, high), interpolation=cv2.INTER_CUBIC)
    x = round((whole - wide) * _ANCHOR.get(country, 0.5))
    return flat[:, x : x + wide].copy()


def draw(country: str, wide: int = WIDTH):
    """The flat flag, BGR, `wide` pixels wide; one from a file keeps the shape that it has there."""
    import cv2

    if country not in _DRAW:
        flat = cv2.imread(str(FILES / _from_file()[country]["file"]), cv2.IMREAD_COLOR)
        if flat is None:
            raise RuntimeError(f"the file of the flag of {country} is broken")
        return cv2.resize(flat, (wide, round(flat.shape[0] * wide / flat.shape[1])),
                          interpolation=cv2.INTER_AREA if wide <= flat.shape[1] else cv2.INTER_CUBIC)
    return cv2.resize(_DRAW[country]().img, (wide, round(wide * HEIGHT / WIDTH)), interpolation=cv2.INTER_AREA)


def waves(flat, t: float):
    """The cloth in the wind at `t`: the picture is shifted a little and lit by its slope."""
    import cv2
    import numpy as np

    high, wide = flat.shape[:2]
    u = wide / 900.0
    y, x = np.mgrid[0:high, 0:wide].astype(np.float32)
    grow = np.clip(x / (0.35 * wide), 0.25, 1.0)            # calmer at the hoist
    phase = 2 * math.pi * (x / (470.0 * u) - 0.85 * t) + y / (260.0 * u)
    second = 2 * math.pi * (x / (210.0 * u) - 1.3 * t) - y / (190.0 * u)
    lift = u * grow * (9.0 * np.sin(phase) + 2.5 * np.sin(second))
    slope = grow * (np.cos(phase) + 0.45 * np.cos(second))
    # a little larger than its box, so that no edge of the cloth shows
    mx = (x - wide / 2) * 0.985 + wide / 2 + 3.0 * u * grow * np.cos(phase)
    my = (y - high / 2) * 0.94 + high / 2 + lift * 0.9
    cloth = cv2.remap(flat, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE).astype(np.float32)
    light = 1.0 + 0.15 * slope
    lit = cloth * light[..., None] + 22.0 * np.clip(slope, 0.0, None)[..., None]
    return np.clip(lit, 0, 255).astype(np.uint8)
