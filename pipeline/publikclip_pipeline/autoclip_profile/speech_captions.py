"""The captions of a clip (docs/INVARIANTS.md, HS12): one or two words at a time, coloured by speaker, never on the eyes or
the mouth of a face.

Times are seconds of the finished clip. Pure functions, no randomness (HS8)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from math import ceil
import re
import struct

from .. import mild_words
from ..camera import layouts
from ..captions import ass as ass_mod
from ..captions.ass import PLAY_RES_X, Preset
from . import places
from .accents import Box
from .hook_place import eyes

# The one look of the house: heavy condensed white capitals with a black edge.
HOUSE = Preset(
    name="house", font="Anton", font_file="Anton-Regular.ttf", size=156,
    primary="&H00FFFFFF", active="&H00FFFFFF", emphasis="&H00FFFFFF",
    outline_color="&H00000000", outline=9, shadow=3, bold=False, uppercase=True, margin_v=440, pop=True,
    event_tag_color="&H0000E5FF", max_words=2,
)
OTHER_SPEAKER = "&H0000E5FF"          # yellow
SHARE_GAP_S = 0.35                    # two words share a caption only when they are closer than this
STAY_S = 0.25                         # a caption stays at most this long after its last word
SHORTEST_S = 0.04
TOP, BOTTOM = places.CAPTIONS         # the captions stand wholly between these (HS15)
WIDE_TOP, WIDE_BOTTOM = 960, places.BOTTOM      # and between these when there is no free height
USUAL = 1414
MAX_W = 812                           # clear of the buttons of the apps on the right
MOUTH_Y, MOUTH_X = (0.62, 0.92), 0.6  # of a face box
CHIN_Y = (0.92, 1.0)
FACE_CLEAR = 8
CLEAR = 14                            # to the headline, a required text and the like
STEP = 4

_ENDS_SENTENCE = re.compile(r"[.!?\u2026][\"'\u201d\u2019)\]]*$")
_ENDS_PART = re.compile(r"[,;:\u2014\u2013-][\"'\u201d\u2019)\]]*$")
_TRIM = re.compile(r"^[\"\u201c\u201d(\[]+|[\"\u201c\u201d)\],.;:\u2026\u2014\u2013-]+$")


@dataclass(frozen=True)
class Caption:
    words: tuple[dict, ...]           # {text, start, end, speaker, emphasized}
    start: float
    end: float
    color: str | None                 # None: the colours of the preset
    half_w: float
    size: int
    up: float                         # so far the drawn letters reach above the height of the caption (a `center_y`),
    low: float                        # and so far below, with edge and shadow


@dataclass(frozen=True)
class Shot:
    start: float
    end: float
    center_y: int
    level: int = 1                    # 1: in the usual strip, clear of eyes, mouth and chin; 2: clear of them higher or lower;
                                      # 3: clear of eyes and mouth only; 4: nowhere clear, the usual height


def look_of(preset_name: str | None, pinned: bool) -> Preset:
    """A pinned preset keeps its letters and colours; everything else is the look of the house."""
    return ass_mod.PRESETS.get(preset_name or "", HOUSE) if pinned else HOUSE


@dataclass(frozen=True)
class _Font:
    letters: object                   # Pillow font, 1000 pixels per em
    em: float                         # em as a share of the ASS font size
    base: float                       # baseline below the top of the line, as a share of the ASS font size
    capital: float                    # height of a capital, in em


@lru_cache(maxsize=8)
def _font(file: str) -> _Font:
    """The font as libass uses it: the ASS font size is usWinAscent + usWinDescent of the table OS/2. (Pillow gives the numbers
    of the table hhea, which are others in Anton and in Archivo Black.)"""
    from PIL import ImageFont

    data = (ass_mod.FONTS_DIR / file).read_bytes()
    count = struct.unpack(">H", data[4:6])[0]
    tables = {data[i : i + 4]: struct.unpack(">I", data[i + 8 : i + 12])[0] for i in range(12, 12 + 16 * count, 16)}
    per_em = struct.unpack(">H", data[tables[b"head"] + 18 :][:2])[0]
    ascent, descent = struct.unpack(">HH", data[tables[b"OS/2"] + 74 :][:4])
    letters = ImageFont.truetype(str(ass_mod.FONTS_DIR / file), 1000)
    return _Font(letters, per_em / (ascent + descent), ascent / (ascent + descent), -letters.getbbox("H", anchor="ls")[1] / 1000)


def text_width(text: str, look: Preset, size: float) -> float:
    """Pixels from the first letter to the last, without the edge."""
    try:
        font = _font(look.font_file)
        return float(font.letters.getlength(text)) / 1000 * font.em * size
    except Exception:  # noqa: BLE001 - no Pillow or no font file: a wide guess
        return 0.6 * size * len(text)


def _edge(look: Preset) -> int:
    return look.outline + look.shadow


def _reach(text: str, look: Preset, size: float) -> tuple[float, float]:
    """How far the drawn letters reach above and below the height of the caption, which is the middle of a capital."""
    try:
        font = _font(look.font_file)
        _, top, _, bottom = font.letters.getbbox(text, anchor="ls")
        em = font.em * size
        up, low = -top / 1000 * em - font.capital * em / 2, bottom / 1000 * em + font.capital * em / 2
    except Exception:  # noqa: BLE001 - the whole line
        up = low = 0.8 * size
    return ceil(up) + look.outline + 1, ceil(low) + _edge(look) + 1        # 1: whole pixels and soft edges


def _line_middle(look: Preset, size: float) -> float:
    """How far the middle of the line, where libass puts the text (\\an5), is below the middle of a capital."""
    try:
        font = _font(look.font_file)
        return size * (font.em * font.capital / 2 + 0.5 - font.base)
    except Exception:  # noqa: BLE001
        return 0.0


def box(c: Caption, center_y: float) -> Box:
    """The pixels that a caption covers at this height, with edge and shadow. While it pops in it is smaller."""
    return PLAY_RES_X / 2 - c.half_w, center_y - c.up, PLAY_RES_X / 2 + c.half_w, center_y + c.low


def span(captions: Sequence[Caption], shots: Sequence[Shot]) -> tuple[float, float]:
    """The highest and the lowest pixel row that the captions of a clip can cover."""
    return (min(s.center_y for s in shots) - max((c.up for c in captions), default=0.0),
            max(s.center_y for s in shots) + max((c.low for c in captions), default=0.0))


def shown_text(word: dict, look: Preset) -> str:
    text = _TRIM.sub("", str(word["text"]).strip()) or str(word["text"]).strip()
    return text.upper() if look.uppercase or (look.uppercase_emphasis and word.get("emphasized")) else text


def _speakers(words: Sequence[dict]) -> list:
    """Who says each word; a word without a name belongs to the one before it. All None when nobody knows."""
    out, last = [], None
    for w in words:
        last = w.get("speaker") if w.get("speaker") is not None else last
        out.append(last)
    first = next((s for s in out if s is not None), None)
    return [first if s is None else s for s in out]


def chunk(
    words: Sequence[dict], look: Preset = HOUSE, total: float | None = None, colored: bool = True, *,
    mask: bool = True, mask_swears: bool = True, keep_exact: Sequence[str] = (),
) -> list[Caption]:
    """The captions of the finished cut, in the order the words are spoken. `words`: {text, start, end} and, when known,
    `speaker`, `part` (segment of the clip) and `emphasized`."""
    clean = []
    for w in words:
        text = ass_mod.strip_asr_noise(str(w["text"]))
        if text:
            clean.append({**w, "text": text, "start": float(w["start"]), "end": float(w["end"])})
    clean.sort(key=lambda w: w["start"])
    if mask and clean:
        clean = mild_words.mask_words(clean, mask_swears=mask_swears, keep_exact=keep_exact)
    for before, w in zip(clean, clean[1:]):       # two words never start at once
        w["start"] = max(w["start"], before["start"] + SHORTEST_S)
        w["end"] = max(w["end"], w["start"] + SHORTEST_S)
    who = _speakers(clean)
    first = who[0] if who else None

    def width(group: Sequence[dict]) -> float:
        return text_width(" ".join(shown_text(w, look) for w in group), look, look.size)

    groups: list[tuple[list[dict], object]] = []
    i = 0
    while i < len(clean):
        group = [clean[i]]
        if i + 1 < len(clean):
            a, b = clean[i], clean[i + 1]
            if (b["start"] - a["end"] < SHARE_GAP_S and who[i] == who[i + 1] and a.get("part") == b.get("part")
                    and not _ENDS_SENTENCE.search(a["text"]) and not _ENDS_PART.search(a["text"])
                    and width([a, b]) + 2 * _edge(look) + 4 <= MAX_W):
                group.append(b)
        groups.append((group, who[i]))
        i += len(group)
    out: list[Caption] = []
    for k, (group, speaker) in enumerate(groups):
        start, spoken = group[0]["start"], max(w["end"] for w in group)
        limit = groups[k + 1][0][0]["start"] if k + 1 < len(groups) else float("inf")
        if total is not None:
            limit = min(limit, total)
        end = min(limit, spoken + STAY_S)
        if end <= start:
            continue
        w = width(group)
        side = _edge(look) + 2                 # 2: libass sets each letter on a whole pixel, and soft edges
        room = MAX_W - 2 * side
        size = look.size if w <= room else int(look.size * room / w)
        half = w * size / look.size / 2 + side
        color = None if not colored else look.primary if speaker == first else OTHER_SPEAKER
        out.append(Caption(tuple(group), round(start, 3), round(end, 3), color, half, size,
                           *_reach(" ".join(shown_text(w, look) for w in group), look, size)))
    return out


# --- where they stand -------------------------------------------------------------------------------------------------


def mouth(f: Box) -> Box:
    w, h = f[2] - f[0], f[3] - f[1]
    side = (1.0 - MOUTH_X) / 2 * w
    return f[0] + side, f[1] + MOUTH_Y[0] * h, f[2] - side, f[1] + MOUTH_Y[1] * h


def chin(f: Box) -> Box:
    x1, _, x2, _ = mouth(f)
    return x1, f[1] + CHIN_Y[0] * (f[3] - f[1]), x2, f[1] + CHIN_Y[1] * (f[3] - f[1])


def _seen(frame: Sequence[Box], layout: str, parts=(eyes, mouth)) -> list[Box]:
    """These parts of the faces of one frame, as far as the picture shows them."""
    top, tall = layouts.picture(layout)
    out = []
    for f in frame:
        for part in parts:
            x1, y1, x2, y2 = part(f)
            y1, y2 = max(y1, float(top)), min(y2, float(top + tall))
            if y2 > y1 and x2 > 0 and x1 < PLAY_RES_X:
                out.append((x1, y1, x2, y2))
    return out


def _free(blocked: Sequence[tuple[float, float]], low: float, high: float, usual: float) -> int | None:
    """The height nearest to `usual` between `low` and `high` that lies in none of the open intervals."""
    ok = [y for y in (int(usual), *range(int(-(-low // 1)), int(high) + 1, STEP), int(high))
          if low <= y <= high and not any(a < y < b for a, b in blocked)]
    return min(ok, key=lambda y: (abs(y - usual), y)) if ok else None


def place(
    captions: Sequence[Caption], cuts: Sequence[float], total: float, faces: Sequence[Sequence[Box]] | None, fps: float,
    layout: str, look: Preset = HOUSE, taken: Sequence[Box] = (), last_resort: bool = False,
) -> list[Shot] | None:
    """The height of the captions in every shot (HS12, HS15), or None when a shot has none in the usual strip and the clip can
    still take another layout. `cuts`: when the picture cuts; `faces`: the face boxes of every frame; `taken`: headline, required and
    burned-in text. `last_resort`: the best there is instead of None."""
    up, down = max((c.up for c in captions), default=0.0), max((c.low for c in captions), default=0.0)
    usual = min(USUAL, BOTTOM - down)
    bounds = [0.0, *sorted({round(c, 4) for c in cuts if 0.0 < c < total}), total]
    spans = list(zip(bounds, bounds[1:]))

    def blocked(parts) -> list[set[tuple[float, float]]]:
        """For every shot the heights at which a caption lies on `taken` or on one of these parts of a face."""
        per_shot: list[set[tuple[float, float]]] = [set() for _ in spans]
        for c in captions:
            x1, x2 = PLAY_RES_X / 2 - c.half_w, PLAY_RES_X / 2 + c.half_w
            for n, (a, b) in enumerate(spans):
                if c.end <= a or c.start >= b:
                    continue
                for t in taken:
                    if t[0] < x2 + CLEAR and t[2] > x1 - CLEAR:
                        per_shot[n].add((t[1] - c.low - CLEAR, t[3] + c.up + CLEAR))
                if not faces:
                    continue
                f0, f1 = int(max(a, c.start) * fps), int(min(b, c.end) * fps)
                for f in range(max(0, f0), min(len(faces) - 1, f1) + 1):
                    if not a - 1e-6 <= f / fps < b:   # a frame of the next shot
                        continue
                    for m in _seen(faces[f], layout, parts):
                        if m[0] < x2 + FACE_CLEAR and m[2] > x1 - FACE_CLEAR:
                            per_shot[n].add((round(m[1] - c.low - FACE_CLEAR), round(m[3] + c.up + FACE_CLEAR)))
        return per_shot

    clear = blocked((eyes, mouth, chin))
    same = _free([x for shot in clear for x in shot], TOP + up, BOTTOM - down, usual)
    if same is not None:     # no jumps between the shots of a clip
        return [Shot(0.0, total, same)]
    loose = None
    out = []
    for n, (a, b) in enumerate(spans):
        y, level = _free(list(clear[n]), TOP + up, BOTTOM - down, usual), 1
        if y is None and layout != layouts.BANDS and not last_resort:
            return None
        if y is None:
            y, level = _free(list(clear[n]), WIDE_TOP + up, WIDE_BOTTOM - down, usual), 2
        if y is None:
            loose = loose or blocked((eyes, mouth))
            y, level = _free(list(loose[n]), WIDE_TOP + up, WIDE_BOTTOM - down, usual), 3
        out.append(Shot(a, b, int(usual), 4) if y is None else Shot(a, b, y, level))
    return out


def heights(caption: Caption, shots: Sequence[Shot]) -> list[tuple[float, float, int]]:
    """(from, to, centre) for a caption; more than one only where the picture cuts under it."""
    out: list[tuple[float, float, int]] = []
    for s in shots:
        a, b = max(caption.start, s.start), min(caption.end, s.end)
        if b <= a:
            continue
        if out and out[-1][2] == s.center_y:
            out[-1] = (out[-1][0], b, s.center_y)
        else:
            out.append((a, b, s.center_y))
    if out:
        out[-1] = (out[-1][0], caption.end, out[-1][2])
    return out or [(caption.start, caption.end, shots[-1].center_y if shots else USUAL)]


def on_part_s(part, captions: Sequence[Caption], shots: Sequence[Shot], faces: Sequence[Sequence[Box]] | None, fps: float,
               layout: str) -> float:
    """For how long a caption lies on this part (`eyes`, `mouth`) of a face in the picture."""
    hit = set()
    for c in captions:
        for a, b, y in heights(c, shots):
            at = box(c, y)
            for f in range(int(-(-(a * fps - 1e-6) // 1)), int(b * fps - 1e-6) + 1):
                if faces and f < len(faces) and any(
                        m[0] < at[2] and m[2] > at[0] and m[1] < at[3] and m[3] > at[1] for m in _seen(faces[f], layout, (part,))):
                    hit.add(f)
    return round(len(hit) / fps, 3)


# --- how they are drawn -----------------------------------------------------------------------------------------------


def _letters(
    c: Caption, look: Preset, *, mask: bool = True, mask_swears: bool = True, keep_exact: Sequence[str] = (),
) -> str:
    words = mild_words.mask_words(c.words, mask_swears=mask_swears, keep_exact=keep_exact) if mask else c.words
    if c.color is not None:
        line = " ".join(shown_text(w, look) for w in words)
        if mask:
            line = mild_words.mask_text(line, mask_swears=mask_swears, keep_exact=keep_exact)
        return f"{{\\c{c.color}}}" + ass_mod._esc(line)  # noqa: SLF001
    parts = []
    for n, w in enumerate(words):
        plain = look.emphasis if w.get("emphasized") else look.primary
        tags = f"\\c{look.active}" if n == 0 else f"\\c{plain}"
        if len(words) > 1:
            at = max(0, int(round((words[1]["start"] - c.start) * 1000)))
            tags += f"\\t({at},{at + 1},\\c{plain if n == 0 else look.active})"
        shown = shown_text(w, look)
        if mask:
            shown = mild_words.mask_text(shown, mask_swears=mask_swears, keep_exact=keep_exact)
        parts.append(f"{{{tags}}}{ass_mod._esc(shown)}")  # noqa: SLF001
    return " ".join(parts)


def dialogues(
    captions: Sequence[Caption], shots: Sequence[Shot], look: Preset = HOUSE, *,
    mask: bool = True, mask_swears: bool = True, keep_exact: Sequence[str] = (),
) -> list[str]:
    """One ASS line per caption; it jumps to the height of the next shot with the very cut."""
    x = PLAY_RES_X // 2
    out = []
    for c in captions:
        at, down = heights(c, shots), _line_middle(look, c.size)
        groups = [at] if len(at) <= 2 else [[h] for h in at]
        for n, part in enumerate(groups):
            a, b = part[0][0], part[-1][1]
            if len(part) == 1:
                pos = f"\\pos({x},{part[0][2] + down:.1f})"
            else:
                jump = max(1, int((part[1][0] - a) * 1000) - 4)
                pos = f"\\move({x},{part[0][2] + down:.1f},{x},{part[1][2] + down:.1f},{jump},{jump + 1})"
            size = f"\\fs{c.size}" if c.size != look.size else ""
            pop = "\\fscx84\\fscy84\\t(0,80,\\fscx100\\fscy100)" if look.pop and n == 0 else ""
            out.append(f"Dialogue: 0,{ass_mod._fmt_time(a)},{ass_mod._fmt_time(b)},Cap,,0,0,0,"  # noqa: SLF001
                       f"{{\\an5{pos}{size}{pop}}}{_letters(c, look, mask=mask, mask_swears=mask_swears, keep_exact=keep_exact)}\n")
    return out
