"""Campaign requirements the bot cannot satisfy (a required approved sound, a dedicated account, a mandatory overlay,
fixed caption wording, AI-made videos, a required audience). Pure: no database, no network, no clock; it reads only the
campaign's title, brief_text and kind.

`unmet(campaign)` returns reason codes in the fixed order of CODES, each at most once. `describe(code)` is one plain
sentence per code. The patterns look for wording that DEMANDS something (must, official sound, on every clip, mute ...
audio), not for bare keywords, so a brief that only mentions music, sound, captions or AI in passing stays workable.
A hit is dropped when the words just before it in the same clause negate or soften it (no, not, never, don't, may, can,
optional, if you ...).
"""

from __future__ import annotations

import re
from typing import Any

# Reported but never refuse a campaign: the owner accepts that some submissions get rejected for the audience make-up.
WARN_ONLY = ("audience_requirement",)

CODES = ("required_sound", "music_campaign", "dedicated_account", "required_overlay", "caption_text", "ai_generated",
         "audience_requirement", "account_minimum", "manual_only", "creator_footage", "pinned_comment", "paid_label",
         "bio_setup", "analytics_proof", "brand_end_card")

DESCRIPTIONS = {
    "required_sound": "The brief demands a specific sound or song on the clip, or muting the footage's own audio, "
                      "and this bot cannot add or swap sound.",
    "music_campaign": "It is a music campaign, which accepts only its own approved sound, and this bot cannot add one.",
    "dedicated_account": "It wants posts on a dedicated account made for the campaign.",
    "required_overlay": "It wants a fixed overlay on every clip, which this bot does not add.",
    "caption_text": "It wants fixed wording in every caption or description, which this bot does not write.",
    "ai_generated": "It wants AI-made videos, which this bot does not make.",
    "audience_requirement": "It requires a specific audience make-up, which this bot cannot promise.",
    "account_minimum": "It only accepts accounts above a follower count or age that this bot's accounts do not have.",
    "manual_only": "It forbids automated clipping or demands manually edited clips, which this bot cannot provide.",
    "creator_footage": "It requires the creator's own footage, facecam, reaction or voiceover in every clip, "
                       "which this bot does not add.",
    "pinned_comment": "It requires a pinned comment on every post, which this bot does not write.",
    "paid_label": "It requires the platform's paid partnership label, which this bot does not switch on.",
    "bio_setup": "It requires a link or set-up in the account's bio or description, which only the owner can do.",
    "analytics_proof": "It requires an analytics screenshot or recording with each submission, which this bot does not send.",
    "brand_end_card": "It requires naming the brand at the end of every video, which this bot does not add.",
}

_Q_OPEN = r"""(?:"|(?<!\w)')"""
_Q_CLOSE = r"""(?:"|'(?!\w))"""
_BEFORE = re.compile(r"\b(?:no|not|never|don'?t|do not|without|optional|optionally|may|can|could|might|if you)\b"
                     r"(?! (?:skip|miss|forget|ignore)\b)[^.!?;]{0,25}$")  # "don't skip: must have ..." still demands
_AFTER = re.compile(r"[^.!?;]{0,30}\b(?:not allowed|not required|not needed|banned|prohibited|forbidden|not accepted|optional)\b")


def _norm(text: str) -> str:
    t = (text or "").lower()
    t = t.replace("“", '"').replace("”", '"').replace("„", '"').replace("‘", "'").replace("’", "'")
    return re.sub(r"\s+", " ", t).strip()


def _demand(pattern: str, text: str) -> "re.Match[str] | None":
    """First match of `pattern` that is not negated or softened by the words around it."""
    for m in re.finditer(pattern, text):
        if _BEFORE.search(text[max(0, m.start() - 40):m.start()]) or _AFTER.match(text, m.end()):
            continue
        return m
    return None


def _ai_demand(text: str) -> bool:
    """A demand for AI-made videos, not a ban or warning about them."""
    for pat in _AI:
        for m in re.finditer(pat, text):
            if _BEFORE.search(text[max(0, m.start() - 40):m.start()]) or _AFTER.match(text, m.end()):
                continue
            before = re.split(r"[.!?;]", text[max(0, m.start() - 80):m.start()])[-1]
            after = re.split(r"[.!?;]", text[m.end():m.end() + 80])[0]
            if _AI_BAN.search(before) or _AI_BAN.search(after):
                continue
            return True
    return False


def _real_words(quoted: str) -> bool:
    """True when quoted text holds wording beyond hashtags, mentions and links (those are handled as required tags)."""
    rest = re.sub(r"(?:[#@]\w+|https?://\S+|\S+\.(?:com|tv|ly|ba)\S*)", " ", quoted)
    return len(re.findall(r"[a-z0-9]{2,}", rest)) >= 2


