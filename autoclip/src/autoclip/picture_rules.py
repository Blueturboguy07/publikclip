"""Campaign picture and attribution demands, with quotes from the rules."""

from __future__ import annotations

import re
from dataclasses import dataclass

_FULL = re.compile(
    r"\b(?:full[ -]*screen|full[ -]+bleed|edge[ -]*to[ -]*edge|borderless|"
    r"fill(?:s|ing)?[ \t]+(?:(?:the|your)[ \t]+)?(?:(?:whole|entire|full)[ \t]+)?(?:9[ \t]*[:x][ \t]*16[ \t]+)?(?:screen|frame|canvas)|"
    r"(?:use|cover)[ \t]+(?:the[ \t]+)?(?:whole|entire|full)[ \t]+(?:9[ \t]*[:x][ \t]*16[ \t]+)?(?:frame|canvas|screen)|"
    r"(?:no|without|avoid|never|free (?:of|from)|don't|do not)\s+(?:(?:use|add|include)\s+)?(?:any\s+)?"
    r"(?:(?:black|colored|coloured|visible|added|empty)\s+)?"
    r"(?:borders?|bars?|padding|letter[ -]*box(?:es|ed|ing)?|pillar[ -]*box(?:es|ed|ing)?|background[ -]+blur|"
    r"(?:black\s+or\s+)?blur(?:red|ry|ring)?[ -]+(?:fill|bands?|bars?|backgrounds?|borders?|padding|edges?)|"
    # A bare "no blur" speaks of the picture. "No blur on faces" or "never blur out names" speaks of a thing in it.
    r"blur(?:ring|red)?(?=\s*(?:[.,;:!)\n]|$|(?:and|or)\b|(?:at|on|around)\s+the\s+(?:top|bottom|sides?|edges?)\b))|"
    r"black\s+(?:edges?|space))|"
    r"(?:blur(?:red)?[ -]+(?:fill|bands?|bars?|backgrounds?)|(?:black\s+)?(?:borders?|bars?|padding)|"
    r"letter[ -]*box(?:ing)?|pillar[ -]*box(?:ing)?)"
    r"\s+(?:(?:is|are)\s+)?(?:not allowed|prohibited|forbidden))\b",
    re.I,
)
_NEGATIVE = re.compile(r"\b(?:not|never|no|don't)\s+(?:(?:use|require|need)(?:\s+for)?\s+)?(?:an?\s+|the\s+)?$", re.I)
_OPTIONAL = re.compile(r"^\s*(?:(?:layout|framing|format|picture|video|look|crop)s?\s+)?(?:\(\s*)?(?:is |are )?"
    r"(?:optional|not (?:required|necessary|needed|mandatory|a must)|if (?:wanted|desired|you (?:like|want)))\b", re.I)
_WAIVED = re.compile(r"\b(?:is|are)\s+(?:optional|not\s+(?:required|necessary|needed|mandatory))\b", re.I)
_OPEN = re.compile(
    r"\b(?:start|open|lead|begin)\s+(?:the\s+(?:clip|video)\s+)?(?:on|with)\s+(?:(?:the|your|its)\s+)?(?:(?:best|strongest)\s+)?(?:spoken\s+)?"
    r"(?:hook|strongest (?:line|quote)|best (?:line|quote))\b|"
    r"\b(?:put\s+)?(?:(?:the|your|its)\s+)?(?:strongest|best)\s+(?:spoken\s+)?"
    r"(?:line|quote)\s+(?:(?:comes?|goes?|must come|must go)\s+)?first\b|"
    r"\b(?:strongest|best|hook)\s+(?:spoken\s+)?(?:line|quote|hook)?\s*[^.;\n]{0,65}?"
    r"\b(?:first|within)\s+(?:(?:the|its)\s+)?(?:2|two)\s*(?:seconds?|secs?|s)\b", re.I,
)
_EPISODE = re.compile(
    r"\b(?:link\s+(?:back\s+)?(?:to\s+)?(?:the\s+)?(?:full|entire|original)\s+(?:episode|podcast|show)|"
    r"(?:include|add|share|provide|paste)\s+(?:a\s+|the\s+)?(?:link|url)\s+(?:to|for)\s+(?:the\s+)?"
    r"(?:full|entire|original)\s+(?:episode|podcast|show)|"
    r"(?:full|entire|original)\s+(?:episode|podcast|show)\s+(?:link|url)|"
    r"link\s+(?:back\s+)?to\s+(?:the\s+)?(?:source|episode))\b", re.I,
)
_CAPTION = r"(?:caption|description|post)s?"
_CREDIT_NAME = re.compile(
    r"\b(?:credit|attribute|name|mention)\s+(?:to\s+)?(?:the\s+)?(?P<name>[^\n,;:]{2,100}?)"
    r"\s+(?:by name\s+)?(?:in|on)\s+(?:(?:your|the|every|each|all)\s+)?" + _CAPTION + r"\b", re.I,
)
_GIVE_CREDIT = re.compile(
    r"\b(?:give|include|add)\s+(?:credit|attribution)\s+(?:to|for)\s+(?:the\s+)?(?P<name>[^\n,;:]{2,100}?)"
    r"\s+(?:in|on)\s+(?:(?:your|the|every|each|all)\s+)?" + _CAPTION + r"\b", re.I,
)
_REVERSE_CREDIT = re.compile(
    r"\b(?:caption|description)s?\s+(?:must|should|has to|needs to)\s+"
    r"(?:include\s+(?:the\s+)?(?:name|credit)\s+(?:of|for|to)\s+|credit\s+|name\s+)"
    r"(?:the\s+)?(?P<name>[^\n,;:.]{2,100}?)(?=\s+and\b|[,;:.]|$)", re.I,
)
_GENERIC = {"show", "podcast", "source", "creator", "host", "channel", "original creator", "show by name", "podcast by name"}


