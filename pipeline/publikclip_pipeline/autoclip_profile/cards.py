"""Context card as ASS (SPEC 3c): a boxed text card on screen for 2 to 3 s, right after the hook text.

Drawn with libass vector drawings plus text in the SAME .ass file the captions
use, so it costs no extra ffmpeg pass and no extra font. The card sits in the
upper third (y about 300 to 560 of 1920), clear of the platform top bar and of
the bottom captions. Four looks rotate (see rotation.py): banner, sticky, chip,
headline.
"""

from __future__ import annotations

import textwrap
from dataclasses import dataclass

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
    center_y: int | None = None,
) -> tuple[list[str], dict]:
    """(Dialogue lines, geometry) for one card. Empty text gives no lines. `min_top` moves the
    card down when its top edge would sit above that y (used to clear the hook text)."""
    text = text.strip()
    if not text:
        return [], {}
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


def credit_style_line() -> str:
    return (
        "Style: Credit,Inter,34,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,2,0,1,48,48,380,1"
    )


def credit_dialogue(text: str, start: float, end: float) -> str:
    return f"Dialogue: 1,{_fmt_time(start)},{_fmt_time(end)},Credit,,0,0,0,{{\\alpha&H30&}}{_esc(text)}\n"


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
# Hook text overlay on frame 0 (faceless.md R1, R3): on screen for HOOK_END_S then cleared
# (music clips hold it for the whole clip as the headline). Looks differ per archetype so the
# five do not read as one template.
#
# Viral round 1, R4: fully visible from frame 0 (no fade), in the top third (centre y 15 to 35
# percent of the frame), and sized so the text spans HOOK_TARGET_W of the frame width, in one
# line or two. libass draws Anton at about ASS_EM of the font size, so the size is derived from
# the measured line width instead of a per-character guess.

HOOK_START_S = 0.0
HOOK_END_S = 2.4


def hook_window(first_segment_duration: float) -> Span:
    """When the opening hook text of a spoken clip is on screen."""
    return HOOK_START_S, round(min(HOOK_END_S, first_segment_duration - 0.1), 2)



HOOK_LOOKS = {
    # archetype: (text colour, outline colour, box colour or None) — clean viral typography, no opaque boxes
    "curiosity_gap": ("&H00FFFFFF", "&H00000000", None),
    "bold_claim": ("&H0000E8FF", "&H00000000", None),
    "relatable_pain": ("&H00FFFFFF", "&H00000000", None),
    "pattern_interrupt": ("&H0000E8FF", "&H00000000", None),
    "visual_shock": ("&H00FFFFFF", "&H00000000", None),
}
HOOK_SIZE = 90                  # style default; every hook line sets its own size with \fs
HOOK_CENTER_Y = 320             # 16.7 percent of 1920, sits in top header zone above faces (inside 15..35%)
HOOK_TARGET_W = 0.675           # text box width as a share of the frame, inside 0.60 to 0.75
HOOK_MIN_SIZE, HOOK_MAX_SIZE = 70, 230
HOOK_ONE_LINE_MIN_SIZE = 130    # a single line must still come out at least this large
ASS_EM = 0.578                  # rendered em as a share of the ASS font size (Anton, libass)
ASS_LINE_PITCH = 1.0            # line pitch, times the font size
ASS_CAP_H = 0.50                # cap height, times the font size
_AVG_ADVANCE_100 = 41.0         # Anton caps, average advance at size 100, for when PIL is missing

_font_cache: dict = {}


def _line_w100(line: str) -> float:
    """Width in pixels of `line` in Anton at size 100 (before the libass scale)."""
    try:
        font = _font_cache.get("anton")
        if font is None:
            from PIL import ImageFont

            from ..captions.ass import FONTS_DIR

            font = _font_cache["anton"] = ImageFont.truetype(str(FONTS_DIR / "Anton-Regular.ttf"), 100)
        return float(font.getlength(line))
    except Exception:  # noqa: BLE001 - no Pillow or no font file: a close average
        return _AVG_ADVANCE_100 * len(line)


