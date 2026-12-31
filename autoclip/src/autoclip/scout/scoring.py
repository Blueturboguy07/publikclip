"""Campaign scoring and hard gates (SPEC.md section 1). Pure: no I/O, no network.

    E_clip = Pmin * Pa * Pb * Pc * Pr * min(V * r * (1-f) / 1000, C * (1-f))
    Score  = E_clip * 60 / minutes_per_clip

computed per platform we run an account on; the best platform wins. Every factor
is stored in `Campaign.score_factors`. Inputs the adapters know but `Campaign`
has no field for (per-platform min payout, launch date, payout model) travel in
`score_factors["inputs"]`, which `score()` reads and preserves.

All priors are unproven starting values. Override under `settings.scout:` in
accounts.yaml (Config.settings["scout"]) or pass `priors=`.
"""

from __future__ import annotations

import copy
import dataclasses
import logging
import math
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timezone
from typing import Any

from .. import campaignreads, clipsterbrief, joinpolicy, requirements
from ..types import Campaign

log = logging.getLogger("autoclip.scout")

DEFAULT_PLATFORMS = ("instagram", "youtube")  # v1 scope when accounts.yaml has none yet

GAMBLING_ADULT_PATTERNS = [
    r"\bcasinos?\b", r"\bslots?\b(?!\s+(?:are\s+)?(?:available|left|open|remaining|filled|per|for)\b)", r"\bgambl\w*", r"\bsportsbooks?\b", r"\bbetting\b", r"\bbet ?365\b",
    r"\b1 ?win\b", r"\b1\s*x[\s._-]*bet\b", r"\b1\s*x[\s._-]*(?:casino|slots|games|sport)\b",
    r"\bmel ?bet\b", r"\bmost ?bet\b", r"\brain ?bet\b", r"\broo ?bet\b", r"\bvavada\b",
    r"\bstake\.(?:com|us|bet|gg|io)\b", r"\bstake\s+(?:casino|sportsbook|betting|bets?|slots?|gambling|poker|promo|bonus)\b",
    r"\bbetway\b", r"\bduel ?bits\b", r"\bjackpot ?city\b", r"\broll ?bit\b", r"\bbc\s*\.\s*game\b", r"\bbcgame\b",
    r"\bbovada\b", r"\bbet ?online\b", r"\bmy ?bookie\b", r"\bunibet\b", r"\b888\s*(?:casino|sport|poker)\b",
    r"\bpoker\b(?![- ]?faced?s?\b)", r"\bpoker ?stars\b", r"\bgg ?poker\b", r"\bparty ?poker\b", r"\bblackjack\b", r"\broulette\b", r"\bporn\w*",
    r"\bdraft ?kings\b", r"\bfan ?duel\b", r"\bbet ?mgm\b", r"\bbet ?rivers\b", r"\bbet ?fair\b", r"\bbetsson\b",
    r"\bpoints ?bet\b", r"\bespn\s+bet\b", r"\bhard\s+rock\s+bet\b", r"\bcaesars\s+sportsbook\b",
    r"\bpari ?match\b", r"\b22 ?bet\b", r"\b20 ?bet\b", r"\bcloud ?bet\b", r"\bgamdom\b",
    r"\bshuffle\.(?:com|io)\b", r"\bcsgo\s*(?:roll|empire|luck)\b", r"\bsportsbet\.io\b", r"\bbit ?casino\b",
    r"\bchumba\s+casino\b", r"\bslots\.lv\b", r"\bignition\s+casino\b", r"\bladbrokes\b", r"\bwilliam\s+hill\b", r"\bpaddy\s+power\b",
    r"\bprize ?picks\b", r"\bparlays?\b", r"\b(?:bonus|free) bets?\b", r"\bfree spins?\b", r"\b(?:first[- ]?)?deposit bonus\b",
    r"\b(?:bonus|promo|referral) code\b[^.!?\n]{0,45}\b(?:bet|bets|betting|casino|sportsbook|deposit|wager|spins?|odds|gambl\w*)\b",
    r"\b(?:bet|bets|betting|casino|sportsbook|deposit|wager|spins?|odds|gambl\w*)\b[^.!?\n]{0,45}\b(?:bonus|promo) code\b",
    r"\bnsfw\b", r"\badult content\b", r"\berotic\b", r"\bsweepstakes casino\b",
    # adult-creator platforms and adult terms (a bare "18+" is an age rule on many clean campaigns, so it only counts
    # when it describes the content, creators or platform)
    r"\bfanvue\b", r"\bfansly\b", r"\bmanyvids\b", r"\bloyalfans\b", r"\bfancentro\b", r"\bjust ?for ?fans\b",
    r"\bonly ?fans\b", r"\bchaturbate\b", r"\bstripchat\b", r"\bcamsoda\b", r"\bcam ?girls?\b",
    r"\bai[\s-]+(?:girlfriends?|boyfriends?|waifus?|girls?|model creators?|models? creators?)\b",
    r"\bvirtual girlfriends?\b", r"\badult (?:creators?|platforms?|sites?|entertainment|industry|models?)\b",
    r"\b18\+\s*(?:content|creators?|platforms?|videos?|material|sites?|models?)\b",
    r"\bxxx\b", r"\bhentai\b", r"\bexplicit (?:content|material)\b", r"\bsex(?:ual)? content\b",
]

