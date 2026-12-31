"""Rules that let a brand refuse a clip after the views are in, and marketplaces that get no new clips.

`traps(...)` names the rules nobody can promise to meet when a clip is made: a minimum engagement rate, a ban on "low
engagement" accounts, or a demand about where the viewers live. A campaign with one of them is not worked: no join, no
fetch, no clip, no post. Posts that are already out are still tracked, submitted and appealed. The user can accept the
rules of one campaign (kv `rules_ok:<campaign id>`), which lifts this stop for that campaign only.

`marketplace_on(...)` answers whether a marketplace gets new clips (kv `new_clips:<source>`, "0" is off, on by default).
docs/INVARIANTS.md FR1 to FR6."""
from __future__ import annotations

import math
import re
import sqlite3
from typing import Any

from . import compliance, db, requirements

OK_PREFIX = "rules_ok:"
ENGAGEMENT_OK_KEY = "engagement_ok_pct"
ENGAGEMENT_OK_PCT = 0.2  # a stated minimum up to this is one nearly every clip meets, so it holds nothing (FR9)
MARKET_PREFIX = "new_clips:"
BLOCK_PREFIX = "unfair rules:"
MARKET_BLOCK_PREFIX = "marketplace off:"
APP_OFF_BY_DEFAULT = ("contentrewards",)  # what a new install of the app starts with

CODES = ("engagement_minimum", "low_engagement_ban", "audience_demand")
PLAIN = {
    "engagement_minimum": "It refuses clips under a set like rate, even after they got the views.",
    "low_engagement_ban": "It refuses accounts it finds to have low engagement.",
    "audience_demand": "It refuses clips when too few viewers live in the countries it wants.",
}

_PCT = r"\d{1,3}(?:[.,]\d+)?\s*%"
_BOUND = (r"(?:min(?:imum)?\.?|at least|above|over|more than|less than|under|below|reach\w*|keep|maintain|hit|need\w*|"
          r"requir\w*|must|or (?:higher|more|above)|>=?|<|≥|threshold)")
_WHERE = (r"(?:tier[- ]?(?:1|one)|t1|native|us|u\.s\.|usa|uk|u\.k\.|united states|united kingdom|canada|american|"
          r"english[- ]speaking|western)")
_WHO = r"(?:audience|viewers?|viewership|views|followers|traffic|demographics?)"
# a percentage that counts viewers ("30% US audience") is never an engagement figure of the words before it
_EPCT = rf"{_PCT}(?!\+?\s*(?:of\s+)?(?:the\s+|your\s+)?(?:{_WHERE}(?!\w)|(?:audience|viewership|followers|traffic|demographics?)\b))"
_ANY = r"(?:[^.!?;\n]|\.(?=\d))"  # inside one sentence; the point of "0.35" does not end it
_ENGAGEMENT = [
    rf"{_BOUND}{_ANY}{{0,40}}{_EPCT}{_ANY}{{0,20}}\bengagement\b",
    rf"{_BOUND}{_ANY}{{0,40}}\bengagement\b{_ANY}{{0,25}}{_EPCT}",
    rf"\bengagement\b{_ANY}{{0,30}}{_BOUND}{_ANY}{{0,15}}{_EPCT}",
    rf"\bengagement\b{_ANY}{{0,25}}{_EPCT}{_ANY}{{0,15}}{_BOUND}",
    rf"{_EPCT}\+?{_ANY}{{0,15}}\bengagement\b{_ANY}{{0,20}}{_BOUND}",
    rf"{_EPCT}\s*\+\s*engagement\b",
    r"\b(?:min(?:imum)?\.?|required) engagement(?: rate)?\b",
]
_LOW = [
    r"\blow[- ]engagement (?:accounts?|pages?|channels?|clips?|videos?|posts?)\b",
    r"\b(?:accounts?|pages?|channels?|clips?|videos?|posts?|it) (?:with|has|have|had|that ha(?:s|ve)|show(?:s|ing)?|get(?:s|ting)?) "
    r"(?:very |too |extremely )?low engagement\b",
    r"\b(?:very|too|extremely|way too) low (?:of )?(?:an )?engagement\b",
    r"\bengagement (?:is|was) (?:very |too |way too )?low\b",
]
_AUDIENCE = [
    rf"{_PCT}\+?[^.!?;\n]{{0,25}}(?<![\w.]){_WHERE}(?!\w)[^.!?;\n]{{0,20}}\b{_WHO}\b",
    rf"{_PCT}\+?[^.!?;\n]{{0,15}}\b{_WHO}\b[^.!?;\n]{{0,60}}(?<![\w.]){_WHERE}(?!\w)",
    rf"\b{_WHO}\b[^.!?;\n]{{0,45}}{_PCT}\+?[^.!?;\n]{{0,15}}(?<![\w.]){_WHERE}(?!\w)",
    rf"(?<![\w.]){_WHERE}(?!\w)[^.!?;\n]{{0,15}}\b{_WHO}\b[^.!?;\n]{{0,15}}\b(?:required|only|mandatory|needed|must|majority)\b",
    rf"\b(?:must|required|mandatory|only|need|needs|majority|mostly)\b[^.!?;\n]{{0,30}}(?<![\w.]){_WHERE}(?!\w)[^.!?;\n]{{0,15}}\b{_WHO}\b",
    rf"\b{_WHO}\b[^.!?;\n]{{0,20}}\b(?:must|should|has to|have to|required|mostly)\b[^.!?;\n]{{0,25}}(?<![\w.]){_WHERE}(?!\w)",
    rf"\b(?:tier[- ]?|t)[23](?:\s*(?:&|and|or|/|,|to|-)\s*(?:tier[- ]?|t)?[23])?\s*{_WHO}\b",
    rf"{_PCT}\+? {_WHO} from (?:markets|countries)\b",
    rf"(?<![\w.]){_WHERE}(?!\w)(?:-based)?\s+creators?\s+only\b",
    rf"(?<![\w.]){_WHERE}(?!\w)\s+majority\b",  # "Tier 1 majority, Tier 2 accepted"
    r"\b(?:screenshot|proof)\b[^.!?;\n]{0,45}\b(?:analytics|insights)\b[^.!?;\n]{0,45}\b(?:country|countries|location|demographics|region)\b",
]
# "no minimum engagement", "engagement does not matter", "we do not require ..." state that the rule is absent
_ABSENT = re.compile(r"\b(?:no|without(?: any| a)?|not (?:a|any)|there is no|there'?s no|don'?t (?:have|need|require)(?: any| an?)?|"
                     r"do(?:es)? not (?:have|need|require)(?: any| an?)?|isn'?t (?:a|any)|never (?:ask|require)\w*(?: for)?(?: any| an?)?|"
                     r"(?<![\d.,])0(?:[.,]0+)?\s*%)"
                     rf"\s+(?:set |fixed |strict |specific )?(?:{_PCT}\+?\s*)?$", re.I)
