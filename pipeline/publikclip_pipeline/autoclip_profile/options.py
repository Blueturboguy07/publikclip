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
    source_channel: str = ""     # the name of the channel the source is from; empty: what the site says of a downloaded source (HS2)
    niche: str = ""
    # Niche visual styling selector: "auto" | "podcast" | "gaming" | "music".
    niche_style: str = "auto"
    # Campaign says the clip may be a sponsor read (then the sponsor-read rejection is off).
    allow_sponsor_read: bool = False
    # Required on-screen credit, e.g. "Clip from @name". Empty means none.
    credit_text: str = ""
    picture_layout: str = "auto"  # "full" requires real picture to cover the entire canvas (FF1).
    layout_wish: str = ""        # "blurred_background": the whole width of a wide source over its blurred copy (HS9). Anything else: no wish.
    hook_first: bool = False      # The selected spoken hook must begin within two seconds (FF4).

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
    # The headline of the clip (docs/INVARIANTS.md, HS2), on screen from the first to the last frame.
    hook_overlay: bool = True
    hook_archetypes: list[str] = field(default_factory=lambda: list(HOOK_ARCHETYPES))
    # Closed list of allowed verbatim on-screen hook lines demanded by the campaign (HS24).
    required_hooks: list[str] = field(default_factory=list)
    # Phrase that the on-screen headline must contain verbatim (HS24).
    hook_must_contain: str = ""
    # When true (app runs) and no clip passed the profile rules at the end, clips refused ONLY
    # for headline_none (never headline_campaign_rules or any other reason) may still be made
    # without a headline (docs/INVARIANTS.md, HS2). Default false so the bot stays strict.
    headline_optional: bool = False
    # The boxed line of context. Off (docs/INVARIANTS.md, HS1): the headline explains the clip alone. True brings the old
    # card back, together with the short opening hook it follows, and nothing else: the way back to the old look is the engine
    # version 54f43bc.
    info_card: bool = False
    # Paid campaigns (HS2). The caller fills these; a paid clip with one of them left out gets a plain sentence of its own
    # as headline and the record says campaign_check = not_filled.
    paid_campaign: bool | None = None         # None: true when brief_text is not empty
    product_names: list[str] | None = None    # every name of the product, brand, artist or song; at least one
    wording_must: list[str] | None = None     # phrases the headline must hold; [] says there are none
    wording_never: list[str] | None = None    # phrases it must not hold; [] says there are none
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

    # Wordless action clips: the hook says what happens in the clip, written from its own frames (HS2).
    #   None  : one model call per clip; without a usable answer the ready-made gaming line stays, and the record says so
    #   True  : a clip whose frames give no usable text is refused
    #   False : always the ready-made lines, no model call
    action_text_from_frames: bool | None = None

    # Gap tightening: remove dead-air pauses on single units while keeping intentional beats.
    tighten: bool = True

    # Caption suppression & headless visual/audio retention layers.
    suppress_on_burned_source: bool = False
    visual_overlays: bool = True
    max_visual_overlays: int = 2
    keyword_callouts: bool = False   # a word in a drawn box: off (docs/INVARIANTS.md, HS1)
    progress_bar: bool = False       # a line that grows along the lower edge: off (HS13)
    sfx: bool = True
    graphics: bool = True            # large pictures of what the clip is about: flags and photographs (HS7)
    cutouts: bool = False            # the small cut-out pictures of the first house style; off

    # Render quality & storyline coherence tunables (also driven by RSI recipes).
    output_fps_cap: float = 60.0
    x264_crf: int | None = None
    story_max_gap_s: float | None = None
    mask_swears: bool = True  # Mask strong swear words in generated text (slurs are always masked).

    # Music-video & campaign rule knobs (TS1-TS6).
    music_video: bool = False          # Force music-video pipeline even when vocals/rap lyrics are present.
    track_artist: str = ""             # Explicit artist name from campaign brief/title.
    track_song: str = ""               # Explicit exact song title from campaign brief/title.
    focus_start_s: float | None = None # Optional focus segment start (e.g. 173.0 for "from 2:53 onwards").
    focus_end_s: float | None = None   # Optional focus segment end in source seconds.
    positive_only: bool = False        # Ban negative phrasing in generated on-screen hooks.
    no_foreign_footage: bool = False   # Strictly forbid stock, B-roll, cutouts, and visual overlays.
    beat_cut: bool = False             # Align music-video window boundaries and visual cuts to musical beats.
    preserve_source_fps: bool = False  # Keep native source rate (e.g. 24 fps) instead of forcing 30 fps pulldown.
    keep_exact: list[str] = field(default_factory=list)  # exact required titles/phrases never swear-masked
    lyrics_captions: bool = False      # Only burn lyrics/speech captions in music_video mode when explicitly asked.
    watermark_allowed: bool = False    # Keep unrequested watermarks/credits/progress bars off music videos.

    def __post_init__(self) -> None:
        self.two_layer_floor_keep = 3 if self.two_layer_floor_keep is None else max(0, int(self.two_layer_floor_keep))
        self.tighten = True if self.tighten is None else bool(self.tighten)
        ns = str(self.niche_style or "auto").strip().lower()
        self.niche_style = ns if ns in NICHE_STYLES else "auto"
        self.burn_event_tags = bool(self.burn_event_tags)
        self.layout_wish = "blurred_background" if self.layout_wish == "blurred_background" else ""
        self.finished_edit = bool(self.finished_edit)
        if self.action_text_from_frames is not None:
            self.action_text_from_frames = bool(self.action_text_from_frames)
        self.suppress_on_burned_source = bool(self.suppress_on_burned_source)
        self.visual_overlays = True if self.visual_overlays is None else bool(self.visual_overlays)
        self.max_visual_overlays = 2 if self.max_visual_overlays is None else max(0, int(self.max_visual_overlays))
        self.keyword_callouts = bool(self.keyword_callouts)
        self.progress_bar = bool(self.progress_bar)
        self.info_card = bool(self.info_card)
        raw_req = self.required_hooks if isinstance(self.required_hooks, (list, tuple)) else []
        cleaned_req: list[str] = []
        seen_req: set[str] = set()
        for item in raw_req:
            line = " ".join(str(item or "").split()).strip()
            if line and line not in seen_req:
                seen_req.add(line)
                cleaned_req.append(line)
        self.required_hooks = cleaned_req
        self.hook_must_contain = " ".join(str(self.hook_must_contain or "").split()).strip()
        self.sfx = True if self.sfx is None else bool(self.sfx)
        self.graphics = True if self.graphics is None else bool(self.graphics)
        self.cutouts = bool(self.cutouts)
        self.mask_swears = True if self.mask_swears is None else bool(self.mask_swears)
        self.music_video = bool(self.music_video)
        self.track_artist = " ".join(str(self.track_artist or "").split()).strip()
        self.track_song = " ".join(str(self.track_song or "").split()).strip()
        self.focus_start_s = None if self.focus_start_s is None else max(0.0, float(self.focus_start_s))
        self.focus_end_s = None if self.focus_end_s is None else max(0.0, float(self.focus_end_s))
        self.positive_only = bool(self.positive_only)
        self.no_foreign_footage = bool(self.no_foreign_footage)
        self.beat_cut = bool(self.beat_cut)
        self.preserve_source_fps = bool(self.preserve_source_fps)
        self.lyrics_captions = bool(self.lyrics_captions)
        self.watermark_allowed = bool(self.watermark_allowed)
        if self.no_foreign_footage:
            self.visual_overlays = False
            self.graphics = False
            self.cutouts = False
        if self.music_video:
            self.no_speech_fallback = "music"
            self.sfx = False
            self.visual_overlays = False
            self.graphics = False
            self.cutouts = False
            if not self.watermark_allowed:
                self.progress_bar = False
                self.credit_text = ""
        self.paid_campaign = None if self.paid_campaign is None else bool(self.paid_campaign)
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
        if not out.get("info_card"):
            out.pop("info_card", None)
        if out.get("graphics"):
            out.pop("graphics", None)
        if not out.get("cutouts"):
            out.pop("cutouts", None)
        for key in ("paid_campaign", "product_names", "wording_must", "wording_never"):
            if out.get(key) is None:
                out.pop(key, None)
        if out.get("picture_layout") == "auto":
            out.pop("picture_layout", None)
        if not out.get("layout_wish"):   # no wish: the same plan and fingerprint as before
            out.pop("layout_wish", None)
        if not out.get("hook_first"):
            out.pop("hook_first", None)
        for key in (
            "music_video", "positive_only", "no_foreign_footage", "beat_cut",
            "preserve_source_fps", "lyrics_captions", "watermark_allowed",
        ):
            if not out.get(key):
                out.pop(key, None)
        for key in ("track_artist", "track_song"):
            if not out.get(key):
                out.pop(key, None)
        for key in ("focus_start_s", "focus_end_s"):
            if out.get(key) is None:
                out.pop(key, None)
        if not out.get("finished_edit"):
            out.pop("finished_edit", None)
        if out.get("action_text_from_frames") is None:
            out.pop("action_text_from_frames", None)
        if not out.get("required_hooks"):
            out.pop("required_hooks", None)
        if not out.get("hook_must_contain"):
            out.pop("hook_must_contain", None)
        if out.get("mask_swears", True):
            out.pop("mask_swears", None)
        if not out.get("keep_exact"):
            out.pop("keep_exact", None)
        return out

    def exact_texts(self) -> tuple[str, ...]:
        """Campaign texts that are drawn word for word: never masked (MW6, HS24, TS5)."""
        extras = [
            *(self.wording_must or ()),
            *self.required_hooks,
            self.hook_must_contain,
            *(self.keep_exact or ()),
            self.track_song,
            f"{self.track_song} - {self.track_artist}" if self.track_song and self.track_artist else "",
            f"{self.track_artist} - {self.track_song}" if self.track_song and self.track_artist else "",
        ]
        seen: list[str] = []
        for t in extras:
            val = str(t or "").strip()
            if val and val.lower() not in {x.lower() for x in seen}:
                seen.append(val)
        return tuple(seen)

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> "AutoclipOptions":
        known = {f.name for f in fields(cls)}
        clean = {k: v for k, v in (data or {}).items() if k in known}
        return cls(**clean)

    def buckets(self) -> dict[str, tuple[float, float]]:
        return dict(DEFAULT_BUCKETS)