# Briefs that forbid the edits our originality gate needs (captions, cards, joins, overlays).
FORBIDDEN_EDIT_PATTERNS = [
    r"\b(?:do not|don'?t|no|never|without)\s+(?:any\s+)?(?:edit|editing|edits)\b",
    r"\bunedited\b",
    r"\b(?:do not|don'?t|never)\s+add\s+(?:any\s+)?(?:text|captions?|subtitles?|overlays?|graphics?|cards?|music)\b",
    r"\bno\s+(?:text\s+|caption\s+|graphic\s+)?overlays?\b",
    r"\braw footage only\b", r"\bposted as[- ]is\b", r"\bexactly as (?:provided|given)\b",
]
# Phrases that look forbidding but are not (checked first, then removed from the text).
FORBIDDEN_EDIT_SAFE = [
    r"\bno\s+(?:full\s+)?vods?\b", r"\bunedited\s+(?:stream|vod)s?\s+segments?\b",
    r"\bno\s+unedited\b", r"\bnot?\s+unedited\b", r"\bevery clip must be an edit\b",
    r"\bre-?(?:up)?(?:load|post)(?:s|ed|ing)?\s+(?:\w+\s+){0,3}?without\s+(?:any\s+)?edit(?:s|ing)?\b",  # bans the unedited copy
    # bans a dishonest edit, not editing: "No edits that misrepresent the show", "Do not edit the footage in a way that misleads"
    r"\b(?:do not|don'?t|no|never)\s+(?:any\s+)?edit(?:s|ing)?\b(?:(?!\b(?:and|or|nor|but)\b)[^.!?;,\n]){0,60}?\b(?:misrepresent|mislead|out of context|distort|defam)\w*",
]

# Brief signals that lower Pr (our clips are transformed cuts, not filmed UGC).
PR_PENALTIES = [
    (r"\bface on camera\b|\bshow your face\b|\bon[- ]camera\b|\bfilm yourself\b|\byour own footage\b", 0.3, "needs_creator_on_camera"),
    (r"\bvoice ?over\b|\bvoiceover\b", 0.85, "voiceover_mentioned"),
    (r"\bno ai\b|\bai[- ]generated (?:voice|content) (?:is )?(?:not allowed|banned|prohibited)", 0.8, "ai_restricted"),
]


# Our accounts are English and US-based: campaigns that target another language or country are out.
_LANG_NAMES = (r"fran[cç]ais|francaise?|french|espa[nñ]ol|espanola|spanish|deutsch|german|hindi|portugu[eê]s|portuguese|"
               r"italiano|italian|arabic|turkish|t[uü]rk[cç]e|russian|indonesian|bahasa|japanese|korean|vietnamese|"
               r"tagalog|filipino|polish|dutch|nederlands|swahili|thai|urdu|bengali|tamil|persian|farsi|ukrainian")
_COUNTRY_NAMES = (r"france|brazil|brasil|latam|latin america|africa|nigeria|south africa|kenya|ghana|india|indonesia|"
                  r"mexico|spain|germany|italy|portugal|turkey|t[uü]rkiye|russia|japan|korea|vietnam|philippines|thailand|"
                  r"pakistan|bangladesh|egypt|saudi arabia|uae|dubai|middle east|colombia|argentina|chile|peru|poland|"
                  r"netherlands|china|europe|asia|mena|morocco|algeria|tunisia|ukraine|malaysia|singapore|emea|apac|gcc|"
                  r"southeast asia|south asia|saudi|qatar|kuwait|iraq|iran|israel|greece|romania|hungary|czech republic|"
                  r"sweden|norway|denmark|finland|belgium|switzerland|austria|venezuela|ecuador|bolivia|uruguay|"
                  r"hong kong|taiwan|nepal|sri lanka|ethiopia|tanzania|uganda|senegal|serbia|croatia|bulgaria|lebanon")
_ENGLISH_COUNTRIES = r"uk|united kingdom|britain|canada|australia|new zealand|ireland"
GEO_LANG_TITLE = [
    r"\ben\s+(?:" + _LANG_NAMES + r")\b", r"\bin\s+(?:" + _LANG_NAMES + r")\b",
    r"\b(?:" + _LANG_NAMES + r")[\s-]+(?:speaking|language|only|audience|creators?|clips?|version|content|channel)\b",
    r"\b(?:fran[cç]ais|espa[nñ]ol|deutsch|portugu[eê]s|italiano)\b",
    r"\b(?:" + _COUNTRY_NAMES + r")\b",
]
GEO_LANG_BRIEF = [
    r"\b(?:in|en)\s+(?:" + _LANG_NAMES + r")\b",
    r"\b(?:" + _LANG_NAMES + r")[\s-]+(?:speaking|language|only|audience|creators?|clips?|version)\b",
    r"\b(?:in|from|for|targeting|target|to|within)\s+(?:the\s+)?(?:" + _COUNTRY_NAMES + r")\s+(?:audience|market|viewers?|creators?|only)\b",
    r"\b(?:" + _COUNTRY_NAMES + r")[\s-]+(?:based|audience|market|only|viewers?|creators?)\b",
    r"\b(?:target(?:ing)?|audience|market)s?\s*(?::|is|are|in)?\s*(?:the\s+)?(?:" + _COUNTRY_NAMES + r")\b",
]
_VIEWS_ORIGIN = re.compile(
    r"\b(?:views?|viewers?|traffic|audience|engagement)\b[^.\n]{0,50}?\b(?:from|in|located in|based in)\s+"
    r"(?:the\s+)?(?P<where>[^.\n]{0,60})", re.I)
