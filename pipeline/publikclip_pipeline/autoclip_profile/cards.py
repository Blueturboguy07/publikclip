"""Context card as ASS (SPEC 3c): a boxed text card on screen for 2 to 3 s, right after the hook text.

Drawn with libass vector drawings plus text in the SAME .ass file the captions
use, so it costs no extra ffmpeg pass and no extra font. The card sits in the
upper third (y about 300 to 560 of 1920), clear of the platform top bar and of
the bottom captions. Four looks rotate (see rotation.py): banner, sticky, chip,
headline.
"""

from __future__ import annotations

from collections.abc import Sequence
import textwrap
from dataclasses import dataclass

from .. import mild_words
from ..captions.ass import PLAY_RES_X, _esc, _fmt_time

CARD_START_S = 0.0
CARD_MAX_END_S = 2.5
SAFE_WIDTH = 900


@dataclass(frozen=True)
class CardLook:
    name: str
    font: str
    size: int
    char_w: float            # average glyph width as a fraction of size
    text_color: str          # &HBBGGRR
    box_color: str | None    # None = no box
    box_alpha: str           # &HAA (00 opaque .. FF clear)
    outline: int
    outline_color: str
    shadow: int
    uppercase: bool
    bold: bool
    center_y: int
    angle: float
    radius: int
    pad_x: int
    pad_y: int
    align_left: bool = False


LOOKS: dict[str, CardLook] = {
    "editorial_card": CardLook(
        "editorial_card", "Inter", 46, 0.56, "&H00121212", "&H00FFFFFF", "&H00", 0, "&H00000000", 0, False, True,
        center_y=340, angle=0.0, radius=24, pad_x=40, pad_y=26,
    ),
    "banner": CardLook(
        "banner", "Inter", 50, 0.58, "&H00FFFFFF", "&H00141414", "&H28", 0, "&H00000000", 0, False, True,
        center_y=380, angle=0.0, radius=0, pad_x=44, pad_y=30,
    ),
    "sticky": CardLook(
        "sticky", "Archivo Black", 50, 0.66, "&H00101010", "&H004DE1FF", "&H00", 0, "&H00000000", 3, False, False,
        center_y=450, angle=-3.0, radius=14, pad_x=40, pad_y=34,
    ),
    "chip": CardLook(
        "chip", "Inter", 44, 0.58, "&H00141414", "&H00F2F2F2", "&H10", 0, "&H00000000", 0, False, True,
        center_y=330, angle=0.0, radius=34, pad_x=36, pad_y=26, align_left=True,
    ),
    "headline": CardLook(
        "headline", "Anton", 84, 0.44, "&H00FFFFFF", None, "&H00", 7, "&H00000000", 3, True, False,
        center_y=420, angle=0.0, radius=0, pad_x=0, pad_y=0,
    ),
}


def wrap_text(text: str, look: CardLook) -> list[str]:
    """Word-wrap to the card width using the look's glyph width estimate."""
    t = text.upper() if look.uppercase else text
    max_chars = max(10, int((SAFE_WIDTH - 2 * look.pad_x) / (look.size * look.char_w)))
    return textwrap.wrap(t, width=max_chars, break_long_words=False) or [t]