_SOUND = [
    r"\bsound campaign\b",
    r"\bofficial (?:sound|song)s?\b",
    r"\bmute\b[^.!?;]{0,30}\b(?:audio|sound|volume)\b",
    r"\bmute (?:them|it|the (?:clips?|videos?|footage)|all)\b",
    r"\b(?:song|sound|music|audio)\b[^.!?;]{0,25}\bmust be (?:overlay\w*|added|applied|used|included|on)\b",
    r"\b(?:must|required to|need to|have to) (?:use|add|include|overlay|attach)\b[^.!?;]{0,25}"
    r"\b(?:the|this|our|provided|approved|specified|campaign) (?:\w+ )?(?:sound|song)\b",
    r"\badd (?:the |this |our )?" + _Q_OPEN + r"[^\"'.]{1,60}" + _Q_CLOSE + r" (?:sound|song)\b",
]
_WGAP = r"(?:(?!\b(?:no|not|never|any|other|without|remove)\b)[^.!?;]){0,40}"
_OVERLAY = [
    r"\bon-?screen text (?:must|has to|needs to) (?:use|be in|be set in|be written in)\b[^.!?;]{0,40}\bfont\b",  # a look we do not have
    r"\boverlay\b[^.!?;]{0,25}\bon (?:every|each|all) (?:clip|video|post)s?\b",
    r"\b(?:every|each) (?:clip|video|post)\b[^.!?;]{0,30}\b(?:must|should)? ?(?:have|include|contain|feature|show|carry)\b"
    r"[^.!?;]{0,25}\boverlay\b",
    r"\b(?:must|required to|need to|have to) (?:include|have|add|use|show|feature)\b[^.!?;]{0,20}\boverlay\b",
    # a demanded watermark ("add @name watermark to every video", "must have the X watermark", "watermark is required")
    r"\b(?:add|put|place|apply|include|use|keep|show|overlay)\b" + _WGAP + r"\bwatermarks?\b[^.!?;]{0,25}"
    r"\b(?:to|on|in|over|across) (?:every|each|all)\b",
    r"\b(?:must|should|need to|needs to|have to|required to) (?!not\b|never\b)(?:\w+ ){0,2}?"
    r"(?:have|include|show|display|add|use|keep|carry)\b" + _WGAP + r"\bwatermarks?\b",
    r"\bwatermarks? (?:is|are) (?:required|mandatory|compulsory|a must)\b",
    r"\b(?:required|mandatory|compulsory) watermarks?\b",
    # "every clip needs the X watermark", "the watermark (required)", "watermark required", "watermark on every clip"
    r"\b(?:every|each|all) (?:clip|video|post)s? (?:needs?|requires?)\b" + _WGAP + r"\bwatermarks?\b",
    r"\bwatermarks?:? ?\(?(?:required|mandatory|compulsory)\b(?!\?)",
    r"\bwatermarks? (?:visible )?(?:on|in|over|across|for) (?:every|each|all|the (?:whole|entire|full)) (?:clip|video|post)s?\b",
    r"\bmust (?:include )?(?:include|have|show|contain)\b[^.!?;]{0,30}\b(?:png|logo)\b",
]
_DEDICATED = [r"\bdedicated (?:\w+ ){0,2}account\b"]
_AI = [
    r"\bcreative ai (?:videos?|content|clips?)\b",
    r"\b(?:ai[- ]generated|ai[- ]made|made with ai|created with ai) (?:videos?|clips?|content|ads?)\b",
    r"\b(?:make|create|produce|generate) (?:\w+ ){0,2}ai (?:videos?|clips?|content)\b",
]
# A ban or warning that names AI content ("AI-generated content will be rejected", "Botting views, AI-generated
# content ... removes you from every campaign") is not a demand for it: such a hit is dropped when a ban word stands
# in the same sentence within 80 characters.
_AI_BAN = re.compile(r"\b(?:ban(?:s|ned)?|prohibit\w*|forbid\w*|forbidden|disallow\w*|reject\w*|remov\w*|disqualif\w*|"
                     r"botting|bots?|game the system|violat\w*|penali[sz]\w*|terminat\w*|suspend\w*|fraud\w*|cheat\w*|"
                     r"spam\w*|not (?:allowed|permitted|accepted)|(?:aren'?t|isn'?t) (?:allowed|permitted|accepted)|"
                     r"(?:won'?t|will not) be (?:accepted|approved|paid)|unacceptable|ineligible|will result)\b")
_AUDIENCE = [
    r"\b\d{1,3} ?%\+? (?:of )?(?:your |the )?(?:tier[- ]?\d|us|usa|american|english[- ]speaking)\b[^.!?;]{0,15}"
    r"\b(?:audience|viewers|views|followers|traffic)\b",
    r"\btier[- ]?1\b[^.!?;]{0,15}\b(?:audience|viewers|views|followers|traffic)\b",
]
# account minimums: a follower or subscriber count above zero tied to a demand word, or a minimum account age.
# Minimum VIEW counts are payout thresholds and are not matched (the words between number and noun may not be "views").
_NUM = r"(?!0+\b)(?:\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?: ?[km]\b)?"
_FOLL = r"(?:followers|subscribers|subs)\b"
_FOLL1 = r"(?:followers?|subscribers?|subs)\b"  # also the singular ("2.5k follower requirement")
_GAP = r"(?:(?!views\b)\w+ ){0,2}"
_AGE_UNIT = r"(?:days?|weeks?|months?|years?)\b"
_MINIMUM = [
    r"\b(?:minimum|min\.?|at least|over|more than|above)(?: of)?:? " + _NUM + r"\+? " + _GAP + _FOLL,
    r"\b(?:must have|need|needs|needed|required|requires?)(?: to have)?:?(?: a minimum of| at least)? " + _NUM + r"\+? " + _GAP + _FOLL,
    r"\b" + _NUM + r"(?:\+| or more| and (?:above|up)| plus) " + _GAP + _FOLL,
    r"\b" + _FOLL + r":? ?" + _NUM + r"(?:\+| (?:minimum|min\b\.?|or more|required))",
    r"\b" + _NUM + r" ?" + _GAP + _FOLL + r"(?:\+| (?:minimum|min\b\.?|or more|required))",
    r"\b" + _NUM + r"\+? " + _FOLL1 + r" (?:requirement|minimum)\b",
    r"\b" + _FOLL1 + r" (?:requirement|minimum)(?: of)?:? " + _NUM,
    r"\b(?:minimum|min\.?)(?: of)? " + _FOLL1 + r":? " + _NUM,
    r"(?<![\w-])" + _FOLL1 + r": ?" + _NUM,  # a structured line: "Followers: 2,500", "Subscribers: 1,000+"
    r"\baccounts? (?:\w+ ){0,3}?(?:at least|older than|over|minimum of) \d+ " + _AGE_UNIT,
    r"\b(?:minimum|min\.?) (?:account|channel) age\b",
]
# fixed caption wording: a quoted phrase the caption or description must say, or a quoted phrase "in every caption"
_CAPTION = [
    r"\b(?:description|caption|title)s? (?:must|should|needs to|has to) (?:say|include|contain|read|have|mention|"
    r"start with|begin with|end with) ?:? ?(?:the (?:phrase|text|words|line) )?" + _Q_OPEN + r" ?(?P<q>[^\"']{3,120}?) ?" + _Q_CLOSE,
    _Q_OPEN + r" ?(?P<q>[^\"'\n]{3,120}?) ?" + _Q_CLOSE
    + r" (?:must be |should be )?(?:in|on|included in|added to|at the end of|at the start of) (?:every|each|all|the) "
      r"(?:caption|description|post)s?\b",
    # "All pieces of content should have "Follow and meet X for more @...""
    r"\b(?:all|every|each) (?:pieces? of )?(?:content|posts?|clips?|videos?) (?:must|should|needs? to|has to|have to) "
    r"(?:have|include|contain|say) ?:? ?" + _Q_OPEN + r" ?(?P<q>[^\"']{3,120}?) ?" + _Q_CLOSE,
]


def _caption_text(text: str) -> bool:
    for pat in _CAPTION:
        for m in re.finditer(pat, text):
            if _BEFORE.search(text[max(0, m.start() - 40):m.start()]) or not _real_words(m.group("q")):
                continue
            return True
    return False