_COUNTRY_ANY = re.compile(r"\b(?:" + _COUNTRY_NAMES + "|" + _ENGLISH_COUNTRIES + r")\b", re.I)
_US_NAMES = re.compile(r"\b(?:us|usa|u\.s\.a?\.?|united states|america|american)\b", re.I)

UGC_PATTERNS = [
    r"\bugc\b", r"\bface[- ]to[- ]camera\b", r"\btestimonials?\b", r"\bunboxing (?:video|by you|yourself)\b",
    r"\byou (?:unbox|unboxing)\b",
]


# Brief-wide country check: a non-US country name as a standalone capitalised word anywhere in the brief ("Europe",
# "Turkey"), not "New Mexico", and not negated ("not India", "no Brazil").
_COUNTRY_BRIEF = re.compile(r"(?<![\w-])(?:%s)(?![\w-]|['’]s\b)" % _COUNTRY_NAMES, re.I)
_NEW_MEXICO = re.compile(r"new\s+$", re.I)
_US_CASED = re.compile(r"\b(?:US|USA|U\.S\.A?\.?|United States|America|Americans?)\b")


def _is_latin(ch: str) -> bool:
    try:
        return unicodedata.name(ch).startswith("LATIN")
    except ValueError:
        return False


def non_latin_ratio(text: str) -> float:
    """Share of the letters in `text` that are not Latin script (0.0 when it has no letters)."""
    letters = [ch for ch in text or "" if ch.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for ch in letters if not _is_latin(ch)) / len(letters)


# Stopwords that are distinctive for their language: words that are also common English words (a, in, me, he, die,
# was, as, no, an, am, come, plus, par, pelo, sin) are left out on purpose.
_STOPWORDS: dict[str, frozenset[str]] = {
    "en": frozenset("the and to of is you your for with that this will are on be it by from or we our can all have must not at "
                    "if they their has was but what when how who which more about into out up one any each per your clips "
                    "clip video videos post posts content views".split()),
    "es": frozenset("el los las del que por con para una es se su sus al lo como más pero ya este esta estos esto muy sin sobre "
                    "también hasta hay donde desde todo todos nos les ni contra otros ese eso ante ellos entre cuando "
                    "porque qué vídeos videos tu tus puedes debes deben nuestro nuestra".split()),
    "fr": frozenset("le les des du une et est que qui pour dans ce pas sur avec vous nous sont ou au aux ne se par votre vos notre "
                    "cette ces mais comme être fait faire vidéo vidéos sans tout tous ont il elle ils sera peut doit "
                    "doivent chaque aussi très".split()),
    "de": frozenset("der die das und ist nicht ein eine mit für auf den dem von zu auch sich wir sie dass oder wenn aber wie bei "
                    "nach werden wird kann über nur mehr noch zum zur einen einer eines ihre dein deine dich euch unser "
                    "videos müssen musst bitte jeder".split()),
    "nl": frozenset("de het een en van dat niet zijn ik je op met voor ook maar als aan er dan naar bij nog wel deze jouw jullie "
                    "zich worden wordt geen uit om meer kunnen kun ons onze hebben heeft tijdens moet moeten elke "
                    "filmpjes video's jouw".split()),
    "pt": frozenset("os as do da dos das em um uma para com não nao que se por mais como mas foi são tem você voce seu sua seus "
                    "suas ao aos pelo pela também ser está muito quando já isso esse essa conteúdo vídeos ganhe "
                    "ganhar deve devem".split()),
    "it": frozenset("il lo gli di che un una per con non sono del della dei delle nel nella più come anche ma questo questa essere "
                    "hai tuo tua tuoi alla allo ai agli può puoi fare cui suo suoi ogni dovrai devi video contenuti".split()),
    "ar": frozenset("في من على إلى عن مع هذا هذه أن لا ما كل أو التي الذي".split()),
}
_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?", re.UNICODE)


def detect_language(text: str, min_words: int = 12) -> str | None:
    """Non-English language code (es, fr, de, nl, pt, it, ar) when the text is plainly written in it, else None. A plain
    stopword count: at least 4 and at least 15 percent of the words must be that language's stopwords, and they must
    outnumber English ones 2 to 1. Arabic script (over 30 percent of the letters) also counts."""
    words = [w.lower() for w in _WORD.findall(text or "")]
    if non_latin_ratio(text or "") > 0.30 and sum(1 for ch in text if ch.isalpha()) >= 8:
        return "ar" if any("\u0600" <= ch <= "\u06ff" for ch in text) else "non_latin"
    if len(words) < min_words:
        return None
    en = sum(1 for w in words if w in _STOPWORDS["en"])
    best, best_n = None, 0
    for lang, sw in _STOPWORDS.items():
        if lang == "en":
            continue
        n = sum(1 for w in words if w in sw)
        if n > best_n:
            best, best_n = lang, n
    if best and best_n >= 4 and best_n / len(words) >= 0.15 and best_n >= 2 * en:
        return best
    return None