_ABSENT_AFTER = re.compile(r"[^.!?;\n]{0,12}\b(?:(?:is|are) (?:not |n't )(?:needed|required|a requirement)|isn'?t (?:needed|required)|"
                           r"aren'?t (?:needed|required)|not (?:needed|required)|does(?: not|n'?t) matter|optional)\b", re.I)
# "minimum engagement rate is 0%" asks for nothing
_ZERO_AFTER = re.compile(r"\s*(?:is|of|at|:|=)?\s*0(?:[.,]0+)?\s*%", re.I)
# "low engagement clips are not rejected", "... are eligible for payout" allow what the rule would refuse
_LOW_ALLOWED = re.compile(r"[^.!?;\n]{0,12}\b(?:(?:is|are|will be|get|gets) (?:still |also )?(?:eligible|accepted|allowed|fine|ok|okay|welcome|paid|approved)\b"
                          r"(?!\s+(?:only|if|when|unless))|"
                          r"(?:(?:is|are|was|were|will|do|does|can) ?(?:not|never)|(?:is|are|was|were|do|does)n'?t|won'?t|never)(?: be| get)? "
                          r"(?:rejected|refused|declined|denied|disqualified|removed|banned|excluded|penali[sz]ed|a (?:problem|reason)))", re.I)
_SENTENCE_END = re.compile(r"[!?;\n]|\.(?!\d)")
_ANY_PCT = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")
_FIGURE_BELOW = re.compile(r"[ \t]*[:=]?\s{0,4}((?:at least |min\w* |[>≥=]+ ?)?\d[^\n]*)", re.I)
_RX = {"engagement_minimum": [re.compile(p, re.I) for p in _ENGAGEMENT],
       "low_engagement_ban": [re.compile(p, re.I) for p in _LOW],
       "audience_demand": [re.compile(p, re.I) for p in _AUDIENCE]}


def _text(raw: str) -> str:
    t = compliance.strip_html_to_text(raw or "") or ""
    t = t.replace("’", "'").replace("‘", "'").replace("*", " ").replace("_", " ")
    t = re.sub(r"(?<=\d)\s*(?:percent|per cent)\b", "%", t, flags=re.I)
    return re.sub(r"[ \t\u00a0]+", " ", t)