# manual_only: bans on automated/AI/bot clipping or edits or automation tools, or demands for manual/hand editing.
_AUTO_TARGETS = re.compile(
    r"\b(?:"
    r"(?:ai[- ]?)?auto(?:mat(?:ed|ic(?:ally)?))?[- ]?(?:clip(?:ping|pers?|ped|s)?|edit(?:ing|ed|s)?|generated (?:clips?|edits?))"
    r"(?: (?:tools?|software|apps?|services?|generators?|makers?|bots?|programs?|platforms?))?"
    r"|ai[- ]?(?:clip(?:ping|pers?|ped|s)?|edit(?:ing|s)?|"
    r"(?:clip|edit)[- ]?(?:tools?|software|apps?|services?|generators?|makers?|bots?|programs?|platforms?)|"
    r"(?:made|created|generated|edited|cut)[- ]?(?:clips?|edits?))"
    r"(?: (?:tools?|software|apps?|services?|generators?|makers?|bots?|programs?|platforms?))?"
    r"|bot[- ]?(?:clip(?:ping|pers?|ped|s)?|edit(?:ing|ed|s)?|(?:made|created|generated|edited|cut)[- ]?(?:clips?|edits?))"
    r"|(?:clips?|edits?) (?:made|created|generated|edited|cut) (?:by|with|using) (?:ai|(?:a )?bots?)"
    r"|(?:ai|(?:a )?bots?) (?:to|for) (?:clip(?:ping)?|edit(?:ing)?|cut(?:ting)?|(?:make|create) (?:clips?|edits?))"
    r"|automation(?: (?:tools?|software|apps?|bots?|services?|programs?|scripts?))?"
    r"|automated (?:tools?|software|apps?|posting|uploads?|bots?|scripts?|workflows?)"
    r"|(?:clip(?:ping)?|edit(?:ing)?|post(?:ing)?|upload(?:ing)?|automation|auto[- ]?clip(?:ping)?) bots?"
    r")\b"
)
_PERM_BEFORE = re.compile(
    r"(?<!\bnot\s)(?<!\bnever\s)\b(?:may(?!\s+not\b)|can(?!\s+not\b|'?t\b)|feel free to|welcome to|"
    r"(?:allowed|permitted) (?:to|:)|(?:allowed|permitted):|encouraged to)\b[^.!?;,]{0,25}$"
)
_PERM_AFTER = re.compile(
    r"(?:(?:(?!\b(?:not|never|no|neither|nor|aren'?t|isn'?t|won'?t|cannot|can'?t|"
    r"banned|prohibited|forbidden|rejected|disqualified|disallowed|unacceptable|ineligible|only)\b)[^.!?;,]){0,25}"
    r"\b(?:allowed|permitted|welcome|accepted|encouraged|supported|fine|okay|ok)\b"
    r"|[^.!?;,]{0,25}\bnot (?:banned|prohibited|forbidden|rejected|disqualified)\b)"
)
_NOT_BANNED_BEFORE = re.compile(
    r"\b(?:not|don'?t|do not|doesn'?t|does not|never) (?:ban\w*|prohibit\w*|forbid\w*|disallow\w*|reject\w*)\b"
)
_BAN_BEFORE = re.compile(
    r"\b(?:no(?!\s+(?:problem|issue|restriction|ban|prohibition|limit)\b)|not|never|neither|nor|"
    r"don'?t|do not|doesn'?t|does not|didn'?t|did not|cannot|can'?t|"
    r"aren'?t|isn'?t|won'?t|will not|must not|mustn'?t|may not|should not|shouldn'?t|"
    r"without|avoid|(?<!\bno\s)(?<!\bnot\s)(?:forbid\w*|prohibit\w*|ban(?:s|ned|ning)?)|"
    r"disallow\w*|reject\w*|zero tolerance (?:for|on))\b[^.!?;]{0,45}$"
)
_BAN_AFTER = re.compile(
    r"(?:[^.!?;]{0,45}\b(?:(?:not|never|neither|aren'?t|isn'?t) "
    r"(?:even |ever |at all |strictly )?(?:allowed|permitted|accepted|welcome|eligible|tolerated|fine|okay|ok)|"
    r"(?:won'?t|will not|cannot|can'?t|must not|mustn'?t|should not|shouldn'?t|may not) be "
    r"(?:allowed|permitted|accepted|approved|paid|eligible|tolerated)|disallowed|"
    r"(?<!\bnot\s)(?<!\bnever\s)(?:banned|prohibited|forbidden|rejected|disqualified)|unacceptable|ineligible|"
    r"against the rules|will result in)\b"
    r"|:\s*(?:no|none)\b(?!\s+(?:problem|issue|restriction|ban|prohibition|limit)\b))"
)
_DEMAND_WORD = re.compile(
    r"\b(?:only|must|should|needs?|requires?|requiring|required|mandatory|compulsory|have to|has to)\b"
)
_MANUAL_EDIT_ADJ = r"(?:manual(?:ly)?|hand|human)[- ]?(?:edited|cut)"
_MANUAL_EDIT_NOUN = r"(?:manual|hand)[- ]?(?:edits?|editing|clips?|clipping)"
_MANUAL_DEMAND = [
    r"\b(?:hand|human)[- ]?(?:edited|cut)\b",
    r"\b(?:edit(?:ed|ing)?|cut)(?: \w+){0,3} by (?:hand|a human|humans)\b",
    r"\b" + _MANUAL_EDIT_ADJ + r"(?: (?:content|clips?|videos?|submissions?|shorts?|reels?))? only\b",
    r"\bonly (?:\w+ ){0,2}" + _MANUAL_EDIT_ADJ + r"\b",
    r"\b" + _MANUAL_EDIT_NOUN + r" only\b",
    r"\bonly (?:accept(?:s|ing)? )?" + _MANUAL_EDIT_NOUN + r"\b",
    r"\b(?:must|should|needs? to|need to|have to|has to|required to) be " + _MANUAL_EDIT_ADJ + r"\b",
    r"\b(?:must|should|needs? to|need to|have to|has to|required to) (?:manually|hand[- ]?) ?(?:edit|cut)\b",
    r"\b(?:must|should|needs? to|need to|have to|has to|required to) (?:be )?(?:edited|edit|cut)(?: \w+){0,3} "
    r"(?:manually|by hand|by a human|by humans)\b",
    r"\b(?:every|each|all) (?:clip|video|post|short|reel|submission)s? (?:must be |should be |is |are )?"
    r"manual(?:ly)?[- ]?(?:edited|cut)\b",
    r"\b" + _MANUAL_EDIT_NOUN + r"[: ]+(?:is |are )?(?:strictly |always )?(?:required|mandatory|compulsory|a must)\b",
    r"\b" + _MANUAL_EDIT_ADJ + r"(?: (?:content|clips?|videos?|submissions?|shorts?|reels?))?"
    r"[: ]+(?:is |are )?(?:strictly |always )?(?:required|mandatory|compulsory|a must)\b",
    r"\b(?:requires?|requiring|mandatory|compulsory|required)[: ]+" + _MANUAL_EDIT_NOUN + r"\b",
    r"\b(?:requires?|requiring|mandatory|compulsory|required)[: ]+" + _MANUAL_EDIT_ADJ + r"\b",
    r"\b(?:edited|cut) (?:manually|by hand|by a human|by humans) only\b",
]
_NEG_BEFORE = re.compile(
    r"\b(?:no|not|never|neither|nor|don'?t|do not|doesn'?t|does not|didn'?t|did not|need not|needn'?t|"
    r"aren'?t|isn'?t|won'?t|without|optional|optionally|may(?!\s+only\b)|can(?!\s+only\b)|could|might|if you)\b[^.!?;]{0,30}$"
)
_CLAUSE_AFTER = re.compile(
    r"[^.!?;,]{0,30}\b(?:(?:not|never|aren'?t|isn'?t) (?:allowed|permitted|required|needed|accepted)|"
    r"banned|prohibited|forbidden|disallowed|optional)\b"
)


