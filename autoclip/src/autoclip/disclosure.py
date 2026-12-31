"""Paid campaign caption policy, shared by caption building and posting."""
from __future__ import annotations

import re
from typing import Any

from . import mild_words, requirements, unpaid
from .config import DISCLOSURE_TAGS
from .types import Campaign

HASHTAG = re.compile(r"(?<![\w&/#])#\w+")
MENTION = re.compile(r"(?<![\w@])@[A-Za-z0-9._]*[A-Za-z0-9_]")
INSTAGRAM_CAP = 5
REFUSED = "ad disclosure: "

_PLAT_ALIAS = {
    "ig": "instagram",
    "reels": "instagram",
    "instagram": "instagram",
    "yt": "youtube",
    "shorts": "youtube",
    "youtube": "youtube",
    "tt": "tiktok",
    "tiktok": "tiktok",
    "twitter": "x",
    "x": "x",
}


def _norm_platform(platform: str | None) -> str:
    s = str(platform or "").strip().lower()
    return _PLAT_ALIAS.get(s, s)


def _sf_and_inputs(campaign: Campaign | None) -> tuple[dict[str, Any], dict[str, Any]]:
    sf = getattr(campaign, "score_factors", None)
    if not isinstance(sf, dict):
        return {}, {}
    inp = sf.get("inputs") if isinstance(sf.get("inputs"), dict) else {}
    return sf, inp


def campaign_tags(campaign: Campaign | None) -> list[str]:
    """Campaign-declared FTC disclosure hashtags (e.g. Vyro `ftcDisclosureHashtags`), preserving case."""
    sf, inp = _sf_and_inputs(campaign)
    raw = sf.get("disclosure_tags") if isinstance(sf.get("disclosure_tags"), list) else inp.get("disclosure_tags")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        s = str(item or "").strip()
        if not s:
            continue
        tag = s if s.startswith("#") else f"#{s}"
        if tag.lower() not in seen:
            seen.add(tag.lower())
            out.append(tag)
    return out


def campaign_modes(campaign: Campaign | None) -> dict[str, str]:
    """Per-platform FTC disclosure mode map (`either`, `hashtag`, `paid_partnership`)."""
    sf, inp = _sf_and_inputs(campaign)
    raw = sf.get("disclosure_modes") if isinstance(sf.get("disclosure_modes"), dict) else inp.get("disclosure_modes")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        p = _norm_platform(k)
        m = str(v or "").strip().lower()
        if p and m:
            out[p] = m
    return out


def mentions_for_platform(campaign: Campaign | None, platform: str) -> list[str]:
    """Required `@handle` mentions for `platform` (campaign-wide plus platform-specific)."""
    if campaign is None:
        return []
    out: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        s = str(raw or "").strip().lstrip("@")
        if not s:
            return
        m = f"@{s}"
        if m.lower() not in seen:
            seen.add(m.lower())
            out.append(m)

    for m in getattr(campaign, "required_mentions", None) or []:
        _add(m)
    plat = _norm_platform(platform)
    if plat:
        sf, inp = _sf_and_inputs(campaign)
        pm = sf.get("platform_mentions") if isinstance(sf.get("platform_mentions"), dict) else inp.get("platform_mentions")
        if isinstance(pm, dict) and isinstance(pm.get(plat), list):
            for m in pm[plat]:
                _add(m)
    return out


def mandatory_caption_lines(campaign: Campaign | None) -> list[str]:
    """Mandatory exact sentences required in the caption body."""
    sf, inp = _sf_and_inputs(campaign)
    raw = (
        sf.get("mandatory_caption_lines")
        if isinstance(sf.get("mandatory_caption_lines"), list)
        else inp.get("mandatory_caption_lines")
    )
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        s = " ".join(str(item or "").strip().split())
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def _norm_sentence(s: str) -> str:
    t = (s or "").replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")
    return " ".join(t.split()).lower()


def has_sentence(text: str, sentence: str) -> bool:
    needle = _norm_sentence(sentence)
    if not needle:
        return True
    return needle in _norm_sentence(text)


