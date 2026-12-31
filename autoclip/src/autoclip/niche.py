"""Niche lanes: which campaign suits which account, and the default hashtags of each niche.

Four lanes (SPEC Addendum A): `gaming` (gaming and esports), `sports` (live shopping and sports), `music` (music
and podcasts) and `general` (anything that fits none of them). A campaign gets its lane from its scout data (kind,
title, brief); an account gets its lane from the free text `niche` in accounts.yaml. Pure functions, no I/O.
"""

from __future__ import annotations

import re
from typing import Any

GENERAL = "general"
LANES = ("gaming", "sports", "music", GENERAL)

# Keyword map, one regex alternation per lane (word boundaries; matched on lowercase text).
_KEYWORDS: dict[str, tuple[str, ...]] = {
    "gaming": (
        "gaming", "gamer", "gamers", "game", "games", "gameplay", "esports", "e-sports", "twitch", "valorant",
        "fortnite", "minecraft", "roblox", "league of legends", "dota", "overwatch", "call of duty", "warzone",
        "csgo", "cs2", "apex legends", "gta", "speedrun", "playstation", "xbox", "nintendo", "streamer",
        "streamers", "steam", "playable", "stream clips", "stream highlights", "stream moments", "livestream clips",
        "esport", "indie game", "pc game", "mobile game", "game dev", "gamedev", "wishlist", "let's play", "lets play",
        "ps5", "pokemon", "genshin", "elden ring", "tarkov", "rocket league", "clash royale", "kick streamer",
    ),
    "sports": (
        "sports", "sport", "nba", "nfl", "mlb", "nhl", "wnba", "soccer", "football", "basketball", "baseball",
        "hockey", "ufc", "mma", "boxing", "tennis", "golf", "f1", "formula 1", "athlete", "athletes",
        "live shopping", "live commerce", "livestream shopping", "whatnot", "shopping", "commerce",
        "sneaker", "sneakers", "trading cards", "card break",
    ),
    "music": (
        "music", "song", "songs", "album", "rapper", "rap", "hip hop", "hip-hop", "singer", "concert", "dj",
        "band", "lyrics", "spotify", "live set", "podcast", "podcasts", "artist", "artists", "artist promo",
        "live performance", "live performances", "performing live", "acoustic", "new single", "debut single",
        "remix", "mixtape", "festival", "tour", "vocals", "guitar", "piano", "record label", "country music", "k-pop", "kpop", "edm",
    ),
}
_PATTERNS = {lane: re.compile(r"(?<![a-z0-9])(?:%s)(?![a-z0-9])" % "|".join(re.escape(k) for k in kws))
             for lane, kws in _KEYWORDS.items()}
_KIND_LANE = {"music": "music"}  # Campaign.kind values that count as strong evidence for a lane
# Content Rewards `category` values (inputs.category) that name a lane outright.
_CATEGORY_LANE = {"gaming": "gaming", "games": "gaming", "game": "gaming", "esports": "gaming", "streamer": "gaming",
                  "music": "music", "podcast": "music", "podcasts": "music"}
_WEAK_CATEGORY_LANE = {"entertainment": "music"}  # counts for the lane, but less than a category that names it

# Categories that put a campaign outside every lane, whatever its title says ("Onchain Capital Podcast Clipping" in
# Finance is a finance campaign, not a music or podcast one).
_OUT_OF_LANE_CATEGORY = re.compile(
    r"(?<![a-z0-9])(?:finance|financial|fintech|trading|crypto|cryptocurrency|investing|investment|technology|tech|business)(?![a-z0-9])")
# Music lane needs a music or entertainment category, kind music, or a strong keyword. These alone are too weak
# ("artist", "tour", "festival", "band" show up in business and travel campaigns).
_WEAK_MUSIC = {"artist", "artists", "tour", "festival", "live set", "band"}
_STRONG_MUSIC = re.compile(r"(?<![a-z0-9])(?:%s)(?![a-z0-9])" % "|".join(
    re.escape(k) for k in _KEYWORDS["music"] if k not in _WEAK_MUSIC))
