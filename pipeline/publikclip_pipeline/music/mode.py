"""Music mode: the no-dialogue fallback shared by the pipeline stages.

The ASR stage decides (no speech found and the job asks for the "music"
fallback). Every later stage only asks `is_music(prior)` and takes its
shortcut, so a default job never touches any of this.
"""

from __future__ import annotations

import math
import re

MODE = "music"
ACTION_MODE = "action"
FALLBACK_MODES = (MODE, ACTION_MODE)
# Fewer words than this on a music track are noise or a hallucinated line, not dialogue.
MIN_SPEECH_WORDS = 10
# Footage that has a few voice lines but fewer words per minute than this (gameplay with
# in-game callouts) has no transcript worth scoring: it takes the no-dialogue path too.
SPARSE_WORDS_PER_MINUTE = 20.0


def speech_rate(word_count: int, duration_seconds: float) -> float:
    """Words per minute; 0.0 when there are no words or the duration is not a positive number."""
    if word_count <= 0 or not math.isfinite(duration_seconds) or duration_seconds <= 0:
        return 0.0
    return word_count * 60.0 / duration_seconds


def no_dialogue_reason(word_count: int, duration_seconds: float) -> str | None:
    """Why this transcript is not dialogue: "no_speech" (too few words), "sparse_speech"
    (enough words, but spread too thin over a known duration), or None for real dialogue.
    A zero, negative or non-finite duration only ever gets the word-count rule."""
    if word_count < MIN_SPEECH_WORDS:
        return "no_speech"
    if (
        math.isfinite(duration_seconds)
        and duration_seconds > 0
        and speech_rate(word_count, duration_seconds) < SPARSE_WORDS_PER_MINUTE
    ):
        return "sparse_speech"
    return None


def is_forced_music(settings) -> bool:
    """True when the job explicitly requests music-video editing regardless of sung/rapped lyrics."""
    opts = getattr(settings, "autoclip", None) or {}
    return bool(opts.get("music_video"))


def fallback_for(settings) -> str | None:
    """The job's `no_speech_fallback` ("music", "action", or None). Autoclip defaults to "music"."""
    opts = getattr(settings, "autoclip", None) or {}
    if "no_speech_fallback" in opts:
        value = opts.get("no_speech_fallback")
        if not value:
            return None
        sval = str(value).strip().lower()
        return sval if sval in FALLBACK_MODES else str(value)
    if getattr(settings, "profile", "default") == "autoclip":
        niche_hint = f"{opts.get('niche_style', '')} {opts.get('niche', '')}".strip().lower()
        if "gaming" in niche_hint or "esports" in niche_hint:
            return ACTION_MODE
        return MODE
    return None


def mode_of(prior: dict | None) -> str | None:
    asr = (prior or {}).get("asr") or {}
    m = asr.get("mode")
    return m if m in FALLBACK_MODES else None


def is_music(prior: dict | None) -> bool:
    asr = (prior or {}).get("asr") or {}
    return asr.get("mode") == MODE


def is_action(prior: dict | None) -> bool:
    asr = (prior or {}).get("asr") or {}
    return asr.get("mode") == ACTION_MODE


def is_no_dialogue_mode(prior: dict | None) -> bool:
    asr = (prior or {}).get("asr") or {}
    return asr.get("mode") in FALLBACK_MODES


_NOISE = re.compile(
    r"\b(final|v\d+|mix|master(?:ed)?|official|video|clip|footage|audio|mp4|mov|wav|copy|export|draft|edit|take)\b",
    re.I,
)


def song_name(title: str | None) -> str:
    """A speakable song name from a file name, or "" when it does not look like one."""
    if not title:
        return ""
    t = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", str(title))
    t = re.sub(r"[_\-.]+", " ", t)
    t = _NOISE.sub(" ", t)
    t = re.sub(r"\s+", " ", t).strip()
    words = t.split()
    if not (1 <= len(words) <= 4) or any(w.isdigit() or len(w) > 18 for w in words):
        return ""
    return " ".join(w if w.isupper() else w.capitalize() for w in words)