_NAME_STOP = {
    "the", "a", "an", "your", "his", "her", "their", "our", "this", "that",
    "every", "each", "all", "any", "one", "two", "clip", "clips", "video",
    "videos", "post", "posts", "topic", "show", "guest", "host", "speaker",
}
_NAME_WORD = r"(?:(?:Dr|Mr|Mrs|Ms|Jr|Sr|St)\.|[A-Z]\.|[A-Z][A-Za-z0-9'-]*)"
_NAME_FACT_RE = re.compile(
    rf"(?:^|[.!?;\n]\s*)Name\s+({_NAME_WORD}(?:\s+{_NAME_WORD}){{0,4}})\s*[.,;]?\s*(.*)"
)
_NAME_CONT_RE = re.compile(
    r"^and\s+(?:he|she|they|it)\s+((?:owns?|runs?|is|founded|hosts?|leads?|built|created)\b[^.!?;\n#]{3,100})",
    re.I,
)


def caption_guidance(campaign: Campaign | None, rules_text: str = "") -> str:
    """Campaign caption guidance from score_factors (Vyro requirements.text.caption) or brief 'Caption rules:' line."""
    sf, inp = _sf_and_inputs(campaign)
    raw = str(sf.get("caption_guidance") or inp.get("caption_guidance") or "").strip()
    if raw:
        return raw
    blob = f"{getattr(campaign, 'brief_text', '') or ''}\n{rules_text or ''}"
    m = re.search(r"(?:^|\n)\s*Caption rules:\s*([^\n]+)", blob, re.I)
    return m.group(1).strip() if m else ""


def caption_fact_lines(campaign: Campaign | None, rules_text: str = "") -> list[str]:
    """Plain facts a caption rule asks to name (e.g. 'Name X. and he owns a ... called Y.')."""
    guide = caption_guidance(campaign, rules_text)
    if not guide:
        return []
    m = _NAME_FACT_RE.search(guide)
    if not m:
        return []
    subject = " ".join(m.group(1).split()).strip(".,;")
    words = subject.split()
    if not words or words[0].lower() in _NAME_STOP:
        return []
    rest = (m.group(2) or "").strip()
    cm = _NAME_CONT_RE.match(rest)
    if cm and "require" not in cm.group(1).lower():
        fact = " ".join(cm.group(1).split()).strip(".,;")
        fact = re.sub(
            r"\b(a|an) ([A-Z][a-z]+) ([a-z]+)",
            lambda x: f"{x.group(1)} {x.group(2).lower()} {x.group(3)}",
            fact,
        )
        fact = re.sub(
            r"\b(called|named) ([a-z][a-z0-9' -]{1,40})$",
            lambda x: f"{x.group(1)} " + " ".join(w.capitalize() for w in x.group(2).split()),
            fact,
        )
        return [f"{subject} {fact}."]
    return [subject]


def _has_caption_fact(body: str, fact: str) -> bool:
    low = " ".join((body or "").split()).lower()
    want = " ".join(fact.split()).strip(".,;").lower()
    if not want:
        return True
    if want in low:
        return True
    m = re.match(r"^([a-z0-9'. -]+?)\s+(?:owns?|runs?|is|founded|hosts?|leads?|built|created)\s+(.+)$", want)
    if not m:
        return False
    subj = m.group(1).strip()
    tail = m.group(2).strip()
    if subj not in low:
        return False
    cm = re.search(r"\b(?:called|named)\s+([a-z0-9' -]{2,40})$", tail)
    if cm:
        return cm.group(1).strip() in low
    return tail in low


def accepted_tags(campaign: Campaign | None = None) -> frozenset[str]:
    extra = {t.lower() for t in campaign_tags(campaign)}
    return DISCLOSURE_TAGS | extra if extra else DISCLOSURE_TAGS


def paid(campaign: Campaign | None) -> bool:
    source = getattr(campaign, "source", None)
    return (
        source is not None
        and source.lower() not in {"warmup", unpaid.CAMPAIGN_ID}
        and getattr(campaign, "id", None) != unpaid.CAMPAIGN_ID
    )


def holds_tag(text: str, campaign: Campaign | None = None) -> bool:
    valid = accepted_tags(campaign)
    return any(m[0].lower() in valid for m in HASHTAG.finditer(text))