_CURRENCY_SYMBOLS = re.compile(
    r"[€£₹¥₩₺₽₦₱]|\bR\$|(?<![\w])(?:eur|euros?|gbp|inr|brl|try|aud|cad|mxn|ngn|zar|rub)\s*\d|\d[\d.,]*\s*(?:eur|euros?|gbp|inr|brl)\b|"
    r"\b(?:paid|payouts?|payments?|pay)\s+(?:is\s+|are\s+)?in\s+(?:eur|euros?|gbp|pounds?|inr|rupees?|reais|real|pesos?|naira|lira)\b", re.I)


def currency_hit(title: str, brief: str, currency: Any = None) -> str | None:
    """The non-USD payout currency a campaign shows: an explicit currency field that is not USD, or a currency symbol or
    code next to an amount in the title or brief. None when the campaign pays in dollars (or shows nothing)."""
    cur = str(currency or "").strip().upper()
    if cur and cur not in ("USD", "US$", "$"):
        return cur.lower()
    m = _CURRENCY_SYMBOLS.search(f"{title or ''} {brief or ''}")
    return m.group(0).strip().lower() if m else None


def geo_language_hits(title: str, brief: str, currency: Any = None) -> list[str]:
    """Phrases showing a campaign targets a non-English language, a non-US country audience or pays in a non-USD
    currency (empty when none)."""
    hits: list[str] = []
    for pat in GEO_LANG_TITLE:
        m = re.search(pat, title or "", re.I)
        if m:
            hits.append(m.group(0))
            break
    if not hits and (title or "") and non_latin_ratio(title) > 0.5 and sum(1 for ch in title if ch.isalpha()) >= 3:
        hits.append("non_latin_title")
    if not hits:
        hits = _matches(GEO_LANG_BRIEF, brief or "", skip_negated=True)
    if not hits:
        for m in _VIEWS_ORIGIN.finditer(brief or ""):
            where = m.group("where")
            c = _COUNTRY_ANY.search(where)
            if c and not _US_NAMES.search(where):
                hits.append(c.group(0))
                break
    # A country name anywhere in the brief, as a proper noun, not negated ("not India", "New Mexico"). A brief that
    # also names the US ("viewers must be in the US or the Philippines") still accepts our audience, so it passes.
    if not hits and not _US_CASED.search(brief or ""):
        for m in _COUNTRY_BRIEF.finditer(brief or ""):
            b = brief or ""
            if not m.group(0)[:1].isupper() or _NEW_MEXICO.search(b[max(0, m.start() - 4):m.start()]):
                continue
            if _NEGATION.search(b[max(0, m.start() - 30):m.start()]):
                continue
            hits.append(m.group(0))
            break
    if not hits:
        lang = detect_language(brief or "")
        if lang:
            hits.append(f"language_{lang}")
    if not hits:
        cur = currency_hit(title, brief, currency)
        if cur:
            hits.append(f"currency_{cur}")
    return [h.strip().lower() for h in hits]


