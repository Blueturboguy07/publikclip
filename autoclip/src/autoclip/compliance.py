"""Authenticated campaign rule extraction and strict pre-clip / pre-post compliance gating."""

from __future__ import annotations

import dataclasses
import html
import json
import re
import sqlite3
import struct
from pathlib import Path
from typing import Any

from . import db, requirements, unpaid
from .config import DISCLOSURE_TAGS, Account
from .types import Campaign, ClipRecord

# Music-template phrases produced by music-mode hooks/overlays that must never appear on non-music campaigns.
MUSIC_TEMPLATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("wait until the bass hits", re.compile(r"\bwait until the bass hits\b", re.I)),
    ("part of the song", re.compile(r"\bpart of the song\b", re.I)),
    ("everyone replays", re.compile(r"\b(?:the part of .+ everyone replays|the drop everyone replays|everyone replays)\b", re.I)),
    ("turn your volume", re.compile(r"\bturn (?:your |up the )?volume\b", re.I)),
    ("did not have to go this hard", re.compile(r"\bdid not have to go this hard\b", re.I)),
    ("on replay", re.compile(r"\b(?:song|track|beat|drop|chorus|melody)[^.?!\n]{0,30}\breplays?\b|\bon replay\b", re.I)),
)

# LLM meta-prompt / third-person observer leak phrases that must never ship on cards or hooks.
META_PROMPT_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("source show for this campaign", re.compile(r"\bsource (?:show|footage|video) for this campaign\b", re.I)),
    ("according to the video title", re.compile(r"\baccording to the (?:video title|transcript|provided brief)\b", re.I)),
    ("intended for a", re.compile(r"\bintended for an?\b", re.I)),
    ("one speaker asks", re.compile(r"\bone speaker asks\b", re.I)),
    ("the speaker argues", re.compile(r"\bthe speaker argues\b", re.I)),
    ("the speaker explains", re.compile(r"\bthe speaker explains\b", re.I)),
    ("the host lays out", re.compile(r"\b(?:the|a) host lays out\b", re.I)),
)

# The transcript names voices S0, S1, ... or SPEAKER_1; a caption that repeats such a code was never put into words.
# S1 to S9 are also seasons and products, so those readings are left alone ("Galaxy S9", "S2 finale", "S1 E3").
SPEAKER_CODE_RE = re.compile(
    r"\bspeaker[ _-]?\d{1,2}\b|(?<![\w#@-])S0\b"
    r"|(?<![\w#@-])(?<!galaxy )(?<!samsung )(?<!season )(?<!audi )(?<!model )S[1-9]\b"
    r"(?!\s*(?:e\d|ep\b|episode|finale|premiere|trailer|season|ultra|plus|phone))", re.I)

# What else tells a season or a product from a voice, read around each match of SPEAKER_CODE_RE for S1 to S9:
# a product or series name in front; what a voice does behind (this one wins over the weaker signs that follow);
# "the S9", "in S2"; a season or a phone behind ("S1 of The Office", "S9+", "S2, episode 5"); a title in front
# ("The Office (S2)"). Everything else is a voice.
_S_NAME_BEFORE_RE = re.compile(r"\b(?:galaxy|samsung|audi|amazon|aws|model|seasons?|series)(?:['\u2019]s)?[ \t]*[(\[]?$", re.I)
_S_SPEAKS_RE = re.compile(
    r"[)\]]?[ \t]*(?::|(?:\w+ly[ \t]+)?(?:says?|said|asks?|asked|tells?|told|answers?|answered|repl(?:y|ies|ied)|explains?|"
    r"explained|argues?|argued|claims?|claimed|admits?|admitted|laughs?|laughed|thinks?|thought|agrees?|agreed|"
    r"responds?|responded|reacts?|reacted|jokes?|joked|talks?|talked|speaks?|spoke|mentions?|mentioned)\b)", re.I)
_S_ARTICLE_BEFORE_RE = re.compile(
    r"\b(?:the|an?|this|my|your|his|her|our|their|in|new|newest|latest|old|original|upcoming)[ \t]+$", re.I)
_S_THING_AFTER_RE = re.compile(
    r"\+|[)\]]?[ \t]*,?[ \t]*(?:(?:e\d+|eps?|episodes?|of(?![ \t]+course)|fe|edge|cameras?|battery|display|unboxing|review|recap|"
    r"ending|teaser)\b|(?:vs\.?|versus|or|and)[ \t]+(?:the[ \t]+|an?[ \t]+)?(?:iphone|pixel|galaxy)\b)", re.I)
# "S2's voice" is a voice, "S2's finale" and "S9's camera" are not
_S_OWNS_RE = re.compile(r"['\u2019]s\b", re.I)
_S_OWNS_THING_RE = re.compile(
    r"['\u2019]s[ \t]+(?:new[ \t]+)?(?:e\d+|eps?|episodes?|finale|premiere|trailer|teaser|ending|cast|plot|"
    r"cameras?|battery|display|screen|unboxing|review|recap)\b", re.I)
_S_TITLE_BEFORE_RE = re.compile(r"([A-Z][\w'\u2019]*)[ \t]+([A-Z][\w'\u2019]*)[ \t]*[(\[]?$")
_NOT_A_TITLE_WORD = frozenset(
    "when then what why how who where and but so or if as because before after while until since with without from to for by "
    "about on at than that is are was were does do did has have had can could will would should did not says said asks asked "
    "nobody everybody somebody anybody everyone someone anyone one he she they we you i it "
    "tells told makes made lets let gets got gives gave calls called watch meet see hear".split())


def speaker_code(text: str) -> str | None:
    """The first transcript voice code in the text, or None. Seasons, phones and other products are not codes."""
    for m in SPEAKER_CODE_RE.finditer(text):
        if not re.fullmatch(r"s[1-9]", m.group(0), re.I):
            return m.group(0)
        before, after = text[:m.start()].rsplit("\n", 1)[-1], text[m.end():].split("\n", 1)[0]
        if _S_NAME_BEFORE_RE.search(before):
            continue
        if _S_OWNS_THING_RE.match(after):
            continue
        if _S_SPEAKS_RE.match(after) or _S_OWNS_RE.match(after):
            return m.group(0)
        if _S_ARTICLE_BEFORE_RE.search(before) or _S_THING_AFTER_RE.match(after):
            continue
        title = _S_TITLE_BEFORE_RE.search(before)
        # a title in capitals throughout ("Nobody Expected S1 To Leave") proves nothing, unless the code is in brackets
        if (title and not title.group(0).isupper() and (title.group(0)[-1] in "([" or not re.match(r"[ \t]+[A-Z]", after))
                and title.group(2).lower() not in _NOT_A_TITLE_WORD
                and not re.fullmatch(r"\w{3,}ed", title.group(2))  # "The Chef Blamed S2 for it"
                and title.group(1).lower() not in _NOT_A_TITLE_WORD):
            continue
        return m.group(0)
    return None


_MUSIC_ONLY_TAGS = frozenset({"#music", "#livemusic", "#newmusic", "#musicclips", "#musicvideo"})

_COMMENT_SCRIPT_STYLE_RE = re.compile(
    r"<!--.*?-->|<\s*(?:script|style)\b[^>]*>.*?<\s*/\s*(?:script|style)\s*>",
    re.I | re.S,
)
_BR_BLOCK_CLOSE_RE = re.compile(
    r"<\s*br\s*/?\s*>|<\s*/\s*(?:p|div|li|tr|h[1-6]|section|article|blockquote|ul|ol)\s*>",
    re.I,
)
_LI_OPEN_RE = re.compile(r"<\s*li\b[^>]*>", re.I)
_ANY_TAG_RE = re.compile(r"<[^>]+>")
_CSS_COLOR_PROP_RE = re.compile(
    r"\b(?:color|background(?:-color)?|border(?:-color)?|fill|stroke|outline(?:-color)?)\s*:\s*#[0-9a-fA-F]{3,8}\b",
    re.I,
)
_TAG_TOKEN_RE = re.compile(r"(?<![\w&/:#])#[A-Za-z][A-Za-z0-9_]{1,40}\b")
_MENTION_TOKEN_RE = re.compile(r"(?<![\w./@])@[A-Za-z0-9_][A-Za-z0-9_.]{1,30}")