def _split_two(words: list[str]) -> list[str]:
    """The split of `words` into two lines with the narrowest widest line."""
    best, best_w = [" ".join(words)], _line_w100(" ".join(words))
    for k in range(1, len(words)):
        a, b = " ".join(words[:k]), " ".join(words[k:])
        w = max(_line_w100(a), _line_w100(b))
        if len(best) == 1 or w < best_w:
            best, best_w = [a, b], w
    return best


def hook_layout(text: str, center_y: int = HOOK_CENTER_Y) -> dict:
    """Lines, font size and box geometry of one hook text (uppercase, one or two lines)."""
    t = text.strip().upper()
    words = t.split()
    target = HOOK_TARGET_W * PLAY_RES_X

    def size_for(lines: list[str]) -> int:
        w100 = max(_line_w100(x) for x in lines) * ASS_EM / 100.0
        return int(max(HOOK_MIN_SIZE, min(HOOK_MAX_SIZE, target / max(w100, 1e-6))))

    lines = [t]
    size = size_for(lines)
    if len(words) > 1 and size < HOOK_ONE_LINE_MIN_SIZE:
        two = _split_two(words)
        if len(two) == 2:
            lines, size = two, size_for(two)
    w = int(max(_line_w100(x) for x in lines) * ASS_EM * size / 100.0)
    h = int(size * ASS_CAP_H + (len(lines) - 1) * size * ASS_LINE_PITCH)
    return {
        "lines": lines, "size": size, "w": w, "h": h, "cx": PLAY_RES_X // 2, "cy": center_y,
        "top": center_y - h // 2, "bottom": center_y + h // 2,
    }


def hook_style_lines(archetype: str) -> list[str]:
    text_c, outline_c, _ = HOOK_LOOKS[archetype]
    return [
        f"Style: Hook_{archetype},Anton,{HOOK_SIZE},{text_c},{text_c},{outline_c},&H96000000,0,0,0,0,100,100,0,0,1,7,3,5,0,0,0,1",
        "Style: HookBox,Inter,20,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1",
    ]


def hook_dialogue(
    text: str, archetype: str, start: float, end: float, center_y: int = HOOK_CENTER_Y
) -> list[str]:
    text = text.strip()
    if not text or archetype not in HOOK_LOOKS:
        return []
    geo = hook_layout(text, center_y)
    t0, t1 = _fmt_time(start), _fmt_time(end)
    out: list[str] = []
    _, _, box = HOOK_LOOKS[archetype]
    cx, cy = geo["cx"], geo["cy"]
    size = geo["size"]
    if box:
        bw = min(PLAY_RES_X - 20, geo["w"] + 80)
        bh = geo["h"] + int(size * 0.6)
        out.append(
            f"Dialogue: 2,{t0},{t1},HookBox,,0,0,0,"
            f"{{\\an7\\pos({cx - bw // 2},{cy - bh // 2})\\1c{box}\\1a&H10\\bord0\\shad0\\p1}}"
            f"{_rounded_rect(bw, bh, 18)}{{\\p0}}\n"
        )
    opt_cy = cy + int(round(size * 0.06))  # optical cap-height centre compensation for Anton uppercase
    if len(geo["lines"]) == 2:
        # Tight stacked viral headline leading (~0.62x em) keeps 2-line hooks cohesive
        # as a single top-header block centered around HOOK_CENTER_Y=320 (16.7% of 1920).
        half_step = int(round(size * 0.31))
        for line_idx, line in enumerate(geo["lines"]):
            ly = opt_cy - half_step if line_idx == 0 else opt_cy + half_step
            out.append(
                f"Dialogue: 4,{t0},{t1},Hook_{archetype},,0,0,0,"
                f"{{\\an5\\pos({cx},{ly})\\fs{size}}}{_esc(line)}\n"
            )
    else:
        body = "\\N".join(_esc(line) for line in geo["lines"])
        out.append(f"Dialogue: 4,{t0},{t1},Hook_{archetype},,0,0,0,{{\\an5\\pos({cx},{opt_cy})\\fs{size}}}{body}\n")
    return out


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


def track_dialogue(text: str, start: float, end: float) -> tuple[list[str], dict]:
    """(Dialogue lines, geometry) of the persistent track label. Empty text gives no lines."""
    text = text.strip()
    if not text:
        return [], {}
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