def _only_zero(part: str) -> bool:
    """Every percentage in `part` is zero, so it asks for nothing ("minimum 0% engagement")."""
    pcts = re.findall(r"(\d{1,3}(?:[.,]\d+)?)\s*%", part)
    return bool(pcts) and all(float(p.replace(",", ".")) == 0 for p in pcts)


def engagement_ok_pct(conn: sqlite3.Connection) -> float:
    """The highest stated minimum engagement (percent) that does not hold a campaign; a bad stored value counts as 0."""
    raw = db.kv_get(conn, ENGAGEMENT_OK_KEY)
    if raw is None:
        return ENGAGEMENT_OK_PCT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) and 0 <= value <= 100 else 0.0


def _within(m: "re.Match[str]", text: str, limit: float, field: float) -> bool:
    """The sentence around this engagement demand names only percentages up to `limit`; one without any percentage is
    read with the campaign's own number, when it has one."""
    if limit <= 0:
        return False
    start = max((x.end() for x in _SENTENCE_END.finditer(text, 0, m.start())), default=0)
    after = _SENTENCE_END.search(text, m.end())
    pcts = [float(a.replace(",", ".")) for a in _ANY_PCT.findall(text[start:after.start() if after else len(text)])]
    if not pcts and (below := _FIGURE_BELOW.match(text, m.end())):  # a heading with its figure on the next line
        pcts = [float(a.replace(",", ".")) for a in _ANY_PCT.findall(below[1])]
    if not pcts:
        return 0 < field <= limit
    return all(p <= limit for p in pcts)


def _stated(rx: "re.Pattern[str]", text: str, code: str = "", limit: float = 0.0, field: float = 0.0) -> bool:
    return any(not (code == "engagement_minimum" and _within(m, text, limit, field)) and not _only_zero(m[0]) and not _ABSENT.search(text[max(0, m.start() - 45):m.start()]) and not _ABSENT_AFTER.match(text, m.end())
               and not _ZERO_AFTER.match(text, m.end())
               and not (code == "low_engagement_ban" and _LOW_ALLOWED.match(text, m.end()))
               for m in rx.finditer(text))


def traps(campaign: Any, extra_text: str = "", limit: float = ENGAGEMENT_OK_PCT) -> list[str]:
    """The codes of CODES this campaign states in its fields, brief or full rules, in CODES order, each at most once.
    A minimum engagement up to `limit` percent is not one of them."""
    own = "\n".join(str(getattr(campaign, k, "") or "") for k in ("title", "brief_text"))
    text = _text(f"{own}\n{extra_text or ''}")
    field = float(getattr(campaign, "min_engagement_pct", None) or 0)
    hit = {code: any(_stated(rx, text, code, limit, field) for rx in rxs) for code, rxs in _RX.items()}
    if field > 0 and not field <= limit:
        hit["engagement_minimum"] = True
    from . import clipsterbrief

    geo = (getattr(campaign, "score_factors", None) or {}).get("geo_rules") or []
    clipster_geo = clipsterbrief.applies(campaign) and any(
        isinstance(rule, dict) and rule.get("operator") in {"gte", "lte"} and rule.get("threshold") is not None
        for rule in geo
    )
    if clipster_geo or "audience_requirement" in requirements.unmet(campaign, extra_text):
        hit["audience_demand"] = True
    return [code for code in CODES if hit[code]]


def describe(codes: list[str]) -> str:
    return " ".join(PLAIN[c] for c in codes if c in PLAIN)


def _norm(source: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(source or "").lower())


def marketplace_on(conn: sqlite3.Connection, source: Any) -> bool:
    return str(db.kv_get(conn, f"{MARKET_PREFIX}{_norm(source)}", "1")).strip() != "0"


def set_marketplace(conn: sqlite3.Connection, source: Any, on: bool) -> None:
    db.kv_set(conn, f"{MARKET_PREFIX}{_norm(source)}", "1" if on else "0")


def accepted(conn: sqlite3.Connection, campaign_id: str) -> bool:
    return db.kv_get(conn, f"{OK_PREFIX}{campaign_id}") is not None


def block(conn: sqlite3.Connection, campaign: Any, extra_text: str = "") -> str | None:
    """"marketplace off: <source>" or "unfair rules: <code>[, <code>]", else None."""
    if not marketplace_on(conn, campaign.source):
        return f"{MARKET_BLOCK_PREFIX} {_norm(campaign.source)}"
    if accepted(conn, campaign.id):
        return None
    codes = traps(campaign, extra_text, engagement_ok_pct(conn))
    return f"{BLOCK_PREFIX} {', '.join(codes)}" if codes else None