_NEG_BEFORE_RE = re.compile(
    r"\b(?:no|not|never|don'?t|do not|without|remove|avoid|free of|optional|optionally|may|can|if you)\b[^.!?;:\n]{0,35}$",
    re.I,
)
_NEG_AFTER_RE = re.compile(
    r"^[^.!?;:\n]{0,35}\b(?:not required|not needed|not allowed|prohibited|forbidden|banned|optional|will be rejected)\b",
    re.I,
)

# Positive watermark/logo mandates (carefully excluding "No TikTok watermarks" bans).
_WATERMARK_DEMAND_PATS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:must|required to|need to|needs to|have to|has to|make sure to)\s+"
        r"(?!not\b|never\b)(?:\w+\s+){0,3}?(?:include|add|use|place|put|keep|show|display|overlay)\b"
        r"(?:(?!\b(?:no|not|without|remove|other|third[- ]party|tiktok)\b)[^.!?;:\n]){0,45}"
        r"\b(?:watermark|logo(?:\s+overlay)?)s?\b",
        re.I,
    ),
    re.compile(
        r"\b(?:watermark|logo(?:\s+overlay)?)\s+(?:must|should|needs? to|has to|is)\s+"
        r"(?:be\s+)?(?:visible|shown|displayed|present|included|on[- ]screen|required|mandatory)"
        r"(?:[^.!?;:\n]{0,40}\b(?:entire|whole|throughout|every)\b)?",
        re.I,
    ),
    re.compile(
        r"\b(?:visible\s+(?:watermark|logo)|(?:required|mandatory)\s+watermark)\b"
        r"[^.!?;:\n]{0,40}\b(?:entire|whole|throughout|every|all|clip|video)s?\b",
        re.I,
    ),
    re.compile(
        r"\b(?:add|place|put|include|keep|overlay)\s+(?:the\s+|our\s+|provided\s+|official\s+)?"
        r"(?:@[\w.]+\s+|[\w-]+\s+)?(?:watermark|logo)\s+(?:on|in|over|across|throughout)\s+"
        r"(?:every|each|all|the\s+entire|the\s+whole)\s*(?:clip|video|post|frame)?",
        re.I,
    ),
)

_MANUAL_ANALYTICS_OR_BIO_PATS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:screen[- ]?record(?:ing)?|screenshot)s?\s+of\s+(?:your\s+)?(?:ig\s+|instagram\s+|tiktok\s+|youtube\s+)?"
        r"(?:analytics|insights|demographics|audience)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:upload|submit|provide|attach)\s+(?:a\s+|your\s+)?(?:screen[- ]?record(?:ing)?|analytics\s+video|insights\s+recording)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:must|required to|need to|have to|mandatory:?|put|add|place|include|keep)\b[^.!?;:\n]{0,35}\blink\s+in\s+(?:your\s+)?bio\b",
        re.I,
    ),
    re.compile(r"\bbio\s+(?:must|needs? to|has to)\s+(?:include|have|contain|show)\b", re.I),
    re.compile(
        r"\b(?:must|required to|need to|have to|mandatory:?)\s+(?:pin\s+a\s+comment|leave\s+a\s+pinned\s+comment|include\s+a\s+pinned\s+comment)\b"
        r"|\bpinned\s+comment\s+(?:is\s+)?(?:required|mandatory)\b",
        re.I,
    ),
)

_SOUND_DEMAND_PATS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsound campaign\b|\bofficial (?:sound|song)s?\b", re.I),
    re.compile(
        r"\b(?:must|required to|need to|have to)\s+(?:use|add|attach|include|overlay)\b[^.!?;:\n]{0,30}"
        r"\b(?:the\s+|this\s+|our\s+|provided\s+|approved\s+|campaign\s+)?(?:sound|song|audio)\b",
        re.I,
    ),
    re.compile(r"""\badd\s+(?:the\s+|this\s+|our\s+)?["'][^"'\n]{1,70}["']\s+(?:sound|song|audio)\b""", re.I),
)

_FOLLOWER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:minimum|min\.?|at least|over|more than|above|must have|need|needs|required|requires?)"
        r"(?:\s+of|\s+to\s+have)?:?\s*(?:a\s+minimum\s+of\s+|at\s+least\s+)?"
        r"(?P<n>(?:\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*[km]?)\+?\s+"
        r"(?:(?!views\b)\w+\s+){0,2}(?:followers?|subscribers?|subs)\b",
        re.I,
    ),
    re.compile(
        r"\b(?P<n>(?:\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*[km]?)(?:\+|\s+or\s+more|\s+minimum|\s+min\b)"
        r"\s+(?:(?!views\b)\w+\s+){0,2}(?:followers?|subscribers?|subs)\b",
        re.I,
    ),
    re.compile(
        r"\b(?P<n>(?:\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*[km]?)\+?\s+"
        r"(?:followers?|subscribers?|subs)\s+(?:minimum|min\b|required|requirement)\b",
        re.I,
    ),
    re.compile(
        r"(?<![\w-])(?:followers?|subscribers?|subs)(?:\s+(?:minimum|requirement))?\s*:\s*"
        r"(?P<n>(?:\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*[km]?)\+?",
        re.I,
    ),
)

_RANGE_LEN_RE = re.compile(
    r"\b(?P<a>\d{1,3})\s*(?:[-\u2013\u2014]|to)\s*(?P<b>\d{1,3})\s*(?:seconds?|secs?|s)\b",
    re.I,
)
_BETWEEN_LEN_RE = re.compile(
    r"\bbetween\s+(?P<a>\d{1,3})\s+and\s+(?P<b>\d{1,3})\s*(?:seconds?|secs?|s)\b",
    re.I,
)
_MIN_LEN_RE = re.compile(
    r"(?:\b(?:min(?:imum)?(?:\s+(?:length|duration))?|at\s+least|no\s+shorter\s+than)\s*:?\s*(?P<a>\d{1,3})\s*(?:seconds?|secs?|s)\b"
    r"|\b(?P<b_plus>\d{1,3})\s*\+\s*(?:seconds?|secs?)\b"
    r"|\b(?P<c_plus>\d{1,3})(?:seconds?|secs?|s)\+)",
    re.I,
)
_MAX_LEN_RE = re.compile(
    r"\b(?:max(?:imum)?(?:\s+(?:length|duration))?|under|at\s+most|up\s+to|no\s+(?:longer|more)\s+than)\s*:?\s*(?P<a>\d{1,3})\s*(?:seconds?|secs?|s)\b",
    re.I,
)


