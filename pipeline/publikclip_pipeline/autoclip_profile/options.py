"""AutoclipOptions: the knobs of the autoclip profile.

They travel as a plain dict inside the job's Settings (`Settings.autoclip`),
so a resumed job never picks up changed values. The CLI fills them from
`--autoclip-config <json file>` plus a few explicit flags.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
import re
from typing import Any

from ..music.mode import _strip_target_context

# SPEC 3b: experiment buckets, seconds.
DEFAULT_BUCKETS: dict[str, tuple[float, float]] = {
    "15-25": (15.0, 25.0),
    "25-45": (25.0, 45.0),
    "45-75": (45.0, 75.0),
}
DEFAULT_BUCKET_WEIGHTS: dict[str, float] = {"15-25": 3.0, "25-45": 2.0, "45-75": 1.0}

# High-contrast animated viral caption defaults (every preset carries active-word highlight + crisp outline).
DEFAULT_CAPTION_PRESETS = ["viral_gold", "hormozi", "beast", "karaoke-pop"]
DEFAULT_CARD_STYLES = ["editorial_card", "banner", "chip", "headline"]

NICHE_STYLES = ("auto", "podcast", "gaming", "music")

NICHE_CAPTION_PRESETS: dict[str, list[str]] = {
    "podcast": ["viral_gold", "classic", "karaoke-pop"],
    "gaming": ["gaming_punch", "beast", "hormozi"],
    "music": ["viral_gold", "hormozi", "karaoke-pop"],
}

NICHE_CARD_STYLES: dict[str, list[str]] = {
    "podcast": ["editorial_card", "chip", "banner"],
    "gaming": ["headline", "banner", "editorial_card"],
    "music": ["editorial_card", "banner", "chip"],
}

_GAMING_RE = re.compile(
    r"\b(?:gaming|esports|valorant|tarkov|fortnite|warzone|cs2|csgo|counter-strike|apex|"
    r"minecraft|league\s+of\s+legends|dota|overwatch|rainbow\s+six|siege|gameplay|fps)\b",
    re.IGNORECASE,
)
_PODCAST_RE = re.compile(
    r"\b(?:podcast|podcasts|founder|founders|ceo|interview|conversations?|20vc|wisdom|startup|vc)\b",
    re.IGNORECASE,
)

# Hook archetypes (research/faceless.md R1), rotated per account.
HOOK_ARCHETYPES = ["curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock"]

# SPEC 3e priors (sum to 100).
DEFAULT_PREPUBLISH_WEIGHTS: dict[str, float] = {
    "hook": 30.0,
    "payoff": 20.0,
    "sendability": 20.0,
    "loop": 10.0,
    "pacing": 10.0,
    "niche_fit": 10.0,
}


@dataclass
class AutoclipOptions:
    # Campaign context handed to the LLM calls (card writing, brief violations).
    title: str = ""
    brief_text: str = ""
    niche: str = ""
    # Niche visual styling selector: "auto" | "podcast" | "gaming" | "music".
    niche_style: str = "auto"
    # Campaign says the clip may be a sponsor read (then the sponsor-read rejection is off).
    allow_sponsor_read: bool = False
    # Required on-screen credit, e.g. "Clip from @name". Empty means none.
    credit_text: str = ""

    # SPEC 3b. Hard cap 90 s unless the brief says otherwise (clip.py parses the brief).
    min_length_s: float = 12.0
    max_length_s: float = 90.0
    # One of the bucket names, or "auto" for the weighted rotation.
    length_bucket: str = "auto"
    bucket_weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_BUCKET_WEIGHTS))

    # SPEC 3c rotation: the number of clips already made for the account/campaign,
    # so consecutive jobs continue the cycle instead of restarting it.
    rotation_offset: int = 0
    caption_presets: list[str] = field(default_factory=lambda: list(DEFAULT_CAPTION_PRESETS))
    # True when the caller pinned a preset with --captions (rotation off).
    caption_pinned: bool = False
    card_styles: list[str] = field(default_factory=lambda: list(DEFAULT_CARD_STYLES))
    # Gate non-speech [laughs]/[applause] Stage-4 Tag overlays (OFF by default per VYRA 0/8 refs).
    burn_event_tags: bool = False

    # Originality gate (faceless.md R8): every clip carries at least one layer that
    # adds information not in the audio; at least this share carries two different layers.
    two_layer_share: float = 0.7
    two_layer_floor_keep: int = 3
    max_storylines: int = 3
    # Hook text overlay on frame 0 (faceless.md R1), 3 to 8 words, archetype rotated.
    hook_overlay: bool = True
    hook_archetypes: list[str] = field(default_factory=lambda: list(HOOK_ARCHETYPES))
    # Commentary voiceover (faceless.md R10): OFF by default.
    vo: bool = False
    vo_engine: str = "kokoro"
    vo_voice: str = "af_heart"

    # SPEC 3e
    prepublish_weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_PREPUBLISH_WEIGHTS))
    known_phashes: list[str] = field(default_factory=list)
    phash_max_distance: int = 10

    # What to do when the footage has no dialogue:
    # "music": build clips from song intensity moments with music headline/track card.
    # "action": build clips from audio/energy peaks for gameplay/action with ZERO fake music overlays.
    # "" or None: stop with the no-speech error.
    no_speech_fallback: str | None = "music"

    # Never render more than this many clips per job.
    max_clips: int = 12

    moment_hints: list[dict] = field(default_factory=list)
    reference_hooks: list[str] = field(default_factory=list)

    # The source is a ready-made vertical edit (campaign footage folder): use it whole, add only our
    # hook text and one card. Only applies to 9:16 files that fit max_length_s (see finished.py).
    finished_edit: bool = False

    # Wordless action clips: write the hook and a card from the frames of each clip instead of using the
    # ready-made gaming lines. A clip whose frames give no usable text is refused.
    action_text_from_frames: bool = False

    # Gap tightening: remove dead-air pauses on single units while keeping intentional beats.
    tighten: bool = True

    # Caption suppression & headless visual/audio retention layers.
    suppress_on_burned_source: bool = False
    visual_overlays: bool = True
    max_visual_overlays: int = 2
    keyword_callouts: bool = True
    progress_bar: bool = True
    sfx: bool = True

    # Render quality & storyline coherence tunables (also driven by RSI recipes).
    output_fps_cap: float = 60.0
    x264_crf: int | None = None
    story_max_gap_s: float | None = None

    def __post_init__(self) -> None:
        self.two_layer_floor_keep = 3 if self.two_layer_floor_keep is None else max(0, int(self.two_layer_floor_keep))
        self.tighten = True if self.tighten is None else bool(self.tighten)
        ns = str(self.niche_style or "auto").strip().lower()
        self.niche_style = ns if ns in NICHE_STYLES else "auto"
        self.burn_event_tags = bool(self.burn_event_tags)
        self.finished_edit = bool(self.finished_edit)
        self.action_text_from_frames = bool(self.action_text_from_frames)
        self.suppress_on_burned_source = bool(self.suppress_on_burned_source)
        self.visual_overlays = True if self.visual_overlays is None else bool(self.visual_overlays)
        self.max_visual_overlays = 2 if self.max_visual_overlays is None else max(0, int(self.max_visual_overlays))
        self.keyword_callouts = True if self.keyword_callouts is None else bool(self.keyword_callouts)
        self.progress_bar = True if self.progress_bar is None else bool(self.progress_bar)
        self.sfx = True if self.sfx is None else bool(self.sfx)
        self.output_fps_cap = 60.0 if self.output_fps_cap is None else max(30.0, min(60.0, float(self.output_fps_cap)))
        if self.x264_crf is not None:
            self.x264_crf = max(16, min(20, int(self.x264_crf)))
        if self.story_max_gap_s is not None:
            self.story_max_gap_s = max(60.0, min(600.0, float(self.story_max_gap_s)))

    def resolved_niche_style(self) -> str:
        if self.niche_style in ("podcast", "gaming", "music"):
            return self.niche_style
        blob = f"{self.niche} {self.title} {_strip_target_context(self.brief_text)}"
        if _GAMING_RE.search(blob):
            return "gaming"
        if _PODCAST_RE.search(blob):
            return "podcast"
        return "auto"

    def to_json(self) -> dict[str, Any]:
        out = asdict(self)
        out["two_layer_floor_keep"] = 3 if out["two_layer_floor_keep"] is None else max(0, int(out["two_layer_floor_keep"]))
        out["tighten"] = True if out["tighten"] is None else bool(out["tighten"])
        if out.get("output_fps_cap") == 60.0:
            out.pop("output_fps_cap", None)
        if out.get("x264_crf") is None:
            out.pop("x264_crf", None)
        if out.get("story_max_gap_s") is None:
            out.pop("story_max_gap_s", None)
        if not out.get("finished_edit"):
            out.pop("finished_edit", None)
        if not out.get("action_text_from_frames"):
            out.pop("action_text_from_frames", None)
        return out

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> "AutoclipOptions":
        known = {f.name for f in fields(cls)}
        clean = {k: v for k, v in (data or {}).items() if k in known}
        return cls(**clean)

    def buckets(self) -> dict[str, tuple[float, float]]:
        return dict(DEFAULT_BUCKETS)
