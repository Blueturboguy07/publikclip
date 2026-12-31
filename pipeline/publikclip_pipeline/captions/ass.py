"""ASS caption engine — word-accurate animated captions burned via libass.

Approach follows FujiwaraChoki/supoclip's ASS engine (AGPL-3.0, same
license) and openclaw-easy/ViralMint's chunking rule (AGPL-3.0), rebuilt
over our own word/event structures:

  - ONE Dialogue event per word transition, redrawing the whole chunk with
    the active word color-switched. NEVER native \\k karaoke tags — both
    shipping clones avoid them for cross-build libass reliability.
  - Words are never individually scaled (advance-width reflow makes the
    line vibrate); the chunk gets one entrance pop via \\fscx/\\fscy on the
    whole line's first event only.
  - Chunk breaks at punctuation OR a pause > 0.6 s OR the preset's word budget.
  - Emphasis is OR-combined: power-word/numeric baseline + prosodic
    per-word RMS (top quantile within the clip) — the layer nobody
    surveyed implements (RESEARCH gap, cheap and deterministic).
  - Bracketed ASR noise tokens ([applause], [laughter], [laughs], [music],
    etc.) are stripped from speech words before rendering.

Fonts are bundled OFL faces (Anton / Archivo Black / Inter) — supoclip's
THEBOLDFONT has unresolved licensing, so it was deliberately not vendored.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .. import mild_words

FONTS_DIR = Path(__file__).parent / "fonts"

CHUNK_MAX_WORDS = 4
CHUNK_PAUSE_BREAK = 0.6
EMPHASIS_RMS_QUANTILE = 0.85

PLAY_RES_X = 1080
PLAY_RES_Y = 1920

_PUNCT_BREAK = re.compile(r"[.!?,;:]$")
_NUMERIC = re.compile(r"\d")

# Literal bracketed/parenthesized ASR non-speech noise tokens to strip from speech captions.
_ASR_NOISE_TAG_RE = re.compile(
    r"(?:\[\s*(?:applause|laughter|laughs?|laughing|music|singing|gasps?|cheering|cheers|"
    r"sighs?|sighing|screaming|screams?|shouting|groans?|coughs?|coughing|clears?\s+throat|"
    r"inaudible|unintelligible|silence|blank[_\s-]*audio|noise|bell|buzz(?:er)?|beep)\s*\]"
    r"|\(\s*(?:applause|laughter|laughs?|laughing|music|singing|gasps?|cheering|cheers|"
    r"sighs?|sighing|screaming|screams?|shouting|groans?|coughs?|coughing|clears?\s+throat|"
    r"inaudible|unintelligible|silence|blank[_\s-]*audio|noise)\s*\))",
    re.IGNORECASE,
)

POWER_WORDS = {
    "insane", "crazy", "never", "secret", "worst", "best", "free", "money",
    "dead", "shocked", "literally", "truth", "million", "billion", "hate",
    "love", "wild", "unbelievable", "actually", "exposed", "huge", "zero",
}

EVENT_LABELS = {
    "laugh": "[laughs]",
    "gasp": "[gasps]",
    "scream": "[screaming]",
    "shout": "[shouting]",
    "applause": "[applause]",
    "cheer": "[cheering]",
}


def strip_asr_noise(text: str) -> str:
    """Remove bracketed/parenthesized ASR non-speech noise tokens from a word token."""
    if not text:
        return ""
    cleaned = _ASR_NOISE_TAG_RE.sub("", str(text))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # If only stray punctuation remains after removing a bracketed tag, drop it.
    if cleaned and not any(ch.isalnum() for ch in cleaned):
        return ""
    return cleaned


def clean_word_dicts(raw_words: list[dict]) -> list[dict]:
    """Filter/clean raw ASR word dicts ({'word', 'start', 'end', ...}) before captioning."""
    cleaned_list: list[dict] = []
    for w in raw_words:
        raw_tok = str(w.get("word", w.get("text", "")))
        tok = strip_asr_noise(raw_tok)
        if not tok:
            continue
        if tok == raw_tok:
            cleaned_list.append(w)
        else:
            nw = dict(w)
            if "word" in nw:
                nw["word"] = tok
            if "text" in nw:
                nw["text"] = tok
            cleaned_list.append(nw)
    return cleaned_list


@dataclass
class Preset:
    name: str
    font: str
    font_file: str
    size: int
    # ASS colors are &HAABBGGRR (alpha, blue, green, red)
    primary: str        # base word color
    active: str         # currently-spoken word
    emphasis: str       # emphasized words (prosodic/power)
    outline_color: str
    outline: int
    shadow: int
    bold: bool
    uppercase: bool
    margin_v: int       # from bottom, in PlayRes units
    pop: bool           # chunk entrance pop
    event_tag_color: str
    max_words: int = CHUNK_MAX_WORDS
    uppercase_emphasis: bool = False


PRESETS: dict[str, Preset] = {
    p.name: p
    for p in [
        Preset(
            name="viral_gold",
            font="Archivo Black", font_file="ArchivoBlack-Regular.ttf", size=82,
            primary="&H00FFFFFF", active="&H0000E5FF", emphasis="&H0000FF7F",
            outline_color="&H00000000", outline=6, shadow=3,
            bold=True, uppercase=True, margin_v=500, pop=True,
            event_tag_color="&H0000E5FF",
            max_words=3,
            uppercase_emphasis=True,
        ),
        Preset(
            name="podcast_clean",
            font="Inter", font_file="Inter-Bold.ttf", size=64,
            primary="&H00FFFFFF", active="&H0000E5FF", emphasis="&H0000E5FF",
            outline_color="&H00000000", outline=4, shadow=2,
            bold=True, uppercase=False, margin_v=500, pop=True,
            event_tag_color="&H0000E5FF",
            max_words=3,
            uppercase_emphasis=False,
        ),
        Preset(
            name="gaming_punch",
            font="Archivo Black", font_file="ArchivoBlack-Regular.ttf", size=58,
            primary="&H00FFFFFF", active="&H0000E8FF", emphasis="&H0000E8FF",
            outline_color="&H00000000", outline=5, shadow=1,
            bold=False, uppercase=False, margin_v=460, pop=True,
            event_tag_color="&H0000E8FF",
            max_words=2,
            uppercase_emphasis=True,
        ),
        Preset(
            name="classic",
            font="Inter", font_file="Inter-Bold.ttf", size=72,
            primary="&H00FFFFFF", active="&H0000D7FF", emphasis="&H0000D7FF",
            outline_color="&H00000000", outline=4, shadow=1,
            bold=True, uppercase=False, margin_v=560, pop=False,
            event_tag_color="&H00B0B0B0",
        ),
        Preset(
            name="beast",
            font="Anton", font_file="Anton-Regular.ttf", size=92,
            primary="&H00FFFFFF", active="&H0000E5FF", emphasis="&H000045FF",
            outline_color="&H00000000", outline=6, shadow=2,
            bold=False, uppercase=True, margin_v=560, pop=True,
            event_tag_color="&H0000E5FF",
        ),
        Preset(
            name="hormozi",
            font="Archivo Black", font_file="ArchivoBlack-Regular.ttf", size=80,
            primary="&H00FFFFFF", active="&H0000FF00", emphasis="&H0000D7FF",
            outline_color="&H00000000", outline=5, shadow=0,
            bold=False, uppercase=True, margin_v=560, pop=True,
            event_tag_color="&H0000FF00",
        ),
        Preset(
            name="minimal",
            font="Inter", font_file="Inter-Bold.ttf", size=60,
            primary="&H00FFFFFF", active="&H0000E5FF", emphasis="&H0000E5FF",
            outline_color="&H00000000", outline=4, shadow=2,
            bold=True, uppercase=False, margin_v=500, pop=True,
            event_tag_color="&H0000E5FF",
        ),
        Preset(
            name="karaoke-pop",
            font="Archivo Black", font_file="ArchivoBlack-Regular.ttf", size=76,
            primary="&H00E8E8E8", active="&H00FF9500", emphasis="&H0000D7FF",
            outline_color="&H00000000", outline=5, shadow=1,
            bold=False, uppercase=False, margin_v=560, pop=True,
            event_tag_color="&H00FF9500",
        ),
    ]
}


@dataclass
class Word:
    text: str
    start: float   # relative to clip start
    end: float
    emphasized: bool = False
    speaker: int | str | None = None   # who says it, when the transcript knows


@dataclass
class Chunk:
    words: list[Word] = field(default_factory=list)

    @property
    def start(self) -> float:
        return self.words[0].start

    @property
    def end(self) -> float:
        return self.words[-1].end


def filter_speech_words(words: list[Word]) -> list[Word]:
    """Strip literal ASR noise tokens ([applause], [laughs], etc.) from Word objects."""
    out: list[Word] = []
    for w in words:
        tok = strip_asr_noise(w.text)
        if not tok:
            continue
        if tok == w.text:
            out.append(w)
        else:
            out.append(Word(text=tok, start=w.start, end=w.end, emphasized=w.emphasized, speaker=w.speaker))
    return out


def chunk_words(words: list[Word], max_words: int = CHUNK_MAX_WORDS) -> list[Chunk]:
    """Punctuation OR pause > 0.6 s OR budget (ViralMint rule + single-line guard)."""
    clean = filter_speech_words(words)
    budget = max(1, int(max_words))
    chunks: list[Chunk] = []
    current = Chunk()
    for i, word in enumerate(clean):
        current.words.append(word)
        nxt = clean[i + 1] if i + 1 < len(clean) else None
        # Keep VYRA 1-3 word presets strictly within 1 single line width (~24 chars max)
        single_line_overflow = (
            budget <= 3
            and nxt is not None
            and len(" ".join(w.text for w in current.words)) + 1 + len(nxt.text) > 24
        )
        should_break = (
            len(current.words) >= budget
            or _PUNCT_BREAK.search(word.text) is not None
            or (nxt is not None and nxt.start - word.end > CHUNK_PAUSE_BREAK)
            or single_line_overflow
        )
        if should_break:
            chunks.append(current)
            current = Chunk()
    if current.words:
        chunks.append(current)
    return chunks


def mark_emphasis(words: list[Word], rms_curve, grid_sec: float, clip_start: float) -> None:
    """OR-combine: power-word/numeric baseline + per-word RMS top quantile."""
    import numpy as np

    rms = np.asarray(rms_curve, dtype=float)
    word_rms = []
    for w in words:
        a = int((clip_start + w.start) / grid_sec)
        b = max(a + 1, int((clip_start + w.end) / grid_sec))
        word_rms.append(float(np.mean(rms[a : min(b, len(rms))])) if a < len(rms) else 0.0)
    threshold = float(np.quantile(word_rms, EMPHASIS_RMS_QUANTILE)) if word_rms else 1e9
    for w, r in zip(words, word_rms):
        token = w.text.lower().strip(".,!?\"'")
        w.emphasized = bool(
            token in POWER_WORDS or _NUMERIC.search(w.text) or (r >= threshold and r > 0)
        )


def _fmt_time(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int(t % 3600 // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _esc(text: str) -> str:
    return text.replace("{", "(").replace("}", ")").replace("\\", "/")


HEADLINE_FONT = "Archivo Black"
# Center stays between 18% (346 px) and 20% (384 px) of 1920 height, with
# nothing drawn above 13% (250 px) even for 2 lines at 96 px or 3 lines at 56 px.
HEADLINE_Y = 374  # 19.48% of 1920
HEADLINE_BASE_SIZE = 96
HEADLINE_MIN_SIZE = 56
HEADLINE_MAX_WIDTH_FRAC = 0.86
HEADLINE_BOX_PAD = 14
HEADLINE_MARGIN_X = 76  # 1080 - 2*76 = 928 px (85.9% of 1080)
HEADLINE_MAX_TEXT_W = 888  # <= 86% box width after Outline=14 padding on both sides
_WIDE_CHARS = set("WMmw@%&#")
_NARROW_CHARS = set("ilI1!|.,':;")
_MED_NARROW_CHARS = set('fjrt()[]{}"-/\\')


def _esc_literal(text: str) -> str:
    r"""Escape user text for ASS Dialogue so {, }, \, \N, \n, \h render literally
    and cannot invoke ASS override tags or change styling."""
    # Insert Word Joiner (U+2060) after every backslash so libass never parses
    # user-supplied \N, \n, \h, \{, or \} as control sequences, then escape
    # literal braces with \{ and \}.
    s = text.replace("\\", "\\\u2060")
    return s.replace("{", "\\{").replace("}", "\\}")


def _est_text_width(text: str, font_size: int) -> float:
    """Conservative pixel-width estimate for Archivo Black (stdlib only, no extra deps).
    Mirrored verbatim in app/src/editor/styles.ts so preview matches render."""
    total = 0.0
    for ch in text:
        if ch == " ":
            total += 0.36
        elif ch in _NARROW_CHARS:
            total += 0.36
        elif ch in _MED_NARROW_CHARS:
            total += 0.45
        elif ch in _WIDE_CHARS:
            total += 0.96
        elif ch.isupper() or ch.isdigit():
            total += 0.75
        else:
            total += 0.64
    # libass scales Fontsize by WinAscent+WinDescent (~1.31 em for Archivo Black),
    # so effective glyph advance is ~0.763 * em; 0.78 leaves a ~2% safety margin.
    return total * font_size * 0.78


def _fit_lines(words: list[str], font_size: int, max_width: float, max_lines: int) -> list[str] | None:
    """Pack words into at most max_lines lines within max_width, or None if it overflows."""
    if not words:
        return []
    for w in words:
        if _est_text_width(w, font_size) > max_width:
            return None

    lines: list[str] = []
    cur = words[0]
    for w in words[1:]:
        cand = f"{cur} {w}"
        if _est_text_width(cand, font_size) <= max_width:
            cur = cand
        else:
            lines.append(cur)
            cur = w
            if len(lines) >= max_lines:
                return None
    lines.append(cur)
    if len(lines) > max_lines:
        return None

    # Balance 2-line headlines so both lines look deliberate rather than an orphan last word.
    if len(lines) == 2 and len(words) >= 3:
        best_pair: tuple[str, str] | None = None
        best_diff = float("inf")
        for split in range(1, len(words)):
            left = " ".join(words[:split])
            right = " ".join(words[split:])
            wl = _est_text_width(left, font_size)
            wr = _est_text_width(right, font_size)
            if wl <= max_width and wr <= max_width:
                diff = abs(wl - wr)
                if diff < best_diff:
                    best_diff = diff
                    best_pair = (left, right)
        if best_pair is not None:
            return [best_pair[0], best_pair[1]]
    return lines


def _hard_wrap_three(words: list[str], font_size: int, max_width: float) -> list[str]:
    """Clamp very long text to 3 lines at HEADLINE_MIN_SIZE inside 86% width."""
    lines: list[str] = []
    cur = ""
    truncated = False
    for w in words:
        if len(lines) >= 3:
            truncated = True
            break
        rem = w
        while rem and _est_text_width(rem, font_size) > max_width:
            if cur:
                lines.append(cur)
                cur = ""
                if len(lines) >= 3:
                    truncated = True
                    break
            cut = 1
            while cut < len(rem) and _est_text_width(rem[: cut + 1], font_size) <= max_width:
                cut += 1
            lines.append(rem[:cut])
            rem = rem[cut:]
            if len(lines) >= 3:
                if rem:
                    truncated = True
                break
        if not rem:
            continue
        if len(lines) >= 3:
            truncated = True
            break
        cand = f"{cur} {rem}".strip()
        if _est_text_width(cand, font_size) <= max_width:
            cur = cand
        else:
            if cur:
                lines.append(cur)
                if len(lines) >= 3:
                    truncated = True
                    cur = ""
                    break
            cur = rem
    if cur:
        if len(lines) < 3:
            lines.append(cur)
        else:
            truncated = True
    lines = lines[:3]
    if truncated and lines:
        last = lines[-1]
        while last and _est_text_width(last + "...", font_size) > max_width:
            last = last[:-1].rstrip()
        lines[-1] = (last + "...") if last else "..."
    return lines


def layout_headline(text: str) -> tuple[list[str], int]:
    """Start at 96 px and shrink only when 2 lines do not fit inside 86% width;
    never under 56 px: when 2 lines still do not fit at 56 px, allow a 3rd line."""
    words = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").split()
    if not words:
        return [], HEADLINE_BASE_SIZE

    for size in range(HEADLINE_BASE_SIZE, HEADLINE_MIN_SIZE - 1, -1):
        lines = _fit_lines(words, size, HEADLINE_MAX_TEXT_W, max_lines=2)
        if lines is not None:
            return lines, size

    lines3 = _fit_lines(words, HEADLINE_MIN_SIZE, HEADLINE_MAX_TEXT_W, max_lines=3)
    if lines3 is not None:
        return lines3, HEADLINE_MIN_SIZE
    return _hard_wrap_three(words, HEADLINE_MIN_SIZE, HEADLINE_MAX_TEXT_W), HEADLINE_MIN_SIZE


_wrap_headline = layout_headline


def active_headline(headline: object | None, clip_duration: float | None = None) -> tuple[str, float, float] | None:
    """Return (text, start, end) when headline is enabled and visible, else None."""
    if headline is None:
        return None
    if isinstance(headline, dict):
        enabled = bool(headline.get("enabled", False))
        text = str(headline.get("text", ""))
        start = max(0.0, float(headline.get("start", 0.0)))
        end = float(headline.get("end", 0.0))
    else:
        enabled = bool(getattr(headline, "enabled", False))
        text = str(getattr(headline, "text", ""))
        start = max(0.0, float(getattr(headline, "start", 0.0)))
        end = float(getattr(headline, "end", 0.0))
    if not enabled or not text.strip():
        return None
    if clip_duration is not None and clip_duration > 0:
        end = min(end, float(clip_duration))
    if end <= start:
        return None
    return text, start, end


def _header(preset: Preset, include_headline: bool = False) -> str:
    bold = -1 if preset.bold else 0
    hl_style = (
        f"Style: Headline,{HEADLINE_FONT},{HEADLINE_BASE_SIZE},&H00FFFFFF,&H00FFFFFF,"
        f"&H24120F0E,&H24120F0E,0,0,0,0,100,100,0,0,3,{HEADLINE_BOX_PAD},0,5,{HEADLINE_MARGIN_X},{HEADLINE_MARGIN_X},0,1\n"
        if include_headline
        else ""
    )
    return (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {PLAY_RES_X}\nPlayResY: {PLAY_RES_Y}\n"
        "ScaledBorderAndShadow: yes\nWrapStyle: 2\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Cap,{preset.font},{preset.size},{preset.primary},{preset.primary},"
        f"{preset.outline_color},&H96000000,{bold},0,0,0,100,100,0,0,1,"
        f"{preset.outline},{preset.shadow},2,60,60,{preset.margin_v},1\n"
        f"Style: Tag,{preset.font},{int(preset.size * 0.55)},{preset.event_tag_color},"
        f"{preset.event_tag_color},{preset.outline_color},&H96000000,0,-1,0,0,100,100,0,0,1,"
        f"{max(2, preset.outline - 2)},0,2,60,60,{preset.margin_v + int(preset.size * 1.5)},1\n"
        f"{hl_style}\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Text\n"
    )


def _chunk_text(chunk: Chunk, active_idx: int | None, preset: Preset, entrance: bool) -> str:
    parts: list[str] = []
    if entrance and preset.pop:
        parts.append("{\\fscx82\\fscy82\\t(0,110,\\fscx100\\fscy100)}")
    for i, word in enumerate(chunk.words):
        if preset.uppercase or (preset.uppercase_emphasis and word.emphasized):
            rendered = word.text.upper()
        else:
            rendered = word.text
        text = _esc(rendered)
        if i == active_idx:
            color = preset.active
        elif word.emphasized:
            color = preset.emphasis
        else:
            color = preset.primary
        parts.append(f"{{\\c{color}}}{text}")
    return " ".join(parts)


def build_ass(
    words: list[Word],
    events: list[dict],
    preset_name: str = "classic",
    emoji_ok: bool = False,
    *,
    emit_event_tags: bool = True,
    headline: object | None = None,
    clip_duration: float | None = None,
    mask: bool = True,
    mask_swears: bool = True,
    mask_headline: bool | None = None,
    keep_exact: Sequence[str] = (),
) -> str:
    """The full ASS document for one clip. `events` carry clip-relative
    start/end + type; only bus-detected non-speech events become tags when
    `emit_event_tags` is True. When `headline` is enabled with non-empty text
    and end > start, burns it on layer 2 centered at 19% of frame height."""
    preset = PRESETS.get(preset_name, PRESETS["classic"])
    hl = active_headline(headline, clip_duration=clip_duration)
    if hl is not None and (mask if mask_headline is None else mask_headline):
        hl = (mild_words.mask_text(hl[0], mask_swears=mask_swears, keep_exact=keep_exact), hl[1], hl[2])
    drawn_words = mild_words.mask_words(words, mask_swears=mask_swears, keep_exact=keep_exact) if mask else words
    lines = [_header(preset, include_headline=hl is not None)]

    for chunk in chunk_words(drawn_words, max_words=preset.max_words):
        for i, word in enumerate(chunk.words):
            start = word.start
            end = chunk.words[i + 1].start if i + 1 < len(chunk.words) else chunk.end
            if end <= start:
                end = start + 0.04
            text = _chunk_text(chunk, i, preset, entrance=(i == 0))
            lines.append(
                f"Dialogue: 0,{_fmt_time(start)},{_fmt_time(end)},Cap,,0,0,0,{text}\n"
            )

    if emit_event_tags:
        for event in events:
            label = EVENT_LABELS.get(event["type"])
            if not label:
                continue
            start, end = event["start"], min(event["end"], event["start"] + 2.5)
            if emoji_ok and event["type"] == "laugh":
                label = f"{label} 😂"
            lines.append(
                f"Dialogue: 1,{_fmt_time(start)},{_fmt_time(end)},Tag,,0,0,0,"
                f"{{\\alpha&H30&}}{label}\n"
            )
    if hl is not None:
        hl_text, hl_start, hl_end = hl
        wrapped, hl_size = _wrap_headline(hl_text)
        if wrapped:
            escaped = r"\N".join(_esc_literal(line) for line in wrapped)
            size_tag = f"\\fs{hl_size}" if hl_size != HEADLINE_BASE_SIZE else ""
            lines.append(
                f"Dialogue: 2,{_fmt_time(hl_start)},{_fmt_time(hl_end)},Headline,,0,0,0,"
                f"{{\\an5\\pos({PLAY_RES_X // 2},{HEADLINE_Y}){size_tag}}}{escaped}\n"
            )

    return "".join(lines)


def emoji_probe(fonts_dir: Path = FONTS_DIR) -> bool:
    """Mandatory libass guard: render one frame with an emoji through the
    subtitles filter and check it differs from a frame with plain text.
    Graceful degradation — emoji are dropped, never tofu'd."""
    import subprocess
    import tempfile

    from ..render import ffmpeg_bin, renderer

    if not ffmpeg_bin.supports_captions():
        return False

    with tempfile.TemporaryDirectory() as tmp:
        results = []
        for text in ("", "😂"):
            ass_path = Path(tmp) / f"probe_{len(results)}.ass"
            ass_path.write_text(
                "[Script Info]\nScriptType: v4.00+\nPlayResX: 192\nPlayResY: 108\n\n"
                "[V4+ Styles]\n"
                "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
                "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
                "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
                "MarginL, MarginR, MarginV, Encoding\n"
                "Style: D,Inter,60,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,"
                "100,100,0,0,1,0,0,5,0,0,0,1\n\n[Events]\n"
                "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Text\n"
                f"Dialogue: 0,0:00:00.00,0:00:01.00,D,,0,0,0,{text}\n",
                encoding="utf-8",
            )
            out = Path(tmp) / f"probe_{len(results)}.png"
            vf = (
                f"subtitles=filename={renderer._q(str(ass_path))}"  # noqa: SLF001
                f":fontsdir={renderer._q(str(fonts_dir))}"  # noqa: SLF001
            )
            proc = subprocess.run(
                [
                    ffmpeg_bin.ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "color=black:s=192x108:d=1",
                    "-vf", vf,
                    "-frames:v", "1", str(out),
                ],
                capture_output=True, timeout=60,
            )
            if proc.returncode != 0 or not out.exists():
                return False
            results.append(out.read_bytes())
        return results[0] != results[1]