@dataclass(frozen=True)
class Demands:
    picture_fill: str = ""
    hook_first: str = ""
    caption_credit: str = ""
    show_name: str = ""
    episode_link: str = ""


def _demand(text: str, pattern: re.Pattern) -> re.Match | None:
    for hit in pattern.finditer(text):
        if (not _NEGATIVE.search(text[max(0, hit.start() - 28):hit.start()]) and not _WAIVED.search(hit[0])
                and not _OPTIONAL.match(text[hit.end():])):
            return hit
    return None


def read(brief: str, campaign_title: str = "") -> Demands:
    """Read explicit demands. Store the source words, as on a rule sheet."""
    fill = _demand(brief, _FULL)
    opening = _demand(brief, _OPEN)
    episode = _demand(brief, _EPISODE)
    credit = _demand(brief, _CREDIT_NAME) or _demand(brief, _GIVE_CREDIT) or _demand(brief, _REVERSE_CREDIT)
    name = credit["name"] if credit else ""
    if combined := re.search(r"\s+and\s+(?=" + _EPISODE.pattern + ")", name, re.I):
        name = name[:combined.start()]
    name = name.strip(" \"'“”‘’")
    title = re.sub(r"\s+(?:(?:short[- ]?form |video )?clipping(?: campaign)?|clips?(?: campaign)?|campaign)\s*$",
                   "", campaign_title, flags=re.I)
    if name.casefold() in _GENERIC or not name and episode:
        name = title.strip()
    if name.startswith("@"):
        # Handle-only credit is the existing required-mentions rule.
        credit = None
        name = title.strip() if episode else ""
    if name.casefold() in _GENERIC:
        name = ""
    return Demands(fill[0] if fill else "", opening[0] if opening else "", credit[0] if credit else "", name,
                   episode[0] if episode else "")
_FORBIDS_GRAPHICS_SAFE = (
    re.compile(
        r"\b(?:no|without|remove|avoid|(?:do\s+not|don'?t|never|must\s+not)\s+(?:use|add|include|show|leave))\s+"
        r"(?:any\s+)?(?:(?:tiktok|instagram|ig|youtube|yt|snapchat|facebook|third[- ]party|other|other\s+platforms?'?s?|"
        r"platform|competitor|unaffiliated|non[- ]affiliated)\s+(?:(?:or|and)\s+)?)+watermarks?\b",
        re.I,
    ),
    re.compile(
        r"\b(?:any\s+)?(?:unaffiliated|third[- ]party|other\s+platforms?'?s?|tiktok|instagram|youtube|platform)\s+"
        r"watermarks?(?:\s+and\s+logos?)?\b",
        re.I,
    ),
    re.compile(
        r"\bwatermarks?\s+(?:from|of)\s+(?:other\s+platforms?|tiktok|instagram|youtube|another\s+(?:platform|app))\b",
        re.I,
    ),
    re.compile(
        r"\b(?:do\s+not|don'?t|never|must\s+not)\s+use\s+(?:any\s+)?[^.!?\n]{0,120}\b"
        r"(?:that\s+(?:is|are)\s+)?not\s+affiliated\s+with\s+(?:this|the)\s+campaign\b",
        re.I,
    ),
    re.compile(
        r"\bno\s+(?:(?:added|extra|background|custom|outside)\s+)?"
        r"(?:graphics?|overlays?|visuals?|visual\s+elements?|music|sounds?|sound\s+effects?|sfx|audio)\s+"
        r"(?:is\s+|are\s+)?(?:required|needed|necessary)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:do\s+not|don'?t|no|never|must\s+not)\s+(?:alter|modify|change|edit)\s+(?:the\s+)?(?:video|clip|footage|picture|frame)\b"
        r"[^.!?;,\n]{0,60}?\b(?:misrepresent|mislead|out\s+of\s+context|distort|defam)\w*",
        re.I,
    ),
)