def strip_html_to_text(raw: str | None) -> str:
    """Convert campaign HTML or mixed text to plain text safely before scanning for #tags or rules."""
    if not raw:
        return ""
    s = str(raw)
    s = _COMMENT_SCRIPT_STYLE_RE.sub(" ", s)
    s = _LI_OPEN_RE.sub("\n- ", s)
    s = _BR_BLOCK_CLOSE_RE.sub("\n", s)
    s = _ANY_TAG_RE.sub(" ", s)
    s = _CSS_COLOR_PROP_RE.sub(" ", s)
    # Unescape AFTER stripping tags so &#39; becomes ' (never #39) and inline CSS hex attributes are already gone.
    for _ in range(2):
        unescaped = html.unescape(s)
        if unescaped == s:
            break
        s = unescaped
    s = _CSS_COLOR_PROP_RE.sub(" ", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def extract_required_tags(raw_html_or_text: str | None) -> list[str]:
    """Extract unique #Hashtag tokens from HTML/text without CSS hex color or HTML-entity false positives."""
    clean = strip_html_to_text(raw_html_or_text)
    seen: set[str] = set()
    out: list[str] = []
    for m in _TAG_TOKEN_RE.finditer(clean):
        tok = m.group(0)
        key = tok.lower()
        if key not in seen:
            seen.add(key)
            out.append(tok)
    return out


def extract_required_mentions(raw_html_or_text: str | None) -> list[str]:
    """Extract unique @handle mentions from HTML/text."""
    clean = strip_html_to_text(raw_html_or_text or "")
    seen: set[str] = set()
    out: list[str] = []
    for m in _MENTION_TOKEN_RE.finditer(clean):
        tok = m.group(0).rstrip(".,;:)")
        if len(tok) < 2:
            continue
        key = tok.lower()
        if key not in seen:
            seen.add(key)
            out.append(tok)
    return out


def extract_required_tags_and_mentions(raw_html_or_text: str | None) -> tuple[list[str], list[str]]:
    """Return `(required_tags, required_mentions)` extracted from campaign brief/requirements HTML or text."""
    return extract_required_tags(raw_html_or_text), extract_required_mentions(raw_html_or_text)


def holds_disclosure(campaign: Any, text: str) -> bool:
    """The text holds, as a whole hashtag, one of the config.DISCLOSURE_TAGS that the campaign itself requires."""
    listed = {f"#{str(t).lstrip('#').lower()}" for t in getattr(campaign, "required_tags", None) or []} & DISCLOSURE_TAGS
    return any(re.search(rf"(?<![\w&/#]){re.escape(d)}(?!\w)", text, re.I) for d in listed)


def missing_required(campaign: Any, text: str, mention_text: str | None = None) -> list[str]:
    """Reasons for each required hashtag not in `text` and each required mention not in `mention_text` (default: the
    same text). Compared whole and without case; a part of a link (site.com/@name, page/#ad) is neither. The disclosure
    tags say the same thing, so any one of those the campaign lists is enough."""
    reasons: list[str] = []
    disclosed = holds_disclosure(campaign, text)
    for req_tag in getattr(campaign, "required_tags", None) or []:
        norm_tag = req_tag if str(req_tag).startswith("#") else f"#{req_tag}"
        if disclosed and norm_tag.lower() in DISCLOSURE_TAGS:
            continue
        if not re.search(rf"(?<![\w&/#]){re.escape(norm_tag)}(?!\w)", text, re.I):
            reasons.append(f"missing_required_tag:{norm_tag}")
    for req_mention in getattr(campaign, "required_mentions", None) or []:
        norm_m = req_mention if str(req_mention).startswith("@") else f"@{req_mention}"
        # a dot belongs to the handle only when more of it follows: "@name." ends a sentence
        if not re.search(rf"(?<![\w@/.]){re.escape(norm_m)}(?!\.?\w)", text if mention_text is None else mention_text, re.I):
            reasons.append(f"missing_required_mention:{norm_m}")
    return reasons


def _parse_human_count(raw: str) -> int:
    s = raw.replace(",", "").strip().lower()
    mult = 1.0
    if s.endswith("k"):
        mult = 1_000.0
        s = s[:-1].strip()
    elif s.endswith("m"):
        mult = 1_000_000.0
        s = s[:-1].strip()
    try:
        val = int(round(float(s) * mult))
        return val if val > 0 else 0
    except ValueError:
        return 0


def _unnegated(pat: re.Pattern[str], text: str) -> list[re.Match[str]]:
    hits: list[re.Match[str]] = []
    for m in pat.finditer(text):
        before = text[max(0, m.start() - 45):m.start()]
        after = text[m.end():m.end() + 45]
        if _NEG_BEFORE_RE.search(before) or _NEG_AFTER_RE.search(after):
            continue
        hits.append(m)
    return hits


def extract_min_followers(raw_html_or_text: str | None, configuration: dict[str, Any] | None = None) -> int:
    """Extract highest applicable minimum follower/subscriber requirement from structured config + brief text."""
    found: list[int] = []
    if isinstance(configuration, dict):
        req = configuration.get("requirement") if isinstance(configuration.get("requirement"), dict) else {}
        for d in (configuration, req):
            for key in ("followerMinimum", "minFollowers", "minimumFollowers", "subscriberMinimum", "minSubscribers"):
                v = d.get(key)
                if v is not None:
                    try:
                        iv = int(float(v))
                        if iv > 0:
                            found.append(iv)
                    except (TypeError, ValueError):
                        pass
    clean = strip_html_to_text(raw_html_or_text)
    for pat in _FOLLOWER_PATTERNS:
        for m in _unnegated(pat, clean):
            val = _parse_human_count(m.group("n"))
            if val > 0:
                found.append(val)
    return max(found) if found else 0


def extract_length_limits(
    raw_html_or_text: str | None, configuration: dict[str, Any] | None = None
) -> tuple[float | None, float | None]:
    """Extract (min_length_s, max_length_s) from structured configuration + brief/rules text."""
    mins: list[float] = []
    maxes: list[float] = []
    if isinstance(configuration, dict):
        req = configuration.get("requirement") if isinstance(configuration.get("requirement"), dict) else {}
        content = configuration.get("content") if isinstance(configuration.get("content"), dict) else {}
        for d in (configuration, req, content):
            for k in ("minLengthSec", "minDurationSec", "minLength", "minDuration"):
                if d.get(k) is not None:
                    try:
                        v = float(d[k])
                        if 0 < v <= 600:
                            mins.append(v)
                    except (TypeError, ValueError):
                        pass
            for k in ("maxLengthSec", "maxDurationSec", "maxLength", "maxDuration"):
                if d.get(k) is not None:
                    try:
                        v = float(d[k])
                        if 0 < v <= 600:
                            maxes.append(v)
                    except (TypeError, ValueError):
                        pass
    clean = strip_html_to_text(raw_html_or_text)
    for rx in (_RANGE_LEN_RE, _BETWEEN_LEN_RE):
        for m in rx.finditer(clean):
            lo, hi = float(m.group("a")), float(m.group("b"))
            if 0 < lo <= hi <= 600:
                mins.append(lo)
                maxes.append(hi)
    for m in _MIN_LEN_RE.finditer(clean):
        raw_n = m.group("a") or m.group("b_plus") or m.group("c_plus")
        if raw_n:
            v = float(raw_n)
            if 0 < v <= 600:
                mins.append(v)
    for m in _MAX_LEN_RE.finditer(clean):
        v = float(m.group("a"))
        if 0 < v <= 600:
            maxes.append(v)
    lo_out = max(mins) if mins else None
    hi_out = min(maxes) if maxes else None
    if lo_out is not None and hi_out is not None and lo_out > hi_out:
        hi_out = None
    return lo_out, hi_out


def detect_must_use_provided_sound(raw_html_or_text: str | None, configuration: dict[str, Any] | None = None) -> bool:
    if isinstance(configuration, dict):
        snd = configuration.get("sound")
        if isinstance(snd, dict) and (snd.get("mustUseProvided") is True or snd.get("required") is True):
            return True
    clean = strip_html_to_text(raw_html_or_text)
    for pat in _SOUND_DEMAND_PATS:
        if _unnegated(pat, clean):
            return True
    has_mute = bool(_unnegated(re.compile(r"\bmute\b[^.!?;:\n]{0,40}\b(?:audio|sound|clip|video|original|volume)\b", re.I), clean))
    has_add_sound = bool(_unnegated(re.compile(r"\b(?:add|use|attach|pick|select)\b[^.!?;:\n]{0,40}\b(?:sound|song|track|music)\b", re.I), clean))
    return has_mute and has_add_sound


def detect_requires_watermark(
    raw_html_or_text: str | None,
    configuration: dict[str, Any] | None = None,
    *,
    watermark_configured: bool = False,
) -> bool:
    if watermark_configured:
        return False
    if isinstance(configuration, dict):
        wm = configuration.get("watermark")
        req = configuration.get("requirement") if isinstance(configuration.get("requirement"), dict) else {}
        if (isinstance(wm, dict) and wm.get("required") is True) or req.get("watermarkRequired") is True:
            return True
    clean = strip_html_to_text(raw_html_or_text)
    return any(bool(_unnegated(pat, clean)) for pat in _WATERMARK_DEMAND_PATS)


def detect_requires_manual_analytics_or_bio(
    raw_html_or_text: str | None, configuration: dict[str, Any] | None = None
) -> bool:
    if isinstance(configuration, dict):
        req = configuration.get("requirement") if isinstance(configuration.get("requirement"), dict) else {}
        if req.get("requiresAnalyticsVideo") is True or req.get("linkInBioRequired") is True:
            return True
    clean = strip_html_to_text(raw_html_or_text)
    return any(bool(_unnegated(pat, clean)) for pat in _MANUAL_ANALYTICS_OR_BIO_PATS)


# Share of a clip's views assumed to come from the countries of a better paid tier. Our own audience split is not known,
# and campaigns that check it usually ask for 40%, so the estimate stays below that.
GEO_TIER_VIEW_SHARE = 0.3


def _cents(row: Any) -> float | None:
    if not isinstance(row, dict):
        return None
    raw = row.get("rateCents") if row.get("rateCents") is not None else row.get("rate")
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def parse_geo_rates(raw: Any, platform: str = "") -> dict[str, dict[str, Any]]:
    """Content Rewards country rates as {platform: {"rest": usd or None, "tiers": [{"countries", "label", "rate_usd"}]}}.
    Reads both shapes the API uses: {"restOfWorld": [{platform, rate}], "tiers": [{platform, rate, countries, label}]}
    and a plain list of {country, rateCents} rows. `platform` names the platform of rows that carry none."""
    out: dict[str, dict[str, Any]] = {}
    rest = raw.get("restOfWorld") if isinstance(raw, dict) else None
    tiers = raw.get("tiers") if isinstance(raw, dict) else raw
    for row in rest if isinstance(rest, list) else []:
        cents, plat = _cents(row), str((row.get("platform") if isinstance(row, dict) else "") or platform).strip().lower()
        if cents is not None and plat:
            out.setdefault(plat, {"rest": None, "tiers": []})["rest"] = round(cents / 100.0, 4)
    for row in tiers if isinstance(tiers, list) else []:
        cents, plat = _cents(row), str((row.get("platform") if isinstance(row, dict) else "") or platform).strip().lower()
        if cents is None or not plat:
            continue
        lands = row.get("countries") or ([row["country"]] if row.get("country") else [])
        out.setdefault(plat, {"rest": None, "tiers": []})["tiers"].append({
            "countries": sorted({str(x).strip().upper() for x in lands if str(x).strip()}) if isinstance(lands, (list, tuple)) else [],
            "label": str(row.get("label") or ""), "rate_usd": round(cents / 100.0, 4)})
    return out


def expected_geo_rate(flat_usd: float | None, geo: dict[str, Any]) -> float:
    """Cautious USD per 1,000 views over a mixed audience: GEO_TIER_VIEW_SHARE of the views at the LOWEST paying tier, the
    rest at the rest-of-world rate. Never above the top tier, 0 only when every country pays 0."""
    base = geo.get("rest") if geo.get("rest") is not None else (flat_usd or 0.0)
    paying = [t["rate_usd"] for t in geo.get("tiers") or [] if t["rate_usd"] > 0]
    if not paying:
        return round(base, 4)
    return round(base * (1 - GEO_TIER_VIEW_SHARE) + max(base, min(paying)) * GEO_TIER_VIEW_SHARE, 4)


def parse_my_payout_terms(payload: Any) -> dict[str, dict[str, Any]]:
    """Normalize ContentRewards `/my-payout-terms` payload into `{platform_lower: {...}}`."""
    if not payload:
        return {}
    data = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
    entries: list[tuple[str, dict[str, Any]]] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and item.get("platform"):
                entries.append((str(item["platform"]).strip().lower(), item))
    elif isinstance(data, dict):
        for container_key in ("platforms", "byPlatform", "payoutTerms", "terms", "items", "rates"):
            sub = data.get(container_key)
            if isinstance(sub, list):
                for item in sub:
                    if isinstance(item, dict) and item.get("platform"):
                        entries.append((str(item["platform"]).strip().lower(), item))
            elif isinstance(sub, dict):
                for k, v in sub.items():
                    if isinstance(v, dict):
                        entries.append((str(k).strip().lower(), v))
        if not entries:
            if data.get("platform") and ("rateCents" in data or "rate" in data):
                entries.append((str(data["platform"]).strip().lower(), data))
            else:
                for k, v in data.items():
                    if isinstance(v, dict) and ("rateCents" in v or "rate" in v or "geoRates" in v):
                        entries.append((str(k).strip().lower(), v))
    out: dict[str, dict[str, Any]] = {}
    for plat, item in entries:
        if not plat:
            continue
        raw_cents = item.get("rateCents")
        if raw_cents is None:
            raw_cents = item.get("rate")
        rate_cents: float | None = None
        if raw_cents is not None:
            try:
                rate_cents = float(raw_cents)
            except (TypeError, ValueError):
                rate_cents = None
        min_cents = item.get("minPayoutCents", item.get("minPayout"))
        max_cents = item.get("maxPayoutCents", item.get("maxPayout"))
        out[plat] = {
            "rate_cents": rate_cents,
            "rate_usd": round(rate_cents / 100.0, 4) if rate_cents is not None else None,
            "min_payout_usd": round(float(min_cents) / 100.0, 2) if min_cents is not None else None,
            "max_payout_usd": round(float(max_cents) / 100.0, 2) if max_cents is not None else None,
            "geo_rates": parse_geo_rates(item.get("geoRates"), plat).get(plat) or {},
        }
    return out


def _flatten_rules_text(detail: dict[str, Any]) -> str:
    """Combine HTML description, configuration.rules, requirement text, and content.guidelines into clean plain text."""
    parts: list[str] = []
    desc = detail.get("description")
    if isinstance(desc, str) and desc.strip():
        parts.append(strip_html_to_text(desc))
    cfg = detail.get("configuration") if isinstance(detail.get("configuration"), dict) else {}
    content = cfg.get("content") if isinstance(cfg.get("content"), dict) else {}
    guidelines = content.get("guidelines")
    if isinstance(guidelines, str) and guidelines.strip():
        parts.append("Guidelines:\n" + strip_html_to_text(guidelines))
    rules = cfg.get("rules")
    if isinstance(rules, str) and rules.strip():
        parts.append("Rules:\n" + strip_html_to_text(rules))
    elif isinstance(rules, list):
        rule_lines: list[str] = []
        for r in rules:
            if isinstance(r, str) and r.strip():
                rule_lines.append("- " + strip_html_to_text(r))
            elif isinstance(r, dict):
                txt = " ".join(
                    strip_html_to_text(str(r.get(k)))
                    for k in ("title", "label", "text", "description", "rule")
                    if r.get(k)
                ).strip()
                if txt:
                    rule_lines.append("- " + txt)
        if rule_lines:
            parts.append("Rules:\n" + "\n".join(rule_lines))
    req = cfg.get("requirement")
    if isinstance(req, dict):
        for k in ("description", "notes", "instructions", "customRequirement"):
            if isinstance(req.get(k), str) and req[k].strip():
                parts.append(strip_html_to_text(req[k]))
    return "\n\n".join(p for p in parts if p).strip()


def enrich_campaign_from_cr_api(
    campaign: Campaign,
    detail_payload: dict[str, Any] | None = None,
    payout_terms_payload: Any = None,
    intake_payload: dict[str, Any] | None = None,
    *,
    watermark_configured: bool = False,
) -> Campaign:
    """Return a copy of `campaign` enriched with authenticated ContentRewards detail, payout terms, and intake."""
    c = Campaign.from_dict(campaign.to_dict())
    detail = (
        detail_payload.get("data")
        if isinstance(detail_payload, dict) and isinstance(detail_payload.get("data"), dict)
        else (detail_payload if isinstance(detail_payload, dict) else {})
    )
    cfg_obj = detail.get("configuration") if isinstance(detail.get("configuration"), dict) else {}
    req_obj = cfg_obj.get("requirement") if isinstance(cfg_obj.get("requirement"), dict) else {}

    combined_raw_parts: list[str] = []
    if detail:
        if isinstance(detail.get("description"), str):
            combined_raw_parts.append(detail["description"])
        content_obj = cfg_obj.get("content") if isinstance(cfg_obj.get("content"), dict) else {}
        if isinstance(content_obj.get("guidelines"), str):
            combined_raw_parts.append(content_obj["guidelines"])
        rules_raw = cfg_obj.get("rules")
        if isinstance(rules_raw, str):
            combined_raw_parts.append(rules_raw)
        elif isinstance(rules_raw, list):
            combined_raw_parts.extend(
                r if isinstance(r, str) else json.dumps(r) for r in rules_raw
            )

    clean_auth_text = _flatten_rules_text(detail) if detail else strip_html_to_text(c.brief_text)
    if clean_auth_text:
        c.brief_text = clean_auth_text

    raw_for_tokens = "\n".join(combined_raw_parts) if combined_raw_parts else c.brief_text
    tags = extract_required_tags(raw_for_tokens)
    existing_tag_keys = {t.lower() for t in tags}
    for t in c.required_tags:
        for ct in extract_required_tags(t):
            if ct.lower() not in existing_tag_keys:
                existing_tag_keys.add(ct.lower())
                tags.append(ct)
    c.required_tags = tags

    mentions = extract_required_mentions(raw_for_tokens)
    existing_mention_keys = {m.lower() for m in mentions}
    for m in c.required_mentions:
        for cm in extract_required_mentions(m):
            if cm.lower() not in existing_mention_keys:
                existing_mention_keys.add(cm.lower())
                mentions.append(cm)
    c.required_mentions = mentions

    lo_s, hi_s = extract_length_limits(clean_auth_text, cfg_obj)
    if lo_s is not None:
        c.min_length_s = lo_s
    if hi_s is not None:
        c.max_length_s = hi_s

    min_foll = extract_min_followers(clean_auth_text, cfg_obj)
    if min_foll > 0:
        c.min_followers = max(int(c.min_followers or 0), min_foll)

    c.must_use_provided_sound = bool(
        c.must_use_provided_sound or detect_must_use_provided_sound(clean_auth_text, cfg_obj)
    )

    access = detail.get("access") if isinstance(detail.get("access"), dict) else {}
    if "canSubmit" in access and access["canSubmit"] is not None:
        c.can_submit = bool(access["canSubmit"])
    elif "canSubmit" in detail and detail["canSubmit"] is not None:
        c.can_submit = bool(detail["canSubmit"])

    pre_approval = bool(
        req_obj.get("preApproval") is True
        or cfg_obj.get("preApproval") is True
        or detail.get("preApproval") is True
        or detail.get("requiresApplication") is True
        or c.requires_application
    )
    c.requires_pre_approval = bool(pre_approval and not bool(c.can_submit))

    c.requires_watermark = detect_requires_watermark(
        clean_auth_text, cfg_obj, watermark_configured=watermark_configured
    )
    c.requires_manual_analytics_or_bio = bool(
        c.requires_manual_analytics_or_bio
        or detect_requires_manual_analytics_or_bio(clean_auth_text, cfg_obj)
    )

    cr_status = str(detail.get("status") or "").strip().lower()
    if cr_status:
        sf = dict(c.score_factors or {})
        inp = dict(sf.get("inputs") or {})
        inp["status"] = cr_status
        sf["inputs"] = inp
        c.score_factors = sf

    pm = cfg_obj.get("payoutModel")
    rates = dict(c.platform_rates_usd or {})
    if isinstance(pm, list):
        for row in pm:
            if not isinstance(row, dict) or not row.get("platform"):
                continue
            plat = str(row["platform"]).strip().lower()
            rc = row.get("rate") if row.get("rate") is not None else row.get("amount")
            if rc is not None:
                try:
                    rates[plat] = round(float(rc) / 100.0, 4)
                except (TypeError, ValueError):
                    pass

    terms = parse_my_payout_terms(payout_terms_payload)
    if terms:
        cpm = dict(c.cpm_by_platform or {})
        ptype = str(((c.score_factors or {}).get("inputs") or {}).get("payout_type") or "cpm").lower()
        for plat, info in terms.items():
            if info["rate_usd"] is not None:
                rates[plat] = float(info["rate_usd"])
                if ptype == "cpm":
                    cpm[plat] = float(info["rate_usd"])
        c.cpm_by_platform = cpm
        if not c.platforms:
            c.platforms = sorted(terms.keys())

    # Rates by country: the tiers are stored as they are, the campaign's rate becomes the cautious expected one.
    geo = parse_geo_rates(cfg_obj.get("geoRates"))
    geo.update({plat: info["geo_rates"] for plat, info in terms.items() if info["geo_rates"]})
    geo = {plat: g for plat, g in geo.items() if g["tiers"]}
    sf = dict(c.score_factors or {})
    inp = dict(sf.get("inputs") or {})
    if geo:
        cpm = dict(c.cpm_by_platform or {})
        for plat, g in geo.items():
            rates[plat] = cpm[plat] = expected_geo_rate(rates.get(plat), g)
        c.cpm_by_platform = cpm
        inp["geo_tiers"] = geo
    else:
        inp.pop("geo_tiers", None)
    if geo or "geo_tiers" in ((c.score_factors or {}).get("inputs") or {}):
        sf["inputs"] = inp
        c.score_factors = sf
    c.platform_rates_usd = rates

    if isinstance(intake_payload, dict) and intake_payload:
        intake_val = intake_payload.get("intake")
        if isinstance(intake_val, str) and intake_val.strip():
            c.intake_open = intake_val.strip().lower() == "open"
        elif isinstance(intake_val, bool):
            c.intake_open = intake_val
        if "creatorMaxReached" in intake_payload:
            c.creator_max_reached = bool(intake_payload.get("creatorMaxReached"))
        if "held" in intake_payload:
            c.cr_held = bool(intake_payload.get("held"))

    return c


def get_account_followers(conn: sqlite3.Connection | None, account: Account | Any) -> int:
    """Best-known follower/subscriber count for `account` from account attributes or synced CR kv rows."""
    direct = getattr(account, "followers", None)
    if direct is not None:
        try:
            if int(direct) > 0:
                return int(direct)
        except (TypeError, ValueError):
            pass
    if conn is None or account is None:
        return 0
    acct_id = str(getattr(account, "id", "") or "").strip()
    if acct_id:
        raw = db.kv_get(conn, f"account_followers:{acct_id}")
        if raw:
            try:
                return max(0, int(float(raw)))
            except ValueError:
                pass
    plat = str(getattr(account, "platform", "") or "").strip().lower()
    handle = str(getattr(account, "handle", "") or "").strip().lstrip("@").lower()
    if plat and handle:
        raw = db.kv_get(conn, f"cr_followers:{plat}:{handle}")
        if raw:
            try:
                return max(0, int(float(raw)))
            except ValueError:
                pass
    return 0



_PLATFORM_ALIASES: dict[str, str] = {
    "ig": "instagram",
    "instagram": "instagram",
    "instagram_reels": "instagram",
    "reels": "instagram",
    "yt": "youtube",
    "youtube": "youtube",
    "youtube_shorts": "youtube",
    "shorts": "youtube",
    "tt": "tiktok",
    "tiktok": "tiktok",
    "twitter": "x",
    "x": "x",
}


def _canon_platform(platform: str | None) -> str:
    raw = re.sub(r"[^a-z0-9_]", "", str(platform or "").strip().lower())
    return _PLATFORM_ALIASES.get(raw, raw)


def _canon_country(country: str | None) -> str:
    raw = str(country or "US").strip().upper()
    if raw in ("USA", "UNITED STATES", "UNITED STATES OF AMERICA"):
        return "US"
    return raw


def _rule_matches_country(rule: dict[str, Any], country_code: str) -> bool:
    for key in ("country", "country_code", "countryCode", "iso", "region"):
        val = rule.get(key)
        if isinstance(val, str) and val.strip():
            return _canon_country(val) == country_code
    for key in ("countries", "country_codes", "countryCodes", "allowed_countries", "regions"):
        vals = rule.get(key)
        if isinstance(vals, (list, tuple, set)):
            normed = {_canon_country(str(v)) for v in vals if str(v).strip()}
            if normed:
                return country_code in normed
    return False


def _rule_matches_platform(rule: dict[str, Any], plat: str) -> bool:
    for key in ("platform", "social_platform", "channel"):
        val = rule.get(key)
        if isinstance(val, str) and val.strip():
            c = _canon_platform(val)
            return c in ("all", "*") or c == plat
    for key in ("platforms", "allowed_platforms", "social_platforms"):
        vals = rule.get(key)
        if isinstance(vals, (list, tuple, set)):
            normed = {_canon_platform(str(v)) for v in vals if str(v).strip()}
            if normed:
                return "all" in normed or "*" in normed or plat in normed
    return True  # rule applies across platforms unless scoped


def effective_platform_rate_in_country(
    campaign: Campaign, platform: str, country: str = "US"
) -> float | None:
    """Return effective CPM USD rate for `(campaign, platform, country)` or None when unspecified.
    Returns `0.0` whenever geo_rules or platform rates explicitly zero/exclude `platform` in `country`."""
    plat = _canon_platform(platform)
    cc = _canon_country(country)
    if not plat:
        return 0.0

    allowed_plats = [_canon_platform(p) for p in (getattr(campaign, "platforms", None) or []) if str(p).strip()]
    if allowed_plats and plat not in allowed_plats:
        return 0.0

    sf = getattr(campaign, "score_factors", None) or {}
    inputs = sf.get("inputs") if isinstance(sf.get("inputs"), dict) else {}
    geo_rules = sf.get("geo_rules")
    if geo_rules is None and isinstance(inputs, dict):
        geo_rules = inputs.get("geo_rules")

    # Inspect structured geo_rules (dict or list of rule dicts)
    if isinstance(geo_rules, dict):
        excluded = geo_rules.get("excluded_countries") or geo_rules.get("blocked_countries")
        if isinstance(excluded, (list, tuple, set)) and cc in {_canon_country(str(x)) for x in excluded}:
            return 0.0
        allowed_c = geo_rules.get("allowed_countries")
        if isinstance(allowed_c, (list, tuple, set)) and allowed_c and cc not in {_canon_country(str(x)) for x in allowed_c}:
            return 0.0
        by_country = geo_rules.get("rates_by_country") or geo_rules.get("by_country") or geo_rules
        if isinstance(by_country, dict):
            for k, v in by_country.items():
                if _canon_country(str(k)) == cc:
                    if isinstance(v, (int, float)):
                        return float(v)
                    if isinstance(v, dict):
                        for pk, pv in v.items():
                            if _canon_platform(str(pk)) in (plat, "all", "*") and isinstance(pv, (int, float)):
                                return float(pv)
        rules_list = geo_rules.get("rules")
        if isinstance(rules_list, list):
            geo_rules = rules_list

    if isinstance(geo_rules, list) and geo_rules:
        matched_country_rule = False
        explicit_allowlist = False
        country_in_allowlist = False
        for rule in geo_rules:
            if not isinstance(rule, dict):
                continue
            if not _rule_matches_platform(rule, plat):
                continue
            rtype = str(rule.get("rule_type") or rule.get("type") or rule.get("action") or "").strip().lower()
            if rtype in ("allow", "include", "whitelist") and any(
                k in rule for k in ("country", "country_code", "countries", "country_codes")
            ):
                explicit_allowlist = True
                if _rule_matches_country(rule, cc):
                    country_in_allowlist = True
            if _rule_matches_country(rule, cc):
                matched_country_rule = True
                if rule.get("allowed") is False or rule.get("blocked") is True or rtype in ("block", "exclude", "deny"):
                    return 0.0
                # Check platform-specific map inside the country rule if present
                pr_map = rule.get("platform_rates") or rule.get("rates")
                if isinstance(pr_map, dict):
                    for pk, pv in pr_map.items():
                        if _canon_platform(str(pk)) == plat and pv is not None:
                            try:
                                return float(pv)
                            except (TypeError, ValueError):
                                pass
                for rkey in (
                    "rate_per_one_thousand_views",
                    "rate_usd",
                    "cpm",
                    "cpm_usd",
                    "rate",
                    "payout_per_1k",
                ):
                    if rule.get(rkey) is not None:
                        try:
                            return float(rule[rkey])
                        except (TypeError, ValueError):
                            pass
        if explicit_allowlist and not country_in_allowlist and not matched_country_rule:
            return 0.0

    rates = {
        _canon_platform(k): float(v)
        for k, v in (getattr(campaign, "platform_rates_usd", None) or {}).items()
        if v is not None
    }
    if plat in rates:
        return rates[plat]

    cpm = {
        _canon_platform(k): float(v)
        for k, v in (getattr(campaign, "cpm_by_platform", None) or {}).items()
        if v is not None
    }
    if plat in cpm:
        return cpm[plat]

    return None


def platform_earns_in_country(campaign: Campaign, platform: str, country: str = "US") -> bool:
    """True when `platform` is allowed on `campaign` and its effective rate in `country` is strictly > $0."""
    plat = _canon_platform(platform)
    if not plat:
        return False
    allowed_plats = [_canon_platform(p) for p in (getattr(campaign, "platforms", None) or []) if str(p).strip()]
    if allowed_plats and plat not in allowed_plats:
        return False
    rate = effective_platform_rate_in_country(campaign, plat, country)
    if rate is not None:
        ptype = str(((getattr(campaign, "score_factors", None) or {}).get("inputs") or {}).get("payout_type") or "cpm").lower()
        if ptype == "cpm" and rate <= 0.0:
            return False
        # Even for non-cpm, an explicit 0.0 geo rule blocks the platform
        sf = getattr(campaign, "score_factors", None) or {}
        if sf.get("geo_rules") and rate <= 0.0:
            return False
    return True


def check_campaign_for_account(
    campaign: Campaign,
    account: Account | Any,
    follower_count: int = 0,
    *,
    watermark_configured: bool = False,
    rules_text: str = "",
) -> list[str]:
    """Return exact compliance violation codes preventing `account` from clipping/posting `campaign`. `rules_text` is
    the text of the linked rule pages; the account rules (branding, allowed platforms) are read from it and the brief."""
    reasons: list[str] = []
    if account is not None:
        rules = f"{getattr(campaign, 'title', '') or ''}\n{getattr(campaign, 'brief_text', '') or ''}\n{rules_text or ''}"
        names = requirements.branded_around(rules)
        if names and not requirements.account_is_branded(account, names):
            reasons.append(f"account_not_branded:{','.join(n or 'unknown' for n in names)}")
        allowed = requirements.post_platforms(rules)
        own = str(getattr(account, "platform", "") or "").strip().lower()
        if allowed and own and own not in allowed:
            reasons.append(f"platform_not_allowed_by_rules:{own}")
        topics = requirements.account_topics(rules)
        if topics and not topics & set(re.findall(r"\w+", str(getattr(account, "niche", "") or "").lower())):
            reasons.append(f"account_topic_required:{','.join(sorted(topics))}")
    if getattr(campaign, "status", "open") in ("gated", "done"):
        reasons.append(f"campaign_status:{campaign.status}")

    cr_state = str(((getattr(campaign, "score_factors", None) or {}).get("inputs") or {}).get("status") or "").lower()
    if cr_state and cr_state not in ("active", "open", "live"):
        reasons.append("campaign_paused")

    if getattr(campaign, "intake_open", None) is False:
        reasons.append("intake_closed")
    if getattr(campaign, "cr_held", False):
        reasons.append("campaign_held")
    if getattr(campaign, "creator_max_reached", False):
        reasons.append("creator_max_reached")

    can_sub = getattr(campaign, "can_submit", None)
    if getattr(campaign, "requires_pre_approval", False) or (
        getattr(campaign, "requires_application", False) and can_sub is False
    ):
        reasons.append("requires_pre_approval")
    elif can_sub is False:
        reasons.append("cannot_submit")

    brief = getattr(campaign, "brief_text", "") or ""
    if getattr(campaign, "must_use_provided_sound", False) or detect_must_use_provided_sound(brief):
        reasons.append("must_use_provided_sound")

    if getattr(campaign, "requires_watermark", False) or detect_requires_watermark(
        brief, watermark_configured=watermark_configured
    ):
        reasons.append("requires_watermark")

    if getattr(campaign, "requires_manual_analytics_or_bio", False) or detect_requires_manual_analytics_or_bio(brief):
        reasons.append("requires_manual_analytics_or_bio")

    plat = str(getattr(account, "platform", "") or "").strip().lower() if account is not None else ""
    camp_plats = {str(p).strip().lower() for p in (getattr(campaign, "platforms", None) or []) if p}
    if plat and camp_plats and plat not in camp_plats:
        reasons.append(f"platform_not_supported:{plat}")

    rates = {str(k).strip().lower(): float(v) for k, v in (getattr(campaign, "platform_rates_usd", None) or {}).items() if v is not None}
    if plat and plat in rates and rates[plat] <= 0.0:
        reasons.append(f"platform_rate_zero:{plat}")
    elif plat and not rates:
        cpm = {str(k).strip().lower(): float(v) for k, v in (getattr(campaign, "cpm_by_platform", None) or {}).items() if v is not None}
        ptype = str(((getattr(campaign, "score_factors", None) or {}).get("inputs") or {}).get("payout_type") or "cpm").lower()
        if ptype == "cpm" and cpm and plat in cpm and cpm[plat] <= 0.0:
            reasons.append(f"platform_rate_zero:{plat}")
    if plat and not platform_earns_in_country(campaign, plat, "US"):
        if f"platform_rate_zero:{plat}" not in reasons and f"platform_not_allowed:{plat}" not in reasons:
            reasons.append(f"platform_rate_zero:{plat}")

    eff_min_followers = max(int(getattr(campaign, "min_followers", 0) or 0), extract_min_followers(brief))
    eff_followers = int(follower_count or getattr(account, "followers", 0) or 0) if account is not None else int(follower_count or 0)
    if eff_min_followers > 0 and eff_followers < eff_min_followers:
        reasons.append(f"min_followers_unmet:{eff_followers}<{eff_min_followers}")

    return list(dict.fromkeys(reasons))


def _mp4_dimensions(path: str | Path | None) -> tuple[int | None, int | None]:
    """Read (width, height) from an MP4 `tkhd` atom if `path` is a real MP4 container; (None, None) otherwise."""
    if not path:
        return None, None
    p = Path(path)
    if not p.is_file():
        return None, None
    try:
        with open(p, "rb") as f:  # only the head: every pass looks at every ready clip for every account
            data = f.read(512_000)
    except OSError:
        return None, None
    if len(data) < 32 or (b"ftyp" not in data[:64] and b"moov" not in data[:64]):
        return None, None
    idx = 0
    while True:
        pos = data.find(b"tkhd", idx)
        if pos < 4 or pos + 4 + 84 > len(data):
            break
        idx = pos + 4
        version = data[pos + 4]
        width_off = pos + 4 + (88 if version == 1 else 76)
        if width_off + 8 > len(data):
            continue
        w_fixed, h_fixed = struct.unpack(">II", data[width_off:width_off + 8])
        w, h = w_fixed >> 16, h_fixed >> 16
        if w > 0 and h > 0:
            return int(w), int(h)
    return None, None


def _clip_meta_dict(clip_row_or_meta: ClipRecord | dict[str, Any] | Any) -> dict[str, Any]:
    if isinstance(clip_row_or_meta, dict):
        meta = dict(clip_row_or_meta)
    elif dataclasses.is_dataclass(clip_row_or_meta):
        meta = dataclasses.asdict(clip_row_or_meta)
    else:
        meta = {}
        for attr in ("id", "campaign_id", "path", "duration_s", "caption_text", "hashtags", "title", "hook_archetype", "segments", "start_s", "end_s"):
            if hasattr(clip_row_or_meta, attr):
                meta[attr] = getattr(clip_row_or_meta, attr)
    path = meta.get("path")
    if path:
        ev_path = Path(str(path)).with_suffix(".evidence.json")
        if ev_path.is_file():
            try:
                ev = json.loads(ev_path.read_text(encoding="utf-8"))
                if isinstance(ev, dict):
                    meta.setdefault("_evidence", ev)
            except (OSError, ValueError):
                pass
    return meta


def check_clip_and_caption_compliance(
    campaign: Campaign,
    clip_row_or_meta: ClipRecord | dict[str, Any],
    caption_bundle: dict[str, Any] | str | None,
    platform: str,
) -> list[str]:
    """Validate rendered clip metadata, overlays/cards, duration, aspect ratio, and final caption compliance."""
    reasons: list[str] = []
    meta = _clip_meta_dict(clip_row_or_meta)
    ev = meta.get("_evidence") if isinstance(meta.get("_evidence"), dict) else {}

    if isinstance(caption_bundle, str):
        caption_text = caption_bundle
        title_text = ""
        bundle_tags: list[str] = []
    elif isinstance(caption_bundle, dict):
        caption_text = str(caption_bundle.get("caption") or caption_bundle.get("caption_text") or "")
        title_text = str(caption_bundle.get("title") or "")
        bundle_tags = [str(t) for t in (caption_bundle.get("hashtags") or [])]
    else:
        caption_text = str(meta.get("caption_text") or meta.get("caption") or "")
        title_text = str(meta.get("title") or "")
        bundle_tags = [str(t) for t in (meta.get("hashtags") or [])]

    surfaces: list[str] = []
    for val in (
        meta.get("hook"),
        meta.get("hook_overlay_text"),
        (meta.get("hook_overlay") or {}).get("text") if isinstance(meta.get("hook_overlay"), dict) else meta.get("hook_overlay"),
        meta.get("card"),
        meta.get("context_card_text"),
        (meta.get("context_card") or {}).get("text") if isinstance(meta.get("context_card"), dict) else meta.get("context_card"),
        ev.get("hook_overlay_text"),
        title_text,
        meta.get("title"),
        caption_text.split("\n", 1)[0] if caption_text else "",
        meta.get("caption_text").split("\n", 1)[0] if isinstance(meta.get("caption_text"), str) and meta.get("caption_text") else "",
    ):
        if isinstance(val, str) and val.strip():
            surfaces.append(val.strip())

    for layer_list in (meta.get("layers"), ev.get("layers")):
        if isinstance(layer_list, list):
            for layer in layer_list:
                if isinstance(layer, dict) and isinstance(layer.get("text"), str) and layer["text"].strip():
                    surfaces.append(layer["text"].strip())

    kind = str(getattr(campaign, "kind", "") or "").strip().lower()
    sb = meta.get("score_breakdown") if isinstance(meta.get("score_breakdown"), dict) else {}
    mode = str(meta.get("mode") or sb.get("mode") or ev.get("mode") or "").strip().lower()
    summary_raw = str(meta.get("summary") or "")

    # 1. Music mode / music-template ban on non-music campaigns
    if kind != "music":
        if mode == "music" or bool(re.match(r"^\s*music moment:", summary_raw, re.I)) or bool(
            re.match(r"^\s*music moment:", caption_text, re.I)
        ):
            reasons.append("music_mode_on_non_music_campaign")
        joined_surfaces = "\n".join(surfaces)
        for label, rx in MUSIC_TEMPLATE_PATTERNS:
            if rx.search(joined_surfaces):
                reasons.append(f"music_phrase_on_non_music_campaign:{label}")
        from . import niche as nichemod

        disallow_music_tags = nichemod.is_spoken_campaign(campaign) or nichemod.campaign_lane(campaign) != "music"
        if disallow_music_tags:
            req_lower = {t.lower() for t in (getattr(campaign, "required_tags", None) or [])}
            all_tags = {t.lower() for t in bundle_tags} | {m.group(0).lower() for m in _TAG_TOKEN_RE.finditer(caption_text)}
            bad_music_tags = sorted((all_tags & _MUSIC_ONLY_TAGS) - req_lower)
            if bad_music_tags:
                reasons.append(f"music_hashtag_on_non_music_campaign:{','.join(bad_music_tags)}")

    # 2. Meta-prompt / robotic observer leak detection across card and hook surfaces
    joined_check = "\n".join(surfaces)
    for label, rx in META_PROMPT_LEAK_PATTERNS:
        if rx.search(joined_check):
            reasons.append(f"meta_prompt_leak:{label}")
    code = speaker_code(f"{joined_check}\n{caption_text}")
    if code:
        reasons.append(f"speaker_code:{code}")

    # 3. Duration compliance (when clip duration is recorded / positive)
    dur: float = 0.0
    if meta.get("duration_s") is not None:
        try:
            dur = float(meta["duration_s"])
        except (TypeError, ValueError):
            dur = 0.0
    if dur <= 0 and meta.get("duration") is not None:
        try:
            dur = float(meta["duration"])
        except (TypeError, ValueError):
            dur = 0.0
    if dur <= 0 and meta.get("start_s") is not None and meta.get("end_s") is not None:
        try:
            dur = max(0.0, float(meta["end_s"]) - float(meta["start_s"]))
        except (TypeError, ValueError):
            dur = 0.0
    if dur <= 0 and isinstance(meta.get("segments"), list) and meta["segments"]:
        try:
            dur = sum(max(0.0, float(s["end"]) - float(s["start"])) for s in meta["segments"] if isinstance(s, dict))
        except (KeyError, TypeError, ValueError):
            dur = 0.0

    brief_lo, brief_hi = extract_length_limits(getattr(campaign, "brief_text", "") or "")
    min_len = getattr(campaign, "min_length_s", None)
    if min_len is None:
        min_len = brief_lo
    elif brief_lo is not None:
        min_len = max(float(min_len), float(brief_lo))

    max_len = getattr(campaign, "max_length_s", None)
    if max_len is None:
        max_len = brief_hi
    elif brief_hi is not None:
        max_len = min(float(max_len), float(brief_hi))

    if dur > 0:
        if min_len is not None and dur + 1e-6 < float(min_len):
            reasons.append(f"duration_below_min:{dur:.1f}s<{float(min_len):.1f}s")
        if max_len is not None and dur - 1e-6 > float(max_len):
            reasons.append(f"duration_above_max:{dur:.1f}s>{float(max_len):.1f}s")

    # 4. Vertical aspect ratio (`width < height`)
    width: int | None = None
    height: int | None = None
    for src_d in (meta, ev):
        if isinstance(src_d, dict) and src_d.get("width") is not None and src_d.get("height") is not None:
            try:
                w_cand, h_cand = int(src_d["width"]), int(src_d["height"])
                if w_cand > 0 and h_cand > 0:
                    width, height = w_cand, h_cand
                    break
            except (TypeError, ValueError):
                pass
    if (width is None or height is None) and meta.get("path"):
        width, height = _mp4_dimensions(meta.get("path"))
    if width is not None and height is not None and width > 0 and height > 0 and width >= height:
        reasons.append(f"non_vertical_aspect_ratio:{width}x{height}")

    # 5. Every required hashtag & required mention must appear in the caption
    full_caption_check = f"{caption_text}\n{' '.join(bundle_tags)}" if caption_text or bundle_tags else ""
    reasons.extend(missing_required(campaign, full_caption_check, caption_text))

    return list(dict.fromkeys(reasons))


def quarantine_noncompliant_ready_clips(
    conn: sqlite3.Connection, cfg: Any, *, apply: bool = True
) -> dict[str, Any]:
    """Audit all `status='ready'` clips in `state.db` against `compliance.py` and exclude defective clips."""
    from . import exactcaption, loop as loopmod

    rows = conn.execute(
        "SELECT id, campaign_id, source_sha256, path, json, score FROM clips WHERE status='ready' AND campaign_id IS NOT ? "
        "AND id NOT IN (SELECT clip_id FROM warmups) "
        "AND NOT (campaign_id='' AND source_sha256 IN (SELECT value FROM kv WHERE key LIKE 'warmup:source:%')) ORDER BY created_at, id",
        (unpaid.CAMPAIGN_ID,)  # no campaign row on purpose: unpaid.pick and autoclip.warmup check those
    ).fetchall()
    watermark_ok = bool((getattr(cfg, "settings", None) or {}).get("watermark_path"))
    accounts = list(getattr(cfg, "accounts", None) or [])
    items: list[dict[str, Any]] = []

    for r in rows:
        clip_id = str(r["id"])
        camp_id = str(r["campaign_id"] or "")
        raw_json = r["json"] or "{}"
        try:
            raw_dict = json.loads(raw_json)
            if not isinstance(raw_dict, dict):
                raw_dict = {}
        except ValueError:
            raw_dict = {}

        camp = db.get_campaign(conn, camp_id) if camp_id else None
        if camp is None:
            reasons = ["missing_campaign"]
        else:
            clip_rec = db.get_clip(conn, clip_id)
            merged_meta = dict(raw_dict)
            merged_meta.setdefault("id", clip_id)
            merged_meta.setdefault("campaign_id", camp_id)
            merged_meta.setdefault("path", r["path"] or "")
            if clip_rec is not None:
                for k, v in clip_rec.to_dict().items():
                    merged_meta.setdefault(k, v)

            reasons = []
            target_platforms = [str(p).lower() for p in (camp.platforms or ["instagram"])]
            eligible_platforms = [
                p for p in target_platforms
                if not any(v.startswith("platform_rate_zero:") for v in check_campaign_for_account(
                    camp, type("_A", (), {"platform": p, "followers": 10**9})(), 10**9, watermark_configured=watermark_ok
                ))
            ]
            check_plats = eligible_platforms or target_platforms

            raw_bundle = {
                "caption": str(merged_meta.get("caption_text") or merged_meta.get("caption") or ""),
                "hashtags": list(merged_meta.get("hashtags") or []),
                "title": str(merged_meta.get("title") or ""),
            }
            raw_has_caption = bool(raw_bundle["caption"].strip() or raw_bundle["hashtags"] or raw_bundle["title"].strip())
            if raw_has_caption:
                raw_reasons = check_clip_and_caption_compliance(camp, merged_meta, raw_bundle, check_plats[0])
                for v in raw_reasons:
                    if not v.startswith(("missing_required_tag:", "missing_required_mention:")):
                        reasons.append(v)

            if clip_rec is not None:
                plat_failures: list[list[str]] = []
                for plat in check_plats:
                    acct_niche = next((a.niche for a in accounts if a.active and a.platform == plat), "")
                    cap, tags, title = loopmod._post_text(conn, clip_rec, camp, plat, acct_niche)
                    v_list = check_clip_and_caption_compliance(
                        camp, merged_meta, {"caption": cap, "hashtags": tags, "title": title}, plat
                    )
                    if exactcaption.get(conn, clip_id):  # held with its reason by the post stage, not thrown away
                        v_list = [v for v in v_list if not v.startswith(("missing_required_tag:", "missing_required_mention:"))]
                    plat_failures.append(v_list)
                if plat_failures and all(plat_failures):
                    reasons.extend(plat_failures[0])

            reasons = list(dict.fromkeys(reasons))

        if not reasons:
            continue

        reason_str = "compliance: " + "; ".join(reasons)
        items.append({
            "clip_id": clip_id,
            "campaign_id": camp_id,
            "reasons": reasons,
            "exclude_reason": reason_str,
        })
        if apply:
            raw_dict["exclude_reason"] = reason_str
            conn.execute(
                "UPDATE clips SET status='excluded', json=? WHERE id=? AND status='ready'",
                (json.dumps(raw_dict, default=str, sort_keys=True), clip_id),
            )
            conn.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"exclude_reason:{clip_id}", reason_str),
            )

    if apply and items:
        conn.commit()

    return {
        "checked": len(rows),
        "quarantined": len(items),
        "kept": len(rows) - len(items),
        "applied": bool(apply),
        "items": items,
    }