@dataclass
class Priors:
    v_default: float = 1500.0  # expected views per clip on our account (re-fit weekly)
    v_by_platform: dict[str, float] = field(default_factory=dict)
    fee_cpm: float = 0.10  # Content Rewards creator fee, standard CPM campaigns
    fee_legacy: float = 0.07
    fee_flat_large: float = 0.0  # per-post/retainer with budget >= 5000
    pa_default: float = 0.60  # approval probability, brand-new account, no history
    pa_accepted: float = 0.85  # campaign we are already accepted into
    pa_by_kind: dict[str, float] = field(default_factory=dict)
    pr_by_kind: dict[str, float] = field(default_factory=lambda: {
        "clipping": 0.80, "music": 0.65, "logo": 0.50, "app_promo": 0.45, "ugc": 0.30})
    minutes_per_clip: float = 5.0
    # Listing cards omit the per-platform minimum payout. Until the campaign page is read, assume the
    # platform median ($2.00, Content Rewards clipping data 2026-11-10) so unread cards are not overrated.
    min_payout_default_usd: float = 2.0
    # The minimum payout is not a fixed dollar amount: it scales with the rate (read 2026-12-01 on 53 detail pages the
    # minimum is 1000 to 2000 views' worth at any rate, median 1500). A flat $2 on a $20 CPM card meant 100 views
    # to qualify instead of about 2000 and overrated that card 3 to 4 times. Unread cards assume at least this many views.
    min_views_default: float = 1500.0
    minutes_by_kind: dict[str, float] = field(default_factory=lambda: {
        "clipping": 5.0, "music": 5.0, "logo": 8.0, "app_promo": 12.0, "ugc": 15.0})
    budget_gate: float = 0.85  # drop when spent/total is over this
    min_remaining_usd: float = 500.0  # remaining budget under this scales Pb down
    lead_days: float = 3.0  # days from now to our first approved clip (warm-up, clip, approval)
    slack_full_days: float = 10.0  # slack at which Pc reaches 1.0
    payout_delay_days: dict[str, float] = field(default_factory=lambda: {
        "cpm": 13.0,  # 7 days earning + 3 day hold + about 3 days approval
        "perPost": 3.0, "flat": 3.0, "retainer": 30.0})
    pmin_model: str = "exponential"  # P(views >= m) = exp(-m / V)
    accepted_campaign_ids: list[str] = field(default_factory=list)
    gambling_adult_patterns: list[str] = field(default_factory=lambda: list(GAMBLING_ADULT_PATTERNS))
    forbidden_edit_patterns: list[str] = field(default_factory=lambda: list(FORBIDDEN_EDIT_PATTERNS))
    # Per-post (flat) payouts count at most this many dollars per clip in the expected value: a flat amount is paid per
    # approved post, often with few slots, so it must not outrank a CPM clip just because the headline is big.
    # 2.5 is about what a typical CPM clip is worth to us (V 1500 views at a $1.5 to $2 CPM, after the fee). At the old
    # $5 a flat $250 post scored 18.8, above every CPM campaign (tops 12 to 15), though a flat fee pays once per
    # approved post and these campaigns allow few posts.
    flat_per_post_cap_usd: float = 2.5
    # A flat-fee campaign that allows only k posts per creator is worth k posts, not an endless stream: its per-clip value
    # is scaled by min(1, k / flat_slots_ref) when the page states k.
    flat_slots_ref: float = 10.0
    # A CPM above this is treated as a data or unit error (Coworker's page lists $1,000 per 1K views with a $250 minimum
    # and $1,000 maximum, which is a per-video flat fee typed as a CPM): the campaign is gated as rate_suspect unless its
    # page text states the same figure per 1K views.
    suspect_cpm_usd: float = 50.0
    # Scout run knobs
    detail_top_n: int = 25  # campaign pages fetched per run (best preliminary scores first)
    # Campaign pages read from sitemap.xml per run (they are on no listing page). The sitemap holds about 900
    # campaigns, and a page costs 3 s at the polite rate, so 250 a run (about 12 minutes) at one scout every 6 h covers
    # all of it within a day. Unseen pages first, then stored in-lane ones whose 6 h detail cache expired.
    sitemap_extra: int = 250
    detail_ttl_hours: float = 6.0
    # Second line of defense: no real campaign should score above this (tops are about 12 to 15); anything higher is a
    # parsing or unit error, so the score is clamped and a warning logged.
    score_clamp: float = 50.0

    def v(self, platform: str) -> float:
        return float(self.v_by_platform.get(platform, self.v_default))

    @classmethod
    def from_cfg(cls, cfg: Any) -> "Priors":
        p = cls()
        over = (getattr(cfg, "settings", None) or {}).get("scout") or {}
        names = {f.name for f in dataclasses.fields(cls)}
        for k, v in over.items():
            if k in names:
                cur = getattr(p, k)
                if isinstance(cur, dict) and isinstance(v, dict):
                    merged = dict(cur)
                    merged.update(v)
                    v = merged
                setattr(p, k, v)
        return p


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _now(now: datetime | None) -> datetime:
    n = now or datetime.now(timezone.utc)
    return n if n.tzinfo else n.replace(tzinfo=timezone.utc)


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _account_platforms(cfg: Any) -> tuple[list[str], bool]:
    """Platforms of active accounts. Second value True when we fell back to defaults."""
    try:
        plats = sorted({a.platform.lower() for a in cfg.active_accounts() if a.platform})
    except Exception:
        plats = []
    if plats:
        return plats, False
    return list(DEFAULT_PLATFORMS), True


_NEGATION = re.compile(r"(?:\bno|\bnot|\bnever|\bavoid|\bwithout|\bban(?:ned)?|\bprohibited|\bno-)\W+(?:\w+\W+){0,3}$", re.I)


_NEGATED_AFTER = re.compile(r"[-\s]?free\b", re.I)  # "NSFW-free", "adult content free"


def _matches(patterns: list[str], text: str, skip_negated: bool = False) -> list[str]:
    hits = []
    for pat in patterns:
        for m in re.finditer(pat, text, re.I):
            if skip_negated and (_NEGATION.search(text[max(0, m.start() - 30):m.start()])
                                 or _NEGATED_AFTER.match(text, m.end())):
                continue
            hits.append(m.group(0))
            break
    return hits


# Unedited-state phrases forbid editing only when demanded positively ("Submit unedited clips",
# "Post without edits"). Inside a ban ("Don't: clips without edits", "No raw unedited reuploads"),
# they forbid unedited uploads, meaning edits are required rather than forbidden.
_UNEDITED_STATE_PATTERNS = (
    r"\bwithout\s+(?:any\s+)?(?:edit|editing|edits)\b",
    r"\bwith\s+no\s+(?:edit|editing|edits)\b",
    r"\bunedited\b",
    r"\braw footage only\b",
    r"\bposted as[- ]is\b",
    r"\bexactly as (?:provided|given)\b",
)
_BAN_LINE_RE = re.compile(
    r"^\s*(?:don'?t|do not|never|avoid|banned|forbidden|not allowed)\s*[:\-]\s*",
    re.I,
)
_BAN_CLAUSE_PREFIX_RE = re.compile(
    r"\b(?:don'?t|do not|can'?t|cannot|stop|never|no|not|avoid|ban(?:ned)?|forbid(?:den)?|prohibit(?:ed)?)\b",
    re.I,
)
_CLAUSE_SPLIT_RE = re.compile(r"([.!?;,]+)")