def hook_texts(title: str | None) -> dict[str, str]:
    """One generic overlay line per hook archetype (3 to 10 words each), for callers that know
    neither artist nor song. No template line ("hits different", "wait for the drop") and no
    drop claim: the per-clip specific lines come from music/hooks.py."""
    from . import hooks

    return {arche: lines[0] for arche, lines in hooks.GENERIC.items()}


# ---------------------------------------------------------------------------
# Track label: "<Artist> · <Song>" read from the campaign title and brief.
# Pure text parsing, never guesses: anything unsure gives "" (no label).

LABEL_MAX = 48
_SEP = " \u00b7 "

_CAP = r"[A-Z0-9](?:[\w&\-]|['\u2019](?=\w\w))*(?:\.(?=\w)(?:[\w&\-]|['\u2019](?=\w\w))*)*"
_CAP_RUN = rf"{_CAP}(?:\s+{_CAP}){{0,3}}"
_KIND = r"(?i:(?:official\s+)?(?:music\s+video|lyric\s+video|video|song|single|track))"
_QUOTED = r"""(?:"[^"\n]{1,60}"|\u201c[^\u201d\n]{1,60}\u201d|(?<![\w])'[^'\n]{2,60}'(?!\w)|\u2018[^\u2019\n]{1,60}\u2019)"""
_POSS = re.compile(rf"({_CAP_RUN})['\u2019]s\s+(?P<song>[^.!?\n|]{{1,60}}?)\s+\(?{_KIND}\)?\b")
_POSS_QUOTED = re.compile(rf"({_CAP_RUN})['\u2019]s\s+(?P<song>{_QUOTED})")
_CONNECT = r"(?:of|the|a|an|in|on|to|and|me|my|you|it|for|no|up|is|be|at)"
_BY = re.compile(
    rf"(?P<song>{_QUOTED}|{_CAP}(?:\s+(?:{_CAP}|{_CONNECT})){{0,6}})\s+by\s+(?P<artist>{_CAP_RUN})"
)
_ANY_QUOTED = re.compile(_QUOTED)

_LEAD_VERBS = {
    "make", "clip", "clips", "create", "cut", "edit", "post", "use", "take", "get", "share",
    "upload", "submit", "produce", "remix", "find", "turn", "record", "film", "show", "promote",
}
_GENERIC = {
    "free", "new", "paid", "open", "join", "earn", "latest", "newest", "upcoming", "official", "full",
    "entire", "whole", "brand", "first", "music", "song", "songs", "video", "videos", "clip", "clips",
    "track", "tracks", "single", "content", "edits", "edit", "cpm", "per", "views", "payout", "campaign",
    "clipping", "clippers", "creators", "creator", "rewards", "reward", "release", "series", "challenge",
    "ugc", "their", "his", "her", "own", "our", "this", "that", "these", "these", "the", "a", "an",
}
_STOP = {
    "to", "for", "and", "of", "in", "on", "your", "you", "with", "from", "at", "by", "is", "are", "be", "or",
    "get", "make", "post", "use", "do", "we", "it", "my", "all", "any", "best", "top", "big", "old", "next",
    "other", "same", "original", "recent", "favorite", "favourite", "hit", "hot", "great", "good",
}
_TITLE_CUT = re.compile(
    r"(?i:\s*(?:\|| [-\u2013\u2014] |:|\u2022|\u00b7)\s*|\s*\bMusic\s+(?:Clipping|Clips?|Video|Campaign)\b"
    r"|\s*\b(?:Clipping|Clips?|Campaign|Clippers?|UGC|Rewards?)\b|\s*\$|\s*\b\d+(?:\.\d+)?\s*(?:CPM|per)\b)"
)
_PAYOUT = re.compile(r"(?i)\$\s*\d[\d.,]*\s*(?:cpm|per\s*(?:1k|1000|k)(?:\s*views)?)?|\bcpm\b|\bper\s*(?:1k|1000)\b")
_CLEAN_EDGE = " \t\r\n\"'\u201c\u201d\u2018\u2019.,;:!?-\u2013\u2014|"