def _clause_before(text: str, start: int, after: str = "", window: int = 50) -> str:
    """Text preceding `start` in the same clause (crosses a comma only for list items joined by or/nor)."""
    before = re.split(r"[.!?;]", text[max(0, start - window):start])[-1]
    if "," in before:
        tail = before.rsplit(",", 1)[1].lstrip()
        if not re.match(r"(?:or|nor)\b", tail) and not re.match(r",\s*(?:or|nor)\b", after):
            return tail
    return before


def _is_banned(text: str, start: int, end: int) -> bool:
    """True when the match at [start:end] is banned in its clause; only a positive permission with no negation cancels."""
    after = text[end:end + 50]
    before = _clause_before(text, start, after, window=50)
    if _NOT_BANNED_BEFORE.search(before):
        return False
    has_ban_before = bool(_BAN_BEFORE.search(before))
    if not has_ban_before and (_PERM_BEFORE.search(before) or _PERM_AFTER.match(after)):
        return False
    return has_ban_before or bool(_BAN_AFTER.match(after))


def _positive_permission(text: str, match: "re.Match[str]") -> bool:
    """True when a bare demand match is actually framed as a positive permission (with no negation or demand word)."""
    if _DEMAND_WORD.search(match.group(0)):
        return False
    after = text[match.end():match.end() + 50]
    before = _clause_before(text, match.start(), after, window=45)
    if _DEMAND_WORD.search(before) or _BAN_BEFORE.search(before):
        return False
    return bool(_PERM_BEFORE.search(before) or _PERM_AFTER.match(after))


def _negated_before(text: str, start: int) -> bool:
    before = text[max(0, start - 45):start]
    if "," in before:
        tail = before.rsplit(",", 1)[1].lstrip()
        if re.match(r"(?:or|nor)\b", tail):
            return bool(re.search(
                r"\b(?:no|not|never|neither|nor|don'?t|do not|doesn'?t|does not|without)\b[^.!?;]{0,45}$", before
            ))
        before = tail
    return bool(_NEG_BEFORE.search(before))


# "Rejection reasons * ... * AI edited videos. * ...": the list's heading is the ban, not a word beside the item
_REJECTION_LIST = re.compile(
    r"\b(?:rejection reasons|reasons for rejection|(?:clips?|videos?|submissions?) (?:will be |are |get )?rejected (?:if|for))\b"
    r".{0,800}?(?:[*\u2022\u274c-]|\d[.)]) ?ai[- ]edited (?:videos?|clips?|content)\b")


def _manual_only(text: str) -> bool:
    if _REJECTION_LIST.search(text):
        return True
    for pat in _MANUAL_DEMAND:
        for m in re.finditer(pat, text):
            if _negated_before(text, m.start()) or _CLAUSE_AFTER.match(text, m.end()) or _positive_permission(text, m):
                continue
            return True
    for m in _AUTO_TARGETS.finditer(text):
        if _is_banned(text, m.start(), m.end()):
            return True
    return False