# The music signal a campaign needs in its title or brief when its category is not Music (an Entertainment listing
# alone is not one: it holds cooking shows, jet ski stunts and theme pages). The strong keywords above plus the plain
# words that name a music or podcast campaign. "single" counts only as a release ("new single"), and "episode" only
# next to a podcast word, since both are common English.
_MUSIC_SIGNAL = re.compile(
    r"(?<![a-z0-9])(?:music|songs?|albums?|artists?|rappers?|singers?|bands?|concerts?|live performances?|podcasts?|"
    r"(?:new|debut|latest|upcoming|first|next|official)\s+singles?|"
    r"(?:podcast|show|audio)\s+episodes?|episodes?\s+of\s+(?:the|our|his|her)\s+podcast)(?![a-z0-9])")


def has_music_signal(title: str, brief: str) -> bool:
    """True when the title or brief carries a music or podcast word (see _MUSIC_SIGNAL, _STRONG_MUSIC)."""
    text = f"{title or ''} {brief or ''}".lower()
    return bool(_STRONG_MUSIC.search(text) or _MUSIC_SIGNAL.search(text))

# Six default topical hashtags per niche, used when a clip brings fewer than three good ones. No filler words.
DEFAULT_TAGS: dict[str, list[str]] = {
    "gaming": ["#gaming", "#esports", "#gamer", "#gameplay", "#gamingclips", "#gamingcommunity"],
    "sports": ["#sports", "#sportshighlights", "#gameday", "#athletes", "#sportsclips", "#gamehighlights"],
    "music": ["#music", "#podcast", "#podcastclips", "#livemusic", "#newmusic", "#musicclips"],
    GENERAL: ["#clips", "#highlights", "#moments", "#bestmoments", "#mustwatch", "#shorts"],
}

SHOPPING_TAGS: list[str] = ["#liveshopping", "#shopping", "#haul", "#unboxing", "#deals", "#livecommerce"]

# Never on a warm-up, from any source: it is mostly people talking, and these say what the clip does not show.
WARMUP_NEVER_TAGS = ("#gameplay", "#esports")
_WARMUP_NEVER_RE = re.compile(rf"[ \t]*(?:{'|'.join(WARMUP_NEVER_TAGS)})(?!\w)", re.I)


def warmup_never(tag: Any) -> bool:
    return "#" + re.sub(r"[^0-9A-Za-z_]", "", str(tag or "")).lower() in WARMUP_NEVER_TAGS


def drop_warmup_never_tags(text: str) -> str:
    """`text` without the hashtags of WARMUP_NEVER_TAGS. Text that holds none comes back unchanged."""
    if not _WARMUP_NEVER_RE.search(text):
        return text
    return "\n".join(_WARMUP_NEVER_RE.sub("", line).strip() for line in text.split("\n"))

_SHOPPING_KEYWORDS: tuple[str, ...] = (
    "live shopping", "live commerce", "livestream shopping", "livestream commerce", "liveshopping", "livecommerce",
    "whatnot", "shopping", "commerce", "ecommerce", "e-commerce", "tiktok shop",
    "haul", "hauls", "unboxing", "unboxings", "sneaker", "sneakers", "trading cards", "card break", "card breaks",
)
_SPORTS_ONLY_KEYWORDS: tuple[str, ...] = (
    "sports", "sport", "nba", "nfl", "mlb", "nhl", "wnba", "soccer", "football", "basketball", "baseball",
    "hockey", "ufc", "mma", "boxing", "tennis", "golf", "f1", "formula 1", "athlete", "athletes",
    "gameday", "sportshighlights", "sportsclips", "gamehighlights",
)
_SHOPPING_RE = re.compile(
    r"(?<![a-z0-9])(?:%s|deals(?!\s+with\b))(?![a-z0-9])" % "|".join(re.escape(k) for k in _SHOPPING_KEYWORDS)
)
_SPORTS_ONLY_RE = re.compile(
    r"(?<![a-z0-9])(?:%s)(?![a-z0-9])" % "|".join(re.escape(k) for k in _SPORTS_ONLY_KEYWORDS)
)

_GOODS_WORDS_RE = re.compile(r"(?<![a-z0-9])(?:tech|technology|sales|trading)(?![a-z0-9])")  # said of goods as well as of talks

PODCAST_SPOKEN_TAGS: list[str] = ["#podcast", "#podcastclips", "#interview", "#founder", "#mindset", "#clips"]