def _strip_banned_unedited_phrases(text: str) -> str:
    out_lines: list[str] = []
    for line in text.splitlines():
        if _BAN_LINE_RE.match(line):
            cleaned_line = line
            for pat in _UNEDITED_STATE_PATTERNS:
                cleaned_line = re.sub(pat, " ", cleaned_line, flags=re.I)
            out_lines.append(cleaned_line)
            continue
        parts = _CLAUSE_SPLIT_RE.split(line)
        rebuilt: list[str] = []
        for idx, part in enumerate(parts):
            if idx % 2 == 1:
                rebuilt.append(part)
                continue
            clause = part
            for pat in _UNEDITED_STATE_PATTERNS:
                def _drop_if_negated(match: re.Match[str], _c: str = clause) -> str:
                    prefix = _c[:match.start()]
                    return " " if _BAN_CLAUSE_PREFIX_RE.search(prefix) else match.group(0)
                clause = re.sub(pat, _drop_if_negated, clause, flags=re.I)
            rebuilt.append(clause)
        out_lines.append("".join(rebuilt))
    return "\n".join(out_lines)


def forbidden_edit_hits(text: str, patterns: list[str]) -> list[str]:
    cleaned = text.replace("\u2019", "'")
    for safe in FORBIDDEN_EDIT_SAFE:
        cleaned = re.sub(safe, " ", cleaned, flags=re.I)
    cleaned = _strip_banned_unedited_phrases(cleaned)
    return _matches(patterns, cleaned)