def _strip_lead_verbs(text: str) -> str:
    words = text.split()
    while words and words[0].lower() in _LEAD_VERBS:
        words.pop(0)
    return " ".join(words)


def _clean_name(text: str, *, quoted: bool = False) -> str:
    t = _PAYOUT.sub(" ", text or "")
    t = re.sub(r"\s+", " ", t).strip(_CLEAN_EDGE).strip()
    # Brackets are stripped from the edges only when unbalanced ("Blue Hour (Remix)" keeps both).
    for opener, closer in ("()", "[]"):
        while t.endswith(closer) and t.count(closer) > t.count(opener):
            t = t[:-1].rstrip(_CLEAN_EDGE + " ")
        while t.startswith(opener) and t.count(opener) > t.count(closer):
            t = t[1:].lstrip(_CLEAN_EDGE + " ")
        while t.endswith(opener) and t.count(opener) > t.count(closer):
            t = t[:-1].rstrip(_CLEAN_EDGE + " ")
    return t


def _artist_ok(name: str) -> bool:
    words = name.split()
    if not (1 <= len(words) <= 5) or len(name) > LABEL_MAX or len(name) < 2:
        return False
    if "$" in name:
        return False
    if not re.match(r"[A-Z0-9]", name):
        # A lowercase-styled name ("lil mercury") is fine, but only when no word is a stop word.
        if len(words) > 3 or any(w.lower().strip(".,") in _GENERIC | _STOP for w in words):
            return False
    if all(w.lower().strip(".,") in _GENERIC for w in words):
        return False
    if re.fullmatch(r"[\d.\s]+", name):
        return False
    return True


_SONG_SKIP_FIRST = {"new", "latest", "newest", "upcoming", "official", "full", "entire", "whole", "brand", "first"}


def _song_ok(song: str, was_quoted: bool, lower_ok: bool = False) -> bool:
    words = song.split()
    if not (1 <= len(words) <= 7) or len(song) > 40 or "$" in song:
        return False
    if not was_quoted and not re.match(r"[A-Z0-9]", song):
        # Lowercase songs only when the artist is anchored by the title and the name has 2+ words.
        if not lower_ok or len(words) < 2 or any(w.lower().strip(".,!?") in _STOP for w in words):
            return False
    if words[0].lower() in _SONG_SKIP_FIRST and not was_quoted:
        return False
    if all(w.lower().strip(".,!?") in _GENERIC for w in words):
        return False
    if re.search(r"(?i)\b(?:cpm|views|per\s*1k)\b", song):
        return False
    return True


def _unquote(raw: str) -> tuple[str, bool]:
    s = raw.strip()
    quoted = len(s) >= 2 and s[0] in "\"'\u201c\u2018" and s[-1] in "\"'\u201d\u2019"
    if quoted:
        s = s[1:-1]
    return _clean_name(s), quoted


def _title_artist(title: str) -> str:
    t = (title or "").strip()
    if not t:
        return ""
    m = _TITLE_CUT.search(t)
    prefix = t[: m.start()] if m else t
    prefix = _clean_name(prefix)
    return prefix if _artist_ok(prefix) else ""


def _cut_off(text: str, start: int) -> bool:
    """True when the word right before `start` is capitalised too (and not a leading verb),
    so the captured name may be only the tail of a longer one."""
    prev = text[:start].split()
    if not prev:
        return False
    w = prev[-1]
    if w.endswith(".") and len(w) <= 4 and w[0].isupper():
        return True  # an abbreviation such as "Dr." is part of the name, not a sentence end
    return bool(re.match(r"[A-Z0-9]", w)) and w.lower() not in _LEAD_VERBS and not w.endswith((".", ":", "!", "?"))


def _same_artist(a: str, b: str) -> bool:
    return a.lower() == b.lower()


_TARGET_CONTEXT_RE = re.compile(r"(?:\r?\n)*\[Autoclip Target Context\][\s\S]*$", re.IGNORECASE)