def _rounded_rect(w: int, h: int, r: int) -> str:
    if r <= 0:
        return f"m 0 0 l {w} 0 l {w} {h} l 0 {h}"
    r = min(r, w // 2, h // 2)
    return (
        f"m {r} 0 l {w - r} 0 b {w} 0 {w} 0 {w} {r} l {w} {h - r} b {w} {h} {w} {h} {w - r} {h} "
        f"l {r} {h} b 0 {h} 0 {h} 0 {h - r} l 0 {r} b 0 0 0 0 {r} 0"
    )


def style_lines(style: str, header_format_cols: int = 23) -> list[str]:
    """`Style:` lines to splice into the ASS header for this card look."""
    look = LOOKS[style]
    bold = -1 if look.bold else 0
    text = (
        f"Style: Card_{style},{look.font},{look.size},{look.text_color},{look.text_color},"
        f"{look.outline_color},&H96000000,{bold},0,0,0,100,100,0,0,1,{look.outline},{look.shadow},5,0,0,0,1"
    )
    box = f"Style: CardBox_{style},Inter,20,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1"
    return [text, box]


def card_dialogue(
    text: str, style: str, start: float, end: float, min_top: int | None = None,
    center_y: int | None = None, *,
    mask: bool = True, mask_swears: bool = True, keep_exact: Sequence[str] = (),
) -> tuple[list[str], dict]:
    """(Dialogue lines, geometry) for one card. Empty text gives no lines. `min_top` moves the
    card down when its top edge would sit above that y (used to clear the hook text)."""
    text = text.strip()
    if not text:
        return [], {}
    if mask:
        text = mild_words.mask_text(text, mask_swears=mask_swears, keep_exact=keep_exact)
    look = LOOKS[style]
    lines = wrap_text(text, look)
    longest = max(len(line) for line in lines)
    tw = int(longest * look.size * look.char_w)
    th = int(len(lines) * look.size * 1.18)
    bw = min(SAFE_WIDTH + 2 * 20, tw + 2 * look.pad_x)
    bh = th + 2 * look.pad_y
    if look.align_left:
        cx = 60 + bw // 2
    else:
        cx = PLAY_RES_X // 2
    cy = look.center_y if center_y is None else center_y
    if min_top is not None and cy - bh // 2 < min_top:
        cy = min_top + bh // 2
    body = "\\N".join(_esc(line) for line in lines)
    fade = "\\fad(180,220)"
    rot = f"\\frz{look.angle}\\org({cx},{cy})" if look.angle else ""
    t0, t1 = _fmt_time(start), _fmt_time(end)
    out: list[str] = []
    if look.box_color is not None:
        x0, y0 = cx - bw // 2, cy - bh // 2
        out.append(
            f"Dialogue: 2,{t0},{t1},CardBox_{style},,0,0,0,"
            f"{{\\an7\\pos({x0},{y0}){rot}{fade}\\1c{look.box_color}\\1a{look.box_alpha}\\bord0\\shad0\\p1}}"
            f"{_rounded_rect(bw, bh, look.radius)}{{\\p0}}\n"
        )
    out.append(
        f"Dialogue: 3,{t0},{t1},Card_{style},,0,0,0,{{\\an5\\pos({cx},{cy}){rot}{fade}}}{body}\n"
    )
    return out, {"x": cx, "y": cy, "w": bw, "h": bh, "lines": len(lines)}


CREDIT_RIGHT = 950              # beside the buttons of the apps (HS15)


def credit_style_line() -> str:
    return (
        "Style: Credit,Inter,34,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,2,0,1,48,48,388,1"
    )


def credit_dialogue(
    text: str, start: float, end: float, *,
    mask: bool = True, mask_swears: bool = True, keep_exact: Sequence[str] = (),
) -> str:
    """One line. A long one gets smaller letters, so that the edge of the picture does not cut it off."""
    if mask:
        text = mild_words.mask_text(text, mask_swears=mask_swears, keep_exact=keep_exact)
    wide = _line_w100(text, "Inter-Bold.ttf") / 100.0 * 2048.0 / 2478.0      # at font size 1 (Inter: ascent 1984, descent 494)
    size = min(34, int((CREDIT_RIGHT - 48 - 8) / max(wide, 0.01)))
    small = f"\\fs{size}" if size < 34 else ""
    return f"Dialogue: 1,{_fmt_time(start)},{_fmt_time(end)},Credit,,0,0,0,{{\\alpha&H30&{small}}}{_esc(text)}\n"


def card_window(first_segment_duration: float) -> tuple[float, float]:
    """Card runs from 0.1 s to 2.9 s, shortened for a very short first segment."""
    return CARD_START_S, max(CARD_START_S + 1.0, min(CARD_MAX_END_S, first_segment_duration - 0.2))


CARD_MIN_S = 2.0  # a card moved behind the hook is only worth drawing when it can be read this long
Span = tuple[float, float]


def place_card(card: Span, hook: Span | None, total: float, stacked: bool = False) -> Span | None:
    """When the card is on screen, or None when it is not drawn (docs/INVARIANTS.md, CARD1, CARD3, CARD4). The only place
    that decides it. `hook` is None when no hook is drawn. All in output seconds. Placing a placed card changes nothing."""
    cs, ce = card
    if ce <= cs or cs >= total:  # a very short clip: nobody would see the card (CARD2)
        return None
    if stacked or hook is None or hook[1] <= hook[0] or not (cs < hook[1] and hook[0] < ce):
        return cs, min(ce, total)  # recorded times never pass the end of the clip (CARD2)
    start = hook[1]
    end = min(round(start + (ce - cs), 3), total)
    return (start, end) if end - start >= CARD_MIN_S - 1e-9 else None


def added_value(layers: list[dict], total: float) -> tuple[float, float]:
    """(seconds, share of the clip) covered by layers that add information."""
    merged: list[list[float]] = []
    for a, b in sorted((l["start_s"], l["end_s"]) for l in layers if l["adds_info"]):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    added = sum(b - a for a, b in merged)
    return round(added, 2), round(added / total, 3) if total > 0 else 0.0


def with_card(unit: dict, window: Span | None) -> dict:
    """A copy of the unit that says the card is drawn in `window`, or that it has none (CARD2): the card itself, its layer,
    layer_types and the added value agree. The track card of a music clip is a layer of its own and stays (CARD5)."""
    plain = lambda l: l.get("type") == "card" and l.get("role") != "track_card"  # noqa: E731
    out = dict(unit)
    layers = [dict(l) for l in unit.get("layers") or []]
    if window is None:
        out["card"] = None
        layers = [l for l in layers if not plain(l)]
        if not any(l.get("type") == "card" for l in layers):
            out["layer_types"] = [t for t in unit.get("layer_types") or [] if t != "card"]
        if out.get("variety"):
            out["variety"] = {**out["variety"], "card_style": None}
    else:
        out["card"] = {**unit["card"], "start": window[0], "end": window[1]}
        for l in layers:
            if plain(l):
                l.update(start_s=window[0], end_s=window[1])
    out["layers"] = layers
    if "added_value_seconds" in unit:
        out["added_value_seconds"], out["added_value_ratio"] = added_value(layers, float(unit["duration"]))
    return out


def splice_into_header(ass_text: str, extra_styles: list[str]) -> str:
    """Insert extra Style lines at the end of [V4+ Styles] of an ASS document."""
    marker = "\n\n[Events]\n"
    if marker not in ass_text:
        return ass_text
    head, tail = ass_text.split(marker, 1)
    return head + "\n" + "\n".join(extra_styles) + marker + tail


# ---------------------------------------------------------------------------
# The headline (docs/INVARIANTS.md, HS2): black heavy letters on white labels with round corners, one label per line, the
# emoji as pictures after the last word. Fully visible from frame 0 (no fade). The labels and the letters are drawn by
# libass, the emoji by ffmpeg (render.py); both take their places from `hook_layout`, and so does hook_place.py.

HOOK_START_S = 0.0
HOOK_END_S = 2.4


def hook_window(first_segment_duration: float) -> Span:
    """When the opening hook text of a spoken clip is on screen (only with the old info card)."""
    return HOOK_START_S, round(min(HOOK_END_S, first_segment_duration - 0.1), 2)


# The archetypes of the writer. They rotate the wording; the look is the same for all.
HOOK_LOOKS = frozenset({"curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock"})
HOOK_FONT, HOOK_FONT_FILE = "Archivo Black", "ArchivoBlack-Regular.ttf"
HOOK_SIZE = 84                  # the usual size (ASS font size)
HOOK_CENTER_Y = 365             # 0.19 of the height (HS15: 0.18 to 0.20)
HOOK_MAX_W = 960                # widest label
HOOK_SMALLEST = 0.75            # two lines may shrink to this share of the usual size, then there are three
HOOK_THREE = 0.655              # three labels are as high as two of the usual size
ASS_EM = 1000.0 / 1347.0        # em as a share of the ASS font size (Archivo Black: ascent 1035, descent 312)
LABEL_H, LABEL_PAD, LABEL_R = 1.32, 0.42, 0.26      # of the em: height, room left and right, radius of the corners
EMOJI_W, EMOJI_GAP, EMOJI_NEXT = 1.10, 0.24, 0.08   # of the em: size, room after the last word and between two
_AVG_ADVANCE_100 = 66.0         # average advance at size 100, for when PIL is missing

_font_cache: dict = {}


def _line_w100(line: str, file: str = HOOK_FONT_FILE) -> float:
    """Width in pixels of `line` at 100 pixels per em."""
    try:
        font = _font_cache.get(file)
        if font is None:
            from PIL import ImageFont

            from ..captions.ass import FONTS_DIR

            font = _font_cache[file] = ImageFont.truetype(str(FONTS_DIR / file), 100)
        return float(font.getlength(line))
    except Exception:  # noqa: BLE001 - no Pillow or no font file: a close average
        return _AVG_ADVANCE_100 * len(line)


def _split(words: list[str], rows: int, tail: float) -> list[str]:
    """The split of `words` into `rows` lines with the narrowest widest line. `tail`: what the emoji add to the last line."""
    if rows <= 1 or len(words) < 2:
        return [" ".join(words)]
    best, best_w = [" ".join(words)], float("inf")
    for k in range(1, len(words) - (rows - 2)):
        lines = [" ".join(words[:k]), *_split(words[k:], rows - 1, tail)]
        w = max(*(_line_w100(x) for x in lines[:-1]), _line_w100(lines[-1]) + tail)
        if w < best_w:
            best, best_w = lines, w
    return best


def hook_layout(text: str, center_y: int = HOOK_CENTER_Y, size: int | None = None, rows: int | None = None,
                emoji: int = 0) -> dict:
    """Lines, font size, labels and places of the emoji (`emoji`: how many) of one headline. `size` and `rows` are given when
    the usual ones do not fit (hook_place.py)."""
    words = text.split()
    tail = (EMOJI_GAP + emoji * EMOJI_W + (emoji - 1) * EMOJI_NEXT) * 100.0 if emoji else 0.0

    def width(lines: list[str], fs: float) -> float:
        w100 = max([_line_w100(x) for x in lines[:-1]] + [_line_w100(lines[-1]) + tail])
        return (w100 / 100.0 + 2 * LABEL_PAD) * ASS_EM * fs

    def largest(lines: list[str], top: float) -> float:
        return min(top, HOOK_MAX_W / width(lines, 1.0))

    options = {n: _split(words, n, tail) for n in ((1, 2, 3) if rows is None else (rows,))}
    if size:
        lines = next((x for x in options.values() if width(x, size) <= HOOK_MAX_W), list(options.values())[-1])
        fs = min(float(size), largest(lines, size))
    elif rows is not None:
        lines = options[rows]
        fs = largest(lines, HOOK_SIZE * (HOOK_THREE if len(lines) > 2 else 1.0))
    else:
        lines = options[1]
        fs = float(HOOK_SIZE)
        if width(lines, fs) > HOOK_MAX_W and len(words) > 1:
            lines = options[2]
            fs = largest(lines, HOOK_SIZE)
            if fs < HOOK_SMALLEST * HOOK_SIZE and len(words) > 2:
                lines = options[3]
                fs = largest(lines, HOOK_SIZE * HOOK_THREE)
        else:
            fs = largest(lines, HOOK_SIZE)
    fs = max(1, int(fs))
    em = ASS_EM * fs
    high = int(round(LABEL_H * em))
    top = int(round(center_y - high * len(lines) / 2))
    cx = PLAY_RES_X // 2
    labels, places, pictures = [], [], []
    for n, line in enumerate(lines):
        text_w = _line_w100(line) / 100.0 * em
        more = tail / 100.0 * em if n == len(lines) - 1 else 0.0
        half = int(round((text_w + more) / 2 + LABEL_PAD * em))
        y0 = top + n * high
        labels.append((cx - half, y0, cx + half, y0 + high))
        places.append((int(round(cx - more / 2)), y0 + high // 2))
        if more:
            s = int(round(EMOJI_W * em))
            x = cx - (text_w + more) / 2 + text_w + EMOJI_GAP * em
            pictures = [(int(round(x + k * (EMOJI_W + EMOJI_NEXT) * em)), y0 + (high - s) // 2, s) for k in range(emoji)]
    x0, x1 = min(b[0] for b in labels), max(b[2] for b in labels)
    return {
        "lines": lines, "size": fs, "w": x1 - x0, "h": high * len(lines), "cx": cx, "cy": center_y, "top": top,
        "bottom": top + high * len(lines), "labels": labels, "places": places, "emoji": pictures,
    }


def layout_of(hook: dict) -> dict:
    """`hook_layout` of a planned headline overlay, with the place it was given."""
    return hook_layout(str(hook["text"]).strip(), int(hook.get("center_y") or HOOK_CENTER_Y), hook.get("size"), hook.get("rows"),
                       len(hook.get("emoji") or []))


def hook_style_lines(archetype: str) -> list[str]:
    return [
        f"Style: Hook_{archetype},{HOOK_FONT},{HOOK_SIZE},&H00000000,&H00000000,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1",
        "Style: HookBox,Inter,20,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1",
    ]


def hook_dialogue(
    text: str, archetype: str, start: float, end: float, center_y: int = HOOK_CENTER_Y,
    size: int | None = None, rows: int | None = None, emoji: int = 0, *,
    mask: bool = True, mask_swears: bool = True, keep_exact: Sequence[str] = (),
) -> list[str]:
    text = text.strip()
    if not text or archetype not in HOOK_LOOKS:
        return []
    if mask:
        text = mild_words.mask_text(text, mask_swears=mask_swears, keep_exact=keep_exact)
    geo = hook_layout(text, center_y, size, rows, emoji)
    t0, t1 = _fmt_time(start), _fmt_time(end)
    radius = int(round(LABEL_R * ASS_EM * geo["size"]))
    boxes = [
        f"Dialogue: 3,{t0},{t1},HookBox,,0,0,0,{{\\an7\\pos({x0},{y0})\\bord0\\shad0\\p1}}"
        f"{_rounded_rect(x1 - x0, y1 - y0, radius)}{{\\p0}}\n" for x0, y0, x1, y1 in geo["labels"]
    ]
    letters = [
        f"Dialogue: 4,{t0},{t1},Hook_{archetype},,0,0,0,{{\\an5\\pos({x},{y})\\fs{geo['size']}}}{_esc(line)}\n"
        for line, (x, y) in zip(geo["lines"], geo["places"])
    ]
    return boxes + letters


# ---------------------------------------------------------------------------
# Track label for music clips: a small persistent "Artist · Song" chip for the whole
# clip. Top left under the platform top bar (y 200 to 290 of 1920: not in the top 8%,
# which ends at 154), clear of the hook text (centre y 800) and the captions (bottom).

TRACK_SIZE = 36
TRACK_CHAR_W = 0.6
TRACK_CENTER_Y = 545
TRACK_X = 60
TRACK_PAD_X = 26
TRACK_PAD_Y = 16


def track_style_lines() -> list[str]:
    return [
        f"Style: Track,Inter,{TRACK_SIZE},&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,0,0,4,0,0,0,1",
        "Style: TrackBox,Inter,20,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1",
    ]


def track_dialogue(
    text: str, start: float, end: float, *,
    mask: bool = True, mask_swears: bool = True, keep_exact: Sequence[str] = (),
) -> tuple[list[str], dict]:
    """(Dialogue lines, geometry) of the persistent track label. Empty text gives no lines."""
    text = text.strip()
    if not text:
        return [], {}
    if mask:
        text = mild_words.mask_text(text, mask_swears=mask_swears, keep_exact=keep_exact)
    max_chars = max(10, int((SAFE_WIDTH - 2 * TRACK_PAD_X) / (TRACK_SIZE * TRACK_CHAR_W)))
    lines = textwrap.wrap(text, width=max_chars, break_long_words=False) or [text]
    tw = int(max(len(x) for x in lines) * TRACK_SIZE * TRACK_CHAR_W)
    bw = min(SAFE_WIDTH, tw + 2 * TRACK_PAD_X)
    bh = int(len(lines) * TRACK_SIZE * 1.2) + 2 * TRACK_PAD_Y
    cy = TRACK_CENTER_Y
    t0, t1 = _fmt_time(start), _fmt_time(end)
    body = "\\N".join(_esc(x) for x in lines)
    out = [
        f"Dialogue: 2,{t0},{t1},TrackBox,,0,0,0,"
        f"{{\\an7\\pos({TRACK_X},{cy - bh // 2})\\1c&H00141414&\\1a&H50&\\bord0\\shad0\\p1}}"
        f"{_rounded_rect(bw, bh, 18)}{{\\p0}}\n",
        f"Dialogue: 3,{t0},{t1},Track,,0,0,0,{{\\an4\\pos({TRACK_X + TRACK_PAD_X},{cy})}}{body}\n",
    ]
    return out, {"x": TRACK_X, "y": cy - bh // 2, "w": bw, "h": bh, "lines": len(lines)}