def required_tag(campaign: Campaign) -> str:
    own = campaign_tags(campaign)
    if own:
        return own[0]
    listed = [
        tag
        for raw in campaign.required_tags or []
        if (tag := "#" + raw.strip().lstrip("#")).lower() in DISCLOSURE_TAGS
    ]
    return next((tag for tag in listed if tag.lower() == "#ad"), listed[0] if listed else "")


def text_tag(campaign: Campaign, rules_text: str = "") -> str:
    """A campaign's own disclosure tag takes precedence over a ban on extra tags."""
    return required_tag(campaign) or ("" if forbids_extra(campaign, rules_text) else "#ad")


def forbids_extra(campaign: Campaign, rules_text: str = "") -> bool:
    sf, inp = _sf_and_inputs(campaign)
    if bool(sf.get("forbids_extra_hashtags") or inp.get("forbids_extra_hashtags")):
        return True
    return requirements.forbids_extra_hashtags(f"{campaign.title}\n{campaign.brief_text}\n{rules_text}")


def _remove_matches(text: str, matches: list[re.Match[str]]) -> str:
    for match in sorted(matches, key=lambda m: m.start(), reverse=True):
        start, end = match.span()
        if start and text[start - 1] in " \t":
            start -= 1
        elif end < len(text) and text[end] in " \t":
            end += 1
        text = text[:start] + text[end:]
    return text


def _remove_tags(text: str, remove: set[str] | frozenset[str]) -> str:
    return _remove_matches(text, [m for m in HASHTAG.finditer(text) if m[0].lower() in remove])


def strip_tags(text: str, campaign: Campaign | None = None) -> str:
    """Remove disclosure tokens from generated text before placing the one permitted token."""
    remove = set(DISCLOSURE_TAGS)
    if campaign is not None:
        remove |= {t.lower() for t in campaign_tags(campaign)}
    return _remove_tags(text, remove).strip()


def _is_tail_block(block: str) -> bool:
    tokens = block.split()
    return bool(tokens) and all(tok.startswith(("#", "@")) for tok in tokens)


def _insert_mandatory_and_mentions(body: str, missing_lines: list[str], missing_mentions: list[str]) -> str:
    if not missing_lines and not missing_mentions:
        return body
    blocks = [b.strip() for b in re.split(r"\n\s*\n", body.strip()) if b.strip()]
    tail = ""
    if blocks and _is_tail_block(blocks[-1]):
        tail = blocks.pop()
    for line in missing_lines:
        blocks.append(line)
    if missing_mentions:
        mention_str = " ".join(missing_mentions)
        if tail:
            tail_lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
            if tail_lines and all(tok.startswith("@") for tok in tail_lines[0].split()):
                tail_lines[0] = f"{tail_lines[0]} {mention_str}".strip()
            else:
                tail_lines.insert(0, mention_str)
            tail = "\n".join(tail_lines)
        else:
            tail = mention_str
    if tail:
        blocks.append(tail)
    return "\n\n".join(blocks)


def keep_exact_of(campaign: Campaign, platform: str = "", rules_text: str = "") -> tuple[str, ...]:
    """Campaign-required tags, mentions, disclosure tags, and mandatory lines that masking must keep verbatim."""
    items: list[str] = []
    for t in campaign.required_tags or []:
        s = str(t or "").strip().lstrip("#").strip()
        if s:
            items.append("#" + s)
    for t in campaign_tags(campaign):
        if t:
            items.append(t)
    for m in campaign.required_mentions or []:
        s = str(m or "").strip()
        if s:
            items.append(s if s.startswith("@") else "@" + s)
    if platform:
        items.extend(mentions_for_platform(campaign, platform))
    items.extend(mandatory_caption_lines(campaign))
    items.extend(caption_fact_lines(campaign, rules_text))
    from . import compliance
    items.extend(compliance.extract_campaign_rules(campaign, rules_text).get("keep_exact") or [])
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        k = it.strip().lower()
        if k and k not in seen:
            seen.add(k)
            out.append(it.strip())
    return tuple(out)