_FORBIDS_GRAPHICS_MOD = (
    r"(?:(?:added|extra|additional|new|custom|on[- ]screen|visual|animated|motion|pop[- ]?up|like|reaction|social|"
    r"outside|external|unrelated|background|unlicensed|non[- ]?commercial|third[- ]?party|other|copyrighted)\s+"
    r"(?:(?:or|and)\s+)?)*"
)

_FORBIDS_GRAPHICS_NOUN = (
    _FORBIDS_GRAPHICS_MOD
    + r"(?:graphics?|overlays?|stickers?|icons?|animations?|pop[- ]?ups?|visual\s+effects?|vfx|visual\s+elements?|"
    r"visuals?|elements?|badges?|buttons?|watermarks?|cta\s+(?:graphics?|overlays?|buttons?)|"
    r"sound\s+effects?|sfx|audio\s+effects?|sounds?|music(?:\s+tracks?)?|audio)"
)

_FORBIDS_VERB = r"(?:add|use|put|place|include|overlay|show|insert|introduce|layer|mix|play)"

_FORBIDS_GRAPHICS_PATTERNS = (
    re.compile(
        r"\b(?:no|without|avoid|free\s+(?:of|from)|never(?:\s+" + _FORBIDS_VERB + r")?|"
        r"(?:do\s+not|don'?t|must\s+not|cannot|can'?t|should\s+not|shouldn'?t)\s+" + _FORBIDS_VERB + r")\s+"
        r"(?:any\s+)?"
        r"(?:(?:[a-z0-9'-]+(?:\s+[a-z0-9'-]+){0,3}\s*(?:,\s*(?:or\s+)?|\bor\s+)){0,4})?"
        + _FORBIDS_GRAPHICS_NOUN + r"\b",
        re.I,
    ),
    re.compile(
        r"\b(?:do\s+not|don'?t|must\s+not|never|cannot|can'?t)\b[^.;!?\n]{0,120}\b(?:or|nor)\s+"
        + _FORBIDS_VERB + r"\s+(?:any\s+)?" + _FORBIDS_GRAPHICS_NOUN + r"\b",
        re.I,
    ),
    re.compile(
        r"\b" + _FORBIDS_GRAPHICS_NOUN
        + r"\s+(?:is|are)?\s*(?:not\s+allowed|not\s+permitted|prohibited|forbidden|banned|strictly\s+prohibited|strictly\s+forbidden|disallowed)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:do\s+not|don'?t|never|must\s+not)\s+(?:alter|modify|change|edit)\s+(?:the\s+)?(?:video|clip|footage|picture|frame)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:clean|unmodified|unaltered|original)\s+(?:footage|video|picture)\s+only\b",
        re.I,
    ),
    re.compile(
        r"\b(?:native|original|source|provided|raw|show'?s?|clip'?s?)\s+(?:audio|sound)\s+(?:only|exclusively)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:only|exclusively)\s+(?:use\s+)?(?:the\s+)?(?:native|original|source|provided|raw)\s+(?:audio|sound)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:use|keep|stick\s+to|leave)\s+(?:only|exclusively)\s+(?:the\s+)?(?:native|original|source|provided|raw)\s+(?:audio|sound)\b",
        re.I,
    ),
)


def forbids_graphics(text: str) -> str:
    """Return the matched quote when campaign rules forbid added graphics, overlays, or picture edits; else ''."""
    if not text:
        return ""
    cleaned = text.replace("\u2019", "'")
    for safe in _FORBIDS_GRAPHICS_SAFE:
        cleaned = safe.sub(" ", cleaned)
    for part in re.split(r"[!;\r\n]+|(?<=\?)|\.(?!\w)", cleaned):
        s = part.strip()
        if not s:
            continue
        for pat in _FORBIDS_GRAPHICS_PATTERNS:
            m = pat.search(s)
            if m:
                return m.group(0).strip()
    return ""
