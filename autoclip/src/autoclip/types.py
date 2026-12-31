"""Shared dataclasses (INTERFACES.md). Every type round-trips through plain dicts/JSON."""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field
from typing import Any


# Status vocabulary, one source of truth for scout, loop, clip, track and digest.
# campaigns.status: open (scouted, passes gates) | gated (fails a hard gate) | picked (chosen to work on, not yet
# joined) | joined (joined on the marketplace, or no join needed: clip and post for it) | done (ended, dropped
# after 3 rejections, or otherwise finished; never worked on again).
CAMPAIGN_STATUSES = ("open", "gated", "picked", "joined", "done")
LIVE_CAMPAIGN_STATUSES = ("open", "picked", "joined")

# Single canonical marketplace IDs and alias map (SITE-1).
CANONICAL_MARKETPLACES: tuple[str, ...] = (
    "clipster",
    "vyro",
    "clipping",
    "tryshoot",
    "promotefun",
    "contentrewards",
)

MARKETPLACE_ALIASES: dict[str, str] = {
    "clipster": "clipster",
    "vyro": "vyro",
    "clipping": "clipping",
    "clipping.net": "clipping",
    "clippingnet": "clipping",
    "clipping_net": "clipping",
    "clipping-net": "clipping",
    "tryshoot": "tryshoot",
    "tryshoot.com": "tryshoot",
    "shoot": "tryshoot",
    "try_shoot": "tryshoot",
    "try-shoot": "tryshoot",
    "promotefun": "promotefun",
    "promote": "promotefun",
    "promote_fun": "promotefun",
    "promote-fun": "promotefun",
    "promote.fun": "promotefun",
    "contentrewards": "contentrewards",
    "content_rewards": "contentrewards",
    "content-rewards": "contentrewards",
    "cr": "contentrewards",
}


def canonical_marketplace(name: str | None) -> str:
    """Map a marketplace name or alias to its canonical ID (SITE-1), or normalized input if unknown."""
    key = str(name or "").strip().lower()
    if key in MARKETPLACE_ALIASES:
        return MARKETPLACE_ALIASES[key]
    compact = "".join(ch for ch in key if ch.isalnum())
    return MARKETPLACE_ALIASES.get(compact, key)
# clips.status: ready (can be posted) | excluded (failed the originality or duplicate gate) | posting (a post is in
# flight or its outcome is unknown) | posted | failed (gave up after repeated failures).
CLIP_STATUSES = ("ready", "excluded", "posting", "posted", "failed")
# Engine error texts (lower case, matched as substrings of the lower-cased text) that are a verdict about the source
# footage, not a render fault. One list for clip.py (raises NoSpeech) and selfheal.py (is_verdict, release_verdict_mutes).
SOURCE_VERDICT_MARKERS = (
    "no speech was found",
    "no audio track",
    "no candidate produced a scoreable transcript",
    "no candidate moments found",
    "no dialogue for this campaign",
)


class _Base:
    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)  # type: ignore[call-overload]

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), default=str, sort_keys=True)

    @classmethod
    def from_dict(cls, d: dict[str, Any]):
        names = {f.name for f in dataclasses.fields(cls)}  # type: ignore[arg-type]
        return cls(**{k: v for k, v in d.items() if k in names})

    @classmethod
    def from_json(cls, s: str):
        return cls.from_dict(json.loads(s))


@dataclass
class Campaign(_Base):
    id: str
    source: str  # contentrewards | vyro | clipster | clipping | tryshoot | promotefun | ...
    url: str
    title: str = ""
    kind: str = "clipping"  # clipping | ugc | app_promo | music | logo
    platforms: list[str] = field(default_factory=list)  # lowercase: instagram, youtube, tiktok, x
    cpm_by_platform: dict[str, float] = field(default_factory=dict)
    min_views: int | None = 0
    max_payout_per_clip: float | None = None
    budget_total: float | None = None
    budget_spent: float | None = None
    ends_at: str | None = None  # ISO 8601
    requires_application: bool = False
    brief_text: str = ""
    source_footage_urls: list[str] = field(default_factory=list)
    required_tags: list[str] = field(default_factory=list)
    required_mentions: list[str] = field(default_factory=list)
    payout_delay_days: int | None = None
    fetched_at: str | None = None
    score: float = 0.0
    score_factors: dict[str, Any] = field(default_factory=dict)
    status: str = "open"  # CAMPAIGN_STATUSES; the campaigns.status column is authoritative, load_campaign syncs it
    min_length_s: float | None = None
    max_length_s: float | None = None
    min_followers: int = 0
    min_engagement_pct: float | None = None
    must_use_provided_sound: bool = False
    requires_pre_approval: bool = False
    requires_watermark: bool = False
    requires_manual_analytics_or_bio: bool = False
    platform_rates_usd: dict[str, float] = field(default_factory=dict)
    intake_open: bool | None = None
    creator_max_reached: bool = False
    cr_held: bool = False
    can_submit: bool | None = None
    only_new_uploads: bool = False
    budget_left_usd: float | None = None


@dataclass
class Source(_Base):
    campaign_id: str
    path: str
    sha256: str


@dataclass
class ClipRecord(_Base):
    id: str
    campaign_id: str
    source_sha256: str
    path: str
    duration_s: float = 0.0
    score: float = 0.0
    best_platform: str = ""
    originality: list[str] = field(default_factory=list)
    caption_preset: str = ""
    card_style: str = ""
    phash: str = ""
    caption_text: str = ""
    hashtags: list[str] = field(default_factory=list)
    title: str = ""
    hook_archetype: str = ""
    segments: list[dict[str, float]] = field(default_factory=list)
    job_id: str | None = None
    clip_index: int | None = None
    checked_title: str = ""  # title and caption line written from the finished cut (autoclip.captioncheck, CQ1)
    checked_line: str = ""
    layout: str = ""  # split_screen, blurred_background or full_frame, when the engine records it (PQ9)


@dataclass
class PostResult(_Base):
    status: str  # published | failed_safe | unknown
    post_url: str | None = None
    post_id: str | None = None
    verified_public: bool = False
    short_confirmed: bool = False
    evidence_dir: str | None = None
    error: str | None = None
    notes: list[str] = field(default_factory=list)  # uploader notes: cover result, processing state at publish


@dataclass
class Submission(_Base):
    id: str
    post_id: str
    campaign_id: str
    status: str = "submitted"  # submitted | approved | rejected | paid
    marketplace_ref: str | None = None
    rules_text: str = ""  # text of the Content Rewards "Before you submit" modal when one was shown, else ""