def _strip_target_context(brief_text: str | None) -> str:
    """Strip the appended `[Autoclip Target Context]` suffix block before regex metadata scanning."""
    text = str(brief_text or "")
    if not text:
        return ""
    return _TARGET_CONTEXT_RE.sub("", text).strip()


_BRACKET_TAG_RE = re.compile(r"\s*(?:\[[^\]]*\]|\([^)]*(?:clipping|campaign|music|official|video|audio|sound)[^)]*\))\s*", re.I)
_SONG_NAME_PAIR_RE = re.compile(
    r"(?i)(?:song|track)\s+name\s*[:\u2192>-]+\s*(?P<a>[^\n|]{2,60}?)\s+[-\u2013]\s+(?P<b>[^\n|]{2,50}?)(?:\s*(?:\n|$|[|,;]))"
)
_FOCUS_ARTIST_RE = re.compile(
    r"(?i)(?:focus\s+on|about|featuring)\s+(?P<name>[A-Z][A-Za-z0-9'.&]+(?:\s+[A-Z][A-Za-z0-9'.&]+){0,3})"
)
_DASH_PAIR_RE = re.compile(r"^\s*(?P<a>[^-\n|]{2,60}?)\s+[-\u2013]\s+(?P<b>[^-\n|]{2,60}?)\s*$")


def _clean_title_piece(raw: str) -> str:
    return re.sub(r"\s+", " ", _BRACKET_TAG_RE.sub(" ", str(raw or ""))).strip(" -:;|")


def _names(piece: str, text: str) -> bool:
    """`piece` stands in `text` as whole words ("rake" is not named by "drake")."""
    return bool(re.search(rf"(?<!\w){re.escape(piece)}(?!\w)", text))


def _other_half(title: str, brief: str, known: str) -> str:
    """The other side of an 'X - Y' title or brief line when one side is `known`, else ""."""
    for line in (title, *brief.splitlines()):
        m = _DASH_PAIR_RE.match(_clean_title_piece(line))
        if m:
            a, b = _clean_title_piece(m.group("a")), _clean_title_piece(m.group("b"))
            if a.lower() == known.lower():
                return b
            if b.lower() == known.lower():
                return a
    return ""


def _infer_pair(title: str, brief: str) -> tuple[str, str]:
    """Resolve (artist, song) when title or brief uses either 'Artist - Song' or 'Song - Artist'."""
    cleaned_title = _clean_title_piece(title)
    m_title = _DASH_PAIR_RE.match(cleaned_title)
    pairs: list[tuple[str, str]] = []
    if m_title:
        pairs.append((_clean_title_piece(m_title.group("a")), _clean_title_piece(m_title.group("b"))))
    for line in brief.splitlines():
        ln = line.strip()
        if not ln or len(ln) > 90:
            continue
        m_sn = _SONG_NAME_PAIR_RE.search(ln)
        if m_sn:
            pairs.append((_clean_title_piece(m_sn.group("a")), _clean_title_piece(m_sn.group("b"))))
        else:
            m_line = _DASH_PAIR_RE.match(_clean_title_piece(ln))
            if m_line:
                pairs.append((_clean_title_piece(m_line.group("a")), _clean_title_piece(m_line.group("b"))))
    if not pairs:
        return "", ""
    # Check brief for explicit subject cues ("Focus on Travis Scott", "about Travis Scott") or "<Song> music video"
    focus_names = [m.group("name").strip().lower() for m in _FOCUS_ARTIST_RE.finditer(brief)]
    brief_low = brief.lower()
    for a, b in pairs:
        if not a or not b:
            continue
        al, bl = a.lower(), b.lower()
        a_is_song = bool(re.search(rf"{re.escape(al)}\s+(?:official\s+)?music\s+video\b", brief_low))
        b_is_song = bool(re.search(rf"{re.escape(bl)}\s+(?:official\s+)?music\s+video\b", brief_low))
        a_is_artist = any(_names(al, fn) for fn in focus_names)
        b_is_artist = any(_names(bl, fn) for fn in focus_names)
        # Reversed pair across title and brief (e.g. title "Song - Artist", brief "Artist - Song")
        if a_is_song or b_is_artist:
            if _artist_ok(b) and _song_ok(a, True):
                return b, a
        if b_is_song or a_is_artist:
            if _artist_ok(a) and _song_ok(b, True):
                return a, b
    # If the title says "X - Y" and a standalone brief line says "Y - X", prefer the brief's Artist - Song order when Y looks like an artist
    if len(pairs) >= 2:
        a0, b0 = pairs[0]
        for a1, b1 in pairs[1:]:
            if a0.lower() == b1.lower() and b0.lower() == a1.lower():
                if _artist_ok(a1) and _song_ok(b1, True):
                    return a1, b1
    return "", ""