# creator_footage: demands for the creator's own person or voice (face, facecam, on-camera appearance,
# reaction, voiceover, commentary) or creator/your own footage. Gameplay and B-roll alone do not match.
_CF_SOFT = re.compile(r"\b(?:feel free|welcome|encouraged|recommended|try|consider)\b[^.!?;]{0,25}$")
_CF_OTHER_OWNER = re.compile(
    r"\b(?:streamer'?s?|host'?s?|player'?s?|speaker'?s?|guest'?s?|crowd'?s?|audience'?s?|their|his|her)\s+$"
)
_CF_OTHER_SUBJECT = re.compile(
    r"\b(?:streamer|host|guest|player|speaker|brand|logo|product|he|she|they)\s+(?:will |may |might |can |should |must |to )?$"
)
_CF_GAP = (
    r"(?:(?!\b(?:no|not|never|without|streamer'?s?|host'?s?|player'?s?|speaker'?s?|guest'?s?|"
    r"crowd'?s?|audience'?s?|their|his|her)\b)[^.!?;]){0,25}"
)
_CF_ITEM = (
    r"(?:face[- ]?cams?|web[- ]?cams?|voice[- ]?overs?|narrations?|"
    r"(?:creator'?s?(?: own)?|personal|self[- ]?recorded) footage|"
    r"(?:your(?: own)?|creator'?s?(?: own)?|personal) "
    r"(?:footage|reactions?|commentary|voice(?:[- ]?overs?)?|face[- ]?cams?|web[- ]?cams?|narrations?)|"
    r"(?:original|spoken|live|audio|voice) (?:commentary|voice[- ]?overs?|narrations?|reactions?)|"
    r"reaction (?:footage|clips?|videos?)|reactions?|commentary)"
)
_CF_VERB = r"(?:include|add|feature|have|contain|record|film|shoot|provide|incorporate|use|insert|put|overlay|speak|do)\b"
_CREATOR_FOOTAGE = [
    r"\b(?:must|should|needs? to|need to|have to|has to|required to) " + _CF_VERB + _CF_GAP + _CF_ITEM + r"\b",
    r"\b" + _CF_ITEM + r" (?:must|should|needs? to|need to|have to|has to) be "
    r"(?:included|added|featured|present|shown|used|recorded|provided|incorporated|inserted|in|on)\b",
    r"\b(?:every|each|all) (?:clip|video|post|short|reel)s? (?:needs?|requires?) " + _CF_GAP + _CF_ITEM + r"\b",
    r"\b" + _CF_ITEM + r"[: ]+(?:is |are )?(?:strictly |always )?(?:required|mandatory|compulsory|a must)\b",
    r"\b(?:required|mandatory|compulsory)[: ]+" + _CF_ITEM + r"\b",
    r"\b(?:requires?|requiring) (?:a |an )?" + _CF_ITEM + r"\b",
    r"\b(?:add|include|record|film|shoot|provide|feature|insert) "
    r"(?:(?:your(?: own)?|creator'?s?(?: own)?|personal|self[- ]?recorded) footage|"
    r"(?:your(?: own)?|original|creator'?s?(?: own)?|personal) "
    r"(?:reactions?|commentary|voice(?:[- ]?overs?)?|face[- ]?cams?|web[- ]?cams?|narrations?))\b",
    r"\b(?:add|include|record|put|feature|use) (?:a |an |your(?: own)? )?" + _CF_ITEM
    + r"\b[^.!?;]{0,25}\b(?:to|in|on|into) (?:every|each|all|your|the) (?:clip|video|post|short|reel)s?\b",
    r"\b(?:you|creators?|clippers?) (?:must|should|needs? to|need to|have to|has to|are required to|is required to) "
    r"(?:appear|be visible|be shown|be featured|be|speak|talk|narrate|react) "
    r"(?:in (?:the |every |each |all )?(?:video|clip|post|short|reel)s?|on[- ]?(?:camera|screen))\b",
    r"\bappear on[- ]?camera\b",
    r"\bappearing on[- ]?camera\b[^.!?;,]{0,20}\b(?:is |are )?(?:required|mandatory|compulsory|a must)\b",
    r"\b(?:must|should|needs? to|need to|have to|has to|required to) (?:appear|be visible|be) on[- ]?camera\b",
    r"\bshow your(?: own)? face\b",
    r"\bshowing your(?: own)? face\b[^.!?;,]{0,20}\b(?:is |are )?(?:required|mandatory|compulsory|a must)\b",
    r"\b(?:must|should|needs? to|need to|have to|has to|required to) (?:show|feature|include|have) (?:your(?: own)? )?face\b",
    r"\b(?:your(?: own)? )?face (?:must|should|needs? to|has to) be "
    r"(?:visible|shown|included|featured|on[- ]?camera|in (?:the |every |each |all )?(?:video|clip|post|short|reel)s?)\b",
    r"\b(?:your(?: own)? )?face[: ]+(?:is )?(?:required|mandatory|compulsory|a must)\b",
    r"\b(?:must|should|needs? to|need to|have to|has to|required to) (?:film|record|shoot) yourself\b",
    r"\b(?:you|creators?|clippers?) (?:must|should|needs? to|need to|have to|has to|are required to|is required to) "
    r"(?:narrate|react)\b",
    r"\b(?:must|should|needs? to|need to|have to|has to|required to) (?:narrate|react to) "
    r"(?:the |every |each |all )?(?:clip|video|footage|short|reel|stream|episode)s?\b",
    r"\b(?:must|should|needs? to|need to|have to|has to|required to) be (?:narrated|voiced[- ]?over)\b",
    r"\b(?:talking[- ]?head|on[- ]?camera(?: (?:presence|appearance|footage|delivery))?)"
    r"[: ]+(?:is |are )?(?:required|mandatory|compulsory|a must)\b",
    r"\b(?:requires?|requiring|must (?:have|include|feature)) (?:a )?"
    r"(?:talking[- ]?head|on[- ]?camera (?:presence|appearance|footage|delivery))\b",
    r"\b(?:creator footage|your own footage|face[- ]?cams?|voice[- ]?overs?|reaction (?:clips?|videos?|footage)) only\b",
]
_CF_BAN_TARGETS = re.compile(
    r"\b(?:"
    r"faceless(?: (?:clips?|videos?|content|posts?|shorts?|reels?|submissions?|edits?|accounts?|channels?|pages?))?"
    r"|(?:clips?|videos?|content|posts?|shorts?|reels?|submissions?|edits?) without (?:a |an |your(?: own)? )?"
    + _CF_ITEM
    + r")\b"
)


def _creator_footage(text: str) -> bool:
    for pat in _CREATOR_FOOTAGE:
        for m in re.finditer(pat, text):
            if _negated_before(text, m.start()) or _CLAUSE_AFTER.match(text, m.end()) or _positive_permission(text, m):
                continue
            before = text[max(0, m.start() - 35):m.start()]
            if _CF_SOFT.search(before) or _CF_OTHER_OWNER.search(before) or _CF_OTHER_SUBJECT.search(before):
                continue
            return True
    for m in _CF_BAN_TARGETS.finditer(text):
        if _is_banned(text, m.start(), m.end()):
            return True
    return False


_PINNED = [r"(?<!\bor )(?<!\bor a )(?<!\bor the )\bpin(?:ned)? (?:(?:the|a|your|this|one) )?(?:(?:first|top) )?comment\b"]
_PAID_LABEL = [r"\bpaid (?:partnership|promotion) (?:label|tag|toggle|disclosure)\b",
               r"\b(?:properly|clearly|always|must|need to|have to|required to) disclose\b[^.!?;]{0,20}\b(?:sponsored|sponsorship|paid|advertis\w+|partnership)\b"]
_FACE = [r"\b(?:creators?|clippers?|you) (?:must )?shows? (?:their|your|his|her) face\b", r"\bshow your face\b"]