_SPOKEN_CAMPAIGN_RE = re.compile(
    r"(?<![a-z0-9])(?:podcasts?|interviews?|founders?|startups?|entrepreneurs?|entrepreneurship|"
    r"tech|technology|ai|artificial intelligence|llm|llms|speakers?|keynotes?|quotes?|mindset|"
    r"ceo|saas|20vc|vc|venture capital|investors?|investing|business|finance|wealth|happiness|"
    r"wisdom|self[- ]?improvement|productivity|leadership|higgsfield|mo gawdat|marketing|sales|"
    r"b2b|coaching|talk show|fireside|conversations?|discussions?|debates?|insights?|crypto|trading)(?![a-z0-9])",
    re.I,
)

_EXPLICIT_MUSIC_TOPIC_RE = re.compile(
    r"(?<![a-z0-9])(?:music|livemusic|songs?|singers?|concerts?|albums?|rappers?|hip[- ]?hop|dj|remixe?s?|music video)(?![a-z0-9])",
    re.I,
)

_MUSIC_BOILERPLATE_RE = re.compile(
    r"\b(?:no|without|avoid|remove|non[- ]?copyright(?:ed)?|copyright(?:ed)?|royalty[- ]?free|background)\s+music\b",
    re.I,
)

_AI_TOPIC_RE = re.compile(
    r"(?<![a-z0-9])(?:ai|artificial intelligence|llm|llms|higgsfield|openai|automation|robotics|tech|technology|saas|software)(?![a-z0-9])",
    re.I,
)

_VC_STARTUP_TOPIC_RE = re.compile(
    r"(?<![a-z0-9])(?:20vc|vc|venture capital|investors?|investing|startups?|founders?|entrepreneurs?|entrepreneurship|ceo|business|finance|wealth|b2b)(?![a-z0-9])",
    re.I,
)

_MINDSET_TOPIC_RE = re.compile(
    r"(?<![a-z0-9])(?:mo gawdat|happiness|wisdom|mindset|self[- ]?improvement|productivity|leadership|philosophy|mental health)(?![a-z0-9])",
    re.I,
)


def is_spoken_campaign(campaign: Any) -> bool:
    """True when `campaign` is a non-music podcast / interview / founder / AI / VC / mindset / tech campaign."""
    if campaign is None:
        return False
    if str(getattr(campaign, "kind", "") or "").strip().lower() == "music":
        return False
    title = str(getattr(campaign, "title", "") or "")
    brief = _MUSIC_BOILERPLATE_RE.sub("", str(getattr(campaign, "brief_text", "") or ""))
    hay = f"{title} {brief}"
    if _EXPLICIT_MUSIC_TOPIC_RE.search(title) and not _SPOKEN_CAMPAIGN_RE.search(title):
        return False
    if _EXPLICIT_MUSIC_TOPIC_RE.search(hay) and not _SPOKEN_CAMPAIGN_RE.search(hay):
        return False
    if _EXPLICIT_MUSIC_TOPIC_RE.search(title) and _EXPLICIT_MUSIC_TOPIC_RE.search(brief):
        return False
    return bool(_SPOKEN_CAMPAIGN_RE.search(hay))


def spoken_tags_for(campaign: Any) -> list[str]:
    """Topic-accurate topical hashtags for spoken/AI/VC/mindset/podcast campaigns (never #music)."""
    if campaign is None:
        return list(PODCAST_SPOKEN_TAGS)
    text = f"{getattr(campaign, 'title', '') or ''} {getattr(campaign, 'brief_text', '') or ''}"
    has_ai = bool(_AI_TOPIC_RE.search(text))
    has_vc = bool(_VC_STARTUP_TOPIC_RE.search(text))
    has_mindset = bool(_MINDSET_TOPIC_RE.search(text))
    if has_ai and has_vc:
        return ["#ai", "#vc", "#startups", "#podcastclips", "#founders", "#tech"]
    if has_ai and has_mindset:
        return ["#ai", "#mindset", "#podcast", "#podcastclips", "#wisdom", "#interview"]
    if has_ai:
        return ["#ai", "#tech", "#podcastclips", "#artificialintelligence", "#innovation", "#future"]
    if has_vc:
        return ["#vc", "#startups", "#podcastclips", "#founders", "#business", "#entrepreneurship"]
    if has_mindset:
        return ["#mindset", "#happiness", "#wisdom", "#podcast", "#podcastclips", "#interview"]
    return list(PODCAST_SPOKEN_TAGS)


