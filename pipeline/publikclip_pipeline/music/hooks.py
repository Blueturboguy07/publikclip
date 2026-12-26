"""Hook lines for music clips (viral round 1, R5 and R6).

A music hook has to be specific: it names the song or the artist, or it points at
something measured in the clip. Template lines ("hits different", "wait for the
drop") are banned. Lines about a drop, a build or a climax are only allowed when
the clip really has a measured rise of at least STEP_MIN_DB dB inside 0.5 s.

Pure text, no model call. The same inputs always give the same lines.
"""

from __future__ import annotations

import re

STEP_MIN_DB = 4.0
MIN_WORDS, MAX_WORDS, MAX_CHARS = 3, 10, 64

# R5: lines that read as a template, matched case-insensitively anywhere in the hook.
BANNED_PHRASES = ("hits different", "wait for the drop", "your playlist needs", "this drop", "this one")
# R6: a hook that mentions any of these needs a measured rise.
# ("just dropped <Song>" means released, not a beat drop, so "dropped" is not in this list.)
_DROP_WORDS = re.compile(r"(?i)\b(?:drops?|build(?:s|-?ups?)?|beat\s*switch|climax)\b")

_SEP = " · "  # the track label separator (music/mode.py)


def is_banned(text: str) -> bool:
    low = (text or "").lower()
    return any(p in low for p in BANNED_PHRASES)


def mentions_drop(text: str) -> bool:
    return bool(_DROP_WORDS.search(text or ""))


def split_label(label: str) -> tuple[str, str]:
    """(artist, song) from a track label "<Artist> · <Song>"; either may be empty."""
    label = (label or "").strip()
    if not label:
        return "", ""
    if _SEP in label:
        artist, song = label.split(_SEP, 1)
        return artist.strip(), song.strip()
    return label, ""


def event_phrase(loud_step_db: float | None, low_step_db: float | None) -> str:
    """A time-free phrase for the measured rise: the bass when the low band carries it."""
    low = low_step_db or 0.0
    loud = loud_step_db or 0.0
    return "the bass hits" if low >= max(STEP_MIN_DB, loud - 1.0) else "the volume jumps"


# Fixed generic lines (artist and song unknown, or a name that cannot be used). None of them holds a
# banned phrase or a drop word. Four per archetype so a long job never runs out.
GENERIC: dict[str, list[str]] = {
    "relatable_pain": [
        "POV: the song starts and you stop scrolling", "POV: your first time hearing this song",
        "POV: you finally found your new favorite song", "POV: the chorus starts and you are gone",
    ],
    "bold_claim": [
        "Nobody warned you about the second half", "Some songs deserve the volume all the way up",
        "Nobody talks about how good this song is", "You will not skip the second half",
    ],
    "curiosity_gap": [
        "The part of the song everyone replays", "The part you will replay all week",
        "The part of the song nobody forgets", "The part everyone sends to a friend",
    ],
    "pattern_interrupt": [
        "They did not have to go this hard", "Somebody had to go this hard",
        "They really did not hold back here", "They did not have to do it like that",
    ],
    "visual_shock": [
        "Turn your volume all the way up", "Stay for the last few seconds",
        "Put your headphones on for this", "Do not scroll past the last few seconds",
    ],
}


def specific(artist: str, song: str, step_phrase: str | None) -> dict[str, str]:
    """The spec's archetype lines filled from the track label (R5), one per archetype. Lines that
    need a name that is missing are left out. `step_phrase` is set only when the clip has a
    measured rise (R6), which is the only time "Wait until ..." is offered."""
    out: dict[str, str] = {}
    if song:
        out["relatable_pain"] = f"POV: your first time hearing {song}"
        out["curiosity_gap"] = f"The part of {song} everyone replays"
    if artist and song:
        out["bold_claim"] = f"POV: {artist} just dropped {song}"
    if artist:
        out["pattern_interrupt"] = f"{artist} did not have to go this hard"
    if step_phrase:
        out["visual_shock"] = f"Wait until {step_phrase}"
    return out


def _clean(text: str) -> str:
    t = re.sub(r"[{}\\]", "", str(text or ""))
    t = re.sub(r"https?://\S+|#\w+|@\w+", "", t)
    return re.sub(r"\s+", " ", t).strip(" \"'")


def valid(text: str, step_db: float | None) -> bool:
    """Shape and rule check of one line: length, no template phrase, and a drop word only with a real rise."""
    t = _clean(text)
    if not (MIN_WORDS <= len(t.split()) <= MAX_WORDS) or len(t) > MAX_CHARS:
        return False
    if is_banned(t):
        return False
    if mentions_drop(t) and not (step_db is not None and step_db >= STEP_MIN_DB):
        return False
    return True


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (text or "").lower()).strip()


def pick(
    artist: str,
    song: str,
    step_db: float | None,
    loud_step_db: float | None,
    low_step_db: float | None,
    used: set[str],
    archetypes: list[str],
) -> dict[str, str]:
    """The lines one clip may use, per archetype. First the spec's specific lines that are valid
    (no banned phrase, no drop word without a real rise) and not yet used in the job. When none is
    left (names unknown, a name that holds a banned phrase, or every specific line already taken)
    the clip falls back to the fixed generic list, so every clip still gets a hook. The caller adds
    the chosen line's `norm` to `used` so no two clips of a job share a hook."""
    gate_ok = step_db is not None and step_db >= STEP_MIN_DB
    phrase = event_phrase(loud_step_db, low_step_db) if gate_ok else None
    chosen: dict[str, str] = {}
    for arche, line in specific(artist, song, phrase).items():
        t = _clean(line)
        if arche in archetypes and valid(t, step_db) and norm(t) not in used:
            chosen[arche] = t
    if chosen:
        return chosen
    for arche in archetypes:
        for line in GENERIC.get(arche, []):
            t = _clean(line)
            if valid(t, step_db) and norm(t) not in used:
                chosen[arche] = t
                break
    return chosen