_BIO = [
    r"\b(?:add|put|place|include|keep|have)\b[^.!?;]{0,40}\blinks?\b[^.!?;]{0,25}\b(?:in|to|on|into) (?:your|the) (?:(?:channel|account|profile|page) )?(?:description ?/ ?)?bio\b",
    r"\b(?:add|put|place|include|keep|have)\b[^.!?;]{0,40}\blinks?\b[^.!?;]{0,25}\b(?:in|to|on|into) (?:your|the) (?:channel|account|profile|page) (?:description|bio)\b",
    r"\b(?:put|add|place|include) (?:a |the )?link in (?:your )?bio\b", r"\blink in (?:your )?bio (?:is )?(?:required|mandatory)\b",
    r"\bset (?:your )?(?:username|display name)[^.!?;]{0,12}\bbio to\b",
    r"\blink (?:https?://)?[\w-]+(?:\.[\w-]+)+\S* in (?:your )?bio\b",  # "Link name.app in your bio"
    r"\binvite link\b[^.!?;]{0,45}\bin (?:your )?bio\b",
    r"\bmust link\b[^.!?;]{0,30}\bin (?:your )?bio\b",
    r"\bmust be in (?:your|the) bio\b", r"\bbio must (?:include|contain|have|say)\b",
]
_ANALYTICS = [r"\b(?:include|attach|send|submit|provide|upload)\b[^.!?;]{0,25}\banalytics (?:screenshots?|screen recordings?|proof)\b",
              r"\b(?:include|attach|send|submit|provide|upload)\b[^.!?;]{0,25}\b(?:screenshots?|screen recordings?) of (?:your |the )?analytics\b",
              r"\b(?:audience|location|demographics?)[\w -]{0,20}\banalytics (?:is|are) (?:required|mandatory)\b",
              r"\bscreen ?-?record\b[^.!?;]{0,40}\banalytics\b",
              # viewer stats sent by hand before a clip pays: nothing here can do that
              r"\b(?:submit|send|provide|attach|include|share) (?:us )?(?:your |the |a |an )?(?:[\w-]+(?: ?/ ?[\w-]+)? ){0,2}"
              r"(?:demographics?|analytics)\b(?! if (?:we|they|you)\b)",
              r"\b(?:analytics|demographics?) (?:proof |evidence )?(?:is |are )?(?:required|mandatory)\b",
              r"\bscreen ?-?recording of [^.!?;]{0,30}\banalytics\b"]
_END_CARD = [r"\bname \w[\w ]{0,30} at the end of (?:your|the|every|each) (?:video|clip|post)s?\b",
             r"\b(?:must|required to|need to|have to) (?:end|finish) with\b[^.!?;]{0,40}\b(?:logo|end ?card|outro|brand)\b",
             r"\b(?:end ?card|outro) (?:is )?(?:required|mandatory)\b"]

# Rules that depend on the ACCOUNT, not on the bot: checked per account by compliance.check_campaign_for_account.
_BRANDED = [
    re.compile(r"\b(?:accounts?|pages?|channels?|profiles?)\b[^.!?;]{0,40}?\bbranded (?:around|to|for|after|as|with) (?:the )?([\w'& -]{1,60})"),
    re.compile(r"\b([\w']+)[- ]branded (?:account|page|channel|profile)s?\b"),
    re.compile(r"\b(?:must|need to|has to|have to|required to)\b[^.!?;]{0,30}\b(?:fan|theme) ?(?:page|account)s? (?:for|of|about|around|dedicated to) (?:the )?([\w'& -]{1,60})"),
]
_BRANDED_WAIVED = re.compile(r"\b(?:no need|not need|n't need|not have to|n't have to|not required|optional|not necessary)\b")
_NAME_STOP = re.compile(r"\s(?:including|with|and|or|to|in|on|so|is|are|will|must|only|content|brand|account|page|channel)\b.*$|\W+$")
_VAGUE_NAMES = {"", "creator", "thecreator", "campaign", "brand", "them", "him", "her", "it", "this", "one", "your", "well", "their",
                "content", "talent", "client", "streamer", "artist"}


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def branded_around(text: str) -> list[str]:
    """The names an account must be branded around to post for this campaign ([] when there is no such rule). "" stands
    for a rule whose name could not be read: no account matches it."""
    t = _norm(text)
    out: list[str] = []
    for pat in _BRANDED:
        for m in pat.finditer(t):
            if _BRANDED_WAIVED.search(t[max(0, m.start() - 30):m.end()]):
                continue
            name = _squash(_NAME_STOP.sub("", m.group(1)))
            out.append("" if name in _VAGUE_NAMES or name.startswith("this") else name)
    names = [n for n in dict.fromkeys(out) if n]
    return names or ([""] if out else [])


_SHORTS_MIN = re.compile(r"\b(\d{1,3}) ?(?:s|secs?|seconds?) (?:or more |minimum )?(?:on|for) (?:youtube )?shorts\b")
_ACCOUNT_TOPIC = re.compile(r"\b(?:must )?(?:only )?post (?:only )?from (?:a|your) (?:dedicated )?(\w+) (?:account|page|channel)\b")


def shorts_min_seconds(text: str) -> float | None:
    """The minimum length a rule sets for YouTube Shorts alone ("30 seconds on Shorts"), None when there is none."""
    found = [float(m.group(1)) for m in _SHORTS_MIN.finditer(_norm(text)) if 5 <= int(m.group(1)) <= 180]
    return max(found) if found else None


def account_topics(text: str) -> set[str]:
    """The kinds of account a "Post from a gaming account" rule names, limited to words that are account niches."""
    known = {"gaming", "music", "podcast", "sports", "finance", "fitness", "comedy", "movie", "anime", "fashion", "beauty"}
    return {m.group(1) for m in _ACCOUNT_TOPIC.finditer(_norm(text))} & known


def account_is_branded(account: Any, names: list[str]) -> bool:
    """True when the account's handle carries every required name. Fails closed: no handle or an unread name is False."""
    handle = _squash(str(getattr(account, "handle", "") or ""))
    return bool(handle) and all(n and n in handle for n in names)


_PLAT_WORDS = {"tiktok": "tiktok", "instagram": "instagram", "youtube": "youtube", "facebook": "facebook", "x": "x", "twitter": "x"}
_PLAT = r"(?:tiktok|instagram|youtube|facebook|twitter|x)(?: (?:reels?|shorts?|videos?))?"
_POST_ON = re.compile(rf"\bpost (?:only )?(?:on|to) ({_PLAT}(?:(?:,? (?:or|and|&) |, ?|/){_PLAT})*)\b")


def post_platforms(text: str) -> set[str]:
    """The platforms a "Post on TikTok or Instagram" sentence allows (every such sentence together), empty when none."""
    t = _norm(text)
    found: set[str] = set()
    for m in _POST_ON.finditer(t):
        if _BEFORE.search(t[max(0, m.start() - 40):m.start()]):
            continue
        found |= {_PLAT_WORDS[w] for w in re.findall(r"tiktok|instagram|youtube|facebook|twitter|\bx\b", m.group(1))}
    return found


_AGE = [
    re.compile(r"\buploaded (?:with)?in the (?:last|past) (\d{1,3}) days?\b"),
    re.compile(r"\buploaded more than (\d{1,3}) days? (?:before|ago)\b"),
    re.compile(r"\b(?:videos?|episodes?|uploads?|streams?|vods?) (?:that are |which are )?older than (\d{1,3}) days?\b"),
]


def source_max_age_days(text: str) -> int | None:
    """N of a "only videos uploaded within the last N days" rule (the smallest one stated), None without such a rule."""
    t = _norm(text)
    found = [int(m.group(1)) for p in _AGE for m in p.finditer(t)]
    return min(found) if found else None