# Words that mark a hashtag as belonging to a lane (the keywords above, spaces removed, plus tag-only words).
_TAG_EXTRAS: dict[str, tuple[str, ...]] = {
    "gaming": ("gamer", "clutch", "fps", "gamingclips", "gamingcommunity", "streamer", "esport"),
    "sports": ("liveshopping", "livecommerce", "haul", "deals", "unboxing", "gameday", "sportshighlights", "athletes"),
    "music": ("livemusic", "newmusic", "musicclips", "hiphop", "songs", "concert", "podcastclips", "interview"),
}
_TAG_WORDS = {lane: {re.sub(r"[\s-]", "", k) for k in (*kws, *_TAG_EXTRAS[lane])} for lane, kws in _KEYWORDS.items()}


def tag_lane(tag: str) -> str:
    """The lane a hashtag is about, or `general` when it names none ("#startup"). Short words must match exactly,
    longer ones also inside a compound ("#gamingclips")."""
    w = re.sub(r"[^a-z0-9]", "", (tag or "").lower())
    if not w:
        return GENERAL
    for lane in ("gaming", "sports", "music"):
        for k in _TAG_WORDS[lane]:
            if w == k or (len(k) >= 6 and k in w):
                return lane
    return GENERAL


def fits_tag(lane: str, tag: str) -> bool:
    """False when `tag` is about another niche than `lane` (a general tag, or any tag for a general lane, is fine)."""
    t = tag_lane(tag)
    return lane == GENERAL or t in (GENERAL, lane)


def _lane_of_text(text: str, bonus: dict[str, int] | None = None) -> str:
    text = (text or "").lower()
    best, best_hits = GENERAL, 0
    for lane in ("gaming", "sports", "music"):  # ties go to the earlier lane
        hits = len(_PATTERNS[lane].findall(text)) + (bonus or {}).get(lane, 0)
        if hits > best_hits:
            best, best_hits = lane, hits
    return best


def account_lane(niche: str | None) -> str:
    """The lane of an account's free text niche ("gaming and esports", "music live and podcast", ...)."""
    return _lane_of_text(niche or "")


def campaign_lane(campaign: Any) -> str:
    """The niche label of a campaign, from its scout data: an explicit `niche` in score_factors wins, then the evidence
    is weighed: keywords in the title (counted double), the listing category (counted double, and a category that
    names a lane adds 3), the kind (`music` adds 3) and the brief."""
    factors = getattr(campaign, "score_factors", None) or {}
    explicit = str(factors.get("niche") or "").strip().lower()
    if explicit in LANES:
        return explicit
    kind = str(getattr(campaign, "kind", "") or "").lower()
    category = str((factors.get("inputs") or {}).get("category") or "").strip()
    title = getattr(campaign, "title", "") or ""
    brief = getattr(campaign, "brief_text", "") or ""
    bonus: dict[str, int] = {}
    if kind in _KIND_LANE:
        bonus[_KIND_LANE[kind]] = bonus.get(_KIND_LANE[kind], 0) + 3
    cat_l = category.lower()
    if _OUT_OF_LANE_CATEGORY.search(cat_l) and cat_l not in _CATEGORY_LANE:
        return GENERAL  # the listing category outranks keyword hits
    cat_lane = _CATEGORY_LANE.get(cat_l)
    if cat_lane:
        bonus[cat_lane] = bonus.get(cat_lane, 0) + 3
    # Music needs a signal of its own: the Music category, kind music, or a music or podcast word in the title or
    # brief. The Entertainment category only adds weight once such a signal exists; alone it assigns nothing.
    music_signal = cat_lane == "music" or kind in _KIND_LANE or has_music_signal(title, brief)
    weak = _WEAK_CATEGORY_LANE.get(cat_l)
    if weak and (weak != "music" or music_signal):
        bonus[weak] = bonus.get(weak, 0) + 2
    lane = _lane_of_text(f"{title} {title} {category} {category} {brief}", bonus)
    if lane == "music" and not music_signal:
        return GENERAL
    return lane


def default_tags(lane: str) -> list[str]:
    return list(DEFAULT_TAGS.get(lane, DEFAULT_TAGS[GENERAL]))


def _campaign_topic_text(campaign: Any) -> str:
    if campaign is None:
        return ""
    factors = getattr(campaign, "score_factors", None) or {}
    category = str((factors.get("inputs") or {}).get("category") or "")
    title = str(getattr(campaign, "title", "") or "")
    brief = str(getattr(campaign, "brief_text", "") or "")
    return f"{title} {title} {category} {brief}".lower()


