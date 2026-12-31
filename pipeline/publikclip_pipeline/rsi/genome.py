"""ClipRecipeGenome: bounded, deterministic clip-generation recipe with OpenEvolve EVOLVE-BLOCK."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
import hashlib
import json
import math
from typing import Any

VALID_CAPTION_PRESETS: tuple[str, ...] = (
    "viral_gold",
    "hormozi",
    "beast",
    "classic",
    "minimal",
    "karaoke-pop",
)
VALID_TITLE_STYLES: tuple[str, ...] = (
    "punchy_hook",
    "curiosity_gap",
    "bold_claim",
)
VALID_HOOK_ARCHETYPES: tuple[str, ...] = (
    "curiosity_gap",
    "bold_claim",
    "relatable_pain",
    "pattern_interrupt",
    "visual_shock",
)
VALID_LENGTH_BUCKETS: tuple[str, ...] = ("15-25", "25-45", "45-75")

FPS_MIN, FPS_MAX = 30.0, 60.0
CRF_MIN, CRF_MAX = 16, 20
STORY_GAP_MIN_S, STORY_GAP_MAX_S = 120.0, 450.0
MUSIC_DUCK_MIN_DB, MUSIC_DUCK_MAX_DB = -28.0, -8.0
WEIGHT_MIN, WEIGHT_MAX = 0.1, 10.0

# EVOLVE-BLOCK-START
DEFAULT_RECIPE_STRATEGY: dict[str, Any] = {
    "output_fps_cap": 60.0,
    "x264_crf": 18,
    "caption_preset": "viral_gold",
    "hook_archetype_weights": {
        "curiosity_gap": 3.0,
        "bold_claim": 2.5,
        "relatable_pain": 2.0,
        "pattern_interrupt": 1.5,
        "visual_shock": 1.0,
    },
    "length_bucket_weights": {
        "15-25": 3.0,
        "25-45": 2.0,
        "45-75": 1.0,
    },
    "story_max_gap_s": 300.0,
    "sfx_enabled": True,
    "music_duck_db": -18.0,
    "title_style": "punchy_hook",
}
# EVOLVE-BLOCK-END


def _clamp_float(value: Any, lo: float, hi: float, default: float) -> float:
    try:
        if isinstance(value, bool):
            raise TypeError("bool is not a float")
        val = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    return round(max(lo, min(hi, val)), 4)


def _clamp_int(value: Any, lo: int, hi: int, default: int) -> int:
    try:
        if isinstance(value, bool):
            raise TypeError("bool is not an int")
        val = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def _clamp_weights(
    raw: Any,
    allowed_keys: tuple[str, ...],
    defaults: Mapping[str, float],
) -> dict[str, float]:
    src = raw if isinstance(raw, Mapping) else {}
    out: dict[str, float] = {}
    for key in allowed_keys:
        out[key] = _clamp_float(src.get(key, defaults[key]), WEIGHT_MIN, WEIGHT_MAX, float(defaults[key]))
    return out


@dataclass
class ClipRecipeGenome:
    """Bounded evolvable recipe controlling clip quality, pacing, captions, and titles."""

    output_fps_cap: float = float(DEFAULT_RECIPE_STRATEGY["output_fps_cap"])
    x264_crf: int = int(DEFAULT_RECIPE_STRATEGY["x264_crf"])
    caption_preset: str = str(DEFAULT_RECIPE_STRATEGY["caption_preset"])
    hook_archetype_weights: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_RECIPE_STRATEGY["hook_archetype_weights"])
    )
    length_bucket_weights: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_RECIPE_STRATEGY["length_bucket_weights"])
    )
    story_max_gap_s: float = float(DEFAULT_RECIPE_STRATEGY["story_max_gap_s"])
    sfx_enabled: bool = bool(DEFAULT_RECIPE_STRATEGY["sfx_enabled"])
    music_duck_db: float = float(DEFAULT_RECIPE_STRATEGY["music_duck_db"])
    title_style: str = str(DEFAULT_RECIPE_STRATEGY["title_style"])

    def clamp(self) -> "ClipRecipeGenome":
        """Return a copy with every field strictly clamped to safe production bounds."""
        preset = str(self.caption_preset or "").strip().lower()
        if preset not in VALID_CAPTION_PRESETS:
            preset = str(DEFAULT_RECIPE_STRATEGY["caption_preset"])
        tstyle = str(self.title_style or "").strip().lower()
        if tstyle not in VALID_TITLE_STYLES:
            tstyle = str(DEFAULT_RECIPE_STRATEGY["title_style"])
        return ClipRecipeGenome(
            output_fps_cap=_clamp_float(
                self.output_fps_cap, FPS_MIN, FPS_MAX, float(DEFAULT_RECIPE_STRATEGY["output_fps_cap"])
            ),
            x264_crf=_clamp_int(
                self.x264_crf, CRF_MIN, CRF_MAX, int(DEFAULT_RECIPE_STRATEGY["x264_crf"])
            ),
            caption_preset=preset,
            hook_archetype_weights=_clamp_weights(
                self.hook_archetype_weights,
                VALID_HOOK_ARCHETYPES,
                DEFAULT_RECIPE_STRATEGY["hook_archetype_weights"],
            ),
            length_bucket_weights=_clamp_weights(
                self.length_bucket_weights,
                VALID_LENGTH_BUCKETS,
                DEFAULT_RECIPE_STRATEGY["length_bucket_weights"],
            ),
            story_max_gap_s=_clamp_float(
                self.story_max_gap_s,
                STORY_GAP_MIN_S,
                STORY_GAP_MAX_S,
                float(DEFAULT_RECIPE_STRATEGY["story_max_gap_s"]),
            ),
            sfx_enabled=bool(self.sfx_enabled),
            music_duck_db=_clamp_float(
                self.music_duck_db,
                MUSIC_DUCK_MIN_DB,
                MUSIC_DUCK_MAX_DB,
                float(DEFAULT_RECIPE_STRATEGY["music_duck_db"]),
            ),
            title_style=tstyle,
        )

    def to_dict(self) -> dict[str, Any]:
        clamped = self.clamp()
        return asdict(clamped)

    def to_json(self) -> str:
        """Deterministic canonical JSON serialization."""
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @property
    def genome_id(self) -> str:
        """Stable SHA-256 prefix uniquely identifying this clamped recipe."""
        return hashlib.sha256(self.to_json().encode("utf-8")).hexdigest()[:16]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "ClipRecipeGenome":
        if not isinstance(data, Mapping):
            return cls().clamp()
        return cls(
            output_fps_cap=data.get("output_fps_cap", DEFAULT_RECIPE_STRATEGY["output_fps_cap"]),
            x264_crf=data.get("x264_crf", DEFAULT_RECIPE_STRATEGY["x264_crf"]),
            caption_preset=data.get("caption_preset", DEFAULT_RECIPE_STRATEGY["caption_preset"]),
            hook_archetype_weights=data.get(
                "hook_archetype_weights", DEFAULT_RECIPE_STRATEGY["hook_archetype_weights"]
            ),
            length_bucket_weights=data.get(
                "length_bucket_weights", DEFAULT_RECIPE_STRATEGY["length_bucket_weights"]
            ),
            story_max_gap_s=data.get("story_max_gap_s", DEFAULT_RECIPE_STRATEGY["story_max_gap_s"]),
            sfx_enabled=data.get("sfx_enabled", DEFAULT_RECIPE_STRATEGY["sfx_enabled"]),
            music_duck_db=data.get("music_duck_db", DEFAULT_RECIPE_STRATEGY["music_duck_db"]),
            title_style=data.get("title_style", DEFAULT_RECIPE_STRATEGY["title_style"]),
        ).clamp()

    @classmethod
    def from_json(cls, raw: str) -> "ClipRecipeGenome":
        return cls.from_dict(json.loads(raw))

    def mutated(self, **overrides: Any) -> "ClipRecipeGenome":
        """Return a new clamped genome with selected fields updated."""
        data = self.to_dict()
        for key, val in overrides.items():
            if key in ("hook_archetype_weights", "length_bucket_weights") and isinstance(val, Mapping):
                merged = dict(data[key])
                merged.update(val)
                data[key] = merged
            elif key in data:
                data[key] = val
        return ClipRecipeGenome.from_dict(data)

    def to_pipeline_options(self) -> dict[str, Any]:
        """Translate this recipe into `AutoclipOptions`-compatible pipeline settings."""
        g = self.clamp()
        ordered_presets = [g.caption_preset] + [
            p for p in ("viral_gold", "hormozi", "beast", "karaoke-pop") if p != g.caption_preset
        ]
        ranked_hooks = sorted(
            VALID_HOOK_ARCHETYPES,
            key=lambda h: (-g.hook_archetype_weights[h], VALID_HOOK_ARCHETYPES.index(h)),
        )
        return {
            "output_fps_cap": g.output_fps_cap,
            "x264_crf": g.x264_crf,
            "caption_presets": ordered_presets,
            "caption_preset": g.caption_preset,
            "hook_archetypes": ranked_hooks,
            "bucket_weights": dict(g.length_bucket_weights),
            "story_max_gap_s": g.story_max_gap_s,
            "sfx": g.sfx_enabled,
            "music_duck_db": g.music_duck_db,
            "title_style": g.title_style,
            "rsi_genome_id": g.genome_id,
        }


def default_genome() -> ClipRecipeGenome:
    """Return the default baseline ClipRecipeGenome."""
    return ClipRecipeGenome.from_dict(DEFAULT_RECIPE_STRATEGY)