def track_label(
    title: str,
    brief_text: str,
    *,
    artist_hint: str = "",
    song_hint: str = "",
) -> str:
    """"<Artist> \u00b7 <Song>", or "<Artist>", or "" when the names cannot be found for sure.

    Reads optional explicit artist/song hints, the campaign title, and the brief.
    Handles both '<Artist> - <Song>' and '<Song> - <Artist> [CLIPPING]' using brief cues."""
    h_artist = _clean_title_piece(artist_hint)
    h_song = _clean_title_piece(song_hint)
    if h_artist and h_song:
        return f"{h_artist}{_SEP}{h_song}"
    title = str(title or "")
    brief = _strip_target_context(brief_text)
    if h_artist:
        song = _other_half(title, brief, h_artist)
        return f"{h_artist}{_SEP}{song}" if song and _song_ok(song, True) else h_artist
    if h_song:
        artist = _other_half(title, brief, h_song)
        if not (artist and _artist_ok(artist)):
            artist = track_label(title, brief).split(_SEP)[0]
        return f"{artist}{_SEP}{h_song}" if artist and artist.lower() != h_song.lower() else ""
    inferred_artist, inferred_song = _infer_pair(title, brief)
    if inferred_artist and inferred_song:
        return f"{inferred_artist}{_SEP}{inferred_song}"
    t_artist = _title_artist(title)
    artist = ""
    song = "" 

    def take_artist(raw: str, text: str = "", start: int = 0) -> str:
        if text and _cut_off(text, start):
            return ""  # the name runs on past what the pattern captured: unsure, no label
        name = _clean_name(_strip_lead_verbs(raw))
        if t_artist and name.lower().endswith(t_artist.lower()):
            name = t_artist  # "Clip Nova Wolf" -> the title already names the artist
        return name if _artist_ok(name) else ""

    m = _POSS.search(brief) or _POSS_QUOTED.search(brief)
    if m:
        cand = take_artist(m.group(1), brief, m.start(1))
        s, q = _unquote(_strip_lead_verbs(m.group("song")) if not _ANY_QUOTED.fullmatch(m.group("song").strip()) else m.group("song"))
        if cand:
            artist = cand
            if _song_ok(s, q):
                song = s
    if t_artist and not song:
        # The title names the artist (maybe in lowercase): read "<artist>'s <song> <kind>" case-blind.
        anchored = re.search(
            rf"(?<![\w'\u2019-]){re.escape(t_artist)}['\u2019]s\s+(?P<song>[^.!?\n|]{{1,60}}?)\s+\(?{_KIND}\)?\b",
            brief, re.I,
        )
        if anchored:
            raw_song = anchored.group("song")
            s, q = _unquote(raw_song if _ANY_QUOTED.fullmatch(raw_song.strip()) else _strip_lead_verbs(raw_song))
            if _song_ok(s, q, lower_ok=True):
                artist, song = t_artist, s
    if not artist or not song:
        for m in _BY.finditer(brief):
            cand = take_artist(m.group("artist"), brief, m.start("artist"))
            raw_song = m.group("song")
            s, q = _unquote(raw_song if _ANY_QUOTED.fullmatch(raw_song.strip()) else _strip_lead_verbs(raw_song))
            if cand and (not artist or _same_artist(cand, artist)) and _song_ok(s, q):
                artist, song = cand, s
                break
            if cand and not artist:
                artist = cand
    if artist and t_artist and not _same_artist(artist, t_artist):
        if t_artist.lower() in artist.lower() or artist.lower() in t_artist.lower():
            artist = t_artist
        else:
            return ""  # the title and the brief name different artists: do not guess
    if not artist:
        artist = t_artist
    if not artist:
        return ""
    if not song:
        for source in (brief, title):
            for q in _ANY_QUOTED.finditer(source):
                s, wq = _unquote(q.group(0))
                if _song_ok(s, wq) and not _same_artist(s, artist):
                    song = s
                    break
            if song:
                break
    label = f"{artist}{_SEP}{song}" if song else artist
    if len(label) > LABEL_MAX:
        label = artist
    return label if len(label) <= LABEL_MAX else ""


