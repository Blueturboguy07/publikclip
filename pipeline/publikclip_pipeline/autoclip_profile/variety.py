"""Variety rotation (faceless.md R14, SPEC 3c).

Five dimensions per clip: caption preset, card style, hook archetype, VO on or
off, music bed. No two consecutive clips for one account may share more than
MAX_SHARED of them. Caption preset, card style and hook archetype each advance
every clip (so consecutive clips differ on all three); VO and music are the two
dimensions that may repeat, which keeps the total at 2 or fewer.
"""

from __future__ import annotations

from .options import AutoclipOptions
from . import rotation

MAX_SHARED = 2
DIMENSIONS = ("caption_preset", "card_style", "hook_archetype", "vo", "music_id")


def shared_dims(a: dict, b: dict) -> int:
    """How many of the five variety dimensions two clips have in common."""
    return sum(1 for d in DIMENSIONS if a.get(d) == b.get(d))


def pick_archetype(k: int, opts: AutoclipOptions, valid: list[str], previous: str | None) -> str | None:
    """The archetype for sequence number k: the rotation's choice when its text is valid,
    otherwise the next valid one; never the previous clip's when another is valid."""
    pool = opts.hook_archetypes or []
    if not pool or not valid:
        return None
    order = [pool[(k + n) % len(pool)] for n in range(len(pool))]
    cands = [a for a in order if a in valid]
    for a in cands:
        if a != previous:
            return a
    return cands[0] if cands else None


def assign(k: int, opts: AutoclipOptions, pinned_caption: str, valid_archetypes: list[str], previous: dict | None) -> dict:
    """Variety fields for the clip with running sequence number k."""
    return {
        "caption_preset": rotation.caption_preset_for(k, opts, pinned_caption),
        "card_style": rotation.card_style_for(k, opts),
        "hook_archetype": pick_archetype(k, opts, valid_archetypes, (previous or {}).get("hook_archetype")),
    }
