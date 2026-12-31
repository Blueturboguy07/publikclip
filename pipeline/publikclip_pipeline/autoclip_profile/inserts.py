"""The large pictures of a clip (docs/INVARIANTS.md, HS7, HS14): for a moment the clip cuts from the talk to a flag or a
photograph of the thing that is named. Which ones and when, what became of every named thing, and how they are drawn.

The plan needs only words and times, no faces, and holds no randomness (HS8)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
import math
import re
from pathlib import Path
import subprocess

from ..camera import layouts
from ..render import ffmpeg_bin
from . import accents, flags, photos, retention

LONG_S, SHORT_S = 2.0, 1.5
FIRST_S = 1.5              # the sound of the headline is at 0, two sounds are 1.5 s apart (HS6)
BETWEEN_S = 4.0            # from start to start
PER_S = 8.0                # at most one in so many seconds of the clip
END_CLEAR_S = 0.5          # without a known punch line
OTHER_CLEAR_S = 0.1        # gone so long before another thing of its kind is named (HS14)
FLASH_S = 0.3              # the talk does not come back for less than this before its next cut
GROW = 0.06                # a photograph grows by this share while it shows

SENSITIVE = "sensitive subject"
TOO_EARLY = "in the first 1.5 s"
PUNCH = "the punch line"
OTHER = "another place or thing is named (HS14)"
AGAIN = "already shown"
TOO_CLOSE = "too close to another picture"
OWN_CAPTIONS = "the captions of the source would be hidden"
BROKEN = "the file cannot be used"
NO_LITERAL_CONTEXT = "no verified literal meaning in this line"


@dataclass(frozen=True)
class Named:
    """A named thing and what became of it. `picture`: the insert it has or could have."""
    word: str
    start: float
    thing: str
    reason: str = ""
    picture: accents.Graphic | None = None

    def to_json(self) -> dict:
        return {"word": self.word, "start_s": round(self.start, 3), "thing": self.thing,
                "result": "refused" if self.reason else "shown", "reason": self.reason}


def pictures(plan: Sequence[Named]) -> list[accents.Graphic]:
    return [n.picture for n in plan if n.picture is not None and not n.reason]


def refuse(plan: Sequence[Named], reason: str, only: set[str] | None = None) -> list[Named]:
    """The same plan without its pictures, or without those of the names in `only`, for this reason."""
    return [n if n.reason or (only is not None and (n.picture is None or n.picture.name not in only)) else replace(n, reason=reason)
            for n in plan]


def file_of(g: accents.Graphic) -> str:
    """What tells the picture of an insert from all others: the file of a photograph, a flag by its name."""
    return g.file if isinstance(g, photos.Photo) else g.name


def _choice(ids: Sequence[str], used: Sequence[str]) -> int:
    """HS7: the first picture that is not in `used` (oldest first), else the one that was last shown longest ago."""
    last = {f: k for k, f in enumerate(used)}
    return min(range(len(ids)), key=lambda n: (last.get(ids[n], -1), n))


def _found(words: Sequence[dict], headline: str, about: Sequence[str], products: Sequence[str],
           used: Sequence[str] = ()) -> list[tuple[int, Named]]:
    """(index of its word, a named thing), with the picture it could have, not yet with times."""
    out: list[tuple[int, Named]] = []
    top, tall = layouts.picture(layouts.BANDS)
    box = (layouts.WIDTH // 2, top + tall // 2, layouts.WIDTH, tall)

    def photo(thing: photos.Thing, start: float, said: str, p: photos.Picture | None = None) -> photos.Photo:
        p = p or thing.pictures[_choice([p.path.name for p in thing.pictures], used)]
        return photos.Photo(f"photo_{thing.name}", p.path, start, start, *box, said, p.source, p.author, p.licence, p.path.name)

    def of_place(m: flags.Mention, start: float) -> accents.Graphic | None:
        """Its flag or a photograph of it (HS7)."""
        place = photos.places().get(m.country)
        choice: list[accents.Graphic] = [photo(place, start, m.words, p) for p in place.pictures] if place else []
        if flags.has_flag(m.country):
            choice.insert(1 if choice and flags.is_dark(m.country) else 0,
                          flags.Flag(f"flag_{m.country}", Path(m.country), start, start, *box, m.words, m.country))
        return choice[_choice([file_of(g) for g in choice], used)] if choice else None

    for m, why in flags.topics(words):
        start = round(m.start, 3)
        picture = of_place(m, start)
        out.append((m.at, Named(m.words, start, m.country.replace("_", " "), why or ("" if picture else photos.NOT_IN_SET), picture)))
    for s in photos.topics(words, headline, about, products):
        start = round(s.start, 3)
        out.append((s.at, Named(s.words, start, s.thing.name if s.thing else s.words, s.why_not,
                                photo(s.thing, start, s.words) if s.thing and not s.why_not else None)))
    return sorted(out, key=lambda n: (n[1].start, n[0]))


def may_show(text: str, headline: str = "", about: Sequence[str] = (), products: Sequence[str] = (), *,
             full: bool = False, literal_visuals: Sequence[dict] = ()) -> bool:
    """Is a place or a thing of the sets spoken of, in a clip that may have pictures?"""
    words = [{"text": t, "start": 0.0, "end": 0.0} for t in text.split()]
    return accents._spoiled(words) is not None and any(  # noqa: SLF001
        not n.reason and (not full or _literal(n, i, words, literal_visuals))
        for i, n in _found(words, headline, about, products)
    )


def _others(words: Sequence[dict], captions: Sequence, headline: str, about: Sequence[str]) -> list[tuple[bool, set[str], float, float]]:
    """HS14: (is it a place, the names that fit, from, to) of every naming, spoken or in a caption."""
    def when(first: int, last: int) -> tuple[float, float]:
        a, b = float(words[first]["start"]), float(words[last]["end"])
        seen = [c for c in captions if c.start < b and a < c.end]
        return min([a, *(c.start for c in seen)]), max([b, *(c.end for c in seen)])

    return ([(True, fits, *when(a, b)) for fits, a, b in flags.namings(words)]
            + [(False, fits, *when(a, b)) for fits, a, b in photos.namings(words, headline, about)])


def _end(start: float, stop: float, cuts: Sequence[float]) -> float:
    """When an insert ends that may not last beyond `stop`: with a cut of the talk, or clear of the next one."""
    end = min(start + LONG_S, stop)
    here = [c for c in cuts if start + SHORT_S <= c <= end]
    if here:
        return here[-1]
    soon = next((c for c in sorted(cuts) if end < c < end + FLASH_S), None)
    return end if soon is None else max(start + SHORT_S, soon - FLASH_S)


def _literal(mention: Named, at: int, words: Sequence[dict], proofs: Sequence[dict]) -> bool:
    """Require a contextual quote from the cut, at this occurrence of the name."""
    def tokens(text: str) -> list[str]:
        return re.findall(r"[^\W_]+", text.casefold())

    name = tokens(mention.word)
    near = tokens(" ".join(str(w["text"]) for w in words[max(0, at - 8):at + 13]))
    found_at = len(tokens(" ".join(str(w["text"]) for w in words[max(0, at - 8):at])))
    for proof in proofs:
        if not isinstance(proof, dict) or tokens(str(proof.get("thing", ""))) != tokens(mention.thing):
            continue
        quote = tokens(str(proof.get("quote", "")))
        if len(quote) < len(name) + 2:
            continue
        for start in range(max(0, found_at - len(quote) + len(name)), found_at + 1):
            where = found_at - start
            if quote[where:where + len(name)] == name and near[start:start + len(quote)] == quote:
                return True
    return False


def plan(words: Sequence[dict], duration: float, headline: str = "", *, about: Sequence[str] = (), products: Sequence[str] = (),
         captions: Sequence = (), punch_at: float | None = None, cuts: Sequence[float] = (), most: int | None = None,
         used: Sequence[str] = (), full: bool = False, literal_visuals: Sequence[dict] = ()) -> list[Named]:
    """Every named thing of the clip in time order, with its insert or the reason why it has none. `captions`: what is written on
    the screen, and when; `punch_at`: where the punch line starts; `cuts`: where the picture of the talk cuts; `most`: so many
    at most, if the sounds allow no more; `used`: the pictures that earlier clips of the source showed, oldest first."""
    found = _found(words, headline, about, products, used)
    if full:
        for j, (at, mention) in enumerate(found):
            if mention.reason or mention.picture is None:
                continue
            if _literal(mention, at, words, literal_visuals):
                picture = replace(mention.picture, y=layouts.HEIGHT // 2, h=layouts.HEIGHT)
                found[j] = (at, replace(mention, picture=picture))
            else:
                found[j] = (at, replace(mention, reason=NO_LITERAL_CONTEXT))
    spoiled = accents._spoiled(words)  # noqa: SLF001
    if spoiled is None:
        return refuse([n for _, n in found], SENSITIVE)
    others = _others(words, captions, headline, about)
    last = min(duration - END_CLEAR_S, duration if punch_at is None else punch_at)

    def timed(n: Named) -> Named:
        """With its times, or with what stands against it whatever else is shown."""
        if n.reason or n.picture is None:
            return n
        start, is_place = n.start, isinstance(n.picture, flags.Flag) or n.picture.name[len("photo_"):] in photos.places()
        name = n.picture.name.split("_", 1)[1]
        wrong = [a - OTHER_CLEAR_S for kind, fits, a, b in others if kind == is_place and name not in fits and b > start]
        touchy = [a for a, b in spoiled if b > start]
        if start < FIRST_S:
            return replace(n, reason=TOO_EARLY)
        for stop, why in ((min(touchy, default=duration), SENSITIVE), (last, PUNCH), (min(wrong, default=duration), OTHER)):
            if stop - start < SHORT_S - 1e-6:
                return replace(n, reason=why)
        end = _end(start, min([last, *touchy, *wrong]), cuts)
        return replace(n, picture=replace(n.picture, end=round(end, 3)))

    named = [timed(n) for _, n in found]
    limit = int(duration / PER_S + 1e-9) if most is None else min(most, int(duration / PER_S + 1e-9))
    title = [{"text": t, "start": 0.0, "end": 0.0} for t in headline.split()]
    in_title = {n.thing for _, n in _found(title, "", about, ()) if n.reason != photos.UNSURE}
    order = sorted((k for k, n in enumerate(named) if not n.reason), 
                   key=lambda k: (file_of(named[k].picture) in used, named[k].thing not in in_title, k))
    gap = BETWEEN_S
    while True:
        taken: list[int] = []
        why: dict[int, str] = {}
        for k in order:
            if any(named[k].picture.name == named[j].picture.name for j in taken):
                why[k] = AGAIN
            elif any(abs(named[k].start - named[j].start) < gap - 1e-6 for j in taken):
                why[k] = TOO_CLOSE
            else:
                taken.append(k)
        if len(taken) <= limit or gap > duration:
            break
        gap += 1.0
    if len(taken) > limit:
        why.update({k: TOO_CLOSE for k in taken[limit:]})
    return [replace(n, reason=why[k]) if k in why else n for k, n in enumerate(named)]


def most_with_sound(duration: float, hook: bool) -> int:
    """So many can have their sound (HS6)."""
    return max(0, int(duration / retention.SFX_CLIP_S_PER_CUE + 1e-9) - hook)


def hidden(t: float, graphics: Sequence[accents.Graphic]) -> bool:
    """Does an insert hide what the talk does at this moment?"""
    return any(is_insert(g) and g.start <= t < g.end for g in graphics)


def is_insert(g: accents.Graphic) -> bool:
    return isinstance(g, (flags.Flag, photos.Photo))


# --- drawing ----------------------------------------------------------------------------------------------------------


def _blurred(img, wide: int, high: int):
    """As `render.layout_filters` does it for the talk: a blurred and lit copy that fills wide x high (HS17)."""
    import cv2
    import numpy as np

    small = cv2.resize(img, (180, round(180 * high / wide)), interpolation=cv2.INTER_AREA).astype(np.float32)
    small = cv2.GaussianBlur(small, (0, 0), 9)
    luma = (small @ np.float32([0.0722, 0.7152, 0.2126]))[..., None]
    small = 255 * layouts.DARKEST + layouts.SHARE * (luma + layouts.COLOR * (small - luma))
    return cv2.resize(np.clip(small, 0, 255).astype(np.uint8), (wide, high), interpolation=cv2.INTER_CUBIC)


def frames(picture: accents.Graphic, fps: float):
    """The pictures of an insert, one after the other: the full screen in BGR."""
    import cv2
    import numpy as np

    count = int(math.ceil((picture.end - picture.start) * fps)) + 2
    top = picture.y - picture.h // 2
    full = picture.h == layouts.HEIGHT
    if isinstance(picture, flags.Flag):
        flat = flags.window(picture.country, picture.w, picture.h)
        screen = None if full else _blurred(flat, layouts.WIDTH, layouts.HEIGHT)
        for k in range(count):
            cloth = flags.waves(flat, k / fps)
            if screen is None:
                yield cloth
            else:
                screen[top : top + picture.h] = cloth
                yield screen
        return
    img = cv2.imread(str(picture.path), cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError("the file is broken")
    screen = None if full else _blurred(img, layouts.WIDTH, layouts.HEIGHT)
    h, w = img.shape[:2]
    whole = max(picture.w / w, picture.h / h)
    for k in range(count):
        s = whole * (1.0 + GROW * min(1.0, k / max(1, count - 2)))
        # parts of a pixel count: a slow movement in whole pixels shakes
        m = np.float32([[s, 0, picture.w / 2 - s * w / 2], [0, s, picture.h / 2 - s * h / 2]])
        photo = cv2.warpAffine(img, m, (picture.w, picture.h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        if screen is None:
            yield photo
        else:
            screen[top : top + picture.h] = photo
            yield screen


def make(picture: accents.Graphic, folder: Path, fps: float) -> accents.Graphic:
    """The same insert with the moving picture for one render as its file, written into `folder`."""
    path = Path(folder) / f"{picture.name.replace(' ', '_')}_{int(round(picture.start * 1000)):06d}.mkv"
    proc = subprocess.Popen(
        [ffmpeg_bin.ffmpeg(), "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{layouts.WIDTH}x{layouts.HEIGHT}",
         "-r", f"{fps:g}", "-i", "-", "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p", "-colorspace", "bt709",
         "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv", "-c:v", "ffv1", str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for frame in frames(picture, fps):
            proc.stdin.write(frame.tobytes())
        _, err = proc.communicate(timeout=120)      # closes the input
        if proc.returncode != 0:
            raise RuntimeError(err.decode(errors="replace")[-200:])
    except BaseException:
        proc.kill()
        proc.wait()
        path.unlink(missing_ok=True)
        raise
    return replace(picture, path=path)


def overlay_filters(index: int, k: int, picture: accents.Graphic, fps: float, v_in: str, v_out: str) -> tuple[list[str], list[str]]:
    """(input arguments, filter chains): a hard cut to the insert and back."""
    # half a frame early, so that rounding never shifts a cut by one frame
    a, b = picture.start - 0.5 / fps, picture.end - 0.5 / fps
    return ["-i", str(picture.path)], [
        f"[{index}:v]settb=AVTB,setsar=1,setpts=PTS-STARTPTS+{a:.5f}/TB[gr{k}]",
        f"[{v_in}][gr{k}]overlay=x=0:y=0:eof_action=pass:enable='gte(t,{a:.5f})*lt(t,{b:.5f})'[{v_out}]"]