def generated_text(text: str, campaign: Campaign, platform: str, rules_text: str = "") -> str:
    """Add the disclosure first, ensure mandatory sentences and platform mentions, and fit Instagram's 5-tag cap."""
    tag = text_tag(campaign, rules_text)
    remove_set = set(DISCLOSURE_TAGS)
    if tag:
        remove_set.add(tag.lower())
    body = _remove_tags(text, remove_set).strip()
    body = re.sub(r"\n{3,}", "\n\n", body).strip()

    missing_lines = [line for line in mandatory_caption_lines(campaign) if not has_sentence(body, line)]
    for fact in caption_fact_lines(campaign, rules_text):
        if not _has_caption_fact(body, fact) and fact not in missing_lines:
            missing_lines.append(fact)
    present_mentions = {m[0].lower() for m in MENTION.finditer(body)}
    missing_mentions = [m for m in mentions_for_platform(campaign, platform) if m.lower() not in present_mentions]
    body = _insert_mandatory_and_mentions(body, missing_lines, missing_mentions)
    body = mild_words.mask_text(body, keep_exact=keep_exact_of(campaign, platform, rules_text))

    required = {"#" + t.strip().lstrip("#").lower() for t in campaign.required_tags or []} - remove_set
    if forbids_extra(campaign, rules_text):
        body = _remove_tags(body, {m[0].lower() for m in HASHTAG.finditer(body)} - required).strip()
        body = re.sub(r"\n{3,}", "\n\n", body).strip()
    if _norm_platform(platform) == "instagram":
        tags = list(HASHTAG.finditer(body))
        excess = len(tags) + bool(tag) - INSTAGRAM_CAP
        if excess > 0:
            seen: set[str] = set()
            topical, duplicates = [], []
            for match in tags:
                name = match[0].lower()
                if name not in required:
                    topical.append(match)
                elif name in seen:
                    duplicates.append(match)
                seen.add(name)
            removable = list(reversed(topical)) + list(reversed(duplicates))
            body = _remove_matches(body, removable[:excess])
    from . import clipsterbrief

    prefix, exact_lines = clipsterbrief.caption_parts(campaign, rules_text)
    for line in exact_lines:
        if line not in body:
            body = f"{body.rstrip()}\n{line}".strip()
    start = prefix[0] if prefix else ""
    if start and body.startswith(start):
        body = body[len(start):].lstrip()
    if start == tag:
        tag = ""
    return " ".join(x for x in (start, tag, body.strip()) if x)


def posting_problem(text: str, campaign: Campaign, platform: str, rules_text: str = "") -> str | None:
    """Reason an otherwise compliant paid caption cannot be posted on this platform."""
    plat = _norm_platform(platform)
    modes = campaign_modes(campaign)
    mode = modes.get(plat, "")
    if mode == "paid_partnership" and plat != "youtube":
        return REFUSED + f"{plat} requires paid partnership disclosure and has no supported switch"

    tags = [m[0].lower() for m in HASHTAG.finditer(text)]
    if forbids_extra(campaign, rules_text):
        allowed = {"#" + t.strip().lstrip("#").lower() for t in campaign.required_tags or []}
        allowed |= {t.lower() for t in campaign_tags(campaign)}
        disc = text_tag(campaign, rules_text)
        if disc:
            allowed.add(disc.lower())
        if set(tags) - allowed:
            return REFUSED + "campaign forbids extra hashtags"
    if plat == "instagram" and len(tags) > INSTAGRAM_CAP:
        return REFUSED + "caption exceeds Instagram's five hashtag limit"

    own_disc = {t.lower() for t in campaign_tags(campaign)}
    if own_disc:
        if not (mode == "paid_partnership" and plat == "youtube") and not any(t in own_disc for t in tags):
            want = ", ".join(campaign_tags(campaign))
            return REFUSED + f"{plat} caption is missing required disclosure tag ({want})"
    elif plat != "youtube" and not any(t in DISCLOSURE_TAGS for t in tags):
        return REFUSED + f"{plat} needs a disclosure hashtag in the caption and has no supported paid promotion switch"

    present_mentions = {m[0].lower() for m in MENTION.finditer(text)}
    missing_m = [m for m in mentions_for_platform(campaign, plat) if m.lower() not in present_mentions]
    if missing_m:
        return f"missing required mention for {plat}: {', '.join(missing_m)}"

    missing_s = [line for line in mandatory_caption_lines(campaign) if not has_sentence(text, line)]
    if missing_s:
        return f"missing mandatory caption sentence: {missing_s[0]}"

    return None