def rate_confirmed(rate: float, inputs: dict[str, Any], title: str, brief: str) -> bool:
    """True when the campaign page was read (not just its listing card) and its text states this rate per 1K views
    ("$1,000 per 1K", "$1000/1k", "$1000 CPM")."""
    if not inputs.get("detail"):
        return False
    amount = r"\$\s*%s(?:\.0+)?" % re.escape(f"{rate:g}") if rate == int(rate) else r"\$\s*%s" % re.escape(f"{rate:g}")
    if rate >= 1000:
        amount = r"\$\s*(?:%d,%03d|%d)(?:\.0+)?" % (int(rate) // 1000, int(rate) % 1000, int(rate))
    pat = amount + r"\s*(?:/|per|a|every)?\s*(?:1\s*k\b|1,?000\s*views|thousand|k\s*views)|" + amount + r"\s*cpm\b"
    return bool(re.search(pat, f"{title or ''} {brief or ''}", re.I))


def payout_type(c: Campaign) -> str:
    return str((c.score_factors.get("inputs") or {}).get("payout_type") or "cpm")


def score(c: Campaign, cfg: Any, now: datetime | None = None, priors: Priors | None = None, *, has_logo: bool = False) -> Campaign:
    """Return a copy of `c` with `score` and `score_factors` filled. Gated campaigns get score 0."""
    pr = priors or Priors.from_cfg(cfg)
    n = _now(now)
    out = copy.deepcopy(c)
    inputs: dict[str, Any] = dict((c.score_factors or {}).get("inputs") or {})
    ptype = str(inputs.get("payout_type") or "cpm")
    structured_clipster = clipsterbrief.applies(c) and clipsterbrief.data(c).get("complete")
    brief = c.brief_text or ""
    if structured_clipster:
        brief = "\n".join(r["quote"] for r in clipsterbrief.data(c).get("rows", []) if r["kind"] != "dont")
    extra_req = [str(u) for u in (c.source_footage_urls or []) if u]
    if structured_clipster:
        for _r in clipsterbrief.data(c).get("rows", []):
            if _r.get("kind") != "dont":
                extra_req.extend(str(lk) for lk in (_r.get("links") or []) if lk)
        extra_req.extend(str(lk) for lk in (clipsterbrief.data(c).get("links") or []) if lk)
    for _k in ("brand", "sponsor", "website", "bio_link", "required_words", "required_links", "logo_url", "folder_name"):
        _v = inputs.get(_k)
        if isinstance(_v, str) and _v.strip():
            extra_req.append(_v.strip())
        elif isinstance(_v, (list, tuple)):
            extra_req.extend(str(x).strip() for x in _v if str(x or "").strip())
    text = "\n".join([c.title or "", brief, str(inputs.get("category") or ""), *extra_req])

    gates: list[str] = []

    # ---- gates that need no math
    if inputs.get("status") not in (None, "active"):
        gates.append(f"campaign_not_active:{inputs.get('status')}")
    if c.requires_application and c.id not in set(pr.accepted_campaign_ids):
        gates.append("requires_application_not_accepted")
    bad = _matches(pr.gambling_adult_patterns, text, skip_negated=True)
    if bad:
        gates.append(f"gambling_or_adult:{bad[0].lower()}")
    elif joinpolicy.topic(c) == "gambling or betting":  # the same rule as joining (GB1): accounts, tags, spellings
        gates.append("gambling_or_adult:gambling or betting")
    content_types = [str(x).lower() for x in (inputs.get("content_types") or [])]
    ugc_hits = _matches(UGC_PATTERNS, f"{c.title or ''} {c.brief_text or ''}", skip_negated=True)
    if c.kind == "ugc" or any(t.startswith("ugc") for t in content_types) or (ugc_hits and not structured_clipster):
        gates.append("not_clipping:ugc" + (f":{ugc_hits[0].lower()}" if ugc_hits else ""))
    geo_hits = geo_language_hits(c.title or "", c.brief_text or "", inputs.get("currency"))
    if geo_hits and not structured_clipster:
        gates.append(f"geo_or_language_targeted:{geo_hits[0]}")
    edit_hits = forbidden_edit_hits(c.brief_text or "", pr.forbidden_edit_patterns)
    if edit_hits:
        gates.append(f"brief_forbids_required_edits:{edit_hits[0].lower()}")
    gates.extend(f"requirements_unmet:{code}" for code in requirements.blocking(c, has_logo=has_logo))  # a rule the bot cannot satisfy (a warning-only code is no gate)
    if rule := clipsterbrief.blocking_row(clipsterbrief.checklist(c, unread=[], has_visual=True, fixed_only=True)):
        gates.append(f"Clipster brief: {rule['reason']}")
    ends = _parse_dt(c.ends_at)
    if ends is not None and ends <= n:
        gates.append("campaign_ended")
    gates.extend(g for g in campaignreads.cannot(c) if not any(x.startswith(g) for x in gates))

    # ---- budget
    total, spent = c.budget_total, c.budget_spent
    progress: float | None = None
    remaining: float | None = c.budget_left_usd
    if total and total > 0 and spent is not None:
        progress = spent / total
        remaining = max(0.0, total - spent)
        if progress > pr.budget_gate:
            gates.append(f"budget_spent_over_{int(pr.budget_gate * 100)}pct:{progress:.0%}")

    # ---- platforms
    ours, fallback = _account_platforms(cfg)
    usable = [p for p in c.platforms if p in ours]
    if not usable:
        gates.append("no_account_on_campaign_platforms")
    linked = (c.score_factors or {}).get("linked_platforms")
    if linked is not None and str(c.source).lower() == "clipster" and c.platforms and not set(c.platforms) & set(linked):
        gates.append("no_linked_account_on_campaign_platforms")

    # ---- payout timing (Pc)
    deadline = getattr(cfg, "deadline", None)
    deadline_dt = datetime.combine(deadline, dtime(23, 59), tzinfo=timezone.utc) if hasattr(deadline, "year") \
        else (_parse_dt(str(deadline)) if deadline else None)
    days_left = (deadline_dt - n).total_seconds() / 86400.0 if deadline_dt else None
    if days_left is not None and days_left < 0:
        days_left = None  # the date has passed: it must not stop every campaign for good (FR8)
    if ptype == "pool":
        delay = None
    elif c.payout_delay_days is not None:
        delay = float(c.payout_delay_days)
    else:
        delay = pr.payout_delay_days.get(ptype, pr.payout_delay_days.get("cpm", 13.0))
    if ptype == "pool":
        pc = 0.0
        slack = None
        gates.append("cannot_cash_out_by_deadline:pool_pays_at_campaign_end")
    elif days_left is None:
        slack, pc = None, 1.0
    else:
        slack = days_left - pr.lead_days - float(delay)
        pc = _clamp(0.25 + 0.75 * slack / pr.slack_full_days) if slack > 0 else 0.0
        if slack <= 0:
            gates.append(f"cannot_cash_out_by_deadline:slack_{slack:.1f}d")

    # ---- Pa, Pr, minutes
    pa = pr.pa_by_kind.get(c.kind, pr.pa_default)
    if c.requires_application and c.id in set(pr.accepted_campaign_ids):
        pa = pr.pa_accepted
    prb = pr.pr_by_kind.get(c.kind, 0.5)
    pr_notes: list[str] = []
    for pat, mult, tag in PR_PENALTIES:
        if re.search(pat, c.brief_text or "", re.I):
            prb *= mult
            pr_notes.append(tag)
    minutes = pr.minutes_by_kind.get(c.kind, pr.minutes_per_clip)

    # ---- Pb: P(budget lasts until our payout)
    horizon = pr.lead_days + (delay if delay is not None else 30.0)
    pb_notes: list[str] = []
    if progress is None:
        pb = 0.5
        if remaining is None:
            pb_notes.append("budget_unknown")
        elif pr.min_remaining_usd > 0:
            pb *= _clamp(remaining / pr.min_remaining_usd)
            pb_notes.append("budget_left_only")
    else:
        pb = _clamp(1.0 - progress)  # never zero at exactly the gate: 85 percent spent is still allowed
        launched = _parse_dt(inputs.get("launched_at"))
        if launched is not None and spent and spent > 0:
            age_d = max(0.5, (n - launched).total_seconds() / 86400.0)
            burn = spent / age_d
            days_to_empty = (remaining or 0.0) / burn if burn > 0 else 1e9
            pb = _clamp(0.5 * pb + 0.5 * _clamp(days_to_empty / horizon))
            pb_notes.append(f"burn_per_day={burn:.0f},days_to_empty={days_to_empty:.1f}")
        if remaining is not None and pr.min_remaining_usd > 0:
            pb *= _clamp(remaining / pr.min_remaining_usd)

    # ---- per-platform E_clip
    min_pay = inputs.get("min_payout_usd_by_platform") or {}
    max_pay = inputs.get("max_payout_usd_by_platform") or {}
    min_clip_views = float(inputs.get("min_clip_views") or 0)
    flat = inputs.get("flat_per_post_usd")
    if inputs.get("fee_schedule") and "legacy" in str(inputs["fee_schedule"]).lower():
        fee = pr.fee_legacy
    else:
        fee = pr.fee_cpm
    if ptype in ("perPost", "retainer") and (total or 0) >= 5000:
        fee = pr.fee_flat_large
    if inputs.get("fee") is not None:  # a source with its own clipper fee (Vyro 0, Clipster 0.05) states it
        fee = float(inputs["fee"])

    per_platform: dict[str, Any] = {}
    assumed_min: list[str] = []
    best_p: str | None = None
    best_e = 0.0
    for p in sorted(set(c.platforms)):
        v = pr.v(p)
        r = float(c.cpm_by_platform.get(p, 0.0) or 0.0)
        cap = max_pay.get(p, c.max_payout_per_clip)
        cap = float(cap) if cap is not None else None
        if ptype in ("perPost",) and flat:
            slots = float(inputs.get("max_submissions_per_user") or 0)
            slot_scale = _clamp(slots / pr.flat_slots_ref) if slots > 0 else 1.0
            term_a = min(float(flat), pr.flat_per_post_cap_usd) * (1 - fee) * slot_scale
            m = min_clip_views
        elif r > 0:
            if r > pr.suspect_cpm_usd and not rate_confirmed(r, inputs, c.title, c.brief_text) \
                    and not any(g.startswith("rate_suspect") for g in gates):
                gates.append(f"rate_suspect:{p}=${r:g}_per_1k")
            term_a = v * r * (1 - fee) / 1000.0
            mp = min_pay.get(p)
            if mp is None:
                mp = 0.0 if inputs.get("detail") else max(pr.min_payout_default_usd, r * pr.min_views_default / 1000.0)
                assumed_min.append(p)
            m = max(min_clip_views, float(c.min_views or 0), float(mp) / r * 1000.0)
        else:
            per_platform[p] = {"skipped": "no_rate"}
            continue
        term_b = cap * (1 - fee) if cap is not None else math.inf
        pmin = math.exp(-m / v) if m > 0 and v > 0 else 1.0
        e = pmin * pa * pb * pc * prb * min(term_a, term_b)
        per_platform[p] = {
            "V": v, "r": r, "fee": fee, "C": cap, "min_views_needed": round(m, 1),
            "Pmin": round(pmin, 4), "views_term": round(term_a, 4),
            "cap_term": None if math.isinf(term_b) else round(term_b, 4),
            "E_clip": round(e, 4), "usable": p in usable,
        }
        if p in usable and e > best_e:
            best_e, best_p = e, p

    if not per_platform or all("skipped" in v for v in per_platform.values()):
        gates.append("no_payout_rate")

    sc = best_e * 60.0 / minutes
    clamped_from: float | None = None
    if sc > pr.score_clamp:
        clamped_from = sc
        log.warning("scout: campaign %s %r scored %.1f, above the sanity clamp %.1f (rate %s, kind %s, payout %s); clamped",
                    c.id, c.title, sc, pr.score_clamp, c.cpm_by_platform, c.kind, ptype)
        sc = pr.score_clamp
    refusal = (c.score_factors or {}).get("policy_refusal")
    if refusal:  # CR4: the real reason comes first, and a refused campaign is not "missing a logo"
        gates = [refusal] + [g for g in gates if g not in
                             ("requirements_unmet:required_logo", "requirements_unmet:required_overlay")]
    factors: dict[str, Any] = {
        "inputs": inputs,
        "formula": "Pmin*Pa*Pb*Pc*Pr*min(V*r*(1-f)/1000, C*(1-f)) * 60/minutes_per_clip",
        "Pa": round(pa, 4), "Pb": round(pb, 4), "Pc": round(pc, 4), "Pr": round(prb, 4),
        "min_payout_assumed_for": assumed_min,
        "Pr_notes": pr_notes, "Pb_notes": pb_notes,
        "fee": fee, "minutes_per_clip": minutes,
        "budget_progress": None if progress is None else round(progress, 4),
        "budget_remaining": None if remaining is None else round(remaining, 2),
        "payout_delay_days": delay, "days_to_deadline": round(days_left, 2) if days_left is not None else None,
        "cash_out_slack_days": None if slack is None else round(slack, 2),
        "account_platforms": ours, "account_platforms_fallback": fallback,
        "platforms": per_platform,
        "best_platform": best_p,
        "e_clip": round(best_e, 4),
        "score_ungated": round(sc, 4),
        "score_clamped_from": None if clamped_from is None else round(clamped_from, 4),
        "gated": bool(gates), "gate_reasons": gates,
        "scored_at": n.isoformat(timespec="seconds"),
    }
    for meta_key in (
        "vyro_id", "slug", "geo_rules", "clipster_brief",
        "vyro_signed", "vyro_enrolled", "vyro_reserves", "vyro_restrictions",
        "account_eligible", "linked_platforms", "policy_refusal", "site_joined",
        "disclosure_tags", "disclosure_modes", "platform_mentions", "mandatory_caption_lines",
        "forbids_extra_hashtags", "on_screen_text", "caption_guidance",
    ):
        if isinstance(c.score_factors, dict) and meta_key in c.score_factors:
            factors[meta_key] = c.score_factors[meta_key]
    out.score_factors = factors
    out.score = 0.0 if gates else sc  # full precision: rounding here breaks score ratios
    return out
