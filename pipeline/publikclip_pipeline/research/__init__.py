"""Pre-clipping research pass backed by Publik API (POST /api/v1/research)."""

from .brief import (
    DEFAULT_MAX_MICROS,
    DEFAULT_PLATFORMS,
    RESEARCH_SCHEMA,
    brief_caption_preset,
    brief_hook_styles,
    brief_length_bounds,
    brief_preferred_archetype,
    brief_prompt_guidance,
    build_clip_research_basis,
    build_request_payload,
    collect_own_handles,
    sanitize_public_text,
    score_clip_against_brief,
    validate_brief,
)
from .stage import ResearchStage

__all__ = [
    "DEFAULT_MAX_MICROS",
    "DEFAULT_PLATFORMS",
    "RESEARCH_SCHEMA",
    "ResearchStage",
    "brief_caption_preset",
    "brief_hook_styles",
    "brief_length_bounds",
    "brief_preferred_archetype",
    "brief_prompt_guidance",
    "build_clip_research_basis",
    "build_request_payload",
    "collect_own_handles",
    "sanitize_public_text",
    "score_clip_against_brief",
    "validate_brief",
]