_BANNED_ACTION_MUSIC_WORDS = re.compile(
    r"\b(?:music|song|songs|bass|volume|lyrics?|track|album|melody|chorus|verse|beat|drop|dj|singer|band|replay|replays|hard)\b",
    re.IGNORECASE,
)
_GAMING_CONTEXT_NOUNS = re.compile(
    r"\b(Valorant|Tarkov|Escape\s+from\s+Tarkov|Fortnite|Warzone|CS2|Counter-Strike|Apex(?:\s+Legends)?|"
    r"Minecraft|League\s+of\s+Legends|Overwatch|Rainbow\s+Six|Siege|Dota|Elden\s+Ring|Rust|ARC\s+Raiders|"
    r"Marvel\s+Rivals|Rocket\s+League|Halo|PUBG|GTA|EA\s+FC|NBA\s+2K|UFC)\b",
    re.IGNORECASE,
)


def action_context_subject(title: str | None, brief_text: str | None) -> str:
    """Extract a real game/creator subject for optional clean gaming hooks, or '' when generic."""
    blob = f"{title or ''} {_strip_target_context(brief_text)}".strip()
    if not blob:
        return ""
    m = _GAMING_CONTEXT_NOUNS.search(blob)
    if m:
        raw = re.sub(r"\s+", " ", m.group(1)).strip()
        if not _BANNED_ACTION_MUSIC_WORDS.search(raw):
            return raw
    cand = _title_artist(title or "")
    if cand and not _BANNED_ACTION_MUSIC_WORDS.search(cand):
        low = cand.lower()
        if low not in {"gaming", "gameplay", "action", "esports", "stream", "streamer", "highlights", "test", "src"}:
            return cand
    return ""


def action_hook_variants(
    title: str | None,
    brief_text: str | None,
    used: set[str],
    archetypes: list[str],
) -> dict[str, str]:
    """Optional clean gaming hook lines ONLY when title/brief names a real gaming subject;
    never emits music/song/bass/volume words."""
    subj = action_context_subject(title, brief_text)
    if not subj:
        return {}
    templates = {
        "curiosity_gap": [f"HOW DID {subj.upper()} PULL THIS OFF", f"WATCH THIS {subj.upper()} SEQUENCE"],
        "bold_claim": [f"PEAK {subj.upper()} CLUTCH MOMENT", f"CLEANEST {subj.upper()} PLAY TODAY"],
        "relatable_pain": [f"EVERY {subj.upper()} LOBBY NIGHTMARE", f"ZERO MARGIN IN {subj.upper()}"],
        "pattern_interrupt": [f"BLINK AND YOU MISS {subj.upper()}", f"INSTANT {subj.upper()} CHAOS"],
        "visual_shock": [f"WATCH THIS {subj.upper()} PLAY", f"UNREAL {subj.upper()} TIMING"],
    }
    out: dict[str, str] = {}
    for arche in archetypes:
        for line in templates.get(arche, ()):
            words = line.split()
            if not (3 <= len(words) <= 8):
                continue
            if _BANNED_ACTION_MUSIC_WORDS.search(line):
                continue
            key = re.sub(r"[^a-z0-9]+", " ", line.lower()).strip()
            if key not in used:
                out[arche] = line
                break
    return out
