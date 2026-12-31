"""Clipster brief rows, their fulfillment status, and proof tied to the brief revision."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse


LOGO_RULES = "https://app.notion.com/p/Clipster-Logo-Guidelines-bec4a057b8c98243853a81f28fadbafc"
GENERAL_RULES = "https://www.clipster.com/general-campaign-rules"
SNAPSHOT_VERSION = 1
_URL = re.compile(r'https?://[^\s<>"\]\)]+', re.I)
_IMAGE = re.compile(r"\.(?:png|webp|jpe?g|gif|svg)(?:$|[?#])", re.I)
_MEDIA = re.compile(r"\.(?:mp4|mov|mp3|wav|pdf)(?:$|[?#])", re.I)
_ART = re.compile(
    r"(?:add|use|include|overlay|show|display|keep) (?:the |a |this |one (?:approved )?|1 |provided |campaign )*"
    r"(logo|cut[ -]?out|png|sticker)(?: of [\w .'-]{1,48}?)?"
    r"(?: from (?:the )?(?:asset links?|same folder|assets))?"
    r"(?: (?:at|in|on) (?:the )?(top|bottom|top left|top right|bottom left|bottom right)(?: corner)?)?"
    r"(?: (below the clip))?"
    r"(?: (?:throughout|for) (?:the )?(?:entire |full |whole )?(?:clip|video))?[!.]?",
    re.I,
)
_TAG = re.compile(r"(?:caption must include\s+)?((?:[@#][\w.]+)(?:\s*(?:,|\band\b)?\s*[@#][\w.]+)*)[.!]?", re.I)
_QUOTED_HOOK = re.compile(
    r'(?:add|use|show|display|write) ["“]([^"”]+)["”] (?:as (?:the |an? )?(?:on[- ]screen )?hook|'
    r'(?:on[- ]screen|on (?:the )?screen) (?:at the start|as (?:the |an? )?hook)|'
    r'as on[- ]screen text \(hook or CTA\))[.!]?', re.I,
)
_ASSET_HOST = ("drive.google.com", "dropbox.com", "f.io", "frame.io")
_RULE_HOST = ("docs.google.com", "notion.com", "notion.so", "notion.site", "reachclipping.com")
_NO_PROMOTION = {
    "using viewbots or fake views", "running advertisements to boost your posts",
    "sharing your content in engagement groups", "retweeting or quote-tweeting your own post on x (twitter)",
    "shoutouts or reposts from unrelated third-party accounts",
}
_SECTION_LABELS = {
    "content rules", "general content guidelines", "info", "requirements (every post)", "never do",
    "rejection and removal",
}


def urls_in(text: str) -> list[str]:
    return list(dict.fromkeys(m.group(0).rstrip(".,;:!?") for m in _URL.finditer(text)))


def row(kind: str, quote: str, links: list[str] | None = None, *, media: bool = False) -> dict:
    all_links = list(dict.fromkeys([*(links or []), *urls_in(quote)]))
    return {
        "kind": kind, "quote": quote.strip(),
        **({"links": all_links} if all_links else {}),
        **({"media": True} if media or re.search(r"!\[[^\]]*\]\(", quote) else {}),
    }


_MARKDOWN_LINK = re.compile(r"\[([^\[\]\n]+)\]\((https?://(?:[^\s()]|\([^\s()]*\))+)\)")


def display(rule: dict) -> str:
    labels = {"do": "Do", "dont": "Don't", "caption_start": "Caption must start with",
              "caption_include": "Caption must include", "platform_rule": "Platform rule"}
    quote = _MARKDOWN_LINK.sub(lambda m: m[2] if m[1].strip() == m[2] else f"{m[1]}: {m[2]}", rule["quote"])
    label = labels.get(rule["kind"])
    text = f"{label}: {quote}" if label else quote
    return f"{rule['platform']}: {text}" if rule.get("platform") else text


def _entries(kind: str, value) -> list[dict]:
    if isinstance(value, str):
        return [row(kind, part) for part in value.splitlines() if part.strip()]
    if isinstance(value, list):
        if kind in ("caption", "platform_rule", "requirements", "rules") and value and all(
            isinstance(entry, str) and entry.startswith(("#", "@")) for entry in value
        ):
            return [row(kind, " ".join(value))]
        return [r for entry in value for r in _entries(kind, entry)]
    if isinstance(value, dict):
        content = next((value.get(k) for k in ("content", "text", "description", "value") if isinstance(value.get(k), str)), None)
        if content is not None:
            tag = str(value.get("kind") or "").upper()
            mapped = {"DO": "do", "DONT": "dont", "DON'T": "dont"}.get(tag, kind)
            r = row(mapped, content, [v for k in ("url", "href", "link") if isinstance(v := value.get(k), str)])
            remaining = {k: v for k, v in value.items()
                         if k not in ("content", "text", "description", "value", "kind", "url", "href", "link") and v}
            return [r, *(_entries("unparsed", remaining) if remaining else [])]
        if value:
            return [row("unparsed", json.dumps(value, ensure_ascii=False, sort_keys=True))]
    return []


def api_complete(raw: dict) -> bool:
    return isinstance(raw.get("guidelines"), (str, list)) and bool(raw.get("allowed_platforms")) and all(key in raw for key in (
        "description", "guidelines", "asset_links", "caption_requirements", "post_examples", "allowed_platforms",
        "require_sound_usage", "geo_rules", "minimum_engagement_percentage", "minimum_submission_duration_seconds",
    ))


def api_rows(raw: dict) -> list[dict]:
    rows = []
    for key in ("description", "brief", "guidelines", "rules", "requirements", "platform_rules", "platform_requirements"):
        kind = "platform_rule" if key.startswith("platform") else key
        value = raw.get(key)
        if kind == "platform_rule" and isinstance(value, dict):
            for platform, items in value.items():
                rows.extend({**r, "platform": platform} for r in _entries(kind, items))
        else:
            rows.extend(_entries(kind, value))
    for plat in raw.get("platforms") or []:
        if isinstance(plat, dict):
            name = str(plat.get("platform") or plat.get("name") or "")
            for k in ("rules", "requirements", "guidelines", "caption_requirements"):
                for r in _entries("platform_rule", plat.get(k)):
                    rows.append({**r, "platform": name})
    captions = raw.get("caption_requirements")
    if isinstance(captions, dict):
        for key, value in captions.items():
            if key == "required_tags" and isinstance(value, list):
                for item in value:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        rows.append(row("caption_start" if item.get("is_starting") else "caption_include", item["text"]))
                    else:
                        rows.extend(_entries("caption_include", item))
            elif key in ("hashtags", "tags", "mentions", "handles") and isinstance(value, list):
                prefix = "#" if key in ("hashtags", "tags") else "@"
                for item in value:
                    if isinstance(item, str):
                        rows.append(row("caption_include", prefix + item.lstrip(prefix)))
                    else:
                        rows.extend(_entries("unparsed", item))
            else:
                rows.extend(_entries("caption", value))
    else:
        rows.extend(_entries("caption", captions))
    for key, kind, template in (
        ("minimum_views_for_earnings", "views", "Posts are paid once they pass {:g} views"),
        ("minimum_submission_duration_seconds", "length", "Min video length {:g} s"),
        ("maximum_submission_duration_seconds", "length", "Max video length {:g} s"),
        ("minimum_followers", "followers", "Min {:g} followers per account"),
        ("minimum_engagement_percentage", "engagement", "Min engagement rate {:g}%"),
        ("max_submission_count_per_social_media_account", "post_limit", "Up to {:g} posts per account"),
        ("max_submissions_per_day_per_social_media_account", "post_limit", "Up to {:g} posts a day per account"),
    ):
        if raw.get(key) not in (None, "", 0, "0"):
            rows.append(row(kind, template.format(float(raw[key]))))
    if raw.get("allowed_platforms"):
        rows.append(row("platforms", ", ".join(str(x).removeprefix("SOCIAL_MEDIA_PLATFORM_") for x in raw["allowed_platforms"])))
    for geo in raw.get("geo_rules") or []:
        if isinstance(geo, dict) and isinstance(geo.get("countries"), list):
            countries = ", ".join(str(c) for c in geo["countries"])
            op = {"gte": ">=", "lte": "<="}.get(geo.get("operator"), geo.get("operator"))
            rows.append(row("country", f"Audience from {geo.get('label') or countries} {op} {geo.get('threshold')}%"))
        else:
            rows.extend(_entries("unparsed", geo))
    if raw.get("geo_restrictions_enabled") and not raw.get("geo_rules"):
        rows.append(row("unparsed", "Audience country restrictions are enabled but no country rules were supplied."))
    for asset in raw.get("asset_links") or []:
        link = asset if isinstance(asset, str) else (asset.get("url") or asset.get("link") or asset.get("href")) if isinstance(asset, dict) else None
        if link and (_host(link, _RULE_HOST) or re.search(r"\.pdf(?:[?#]|$)", link, re.I)):
            rows.append(row("rule_document", link))
    if raw.get("require_sound_usage"):
        rows.append(row("sound", "Sounds must be tagged and used in posts."))
    if raw.get("is_application_only"):
        rows.append(row("application", "Application required"))
    if api_complete(raw):
        rows.append(row("rules", "All posts must follow the Content Requirements.", [GENERAL_RULES]))
    return rows


def snapshot(rows: list[dict], examples=None, sounds=None, assets=None, *,
             community: str | None = None, complete: bool) -> dict:
    return {"version": SNAPSHOT_VERSION, "complete": complete, "rows": rows,
            "examples": examples or [], "sounds": sounds or [], "assets": assets or [], "community": community or ""}


def data(campaign) -> dict:
    return (getattr(campaign, "score_factors", None) or {}).get("clipster_brief") or {}


def applies(campaign) -> bool:
    return str(getattr(campaign, "source", "")).lower() == "clipster"


def _host(url: str, hosts: tuple[str, ...]) -> bool:
    try:
        name = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(name == h or name.endswith("." + h) for h in hosts)


def _plain_quote(quote: str) -> str:
    return re.sub(r"\s+", " ", _URL.sub("", _MARKDOWN_LINK.sub(r"\1", quote))).strip(" :")


def _art(rule: dict):
    if rule["kind"] not in ("do", "description", "guidelines", "requirements", "rules", "linked"):
        return None
    quote = _plain_quote(rule["quote"])
    quote = re.sub(r"\s+(?:\[(?:image|asset)\]|linked below|here)[.!]?$", "", quote, flags=re.I)
    quote = re.sub(r"^((?:include|add) (?:one approved|1) logo) in the post[.!]?(?: Use only the logos provided.*)?$", r"\1", quote, flags=re.I)
    return _ART.fullmatch(quote)


def row_rule_links(rule: dict) -> list[str]:
    quote = rule["quote"]
    if re.search(r"\bfollow clipster logo guidelines\b", quote, re.I) and rule["kind"] != "dont":
        return [LOGO_RULES]
    asset = _art(rule)
    asks_to_read = bool(re.search(
        r"\b(?:read|review|follow|guidelines|brief|instructions|requirements|see (?:the |this )?(?:image|video|document))\b",
        quote, re.I,
    ))
    if rule["kind"] == "dont" or _QUOTED_HOOK.fullmatch(quote):
        return []
    links = []
    for url in rule.get("links", []):
        if _host(url, ("discord.gg", "discord.com", "discordapp.com")):
            continue
        if asset and (_IMAGE.search(url) or _host(url, _ASSET_HOST)):
            continue
        if rule["kind"] == "rule_document" or _host(url, _RULE_HOST) or asks_to_read:
            links.append(url)
    return links


def rule_links(campaign) -> list[str]:
    return list(dict.fromkeys(u for r in data(campaign).get("rows", []) for u in row_rule_links(r)))


def footage_links(links: list[str], rows: list[dict]) -> list[str]:
    docs = {u for r in rows for u in row_rule_links(r)}
    artwork = {u for r in rows if _art(r) for u in r.get("links", [])}
    footage = {u for r in rows if not _art(r) and re.search(r"footage|content|clip|folder", _plain_quote(r["quote"]), re.I)
               for u in r.get("links", [])}
    return [u for u in links if u not in docs and not _IMAGE.search(u) and (u not in artwork or u in footage)]


def visual(campaign, extra_text: str = "") -> dict | None:
    specs = []
    for rule in _rules(campaign, extra_text):
        m = _art(rule)
        if m:
            item = "logo" if m[1].lower() == "logo" else m[1].lower()
            position = "below_clip" if m[3] else (m[2] or "default").lower()
            specs.append((item, position, tuple(rule.get("links", []))))
    specs = list(dict.fromkeys(specs))
    if len(specs) != 1:
        return None
    item, position, links = specs[0]
    if item != "logo" and (len(links) != 1 or not re.search(r"\.png(?:[?#]|$)", links[0], re.I)):
        return None
    return {"item": item, "position": position.replace(" ", "_"), "links": list(links)}


def opening_phrase(campaign, extra_text: str = "") -> str:
    phrases = {m[1] for r in _rules(campaign, extra_text) if r["kind"] != "dont"
               and (m := _QUOTED_HOOK.fullmatch(r["quote"]))}
    return next(iter(phrases)) if len(phrases) == 1 else ""


def _rules(campaign, extra_text: str = "") -> list[dict]:
    rows = list(data(campaign).get("rows", []))
    negative = False
    for line in extra_text.splitlines():
        if not line.strip():
            continue
        if re.fullmatch(r"never (?:do|in a clip)(?: \(no exceptions\))?[: ]*", line, re.I):
            negative = True
            rows.append(row("heading", line))
            continue
        is_header = bool(re.fullmatch(r"[A-Z][A-Z ,&]{3,}", line)) or line.lower() == "rejection and removal"
        if is_header or line.lower().startswith("if a moment cannot be cut"):
            negative = False
        rows.append(row("heading" if is_header else "dont" if negative else "linked", line))
    return rows


_QUOTA = re.compile(
    r"(?:up to|max(?:imum)?(?: of)?|no more than) ([\d,]+) posts?"
    r"(?: (a day|per day|daily))? per (?:social media )?account(?: (a day|per day|daily))?[.!]?", re.I,
)
_STRONG = re.compile(r"\b(?:must|only|never|required|rejected)\b", re.I)
# "No minimum followers required.": a line that says there is no account floor asks for nothing.
_NO_FLOOR = re.compile(
    r"(?:there (?:is|are) )?no (?:min(?:imum|\.)? )?(?:number of )?(?:followers?|subscribers?|account age)(?: (?:count|minimum))?"
    r"(?: (?:is |are )?(?:required|needed|necessary))?[.!]?", re.I)
# A line that is only a follower or subscriber minimum: every account is compared with it (CR12).
_SITES = r"(?:youtube|tiktok|instagram|facebook|x|twitter|snapchat)"
_ACCOUNT_FLOOR = re.compile(
    r"(?:account (?:eligibility|requirements?): ?)?"
    rf"(?:(?:all |your |the |each |every )?(?:{_SITES} )?(?:accounts?|channels?|pages?|profiles?|creators?|clippers?|you) "
    r"(?:must|needs?(?: to)?|should|have to|has to) have (?:a )?)?"
    r"(?:(?:at least|min(?:imum|\.)?(?: of)?|over|more than) )?\d[\d,.]* ?[km]?\+? (?:or more )?"
    r"(?:followers?|subscribers?|subs)(?: (?:or more|minimum|required))?"
    rf"(?: on {_SITES}(?:(?:, | or | and |, or |/){_SITES})*)?"
    r"(?: to (?:submit|participate|join|post|qualify|be eligible|enter)(?: (?:clips?|videos?|content|posts?))?)?[.!]?", re.I)
_TAG_LINE = re.compile(
    r"(?:tag|mention|use) (@[\w.]+)(?: (?:under every video|in (?:your |the )?caption|to mentions? the brand))?[.!]?", re.I,
)
_REQUIRED_TAG = re.compile(r"(?:always|must) (?:include|add|use) (#[\w]+)(?: in (?:the |your )?caption)?[.!]?", re.I)
_CAPTION_FACT = re.compile(r"^[^\w]*(?:must )?(?:write|include) ([^+]+?)\s*\+\s*(#[\w]+) in (?:the |your )?caption[.!]?$", re.I)
_ASPECT = re.compile(r"(?:use )?vertical 9:16(?: format)?(?:, optimized for [^.!]+)?[.!]?", re.I)


_SOUND_STEP = re.compile(r"\b(?:trending sound added in tiktok|required (?:campaign )?sound)\b", re.I)
_COMMENT_STEP = re.compile(r"comment .+like (?:your )?own comment\b", re.I)


def person_steps(campaign, extra_text: str = "") -> set[str]:
    """What a person must do in the phone app for this brief: "sound", "comment"."""
    if not applies(campaign):
        return set()
    steps = set()
    for rule in _rules(campaign, extra_text):
        plain = re.sub(r"^(?:[-•] |\d+[.)] )", "", _plain_quote(rule["quote"]))
        if rule["kind"] == "sound" or (rule["kind"] != "dont" and _SOUND_STEP.search(plain)):
            steps.add("sound")
        elif rule["kind"] != "dont" and _COMMENT_STEP.match(plain):
            steps.add("comment")
    return steps


# CR16: a line that only asks for the post to stay online. The bot never deletes a post, and no video can prove it.
_POSTS = r"(?:(?:all|your|the|every|each|any|a) )*(?:posts?|videos?|clips?|reels?|shorts?|content)"
_ONLINE = r"(?:up|live|online|public|posted)"
_TAKE_OFF = r"(?:delet|remov|archiv|hid|privat)(?:e|ing)|tak(?:e|ing) down|unpublish(?:ing)?"
_HOW_LONG = (r"(?: (?:for|until|within|before|after|during|through)\b(?: (?:at least|a|an|the|minimum|of|is|has|have|it|been|"
             r"campaign|posting|publishing|payout|payment|paid|out|approval|ends?|ended|end|over|after|from|date|days?|"
             r"weeks?|months?|hours?|\d+(?:[- ]?(?:days?|weeks?|months?|hours?))?))*)?[.!]?")
_STAY_UP = re.compile(
    rf"(?:(?:you must |please |always )?(?:keep|leave) {_POSTS} {_ONLINE}(?: and {_ONLINE})?"
    rf"|{_POSTS} (?:must|should|need to|has to|have to) (?:stay|remain|be kept|be left) {_ONLINE}(?: and {_ONLINE})?"
    rf"|{_POSTS} (?:must not|mustn't|should not|shouldn't|cannot|can't|may not) be "
    r"(?:deleted|removed|archived|hidden|taken down|unpublished|made private)"
    rf"|(?:do not|don't|never) (?:{_TAKE_OFF})(?: or (?:{_TAKE_OFF}))* {_POSTS}){_HOW_LONG}",
    re.I,
)
_TAKES_OFF = re.compile(rf"(?:{_TAKE_OFF})(?: or (?:{_TAKE_OFF}))* {_POSTS}{_HOW_LONG}", re.I)


def only_stays_up(text: str, kind: str = "") -> bool:
    """CR16: the whole line only asks that a post stays online. A "dont" line may name the act: "Deleting your post"."""
    plain = " ".join(str(text or "").split()).replace("\u2019", "'")
    return bool(_STAY_UP.fullmatch(plain) or (kind == "dont" and _TAKES_OFF.fullmatch(plain)))


# CR17: a line that only bans bought or faked engagement. That is how we act after posting, and no video can prove it.
_FAKE = r"(?:bought|paid(?: for)?|purchased|fake|faked|botted|artificial|artificially inflated|inflated|inorganic|bot)"
_COUNTS = (r"(?:views?|likes?|comments?|followers?|subscribers?|shares?|saves?|engagements?|traffic|"
           r"interactions?|metrics)")
_COUNT_LIST = rf"{_COUNTS}(?:(?:, | and | or |, and |, or |/){_COUNTS})*"
_FAKE_ACT = r"(?:buy|buying|purchase|purchasing|fake|faking|bott?|inflate|inflating|artificially inflat(?:e|ing))"
_FAKING = (rf"(?:(?:the )?(?:use|using) (?:of )?)?(?:{_FAKE}(?: or {_FAKE})* {_COUNT_LIST}"
           rf"|(?:view |engagement |follow )?bots?|(?:view |engagement )?bott?ing"
           rf"|(?:engagement|like|comment|follow)(?:[- ]for[- ](?:like|comment|follow))? (?:groups?|pods?|farms?|farming)"
           rf"|{_FAKE_ACT}(?:(?:, | or | and |, or ){_FAKE_ACT})* "
           rf"(?:your |any |fake |the )?{_COUNT_LIST})")
_FAKING_LIST = rf"{_FAKING}(?:(?:, | and | or |, and |, or |/|, no ){_FAKING})*[.!]?"
_NO_FAKING = re.compile(rf"(?:no|never|do not|don't|avoid|without)(?: use| using)?(?: any)? {_FAKING_LIST}", re.I)
_FAKES = re.compile(_FAKING_LIST, re.I)


def only_bans_faking(text: str, kind: str = "") -> bool:
    """CR17: the whole line only bans bought or faked engagement. A "dont" line may name the act: "Buying views"."""
    plain = " ".join(str(text or "").split()).replace("\u2019", "'")
    return bool(_NO_FAKING.fullmatch(plain) or (kind == "dont" and _FAKES.fullmatch(plain)))


def _fixed(rule: dict, plain: str, pending: set[str], artwork: dict | None,
           has_visual: bool, hook_phrase: str) -> tuple[str, str]:
    kind, quote = rule["kind"], rule["quote"]
    links = row_rule_links(rule)
    if kind in {"unread", "footage"}:
        return "cannot", quote
    if rule.get("media") or any(_IMAGE.search(u) or _MEDIA.search(u) for u in links):
        return "cannot", "Part of the brief is in an unreadable attachment."
    if missing := next((u for u in links if u in pending), None):
        return "cannot", f"Could not read rules at {missing}."
    if kind == "application" or (kind != "dont" and re.search(r"\bafter (?:an? )?approved application\b", plain, re.I)):
        return "cannot", "Campaign requires an approved application."
    if kind == "sound":
        return "person", "A person adds the campaign sound in the phone app when posting."
    if kind in {"engagement", "country", "views"} or re.match(r"min engagement rate |audience from |engagement:", plain, re.I):
        return "risk", "Payout depends on observed results."
    if kind in {"length", "platforms", "followers"}:
        return "construction", {"length": "Check clip duration.", "platforms": "Use an allowed platform.",
                                "followers": "Check account follower count."}[kind]
    if _QUOTA.fullmatch(plain):
        return "limit", "Count our campaign posts and hand-ins."
    if kind in {"post_limit", "unparsed"}:
        return "review", "Needs a look at the structured requirement."
    if re.match(r"^(?:At Clipster,|Artificially inflating views|We're building a platform|Failure to comply)", plain, re.I):
        return "information", ""
    if plain.casefold() in _NO_PROMOTION or re.match(r"^Posts MUST stay up for a minimum of 30 Days after campaign end", plain, re.I) or (
        only_stays_up(plain, kind) or only_bans_faking(plain, kind)
    ):
        return "construction", "Keep posts live and organic."
    from . import requirements

    if kind != "dont":
        if requirements.paid_label_is_set_for(plain):
            return "construction", "The posting step sets the paid promotion label."
        if requirements.POST_UNCHANGED.search(plain):
            return "construction", "Post the supplied video unchanged."
        if _ACCOUNT_FLOOR.fullmatch(plain) and requirements.follower_floor(plain):
            return "construction", "Check account follower count."
        if kind == "caption_start":
            return "construction", "Start the caption with the required text."
        if kind == "caption_include":
            return "construction", "Include the exact required caption text."
        if _CAPTION_FACT.fullmatch(plain):
            return "construction", "Include the campaign name and tag in the caption."
        if _TAG.fullmatch(plain) or _TAG_LINE.fullmatch(plain) or _REQUIRED_TAG.fullmatch(plain):
            return "construction", "Include the required caption tags."
        if hook := _QUOTED_HOOK.fullmatch(quote):
            return ("construction", "Render the quoted opening hook.") if hook[1] == hook_phrase else (
                "cannot", "The brief gives conflicting opening hooks.")
        if art := _art(rule):
            if artwork and has_visual:
                return "construction", f"Draw the required {artwork['item']}."
            return "cannot", f"Required {art[1].lower()} is missing or cannot be rendered as instructed."
        if _ASPECT.fullmatch(plain):
            return "construction", "Render and verify exact 9:16."
        if _SOUND_STEP.search(plain):
            return "person", "A person adds the campaign sound in the phone app when posting."
        if _COMMENT_STEP.match(plain):
            return "person", "A person writes and likes the comment in the phone app after posting."
        for pattern, reason in (
            (r"\b(?:link|affiliate link) in (?:your |the )?bio\b", "Campaign requires a link in bio."),
            (r"\b(?:discord.{0,25}(?:proof|to (?:get paid|submit))|(?:proof|submit).{0,25}(?:in|via|on) discord)\b",
             "Hand-in requires Discord proof."),
            (r"\b(?:join discord for (?:full )?(?:details|information)|must join discord)\b",
             "Full campaign instructions require Discord access."),
            (r"\b(?:new|fresh|fully branded|dedicated) (?:tiktok |instagram |\w+ )?(?:account|page|profile)\b",
             "Campaign requires a new or dedicated account."),
            (r'^(?:say ["“]|(?:you|the creator) must (?:appear|speak|say|record)|record (?:yourself|your own voice))',
             "Campaign requires original on-camera footage or speech."),
            (r"\b(?:add|use|include|overlay|show|apply(?!\s+to\b)) (?:\w+[ .-]+){0,5}(?:cut[ -]?out|watermark|promo code banner|end card)\b",
             "Required artwork could not be obtained or rendered as instructed."),
            (r"\b(?:use the caption template|(?:clip|streamers?).{0,30}in the doc)\b",
             "Required document or caption template could not be read."),
            (r"^remove or moderate comments\b",
             "Campaign requires comment actions the bot cannot perform."),
        ):
            if re.search(pattern, plain, re.I):
                return "cannot", reason
        if (
            re.search(r"\b(?:add|use|include|overlay|show|apply(?!\s+to\b)) (?:\w+[ .-]+){0,5}logo\b", plain, re.I)
            and not re.search(r"\b(?:how to|walks through|if you use|unless a brief)\b", plain, re.I)
        ):
            return "cannot", "Required artwork could not be obtained or rendered as instructed."
    if links and re.match(r"^(?:must read|read instructions|follow the steps in|must follow clipster logo guidelines|all posts must follow)", plain, re.I):
        return "information", ""
    if kind in {"rule_document", "heading"} or (not plain and rule.get("links")) or (
        plain.casefold().strip(":") in _SECTION_LABELS or
        re.fullmatch(r"(?:[📁✅🚫👇]\s*)?(?:allowed|not allowed|requirements|must read instructions|.+: content guidelines)", plain, re.I)
    ):
        return "information", ""
    if re.search(r"\b(?:support|help)\b", plain, re.I) and (
        re.search(r"\b(?:discord for|join exclusive discord|support links?)\b", plain, re.I)
    ):
        return "information", ""
    if kind != "dont" and re.fullmatch(r"(?:clipping \+ slideshows|slideshows|reaction / review video|cosplay / fanart)", plain, re.I):
        return "information", "One of several accepted formats."
    if re.match(r"^(?:relevance|quality|originality|niches|spam caption):", plain, re.I):
        return "guidance", ""
    if _NO_FLOOR.fullmatch(plain):
        return "information", ""
    if re.match(r"^Visibility: All post stats", plain, re.I):
        return "construction", "Publish publicly without hiding stats."
    if re.match(r"^A winner's face may appear only after the winner has agreed", plain, re.I):
        return "guidance", "Avoid winner faces because consent cannot be confirmed."
    if re.search(r"^the footage is uncut\.|^please read this before|^questions\?", plain, re.I):
        return "information", ""
    if kind == "dont" or re.search(
        r"\b(?:clip only from|show only|(?:english|korean|french|german|russian|portuguese)(?: (?:language|content|only)|$)|"
        r"(?:footage|clips?|content) from|must be on screen|all text on screen|on screen text|"
        r"positive (?:about|light)|other creators|goli assets only)\b", plain, re.I,
    ):
        return "guidance", ""
    return "", ""


_STATUS = {
    "construction": "will_be_met", "limit": "will_be_met", "guidance": "check",
    "person": "check", "risk": "risk", "information": "met", "cannot": "blocks", "review": "blocks",
}


def checklist(campaign, extra_text: str = "", *, unread: list[str] | None = None,
              has_visual: bool = False, classified: Mapping[int, tuple[str, str]] | None = None,
              approved: frozenset[int] = frozenset(), fixed_only: bool = False,
              footage_issue: str | None = None) -> list[dict]:
    if not applies(campaign):
        return []
    captured = data(campaign)
    rows = _rules(campaign, extra_text)
    pending = set(rule_links(campaign) if unread is None else unread)
    # Synthetic blockers come last so temporary read failures never renumber captured rows.
    if not captured.get("complete") or captured.get("version") != SNAPSHOT_VERSION:
        rows.append(row("unread", "The full Clipster brief could not be read."))
    if not getattr(campaign, "platforms", None):
        rows.append(row("unread", "The allowed platforms could not be read."))
    rows.extend(row("unread", f"Could not read rules at {url}.") for url in sorted(pending))
    if footage_issue:
        rows.append(row("footage", footage_issue))
    artwork = visual(campaign, extra_text)
    hook = opening_phrase(campaign, extra_text)
    out = []
    for number, rule in enumerate(rows, 1):
        plain = re.sub(r"^(?:[-•] |\d+[.)] )", "", _plain_quote(rule["quote"]))
        category, reason = _fixed(rule, plain, pending, artwork, has_visual, hook)
        fixed = bool(category)
        if not fixed:
            if classified and number in classified:
                category, reason = classified[number]
            elif _STRONG.search(plain) and not fixed_only:
                category, reason = "review", "Needs a look."
            else:
                category, reason = "guidance", ""
        if category == "review" and number in approved:
            category, reason = "guidance", ""
        if rule["kind"] == "dont" and category in {"risk", "information"}:
            category, reason = "guidance", reason
        if category == "review":
            reason = f"Needs a look at row {number}. {rule['quote']}"
        out.append({**rule, "number": number, "category": category, "fixed": fixed,
                    "status": _STATUS[category], **({"reason": reason} if reason else {})})
    return out


def blocking_row(rows: list[dict]) -> dict | None:
    return next((r for r in rows if r["kind"] == "unread"), None) or next(
        (r for r in rows if r["category"] == "cannot"), None
    ) or next((r for r in rows if r["category"] == "review"), None)


def revision(campaign, extra_text: str = "") -> str:
    payload = [campaign.id, campaign.title, data(campaign), extra_text, campaign.platforms, campaign.source_footage_urls,
               campaign.required_tags, campaign.required_mentions,
               campaign.min_length_s, campaign.max_length_s, campaign.min_views, campaign.min_followers,
               campaign.min_engagement_pct, campaign.requires_application, campaign.must_use_provided_sound]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def fresh_clip_problem(conn, cfg, campaign, clip, platform: str, *, hand_in: bool = False) -> str | None:
    """Read the public brief and docs again at each external action. Hold old clips on any change."""
    from . import campaignlogo, fairrules, fetch, loop, memberrules, rulelinks
    from .scout import clipster

    if not applies(campaign):
        return None
    if clip is None or clip.campaign_id != campaign.id:
        return "Clipster brief compliance needs a saved clip for this campaign."
    clip_ev = loop._stored_evidence(clip)
    if not clip_ev.get("clipster_brief_revision"):
        return "The Clipster brief changed or the clip has no brief evidence."
    if not clip_ev.get("clip_sha256"):
        return "The saved clip file does not match its recorded brief evidence."
    now = datetime.now(timezone.utc)
    latest = clipster.reread(campaign, now.isoformat())
    if latest is None:
        return "Could not re-read the current Clipster brief."
    inputs = latest.score_factors.get("inputs") or {}
    if inputs.get("status") == "locked" or latest.intake_open is False:
        return "The current Clipster campaign is closed to submissions."
    entries = rulelinks.refresh(conn, latest, now, force=True)
    if unread := rulelinks.unread(conn, latest, entries=entries):
        return f"Could not read rules at {unread[0]}."
    if footage_why := rulelinks.footage_problem(conn, latest, entries=entries):
        return footage_why
    rules = "\n".join(t for t in (rulelinks.text(conn, latest, entries=entries), memberrules.text(conn, latest)) if t)
    if revision(latest, rules) != revision(campaign, rules):
        return "The public Clipster brief changed. Refresh the campaign before using this clip."
    if (why := loop.campaign_block(conn, latest, now, cfg)) and not (
        hand_in and why.startswith((fairrules.BLOCK_PREFIX, fairrules.MARKET_BLOCK_PREFIX))
    ):
        return why
    if platform not in latest.platforms:
        return f"The current Clipster brief does not allow {platform}."
    evidence = loop._stored_evidence(clip)
    if evidence.get("clipster_brief_revision") != revision(latest, rules):
        return "The Clipster brief changed or the clip has no brief evidence. Re-cut from the current brief."
    try:
        if evidence.get("clip_sha256") != fetch.sha256_file(Path(clip.path)).lower():
            return "The Clipster clip file no longer matches its brief evidence."
    except OSError:
        return "Could not read the Clipster clip file."
    if hook_problem := _hook_problem(evidence, latest, rules):
        return hook_problem
    if artwork := visual(latest, rules):
        record = campaignlogo.artwork_for_brief(conn, latest, rules)
        drawn = evidence.get("logo") or {}
        if (not record or not campaignlogo.evidence_has_drawn_logo(evidence, clip.path)
                or drawn.get("sha256") != record.get("sha256")):
            return f"The clip does not show the current required {artwork['item']}."
        link = record.get("source_url")
        if artwork["links"] == [link] and link and _IMAGE.search(link):
            try:
                with rulelinks.public_client() as client:
                    contents, _, _ = campaignlogo._download_bytes_capped(client, link)
                if hashlib.sha256(contents).hexdigest() != record["sha256"]:
                    return f"The required {artwork['item']} has changed. Re-cut using the current asset."
            except Exception:
                return f"Could not re-read the required {artwork['item']}."
    return picture_problem(latest, rules, clip.path)


def picture_problem(campaign, rules: str, path: str | Path) -> str | None:
    from . import campaignlogo

    if not any(_ASPECT.fullmatch(_plain_quote(r["quote"]))
               for r in _rules(campaign, rules) if r["kind"] != "dont"):
        return None
    try:
        video = campaignlogo._probe_video(Path(path))
        if video["width"] * 16 != video["height"] * 9:
            return "The current Clipster brief requires an exact 9:16 video."
    except (OSError, ValueError, RuntimeError):
        return "Could not verify the Clipster clip dimensions."
    return None


def caption_problem(campaign, extra_text: str, caption: str) -> str | None:
    """Require each structured tag literally and as a whole token."""
    for r in _rules(campaign, extra_text):
        plain = re.sub(r"^(?:[-•] |\d+[.)] )", "", _plain_quote(r["quote"]))
        if r["kind"] == "caption_start":
            quote = r["quote"]
            if not caption.startswith(quote) or (quote[-1:].isalnum() and caption[len(quote):len(quote) + 1].isalnum()):
                return f"The Clipster caption must start with {quote}."
        elif r["kind"] == "caption_include" and not _TAG.fullmatch(plain):
            if r["quote"] not in caption:
                return f"The Clipster caption must include {r['quote']}."
        elif r["kind"] != "dont" and (fact := _CAPTION_FACT.fullmatch(plain)):
            if fact[1].casefold() not in caption.casefold():
                return f"The Clipster caption must include {fact[1]}."
        elif _TAG.fullmatch(plain) or (r["kind"] != "dont" and (_TAG_LINE.fullmatch(plain) or _REQUIRED_TAG.fullmatch(plain))):
            if r["kind"] == "dont":
                continue
        else:
            continue
        for token in re.findall(r"#[\w]+|@[\w.]+", plain):
            if not re.search(rf"(?<![\w/#@]){re.escape(token)}(?!\w|\.\w)", caption, re.I):
                return f"The Clipster caption must include {token}."
    return None


def caption_parts(campaign, rules: str) -> tuple[list[str], list[str]]:
    prefix, required = [], []
    if applies(campaign):
        for r in _rules(campaign, rules):
            q = r["quote"]
            if r["kind"] == "caption_start":
                prefix.append(q)
            elif r["kind"] == "caption_include" and not _TAG.fullmatch(q):
                required.append(q)
            elif r["kind"] != "dont" and (tag := _TAG_LINE.fullmatch(_plain_quote(q))):
                required.append(tag[1])
            elif r["kind"] != "dont" and (fact := _CAPTION_FACT.fullmatch(_plain_quote(q))):
                required.append(fact[1])
    return list(dict.fromkeys(prefix)), list(dict.fromkeys(required))


def rule_tags_and_mentions(campaign, rules: str) -> tuple[list[str], list[str]]:
    tags, mentions = [], []
    if applies(campaign):
        for r in _rules(campaign, rules):
            text = re.sub(r"^(?:[-•] |\d+[.)] )", "", _plain_quote(r["quote"]))
            if r["kind"] != "dont" and (_TAG.fullmatch(text) or _TAG_LINE.fullmatch(text)
                                        or _REQUIRED_TAG.fullmatch(text) or _CAPTION_FACT.fullmatch(text)):
                tags.extend(re.findall(r"#[\w]+", text))
                mentions.extend(re.findall(r"@[\w.]+", text))
    return list(dict.fromkeys(tags)), list(dict.fromkeys(mentions))


def _hook_problem(evidence: dict, campaign, rules: str) -> str | None:
    from . import requirements

    return requirements.hook_text_problem(evidence.get("hook_overlay_text"), campaign, rules)


def platform_key(value: str) -> str:
    return value.strip().lower().removeprefix("social_media_platform_").replace("youtube_shorts", "youtube")


def account_limit_problem(conn, campaign, extra_text: str, account_id: str, *, now: datetime | None = None,
                          post_id: int | None = None, hand_in: bool = False, platform: str = "") -> str | None:
    if not applies(campaign):
        return None
    limits = []
    for r in _rules(campaign, extra_text):
        if r["kind"] == "dont" or (r.get("platform") and platform_key(r["platform"]) != platform):
            continue
        if match := _QUOTA.fullmatch(_plain_quote(r["quote"])):
            limits.append((int(match[1].replace(",", "")), bool(match[2] or match[3])))
    if not limits:
        return None
    day = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date().isoformat()
    events = conn.execute(
        """SELECT p.id, p.posted_at, s.submitted_at, s.id AS submission, h.value AS hand_in
           FROM posts p JOIN clips c ON c.id=p.clip_id
           LEFT JOIN submissions s ON s.post_id=p.id AND s.campaign_id=c.campaign_id
           LEFT JOIN kv h ON h.key='clipster_hand_in:' || p.id
           WHERE c.campaign_id=? AND p.account_id=?
             AND (s.id IS NOT NULL OR p.status IN ('published','unknown','lost','submitted')
                  OR (p.status='pending' AND p.posted_at IS NOT NULL))""",
        (campaign.id, account_id),
    ).fetchall()
    for limit, daily in limits:
        # A post and its hand-in count once in the same window. Hand-in may use a slot already
        # reserved by publication. Other hand-ins still consume slots on the day they occur.
        counted = {r["id"] for r in events if not daily or any(
            str(r[key] or "")[:10] == day for key in ("posted_at", "submitted_at", "hand_in")
        )}
        if hand_in:
            counted.discard(post_id)
        if len(counted) >= limit:
            period = " today" if daily else ""
            return f"Campaign limit of {limit} posts per account{period} reached."
    return None