_TAG_ADD = re.compile(r"\badd ((?:#\w+(?:,| or| and)? ?)+)(?:to|in) (?:the|your|every|each) caption", re.I)
_TAG_RULE = re.compile(r"(?:\bmust (?:always )?(?:include|have|use|contain|add)|\brequired (?:hash ?)?tags?|\bwithout|\bas long as it includes|"
                       r"\balways (?:include|use|add))\b[^.!?;#@\n]{0,40}((?:#\w+(?:,? (?:and )?|\b))+)", re.I)


def rule_tags(text: str) -> list[str]:
    """Hashtags the text demands in so many words ("must include #X", "clips without #X"), in the order they appear."""
    out: dict[str, str] = {}
    flat = re.sub(r"[ \t]+", " ", text or "")
    for m in [*_TAG_RULE.finditer(flat), *_TAG_ADD.finditer(flat)]:
        for tag in re.findall(r"#\w*[A-Za-z]\w*", m.group(1)):
            out.setdefault(tag.lower(), tag)
    return list(out.values())


_MENTION_RULE = re.compile(r"(?:\b(?:must|always|required to) (?:tag|mention)(?: and (?:tag|mention))?|\btag)\b[^.!?;@#\n]{0,25}(@[\w.]*\w)"
                           r"(?=[^.!?;\n]{0,25}\b(?:in|on) (?:every|each|all|your)\b)|\b(?:must|always|required to) (?:tag|mention)\b[^.!?;@#\n]{0,25}(@[\w.]*\w)", re.I)


def rule_mentions(text: str) -> list[str]:
    """Accounts the text demands to be tagged ("Tag @X in every post", "must tag @X"); "don't tag @X" is none."""
    out: dict[str, str] = {}
    flat = re.sub(r"[ \t]+", " ", text or "")
    for m in _MENTION_RULE.finditer(flat):
        if re.search(r"(?:n't|n\u2019t|not|never|no need to)\s*$", flat[max(0, m.start() - 14):m.start()], re.I):
            continue
        name = m.group(1) or m.group(2)
        out.setdefault(name.lower(), name)
    return list(out.values())


# A ban on covers or thumbnails (EC6). Read sentence by sentence as words with one space between them, commas and slashes
# standing alone. The negation must reach the noun: a describing word before it ("no misleading thumbnails"), or a
# preposition ("no text on the cover"), means that something else is banned.
_CV_NOUN = re.compile(
    r"(?<!\S)(?:cover (?:image|photo|picture|frame|pic)s?|(?P<bare>covers?)|thumbnails?)(?= |$)"
    r"(?! (?:songs?|versions?|tracks?|bands?|music|letters?|stor(?:y|ies)|charges?|text|titles?)(?: |$))"
    r"(?! of (?!any (?:kind|sort|type)))")
_CV_SONGS = re.compile(r"\b(?:remix\w*|karaoke|acoustic|sped[- ]up)\b")  # "no covers or remixes" speaks of songs
_CV_PLACE = re.compile(r" (?:on|in|for|to) (?:(?:the|your|any|all|every|each) )?(?:screen|instagram|youtube|tiktok|facebook|"
                       r"(?:instagram |youtube )?(?:reels?|shorts?)|clips?|videos?|posts?)(?= |$)(?! (?:cover|thumbnail)s?\b)")
_CV_DET = (r"(?:(?:any|a|an|the|your|own|our|custom|custom-made|self-made|homemade|personali[sz]ed|manually|"
           r"separate|edited|extra|additional|external|uploaded|added|personal|manual|"
           r"designed|special|reels?|instagram|ig|youtube|yt|shorts?|tiktok|video|post|clip|(?:kind|type|sort) of) )*")
_CV_ACT = (r"(?:use|using|add|adding|upload|uploading|set|setting|put|putting|make|making|create|creating|include|including|"
           r"attach|attaching|have|having|select|selecting|choose|choosing|change|changing|apply|applying|post|posting|submit|"
           r"submitting|design|designing|insert|inserting|want|allow|accept)")
_CV_ACTS = rf"(?:{_CV_ACT}(?: (?:or|and|/|,) {_CV_ACT})* )"
_CV_STOP = (r"(?:misleading|click-?bait\w*|fake|false|blurry|low|low-quality|bad|ugly|explicit|nsfw|inappropriate|offensive|"
            r"unrelated|irrelevant|deceptive|unreadable|on|in|over|to|for|of|from|at|into|but|until|unless|if|before|when|then|"
            r"while|because|just|only|instead|rather|use|add|make|check|keep|choose|pick|ensure|include|upload|put|set|must|"
            r"should|is|are|be|have|has|need|needs|no|not|never|without|and|or|nor|with|\w+n'?t|[,/&:()])(?= )")
_CV_ITEM = rf"(?:(?!{_CV_STOP})\S+ ){{1,4}}"
_CV_LIST = rf"(?P<list>(?:{_CV_ITEM}(?:, (?:or |and |nor )?|or |and |nor |/ |& )){{0,8}})(?:{_CV_ITEM}with )?"
_CV_BANNED = r"(?:not (?:allowed|permitted|accepted)|prohibited|forbidden|banned)"
_CV_NEG = r"(?:not|never|cannot|(?:do|does|should|must|can|ca|wo|are|is|may|need)n'?t)"
_CV_REACH = [re.compile(rf"(?:^|(?<=\s)){neg} (?:: )?(?:(?:ever|even|please|also|manually) )*{act}{_CV_LIST}{_CV_DET}$") for neg, act in (
    (r"(?P<neg>no|avoid|refrain from|" + _CV_BANNED + r"(?: (?:to|from))?)", _CV_ACTS + "?"),
    (r"(?<!why )(?P<neg>" + _CV_NEG + r")(?: be)?", _CV_ACTS),
    (r"(?P<neg>not|never)", r"(?:(?:a|any) )?"),
    (r"(?P<neg>without)", _CV_ACTS + "?"))]
_CV_OTHERS = re.compile(  # said right after the noun: only some covers are meant, or a cover is not needed, or it is demanded
    r"^ (?:that|which|with|without|showing|containing|featuring|from|like|\?|"
    r"=(?! (?:no$|not |prohibited|forbidden|banned))|, no (?:pay\w*|approval|money|post)\b|"
    r"(?:is |are )?(?:required|needed|necessary|mandatory)\b)")
_CV_NEW_CLAUSE = re.compile(r"^ (?:must|should|is|are|can|needs?|may|required|optional|welcome|ok|okay)\b(?! (?:not|never|"
                            r"prohibited|forbidden|banned)\b)(?! be (?:avoided|prohibited|forbidden)\b)")