def _shopping_or_sports(text: str) -> str | None:
    t = (text or "").lower()
    shop = len(_SHOPPING_RE.findall(t))
    sport = len(_SPORTS_ONLY_RE.findall(t))
    if shop > sport:
        return "shopping"
    return "sports" if sport else None  # a tie is sports: sneakers and deals come up in sports, a league rarely in a haul


def is_shopping_campaign(campaign: Any) -> bool:
    """True when `campaign` is about live shopping, hauls, unboxings or deals rather than sports or another niche."""
    if campaign is None or str(getattr(campaign, "kind", "") or "").strip().lower() == "music":
        return False
    # "tech" or "sales" alone does not make a haul a talk show; a podcast, an interview or a founder does
    if is_spoken_campaign(campaign) and _SPOKEN_CAMPAIGN_RE.search(_GOODS_WORDS_RE.sub("", _campaign_topic_text(campaign))):
        return False
    if campaign_lane(campaign) not in ("sports", GENERAL):
        return False
    return _shopping_or_sports(_campaign_topic_text(campaign)) == "shopping"


def tags_for(niche_text: str | None, campaign: Any = None, clip_text: str = "") -> list[str]:
    """The niche default tag list for a clip: podcast/interview/founder tags for spoken campaigns, else lane defaults."""
    if is_shopping_campaign(campaign):
        return list(SHOPPING_TAGS)
    if campaign is not None and is_spoken_campaign(campaign):
        return spoken_tags_for(campaign)
    lane = account_lane(niche_text)
    if lane == GENERAL and campaign is not None:
        is_music = str(getattr(campaign, "kind", "") or "").strip().lower() == "music"  # whatever its title mentions
        lane = "music" if is_music else campaign_lane(campaign)
    if lane == "sports":
        for text in (_campaign_topic_text(campaign), clip_text, niche_text or ""):
            kind = _shopping_or_sports(text)
            if kind == "shopping":
                return list(SHOPPING_TAGS)
            if kind == "sports":
                return default_tags("sports")
        return default_tags("sports")
    if lane == GENERAL:
        for text in (_campaign_topic_text(campaign), clip_text, niche_text or ""):
            kind = _shopping_or_sports(text)
            if kind == "shopping":
                return list(SHOPPING_TAGS)
            if kind == "sports":
                break
    if getattr(campaign, "source", "") == "warmup":  # mostly people talking: these say what the clip does not show
        return [t for t in default_tags(lane) if not warmup_never(t)]
    return default_tags(lane)


def fits(account_niche: str | None, campaign: Any) -> int:
    """2 when the campaign's lane is the account's lane, 1 when the campaign is `general` (or the account has no
    lane of its own, so any campaign will do), 0 when the campaign belongs to another lane."""
    a, c = account_lane(account_niche), campaign_lane(campaign)
    if a == GENERAL:
        return 1
    if c == a:
        return 2
    return 1 if c == GENERAL else 0


def in_lane(account_niche: str | None, campaign: Any) -> bool:
    """True when the campaign's lane is the account's own lane. An account with no lane of its own (no niche, or a
    niche that names none of the lanes) takes anything. `general` campaigns are out of lane for a laned account."""
    a = account_lane(account_niche)
    return a == GENERAL or campaign_lane(campaign) == a


def account_allows_campaign(acct: Any, campaign_id: str) -> bool:
    """True when `acct` may work on `campaign_id`. Accounts without `only_campaigns` allow every campaign;
    pinned accounts allow only campaigns whose ID equals or starts with a configured entry."""
    raw = getattr(acct, "only_campaigns", None)
    if not raw:
        return True
    prefixes = (raw,) if isinstance(raw, str) else raw
    allowed = [s for p in prefixes if p is not None and (s := str(p).strip())]
    if not allowed:
        return True
    cid = str(campaign_id or "").strip()
    if not cid:
        return False
    return any(cid == p or cid.startswith(p) for p in allowed)


def lane_accounts(accounts: Any, campaign: Any) -> list[Any]:
    """The accounts a campaign can feed: same lane, the campaign accepts the account's platform (a campaign that
    lists no platform accepts any), and the account allows the campaign (`only_campaigns`)."""
    plats = {str(p).lower() for p in (getattr(campaign, "platforms", None) or [])}
    cid = str(getattr(campaign, "id", "") or "")
    return [a for a in accounts
            if (not plats or str(a.platform).lower() in plats)
            and in_lane(getattr(a, "niche", ""), campaign)
            and account_allows_campaign(a, cid)]