def check_post_compliance(
    campaign: Campaign,
    *,
    caption: str | None = None,
    duration_s: float | None = None,
    platform: str | None = None,
    country: str = "US",
) -> list[str]:
    """Pre-submission compliance check for a published post before submitting to Clipster / Vyro / ContentRewards."""
    reasons: list[str] = []
    if platform:
        plat = _canon_platform(platform)
        allowed = [_canon_platform(p) for p in (getattr(campaign, "platforms", None) or []) if str(p).strip()]
        if allowed and plat not in allowed:
            reasons.append(f"platform_not_allowed:{plat}")
        elif not platform_earns_in_country(campaign, plat, country):
            reasons.append(f"platform_rate_zero:{plat}:{_canon_country(country)}")

    if duration_s is not None and float(duration_s) > 0:
        dur = float(duration_s)
        brief_lo, brief_hi = extract_length_limits(getattr(campaign, "brief_text", "") or "")
        sf_inputs = ((getattr(campaign, "score_factors", None) or {}).get("inputs") or {})
        min_len = getattr(campaign, "min_length_s", None)
        if min_len is None and sf_inputs.get("min_length_s") is not None:
            min_len = float(sf_inputs["min_length_s"])
        if min_len is None:
            min_len = brief_lo
        max_len = getattr(campaign, "max_length_s", None)
        if max_len is None and sf_inputs.get("max_length_s") is not None:
            max_len = float(sf_inputs["max_length_s"])
        if max_len is None:
            max_len = brief_hi
        if min_len is not None and dur + 1e-6 < float(min_len):
            reasons.append(f"duration_below_min:{dur:.1f}s<{float(min_len):.1f}s")
        if max_len is not None and dur - 1e-6 > float(max_len):
            reasons.append(f"duration_above_max:{dur:.1f}s>{float(max_len):.1f}s")

    if caption is not None and caption.strip():
        reasons.extend(missing_required(campaign, caption))

    return list(dict.fromkeys(reasons))
