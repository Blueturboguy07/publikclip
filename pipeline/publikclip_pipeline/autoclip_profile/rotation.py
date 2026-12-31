"""Caption preset and card style rotation (SPEC 3c, research R3).

`k` is the running sequence number of a clip for the account (the job's
`rotation_offset` plus its position), so consecutive jobs continue the cycle.
Caption presets walk their pool one step at a time, so two posts in a row never
share a preset. Card styles advance one step per clip and one extra step each
time the preset pool wraps, so (preset, card) pairs do not repeat in lockstep.
With three or more styles the card style also never repeats back to back.
"""

from __future__ import annotations

from .options import (
    AutoclipOptions,
    DEFAULT_CAPTION_PRESETS,
    DEFAULT_CARD_STYLES,
    NICHE_CAPTION_PRESETS,
    NICHE_CARD_STYLES,
)

MIN_POOL = 3


def effective_caption_presets(opts: AutoclipOptions) -> list[str]:
    if opts.caption_presets == DEFAULT_CAPTION_PRESETS:
        resolved = opts.resolved_niche_style()
        if resolved in NICHE_CAPTION_PRESETS:
            return list(NICHE_CAPTION_PRESETS[resolved])
    return list(opts.caption_presets) if opts.caption_presets else ["viral_gold"]


def effective_card_styles(opts: AutoclipOptions) -> list[str]:
    if opts.card_styles == DEFAULT_CARD_STYLES:
        resolved = opts.resolved_niche_style()
        if resolved in NICHE_CARD_STYLES:
            return list(NICHE_CARD_STYLES[resolved])
    return list(opts.card_styles) if opts.card_styles else ["editorial_card"]


def caption_preset_for(k: int, opts: AutoclipOptions, pinned: str | None = None) -> str:
    if opts.caption_pinned and pinned:
        return pinned
    pool = effective_caption_presets(opts)
    return pool[k % len(pool)]


def card_style_for(k: int, opts: AutoclipOptions) -> str:
    styles = effective_card_styles(opts)
    presets = effective_caption_presets(opts)
    return styles[(k + k // len(presets)) % len(styles)]


def pools_ok(opts: AutoclipOptions) -> bool:
    """SPEC 3c: at least 3 caption presets and 3 card styles in rotation."""
    return len(set(effective_caption_presets(opts))) >= MIN_POOL and len(set(effective_card_styles(opts))) >= MIN_POOL