_CV_REFUSED = re.compile(r"\b(?:" + _CV_BANNED + r"|reject\w*|denied|removed|disqualified|won'?t|will not|not be)\b")
_CV_LEAD = re.compile(rf"(?:^|(?:^|(?<=\s))(?:[,:(/&>-]|and|or|that|note|sure|(?:on|for) (?:instagram|youtube)(?: reels| shorts)?) |"
                      rf"\S+ with )(?:(?:the )?(?:use of|(?=\w+ing ){_CV_ACT}) )?{_CV_DET}$")
_CV_THEN_BANNED = re.compile(
    rf"^(?:(?: ,)? (?:and|or|/|&|,)(?: (?!(?:{_CV_STOP}|{_CV_ACT} ))\S+){{1,4}})*(?: [:(=-])?"
    r"(?: (?:is|are|will be|must be|should be|to be|must|should|can|may|will))?(?: (?:strictly|absolutely|completely|also|currently))? "
    r"(?:(?:not|never|cannot|(?:are|is|should|must|can|ca|wo)n'?t)(?: be)? (?:allowed|permitted|accepted|used|added|uploaded|included|"
    r"wanted|ok|okay|welcome)(?! to be)|prohibited|forbidden|banned|avoided)\b|"
    rf"^(?: (?:/|&|and|or|,) \S+)*(?: [:=-]| (?:is|are) a) no$")


def _cover_ban(s: str) -> bool:
    for m in _CV_NOUN.finditer(s):
        before, after = s[max(0, m.start() - 300):m.start()], s[m.end():m.end() + 200]
        if _CV_OTHERS.search(after) or (m.group("bare") and _CV_SONGS.search(s)):
            continue
        if _CV_LEAD.search(before) and _CV_THEN_BANNED.search(after):
            return True
        for reach in _CV_REACH:
            hit = reach.search(before)
            if not hit:
                continue
            neg, clause = hit.group("neg"), before[:hit.start()].rsplit(" , ", 1)[-1]
            if hit.group("list") and (_CV_NEW_CLAUSE.search(after) and not (
                    re.match(r" (?:is|are) (?:allowed|permitted|accepted)\b", after) and not before.endswith(", "))):
                continue  # "no spam, thumbnails must be clear"
            if neg in ("not", "never") and m.group("bare") == "cover" and re.search(rf"{neg} (?:ever )?$", before):
                continue  # the verb: "never cover the logo", "never ever cover the logo"
            if neg == "without" and (re.search(rf"\b(?:no|{_CV_NEG}|avoid|{_CV_BANNED})\b", clause) or _CV_REFUSED.search(after)):
                continue  # "never post without a cover" demands one
            if neg == "not" and re.search(r"\bnot \w+ing ", before[hit.start():]) and (
                    clause.endswith("excuse for ") or (not clause and _CV_REFUSED.search(after))):
                continue  # "not adding a thumbnail will get you rejected", "no excuse for not adding a thumbnail"
            if re.search(r"\bif (?:you|they|we) do $", clause) and _CV_REFUSED.search(after):
                continue  # "if you do not add a cover your post is rejected"
            if re.search(r"\b(?:if|when|unless|that|which|who|videos?|clips?|posts?)(?: \w+)? $", clause) and _CV_REFUSED.search(after):
                continue  # "clips that do not have a cover are rejected" demands one
            return True
    return False


def forbids_cover(text: str) -> bool:
    """True when a sentence of the rule text forbids covers or thumbnails (EC6). A line break ends a sentence."""
    for part in re.split(r"[!;\r\n]+|(?<=\?)|\.(?!\w)", text or ""):
        s = re.sub(r"[\"*_`]", "", _norm(part)).replace("reel-cover", "reel cover")
        s = re.sub(r"(?<!\w)'|'(?!\w)", "", s)
        s = re.sub(r"^\W+", "", re.sub(r"\s*([,/&:()=?])\s*", r" \1 ", s)).strip()
        if _cover_ban(_CV_PLACE.sub("", s)) or _cover_ban(s):
            return True
    return False


def unmet(campaign: Any, extra_text: str = "") -> list[str]:
    """Reason codes for the requirements of this campaign that the bot cannot satisfy ([] when none), in CODES order.
    `extra_text` (the text of the rule pages its brief links to) is checked together with the title and brief."""
    title = _norm(getattr(campaign, "title", "") or "")
    text = _norm(f"{getattr(campaign, 'title', '') or ''}\n{getattr(campaign, 'brief_text', '') or ''}"
                 + (f"\n{extra_text}" if extra_text else ""))
    hits: dict[str, bool] = {
        "required_sound": bool(getattr(campaign, "must_use_provided_sound", False))
        or any(_demand(p, text) for p in _SOUND),
        "music_campaign": (getattr(campaign, "kind", "") or "").lower() == "music"
        or bool(re.search(r"\bmusic (?:campaign|clipping)\b", title)),
        "dedicated_account": any(_demand(p, text) for p in _DEDICATED),
        "required_overlay": bool(getattr(campaign, "requires_watermark", False))
        or any(_demand(p, text) for p in _OVERLAY),
        "caption_text": _caption_text(text),
        "ai_generated": _ai_demand(text),
        "audience_requirement": any(_demand(p, text) for p in _AUDIENCE),
        "account_minimum": any(_demand(p, text) for p in _MINIMUM),
        "manual_only": bool(getattr(campaign, "requires_manual_analytics_or_bio", False))
        or _manual_only(text),
        "creator_footage": _creator_footage(text) or any(_demand(p, text) for p in _FACE),
        "pinned_comment": any(_demand(p, text) for p in _PINNED),
        "paid_label": any(_demand(p, text) for p in _PAID_LABEL),
        "bio_setup": any(_demand(p, text) for p in _BIO),
        "analytics_proof": any(_demand(p, text) for p in _ANALYTICS),
        "brand_end_card": any(_demand(p, text) for p in _END_CARD),
    }
    return [code for code in CODES if hits[code]]


def blocking(campaign: Any, extra_text: str = "") -> list[str]:
    """The codes of `unmet` that refuse a campaign (everything except WARN_ONLY), in CODES order."""
    return [code for code in unmet(campaign, extra_text) if code not in WARN_ONLY]


def warnings(campaign: Any, extra_text: str = "") -> list[str]:
    """The codes of `unmet` that only warn (WARN_ONLY), in CODES order."""
    return [code for code in unmet(campaign, extra_text) if code in WARN_ONLY]


def describe(code: str) -> str:
    """One plain sentence for a reason code."""
    return DESCRIPTIONS.get(code, code)