_CAP_DIALOGUE_RE = re.compile(
    r"^Dialogue:\s*\d+,(\d+:\d{2}:\d{2}\.\d{2}),(\d+:\d{2}:\d{2}\.\d{2}),Cap,",
    re.M,
)


def _parse_ass_time(stamp: str) -> float:
    h, m, s = stamp.split(":")
    return int(h) * 3600.0 + int(m) * 60.0 + float(s)


def count_cap_dialogues(ass_text: str) -> int:
    """Count spoken caption (`Cap` style) Dialogue lines in an ASS document."""
    if not ass_text:
        return 0
    return len(_CAP_DIALOGUE_RE.findall(ass_text))


def cap_sample_timestamps(ass_text: str, k: int = 6) -> list[float]:
    """Return up to `k` evenly-spaced midpoint timestamps across `Cap` dialogues."""
    if not ass_text or k <= 0:
        return []
    mids: list[float] = []
    for start_s, end_s in _CAP_DIALOGUE_RE.findall(ass_text):
        a = _parse_ass_time(start_s)
        b = _parse_ass_time(end_s)
        if b > a:
            mids.append(round(0.5 * (a + b), 3))
    if not mids:
        return []
    mids.sort()
    # Deduplicate near-identical timestamps (< 20ms apart)
    uniq: list[float] = []
    for t in mids:
        if not uniq or t - uniq[-1] >= 0.02:
            uniq.append(t)
    if len(uniq) <= k:
        return uniq
    if k == 1:
        return [uniq[len(uniq) // 2]]
    out: list[float] = []
    n = len(uniq)
    for i in range(k):
        idx = int(round(i * (n - 1) / (k - 1)))
        val = uniq[idx]
        if not out or val != out[-1]:
            out.append(val)
    return out
