"""Sound effects and cut-out pictures of a clip (docs/INVARIANTS.md, HS6 to HS8).

Both are planned at render time, when the final cut, the crop of every frame and the drawn texts are known. Nothing here
is random: the same source, words and options give the same plan. Times are seconds of the finished clip unless a name
says `src`."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
import math
from pathlib import Path
import re
from typing import Any, Callable, Sequence

from ..camera import layouts, moments, tiles
from ..captions.ass import PLAY_RES_X, PLAY_RES_Y
from ..render import ffmpeg_bin, renderer
from . import retention

CUTOUT_DIR = Path(__file__).resolve().parent.parent / "cutouts"
CUTOUT_LIST = "cutouts.json"

# --- where a moment of the source lies in the finished clip -----------------------------------------------------------


@dataclass(frozen=True)
class Piece:
    """A stretch of the source that is in the clip without a gap. `part` is its segment (one trajectory each)."""
    src_a: float
    src_b: float
    out_a: float
    part: int

    @property
    def out_b(self) -> float:
        return self.out_a + self.src_b - self.src_a


def pieces_of(segments: Sequence[dict], keep_ranges: Sequence | None) -> list[Piece]:
    spans = [(float(a), float(b), 0) for a, b in keep_ranges] if keep_ranges and len(segments) == 1 else [
        (float(s["start"]), float(s["end"]), k) for k, s in enumerate(segments)]
    out, at = [], 0.0
    for a, b, part in spans:
        out.append(Piece(a, b, at, part))
        at += b - a
    return out


def to_clip(pieces: Sequence[Piece], src_t: float, part: int = 0) -> float | None:
    """The clip time of a source time; a moment inside a removed pause falls on the join. None before the first piece."""
    before = None
    for p in pieces:
        if p.part != part:
            continue
        if p.src_a <= src_t < p.src_b:
            return p.out_a + src_t - p.src_a
        if p.src_b <= src_t:
            before = p.out_b
    return before


def to_source(pieces: Sequence[Piece], t: float) -> tuple[float, Piece]:
    for p in pieces:
        if t < p.out_b:
            return p.src_a + max(0.0, t - p.out_a), p
    return pieces[-1].src_b, pieces[-1]


# --- moments that may carry an effect ---------------------------------------------------------------------------------


def punch_time(words: list[dict], pieces: Sequence[Piece], segments: Sequence[dict], payoff_end: float | None,
               curves: dict) -> float | None:
    """Where the punch line starts in the clip. Without a known one it is the start of the last sentence of the clip;
    None when there are no sentences."""
    from .text import _TERMINAL, sentences_of

    part = len(segments) - 1
    a, b = float(segments[part]["start"]), float(segments[part]["end"])
    inside = [w for w in words if a <= float(w["start"]) < b]
    if not inside:
        return None
    src = moments.punch_line(words, a, b, payoff_end, curves)
    if src is None:
        said = sentences_of(inside)
        if len(segments) == 1 and len(said) == 1 and not _TERMINAL.search(str(inside[-1]["word"]).strip()):
            return None                       # words without any end of a sentence: there are no sentences
        src = said[-1].start
    return to_clip(pieces, src, part)


def zoom_times(trajectories: Sequence[dict], pieces: Sequence[Piece], segments: Sequence[dict]) -> tuple[list[float], list[float]]:
    """(zoom steps in, zoom steps out) as clip times."""
    ins, outs = [], []
    for part, traj in enumerate(trajectories):
        for p in traj.get("punches") or []:
            for key, into in (("start", ins), ("end", outs)):
                if p.get(key) is not None:
                    t = to_clip(pieces, float(segments[part]["start"]) + float(p[key]), part)
                    if t is not None:
                        into.append(t)
    return ins, outs


# --- loudness ---------------------------------------------------------------------------------------------------------

BLOCK_S = 0.01
AROUND_S = 2.0            # "the speech around it": this far to both sides
LOUDEST_S = 0.2           # an effect is as loud as its loudest 200 ms
# How far that lies below the speech around it (HS6): 6 to 14 dB, and 10 to 14 dB when a spoken word falls on the effect.
BELOW_SPEECH_DB = 8.0
BELOW_WORD_DB = 12.0
BELOW_LEAST_DB = 6.5      # as the ear weighs it


def _k_weighted(x, rate: int):
    """`x` as the ear weighs it (the two filters of ITU-R BS.1770, as gains on the spectrum)."""
    import numpy as np

    if not len(x):
        return np.asarray(x, dtype=float)
    f = np.fft.rfftfreq(len(x), 1.0 / rate)
    shelf = 1.0 + (10 ** (4.0 / 20.0) - 1.0) / (1.0 + (1500.0 / np.maximum(f, 1e-6)) ** 4)
    high_pass = f**2 / (f**2 + 38.0**2)
    return np.fft.irfft(np.fft.rfft(x) * shelf * high_pass, len(x))


def _block_power(x, rate: int):
    import numpy as np

    size = max(1, int(rate * BLOCK_S))
    if len(x) < size:
        x = np.pad(x, (0, size - len(x)))
    n = len(x) // size
    return (np.asarray(x[: n * size], dtype=float).reshape(n, size) ** 2).mean(axis=1)


def _effect_samples(path: str):
    import numpy as np

    got = ffmpeg_bin.run([ffmpeg_bin.ffmpeg(), "-v", "error", "-i", path, "-ac", "1", "-ar", "48000", "-f", "f32le", "-"],
                         30, "Reading an effect", capture_output=True)
    if got.returncode != 0 or not got.stdout:           # an error is not kept for the next clip (HS8)
        raise RuntimeError(f"the effect {path} cannot be read")
    return np.frombuffer(got.stdout, dtype=np.float32).astype(float)


@lru_cache(maxsize=64)
def _effect_level(path: str, _mtime: int) -> tuple[float, float, float]:
    """(power, power as the ear weighs it) of the loudest 200 ms of an effect file, and its length in seconds."""
    import numpy as np

    x = _effect_samples(path)
    n = int(round(LOUDEST_S / BLOCK_S))
    length = len(x) / 48000
    x = np.pad(x, (0, max(0, int(LOUDEST_S * 48000) - len(x))))
    plain, heard = (np.convolve(_block_power(y, 48000), np.ones(n) / n, "valid") for y in (x, _k_weighted(x, 48000)))
    return float(plain.max()), float(heard.max()), length


def gains_for(cues: Sequence["retention.SfxCue"], sound, spans: Sequence[tuple[float, float]]) -> list["retention.SfxCue"]:
    """Every effect as loud as HS6 asks for against the speech around it in `sound` (samples, rate). `spans`: the spoken words."""
    from dataclasses import replace

    import numpy as np

    if sound is None or not cues:
        return list(cues)
    samples, rate = sound
    plain, heard = _block_power(samples, rate), _block_power(_k_weighted(samples, rate), rate)
    at = (np.arange(len(plain)) + 0.5) * BLOCK_S
    spoken = np.zeros(len(plain), dtype=bool)
    for a, b in spans:
        spoken |= (at > a) & (at < b)
    out = []
    for cue in cues:
        effect, effect_heard, length = _effect_level(str(cue.path), cue.path.stat().st_mtime_ns)
        a, b = cue.time_s, cue.time_s + length
        near = spoken & (at >= a - AROUND_S) & (at <= b + AROUND_S)
        if not near.any():
            near = spoken if spoken.any() else np.ones(len(plain), dtype=bool)
        speech, speech_heard = float(plain[near].mean()), float(heard[near].mean())
        if min(speech, speech_heard) <= 1e-10 or effect <= 0.0:
            out.append(cue)
            continue
        below = BELOW_WORD_DB
        always_low = cue.name == retention.SFX_OF["cut"]
        if not always_low and not any(s < b and e > a for s, e in spans):   # an effect with a sharp sound seems louder than it is
            sharper = 10 * math.log10(effect_heard / effect * speech / speech_heard)
            below = min(BELOW_WORD_DB, max(BELOW_SPEECH_DB, BELOW_LEAST_DB + sharper))
        out.append(replace(cue, gain_db=round(10 * math.log10(speech / effect) - below, 1), below_speech_db=round(below, 1)))
    return out


LAY_TRIES = 8
LAY_CLOSE_DB = 0.5
LAY_DROP_AFTER = 5         # from this try on an effect that does not come into its range is left out
LAY_TRIM_DB = 3.0          # the effects hardly change the loudness: more than this is never needed
UNDER_WORD_RANGE = (10.0, 14.0)    # HS6: so many dB under the speech when a word falls on the effect, and for the cut sound
FREE_RANGE = (6.0, 14.0)           # ... and away from words
RANGE_ROOM_DB = 0.3


def _under_word(cue: "retention.SfxCue", length: float, spans: Sequence[tuple[float, float]]) -> bool:
    """Does the narrow range hold for this effect?"""
    return cue.name == retention.SFX_OF["cut"] or any(s < cue.time_s + length and e > cue.time_s for s, e in spans)


def _finished_sound(path: Path):
    """The sound of a finished file, which always has two channels, as one: an effect that is the same on both keeps its level."""
    import numpy as np

    raw = ffmpeg_bin.run([ffmpeg_bin.ffmpeg(), "-v", "error", "-i", str(path), "-map", "0:a:0", "-af", "pan=mono|c0=0.5*c0+0.5*c1",
                          "-ar", "48000", "-f", "f32le", "-"], renderer.SOUND_LIMIT_S, "Reading the sound", capture_output=True)
    if raw.returncode != 0:
        raise RuntimeError("the sound of the clip cannot be read")
    return np.frombuffer(raw.stdout, dtype=np.float32).astype(float)


def lay_on(path: Path, cues: Sequence["retention.SfxCue"], spans: Sequence[tuple[float, float]], lufs: float, true_peak: float,
           loud: dict) -> tuple[dict, list["retention.SfxCue"], list[str]]:
    """Lay the effects on the sound of a clip that already has its loudness (`loud`, from `renderer.settle_loudness`), so that
    nothing presses the speech and leaves the effect, or the other way round (HS6). Then only a limiter for the peaks follows.
    What each effect has against the speech is measured in the encoded sound and put right; one that cannot be brought into its
    range is left out. `spans`: the spoken words. Returns (loudness record, effects in the file, what was left out and why).
    The picture is copied. When something fails the clip stays as it was, without effects."""
    from dataclasses import replace

    import numpy as np

    cues = [c for c in cues if c.path.exists()]
    if not cues or loud.get("stopped"):
        return loud, [], [f"{c.name} at {c.time_s} s: the loudness was not settled" for c in cues]
    rate = 48000
    left_out: list[str] = []
    tried, joined = (path.with_name(f"{path.stem}.{word}{path.suffix}") for word in ("effects", "joined"))
    try:
        voice = _finished_sound(path)
        cues = gains_for(cues, (voice, rate), spans)
        block = int(rate * BLOCK_S)
        count = len(voice) // block
        at = (np.arange(count) + 0.5) * BLOCK_S
        spoken = np.zeros(count, dtype=bool)
        for a, b in spans:
            spoken |= (at > a) & (at < b)
        power = lambda x: (x[: count * block].reshape(count, block) ** 2).mean(axis=1)  # noqa: E731
        voice_power, window = power(voice), int(round(LOUDEST_S / BLOCK_S))
        room, trim, good = true_peak - renderer.PEAK_ROOM_DB, 0.0, False
        got: dict = dict(loud)
        for n in range(LAY_TRIES + len(cues)):
            if not cues:
                return loud, [], left_out
            args = [ffmpeg_bin.ffmpeg(), "-y", "-v", "error", "-i", str(path)]
            chains = [f"[0:a]volume={trim:.2f}dB[main]"]
            for k, cue in enumerate(cues):
                args += ["-i", str(cue.path)]
                ms = max(0, int(round(cue.time_s * 1000)))
                chains.append(f"[{k + 1}:a]aformat=sample_rates=48000:channel_layouts=mono,pan=stereo|c0=c0|c1=c0,"
                              f"volume={cue.gain_db + trim:.2f}dB,adelay={ms}|{ms}[e{k}]")
            chains.append("[main]" + "".join(f"[e{k}]" for k in range(len(cues)))
                          + f"amix=inputs={len(cues) + 1}:duration=first:dropout_transition=0:normalize=0,aresample=192000,"
                          f"alimiter=limit={10 ** (room / 20):.4f}:attack=2:release=60:level=disabled,aresample=48000[out]")
            proc = ffmpeg_bin.run([*args, "-filter_complex", ";".join(chains), "-map", "[out]", "-c:a", "aac", "-aac_tns", "0", "-b:a", "192k", "-ar", "48000",
                                   "-ac", "2", "-map_metadata", "-1", str(tried)], renderer.SOUND_LIMIT_S, "Laying on the effects",
                                  capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or "")[-200:])
            whole, peak = renderer.loudness_of(tried)
            heard = _finished_sound(tried)[: len(voice)]
            heard = power(np.pad(heard, (0, len(voice) - len(heard))))
            mix, alone = voice.copy(), []
            for cue in cues:
                first = max(0, int(round(cue.time_s * 1000))) * rate // 1000
                part = _effect_samples(str(cue.path))[: max(0, len(voice) - first)] * 10 ** (cue.gain_db / 20)
                mix[first : first + len(part)] += part
                line = np.zeros(len(voice))
                line[first : first + len(part)] = part
                alone.append((len(part) / rate, power(line)))
            mixed = power(mix)
            # what the limiter did, moment by moment; nothing can be said where there is no sound
            turned = np.where(mixed > mixed.max() * 1e-7, heard / np.maximum(mixed, 1e-20), 0.0)
            moved, off, wrong = [], 0.0, []
            for cue, (length, own) in zip(cues, alone):
                near = spoken & (at >= cue.time_s - AROUND_S) & (at <= cue.time_s + length + AROUND_S)
                near = near if near.any() else spoken if spoken.any() else np.ones(count, dtype=bool)
                speech = float((voice_power * turned)[near].mean())
                loudest = float(np.convolve(own * turned, np.ones(window) / window, "valid").max())
                if cue.below_speech_db is None or min(speech, loudest) <= 1e-12:
                    moved.append(cue)
                    continue
                is_below = 10 * math.log10(speech / loudest)
                low, high = UNDER_WORD_RANGE if _under_word(cue, length, spans) else FREE_RANGE
                if not low + RANGE_ROOM_DB <= is_below <= high - RANGE_ROOM_DB:
                    wrong.append(cue)
                    if n >= LAY_DROP_AFTER:
                        left_out.append(f"{cue.name} at {cue.time_s} s: {is_below:.1f} dB under the speech")
                        continue
                off = max(off, abs(is_below - cue.below_speech_db))
                moved.append(replace(cue, gain_db=round(cue.gain_db + is_below - cue.below_speech_db, 1)))
            over = peak is not None and peak > true_peak
            # a clip that missed the target before is not put right here
            away = lufs - whole if whole is not None and loud.get("ok") else 0.0
            good = not wrong and not over
            if good and abs(away) <= renderer.LOUDNESS_TOL_LU and (off <= LAY_CLOSE_DB or n >= LAY_DROP_AFTER):
                got = {**loud, "lufs": whole, "true_peak_db": peak,
                       "ok": None if loud.get("ok") is None else whole is not None and abs(whole - lufs) <= 1.0}
                break
            good = False
            cues = moved
            if over:
                room -= peak - true_peak + 0.1
            if abs(away) > renderer.LOUDNESS_TOL_LU:
                trim = min(LAY_TRIM_DB, max(-LAY_TRIM_DB, trim + away))
        if not good:
            return loud, [], [*left_out, *(f"{c.name} at {c.time_s} s: no level that keeps the loudness and the peak" for c in cues)]
        proc = ffmpeg_bin.run([ffmpeg_bin.ffmpeg(), "-y", "-v", "error", "-i", str(path), "-i", str(tried), "-map", "0:v?", "-map", "1:a", "-c", "copy",
                               "-movflags", "+faststart", "-map_metadata", "-1", str(joined)], renderer.SOUND_LIMIT_S, "Laying on the effects",
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or "")[-200:])
        joined.replace(path)
        return got, list(cues), left_out
    except (OSError, RuntimeError, ValueError) as err:        # an effect is never worth the clip (HS8)
        return loud, [], [*left_out, f"effects: {err}"[:200]]
    finally:
        tried.unlink(missing_ok=True)
        joined.unlink(missing_ok=True)


# --- the picture set --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CutoutSet:
    pictures: dict[tuple[str, ...], str]   # spoken words -> name of the picture
    blocked: frozenset[tuple[str, ...]]    # phrases in which such a word means something else
    any_case: frozenset[str]               # words that are written in capitals without being a name
    plain: frozenset[tuple[str, ...]]      # everyday words that only fill up a clip with too few pictures
    mood: frozenset[str]                   # pictures that would say the opposite after a "not"
    longest: int


def _tokens(text: str) -> tuple[str, ...]:
    return tuple(text.lower().split())


@lru_cache(maxsize=4)
def _load(path: str, _mtime: int) -> CutoutSet:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    pictures = {_tokens(w): name for name, words in raw["pictures"].items() for w in words}
    blocked = frozenset(_tokens(p) for p in raw.get("not", []))
    return CutoutSet(pictures, blocked, frozenset(raw.get("any_case", [])),
                     frozenset(_tokens(w) for w in raw.get("plain", [])), frozenset(raw.get("mood", [])),
                     max(len(k) for k in [*pictures, *blocked]))


def cutout_set() -> CutoutSet | None:
    path = CUTOUT_DIR / CUTOUT_LIST
    try:
        return _load(str(path), path.stat().st_mtime_ns)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


_EDGE = re.compile(r"^[^\w]+|[^\w]+$")
_ENDS_SENTENCE = re.compile(r"[.!?][\"')\]]*$")
_ENDS_PART = re.compile(r"[,;:.!?][\"')\]]*$")

# In a clip about such things a cheerful picture would be in bad taste.
_GRAVE = re.compile(
    r"\b(died|dies|dying|death|deaths|dead body|killed|killing|killer|murder\w*|suicid\w*|funeral|cancer|tumou?r|leukemia|"
    r"dementia|alzheimer\S*|rape\w*|rapist|abus\w+|molest\w*|traffick\w+|assault\w*|stabb\w+|overdos\w*|miscarriage|"
    r"stillborn|abortion\w*|genocide|terroris\w*|massacre|holocaust|bomb(?:ed|ing|ings)|open(?:ed)? fire|gunfire|gunshots?|gunm[ae]n|gunned down|"
    r"passed away|tragedy|tragic|traged\w+|grief|grieving|widow\w*|orphan\w*|depression|self-harm|heart attack|stroke|"
    r"war|warzone|refugees?|hostages?|tortur\w+|chemotherapy|chemo|terminal(?:ly)? ill\w*|disease|illness|coma|paraly[sz]ed|"
    r"amputat\w+|coffin|cemetery|grave)\b", re.I)
# About such a word no picture comes for a while; the rest of the clip may have some.
_TOUCHY = re.compile(
    r"\b(sick|sickness|hospital\w*|ambulance|surgery|injur\w+|wound\w*|blood\w*|bleed\w*|hurt|pain|painful|violen\w+|attack\w*|"
    r"beaten|punch\w*|fight|fighting|fought|guns?|weapons?|knife|knives|crash\w*|accident|accidents|"
    r"drugs?|addict\w*|alcoholi\w+|rehab|jail|prison|arrest\w*|divorc\w*|racis\w+|victims?|threat\w*|dead|dies?|"
    r"kill|kills|lonely|trauma\w*|panic|anxiety|starv\w+|homeless|disab\w+|autis\w+|diabet\w+|pregnan\w+|sex|sexual\w*)\b", re.I)
TOUCHY_S = 6.0

# "Shot": a person who is shot, or a video, a goal, an espresso.
_SHOT = frozenset("shot shots shoot shoots shooting shootings shooter shooters".split())
_PERSON = frozenset("""him them me us you himself herself themselves myself yourself everyone everybody someone somebody anyone anybody
people person man men woman women guy guys boy boys girl girls kid kids child children baby teenager teenagers student students teacher
cop cops police policeman officer officers soldier soldiers guard driver passenger president king civilian civilians protester protesters
friend friends brother brothers sister sisters father mother dad mom son sons daughter husband wife neighbor neighbour uncle cousin
victim victims suspect intruder robber burglar thief gangster stranger crowd bystander bystanders dude lady""".split())
_FILMED = frozenset("""video videos vlog vlogs film films movie movies scene scenes clip clips footage ad ads commercial commercials episode
episodes photo photos picture pictures pic pics image images portrait portraits headshot headshots selfie content reel reels short shorts
trailer documentary interview interviews wedding podcast series show season pilot sequence tutorial b-roll broll frame frames raw rolls
campaign cover thumbnail intro timelapse camera cameras lens iphone gopro drone tripod location 4k 8k 35mm 16mm imax studio""".split())
_THROWN = frozenset("""goal goals ball balls hoop hoops basket baskets basketball three threes pointer pointers throw throws puck penalty
penalties net par birdie bogey golf pool arrow arrows target targets percent score layup layups dunk jumper marbles dice stars moon""".split())
_SENT = frozenset("text texts email emails message messages note dm look smile glance wink".split())
_LINKS = frozenset("and but because when while so then who that which if as in on with from for near by beside until before after".split())
_BE = frozenset("was were is are am been being be get gets getting got it's he's she's they're i'm".split())
_ONE = frozenset("""a an the my your his her our their this that these those another every each any some no one two three four five six few
many several first second third last next final best better worst worse big biggest long good great nice perfect beautiful amazing crazy
clean free jump penalty bank trick half-court flu booster vaccine allergy b12 insulin espresso tequila vodka whiskey ginger wide close
close-up opening closing tracking hero money winning only same single extra double drone establishing aerial still parting cheap take takes
took taking taken photo video film slap golf three-point""".split())
_FIRED = frozenset("""fired fire heard hear hearing rang gun guns gunman rifle pistol bullet bullets police killed kill killing killer wounded wound
wounds hit struck bled bleeding died dead ambulance shooter murdered warning chest leg head stomach""".split())
_AROUND = frozenset("photo video film movie fashion music product wedding boudoir cover commercial".split())     # "photo shoot"
_SOFT = frozenset("really actually just all also even mostly basically only both literally entirely completely originally never not almost then".split())


def _shot(said: Sequence[str], i: int) -> str:
    """What this word of a sentence, one of _SHOT, speaks of: 'grave' a person is shot, 'touchy' perhaps, '' harmless. In doubt
    it is grave (HS7)."""
    word, before, after = said[i], list(said[:i]), list(said[i + 1 :])
    prev, nxt = before[-1] if before else "", after[0] if after else ""
    if nxt in ("dead", "fired") or after[:2] in (["to", "death"], ["to", "kill"], ["were", "fired"], ["was", "fired"]):
        return "grave"
    if word in ("shooter", "shooters"):
        return "" if prev in ("sharp", "person", "first-person", "third-person", "point", "three-point", "free-throw", "jump", "video", "photo",
                              "trouble", "top-down", "hero", "arcade") or nxt in ("game", "games") else "grave"
    if nxt in ("clock", "glass", "glasses", "list", "lists", "put", "star", "stars", "schedule", "percentage", "guard") or (
            word.startswith("shoot") and prev in _AROUND):
        return ""
    objects = []                              # what follows the verb, to the next part of the sentence
    for t in after:
        if t in _LINKS or len(objects) >= 7:
            break
        objects.append(t)
    person = next((k for k, t in enumerate(objects) if t in _PERSON), None)
    thing = next((k for k, t in enumerate(objects) if t in _FILMED | _THROWN), None)
    her = "her" in objects[:2] and thing is None
    noun = word in ("shots", "shootings") or nxt == "of" or prev in _ONE
    if noun and not (prev in _BE and word == "shot"):
        if word.startswith("shooting"):       # "a shooting", "the shooting of the film"
            return "" if any(t in _FILMED | _THROWN for t in after[:5]) else "grave"
        if word in ("shoot", "shoots"):       # "the shoot was long": only its sentence can tell
            return "" if any(t in _FILMED | _THROWN for t in said) else "touchy"
        if _FIRED & set(said) and not any(t in _FILMED | _THROWN for t in said):
            return "grave"
        return "grave" if nxt == "at" and (person is not None or her) else ""
    if person is not None or her:
        if thing is not None and (person is None or thing < person):
            return ""                         # "shot a video of a man"
        return "" if objects[0] in _PERSON | {"her"} and any(t in _SENT for t in objects[1:5]) else "grave"
    if thing is not None:
        return ""
    k = len(before) - 1
    while k >= 0 and before[k] in _SOFT:
        k -= 1
    passive = k >= 0 and before[k] in _BE
    if passive:
        k -= 1
        while k >= 0 and before[k] in _SOFT | {"has", "have", "had"} | _BE:
            k -= 1
    if k >= 0 and before[k] in _FILMED:       # "the video was shot", "a movie shot in Rome"
        return ""
    if passive and word == "shot":
        return "" if any(t in _FILMED for t in after[:6]) else "grave"
    if nxt in ("up", "past", "off", "out", "through", "to") and word != "shooting":
        rest = after[1:3]
        if nxt == "up" and rest[:1] and rest[0] in ("a", "the", "his", "her", "their", "our"):
            return "grave"
        return "" if nxt in ("up", "past", "off") or rest[:1] == ["of"] or rest == ["the", "roof"] or nxt == "to" else "grave"
    if any(t in _FILMED | _THROWN for t in said):
        return ""
    return "touchy" if word in ("shoot", "shoots") else "grave"


def _shots(words: Sequence[dict]) -> list[tuple[int, str]]:
    """(index of the word, 'grave' | 'touchy') for every "shot" that is not harmless, each judged inside its sentence."""
    out: list[tuple[int, str]] = []
    said: list[str] = []
    at: list[int] = []

    def judge() -> None:
        out.extend((at[i], what) for i, t in enumerate(said) if t in _SHOT and (what := _shot(said, i)))
        said.clear()
        at.clear()

    for n, w in enumerate(words):
        for t in str(w["text"]).lower().replace("\u2019", "'").split():
            bare = t.strip("\"'.,?!;:()[]-")
            if bare:
                said.append(bare)
                at.append(n)
            if t.rstrip("\"')]")[-1:] in (".", "?", "!"):
                judge()
    judge()
    return out
_NOT = frozenset("not no never without nobody none neither nor hardly cannot stop stopped".split())
NOT_REACH = 3              # words


@dataclass(frozen=True)
class Named:
    name: str
    start: float
    end: float
    words: str
    plain: bool = False


def named_things(words: Sequence[dict], known: CutoutSet) -> list[Named]:
    """Every place where the speech names a thing of the set, the longest phrase first. `words` hold `text`, `start`,
    `end`. A word with a capital letter inside a sentence is a name and never matches."""
    raw = [str(w["text"]).strip() for w in words]
    bare = [_EDGE.sub("", t) for t in raw]
    low = [t.lower().replace("\u2019", "'") for t in bare]

    def is_name(i: int) -> bool:
        if not bare[i][:1].isupper() or low[i] in known.any_case:
            return False
        starts = i == 0 or bool(_ENDS_SENTENCE.search(raw[i - 1]))
        followed = i + 1 < len(bare) and bare[i + 1][:1].isupper() and not _ENDS_PART.search(raw[i])
        return not starts or followed

    def denied(i: int) -> bool:
        """"not happy", "never fell in love": a picture of it would say the opposite."""
        for j in range(i - 1, max(-1, i - 1 - NOT_REACH), -1):
            if _ENDS_SENTENCE.search(raw[j]):
                return False
            if low[j] in _NOT or low[j].endswith("n't"):
                return True
        return False

    out: list[Named] = []
    i = 0
    while i < len(words):
        step = 1
        for n in range(min(known.longest, len(words) - i), 0, -1):
            key = tuple(low[i : i + n])
            if any(_ENDS_PART.search(raw[j]) for j in range(i, i + n - 1)):
                continue
            if key in known.blocked:
                step = n
                break
            if key in known.pictures:
                if not any(is_name(j) for j in range(i, i + n)) and not (known.pictures[key] in known.mood and denied(i)):
                    first = i + n - 1 if low[i] in ("a", "an", "the", "my", "your", "his", "her") else i
                    out.append(Named(known.pictures[key], float(words[first]["start"]), float(words[i + n - 1]["end"]),
                                     " ".join(low[i : i + n]), key in known.plain))
                step = n
                break
        i += step
    return out


# --- when and where a picture may stand -------------------------------------------------------------------------------

SHOW_S = 1.2
SHOW_MIN_S = 0.8
MOST = 5                   # pictures in one clip
ENOUGH = 3                 # plain words are used up to this number, in a clip of 24 s or more
BETWEEN_S = 4.0            # from the start of one picture to the start of the next
SHARE_OF_CLIP = 1.0 / 6.0
END_CLEAR_S = 0.3
WIDTHS = (0.26, 0.23, 0.20, 0.17, 0.14)   # of the picture width
POP_OVER = 1.06            # the pop goes this far over the final size
POP_S = 0.16
SAFE_X = (40, 1040)
SAFE_RIGHT_LOW = 940       # beside the buttons of the apps
BUTTONS_FROM_Y = 768
SAFE_TOP = 250
CLEAR_PX = 24
FACE_ROOM = 0.10           # cheeks, chin and movement between two looks of the detector, of the size of the face
HAIR_ROOM = 0.28           # above it
CALM = 0.045               # share of edge pixels under a picture; text and logos have far more
CALM_SPOT = 0.20           # of any small square under it: a small logo on a plain wall
LOOKS = 5                  # frames looked at for one picture
GRID = 40
# With a head that fills the picture down to the captions the only free place is right under them, on the chest. It is a
# narrow band: the apps cover what lies lower.
UNDER_WIDTHS = (0.19, 0.17, 0.155, 0.14, 0.125)
UNDER_TO_Y = 1536
UNDER_CLEAR_PX = 8
UNDER_CALM, UNDER_CALM_SPOT = 0.12, 0.40   # a beard or a knitted shirt is no text
FACE_SLACK_S = 0.25
LOST_S = 0.5               # the detector misses a face for longer than this: it is hidden, not gone
LOOK_AROUND_S = 3.0        # a face seen this close to the picture's time is still in the shot


@dataclass(frozen=True)
class Graphic:
    name: str
    path: Path
    start: float
    end: float
    x: int                 # centre
    y: int
    w: int
    h: int
    words: str

    def to_json(self) -> dict:
        return {"name": self.name, "word": self.words, "start_s": self.start, "end_s": self.end,
                "box": [self.x - self.w // 2, self.y - self.h // 2, self.w, self.h]}


Box = tuple[float, float, float, float]


def _crop_at(trajectory: dict, src_t: float) -> tuple[int, Box]:
    frames = trajectory["frames"]
    k = max(0, min(len(frames) - 1, int((src_t - float(trajectory["clip_start"])) * float(trajectory.get("fps", 25)) + 1e-6)))
    x, y, w, h = frames[k][:4]
    return k, (float(x), float(y), float(w), float(h))


SMALLEST_FACE = 0.06       # of the width: smaller boxes are far background or no face at all (coffee beans)
SMALL_BESIDE = 0.35        # of the width of the largest face in the picture at the same moment: likewise


def that_count(boxes: Sequence[Box], followed: Box | None = None) -> list[Box]:
    """The faces that a headline and a large picture must keep clear of (HS15, "which faces count"), of all in the picture at one
    moment. `followed`: the speaker whom the camera follows, who counts at any size."""
    wide = max((b[2] - b[0] for b in boxes), default=0.0)
    least = max(SMALLEST_FACE * PLAY_RES_X, SMALL_BESIDE * wide)
    return [b for b in boxes if b[2] - b[0] >= least or (followed is not None and _same_face(b, followed))]


def _same_face(p: Sequence[float], q: Sequence[float]) -> bool:
    over = max(0.0, min(p[2], q[2]) - max(p[0], q[0])) * max(0.0, min(p[3], q[3]) - max(p[1], q[1]))
    both = (p[2] - p[0]) * (p[3] - p[1]) + (q[2] - q[0]) * (q[3] - q[1]) - over
    return both > 0 and over >= 0.3 * both


def _hidden_faces(faces: dict, k0: int, k1: int, fps: float) -> list[tuple[int, Sequence[float]]]:
    """(frame, box) for stretches of k0..k1 in which the detector loses the face (a turned head, a cap pulled down): the
    person is still there, somewhere between the last sighting before and the first one after."""
    seen = sorted(int(k) for k, found in faces.items() if found)
    out: list[tuple[int, Sequence[float]]] = []
    for before, after in zip([None, *seen], [*seen, None]):
        lost_a, lost_b = max(k0, -1 if before is None else before), min(k1, k1 + 1 if after is None else after)
        if lost_a > lost_b or (before is not None and after is not None and after - before <= LOST_S * fps):
            continue
        near = [k for k, gap in ((before, k0), (after, k1)) if k is not None and abs(gap - k) <= LOOK_AROUND_S * fps]
        if not near:
            continue        # a shot without people
        boxes = [f for k in near for f in faces[str(k)]]
        hull = [min(f[0] for f in boxes), min(f[1] for f in boxes), max(f[2] for f in boxes), max(f[3] for f in boxes)]
        out += [(k, hull) for k in range(max(k0, lost_a), min(k1, lost_b) + 1)]
    return out


def faces_by_frame(
    pieces: Sequence[Piece], trajectories: Sequence[dict], a: float, b: float, room: float = 0.0, room_top: float | None = None,
    counting: bool = False,
) -> list[list[Box]] | None:
    """For every frame between `a` and `b` the face boxes (x1, y1, x2, y2 of the finished picture), and where a face must be
    that the detector lost for a moment; None when the camera stage left no list of faces, so nobody knows. `room` widens a
    box by this share of its size, `room_top` upwards. `counting`: only those that count for a headline or a large picture."""
    out: list[list[Box]] = []
    fps = float(trajectories[0].get("fps", 25))
    n = max(1, int((b - a) * fps))
    frames: dict[int, list[int]] = {}
    top = room if room_top is None else room_top
    for s in range(n + 1):
        src_t, piece = to_source(pieces, min(max(0.0, a + s / fps), pieces[-1].out_b - 1e-3))
        if (trajectories[piece.part].get("meta") or {}).get("faces") is None:
            return None
        frames.setdefault(piece.part, []).append(_crop_at(trajectories[piece.part], src_t)[0])
    for part, shown in frames.items():
        traj = trajectories[part]
        # the keys are text once the trajectory was written to its file
        found_at = {int(k): list(found) for k, found in traj["meta"]["faces"].items()}
        followed = {int(k): list(f) for k, f in (traj["meta"].get("followed") or {}).items()}
        hidden = {int(k): list(found) for k, found in (traj["meta"].get("hidden_faces") or {}).items()}    # lost heads that were tracked
        up, tall = layouts.picture(layouts.of(traj))

        def on_screen(f: Sequence[float], k: int, side: float = 0.0, above: float = 0.0) -> Box:
            cx, cy, cw, ch = (float(v) for v in traj["frames"][k][:4])
            w, h = f[2] - f[0], f[3] - f[1]
            return ((f[0] - side * w - cx) / cw * PLAY_RES_X, (f[1] - above * h - cy) / ch * tall + up,
                    (f[2] + side * w - cx) / cw * PLAY_RES_X, (f[3] + side * h - cy) / ch * tall + up)

        def visible(f: Sequence[float], k: int) -> bool:
            box = on_screen(f, k)
            return box[2] > 0 and box[0] < PLAY_RES_X and box[3] > up and box[1] < up + tall

        def sure(found: Sequence[Sequence[float]], k: int) -> list:
            """Without the boxes that are in the picture and do not count."""
            if not counting:
                return list(found)
            speaker = followed.get(k)
            found = list(found)
            if speaker is not None and not any(_same_face(f, speaker) for f in found):
                found.append(speaker)       # the detector missed the speaker for a moment
            shown_here = [f for f in found if visible(f, k)]
            wide = {id(f): on_screen(f, k) for f in shown_here}
            count = that_count(list(wide.values()), None if speaker is None else on_screen(speaker, k))
            return [f for f in found if id(f) not in wide or wide[id(f)] in count]

        wanted = set(shown)
        at: dict[int, list] = {}
        for k in wanted:
            near = found_at.get(k) or [f for side in (k - 1, k + 1) for f in found_at.get(side, ())]    # it looks at every second frame
            at[k] = sure([*near, *hidden.get(k, ())], k)
        every = {k: found_at.get(k, []) + hidden.get(k, []) for k in {*found_at, *hidden}}
        last = len(traj["frames"]) - 1
        known = {str(k): sure(found, min(k, last)) for k, found in every.items()}
        for k, f in _hidden_faces(known, min(wanted), max(wanted), fps):
            if k in wanted:
                at[k].append(f)
        for k in shown:
            seen = set()
            for f in at[k]:
                box = on_screen(f, k, room, top)
                if box[2] > 0 and box[0] < PLAY_RES_X and box[3] > up and box[1] < up + tall:
                    seen.add(box)
            out.append(sorted(seen))
    return out


def faces_on_screen(pieces: Sequence[Piece], trajectories: Sequence[dict], a: float, b: float) -> list[Box] | None:
    """Every face box seen between `a` and `b`, with room for hair, chin and movement around it; None when nobody knows."""
    frames = faces_by_frame(pieces, trajectories, a, b, FACE_ROOM, HAIR_ROOM, counting=True)
    return None if frames is None else sorted({f for found in frames for f in found})


def _looks(media: str, pieces: Sequence[Piece], trajectories: Sequence[dict], src_w: int, src_h: int, a: float, b: float) -> list:
    """A few finished pictures of the stretch, half size and grey, as edge maps."""
    import cv2
    import numpy as np

    cap = cv2.VideoCapture(str(media))
    out = []
    try:
        for k in range(LOOKS):
            src_t, piece = to_source(pieces, a + (b - a) * (k + 0.5) / LOOKS)
            cap.set(cv2.CAP_PROP_POS_MSEC, 1000.0 * src_t)
            ok, frame = cap.read()
            if not ok:
                continue
            _, crop = _crop_at(trajectories[piece.part], src_t)
            if tiles.is_whole(crop, src_h):        # the whole width, in the middle of a taller picture
                pad = int(round((crop[3] - src_h) / 2))
                frame = cv2.copyMakeBorder(frame, pad, pad, 0, 0, cv2.BORDER_CONSTANT)
                x, y, w, h = 0, 0, frame.shape[1], frame.shape[0]
            else:
                w, h, x, y = renderer.crop_boxes([list(crop)], src_w, src_h)[0]
            grey = cv2.cvtColor(frame[y : y + h, x : x + w], cv2.COLOR_BGR2GRAY)
            up, tall = layouts.picture(layouts.of(trajectories[piece.part]))
            small = cv2.resize(grey, (PLAY_RES_X // 2, tall // 2), interpolation=cv2.INTER_AREA)
            edges = np.zeros((PLAY_RES_Y // 2, PLAY_RES_X // 2), dtype=bool)
            edges[up // 2 : up // 2 + tall // 2] = cv2.Canny(small, 80, 180) > 0
            out.append(edges)
    finally:
        cap.release()
    return out


def _overlap(p: Box, q: Box) -> bool:
    return p[0] < q[2] and q[0] < p[2] and p[1] < q[3] and q[1] < p[3]


def find_place(
    shape: float, faces: Sequence[Box], taken: Sequence[Box], edges: Sequence, bottom: float, under: float | None = None,
) -> tuple[int, int, int, int] | None:
    """(centre x, centre y, w, h) of the largest free and calm place, beside or above the speaker if there is a choice.
    `shape` is height over width; `taken` are boxes that must stay visible; `bottom` is the top edge of the captions and
    `under` their lower edge: the band below it is the second choice."""
    import cv2
    import numpy as np

    if not edges:
        return None
    sums = [cv2.integral(e.astype(np.uint8)) for e in edges]

    def density(box: Box) -> float:
        x1, y1, x2, y2 = (int(v) // 2 for v in box)
        return max(float(s[y2, x2] - s[y1, x2] - s[y2, x1] + s[y1, x1]) / max(1, (x2 - x1) * (y2 - y1)) for s in sums)

    def search(widths: Sequence[float], top: float, low: float, clear: float, near: tuple[float, float], step: int,
               calm: float, calm_spot: float) -> tuple[int, int, int, int] | None:
        for share in widths:
            w = int(PLAY_RES_X * share) // 2 * 2
            h = int(w * shape) // 2 * 2
            half_w, half_h = w * POP_OVER / 2 + CLEAR_PX, h * POP_OVER / 2 + clear
            best, best_cost = None, None
            for cy in range(math.ceil(top + half_h), int(low - half_h) + 1, step):
                right = SAFE_RIGHT_LOW if cy + half_h > BUTTONS_FROM_Y else SAFE_X[1]
                for cx in range(int(SAFE_X[0] + half_w), int(right - half_w) + 1, GRID):
                    box = (cx - half_w, cy - half_h, cx + half_w, cy + half_h)
                    if any(_overlap(box, f) for f in faces) or any(_overlap(box, t) for t in taken):
                        continue
                    busy = density(box)
                    if busy > calm:
                        continue
                    cell = (box[2] - box[0]) / 4
                    rows = max(1, int((box[3] - box[1]) / cell))
                    if any(density((box[0] + c * cell, box[1] + r * cell, box[0] + (c + 1) * cell, box[1] + (r + 1) * cell))
                           > calm_spot for r in range(rows) for c in range(4)):
                        continue
                    cost = busy / calm + math.hypot(cx - near[0], cy - near[1]) / 500.0
                    if best_cost is None or cost < best_cost - 1e-9:
                        best, best_cost = (cx, cy, w, h), cost
            if best is not None:
                return best
        return None

    if faces:
        near = (sum(f[0] + f[2] for f in faces) / 2 / len(faces), sum(f[1] + f[3] for f in faces) / 2 / len(faces))
    else:
        near = (PLAY_RES_X / 2, 700.0)
    found = search(WIDTHS, SAFE_TOP, bottom, CLEAR_PX, near, GRID, CALM, CALM_SPOT)
    if found is None and under is not None:
        found = search(UNDER_WIDTHS, under, UNDER_TO_Y, UNDER_CLEAR_PX, (PLAY_RES_X / 2, under), GRID // 5,
                       UNDER_CALM, UNDER_CALM_SPOT)
    return found


@lru_cache(maxsize=512)
def _picture_size(path: str, _mtime: int, _size: int) -> tuple[int, int]:
    """Width and height of a picture that ffmpeg can draw, or an error: a failed reading is not kept for the next clip (HS8)."""
    import subprocess

    got = subprocess.run([ffmpeg_bin.ffmpeg(), "-v", "error", "-xerror", "-i", path, "-frames:v", "1", "-pix_fmt", "rgba",
                          "-f", "image2pipe", "-c:v", "pam", "-"], capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
    end = got.stdout.find(b"ENDHDR\n")
    size = [re.search(rb"%s (\d+)" % key, got.stdout[:200]) for key in (b"WIDTH", b"HEIGHT")]
    w, h = (int(m.group(1)) for m in size) if all(size) else (0, 0)
    pixels = got.stdout[end + 7 :] if end >= 0 else b""
    if got.returncode != 0 or w <= 0 or h <= 0 or not any(pixels[3::4]):
        raise OSError(f"{path} cannot be drawn")
    return w, h


def cutout_file(name: str) -> tuple[Path, float] | None:
    """The picture and its height over width, or None when it is missing or broken (HS8)."""
    import subprocess

    path = CUTOUT_DIR / f"{name}.webp"
    try:
        stat = path.stat()
        size = _picture_size(str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, subprocess.SubprocessError):
        return None
    return path, size[1] / size[0]


def _spoiled(words: Sequence[dict]) -> list[tuple[float, float]] | None:
    """The stretches in which something hurtful is talked about; None when the whole clip is about such a thing."""
    text = " ".join(str(w["text"]) for w in words)
    shots = _shots(words)
    if _GRAVE.search(text) or any(what == "grave" for _, what in shots):
        return None
    near = {i for i, _ in shots} | {i for i, w in enumerate(words) if _TOUCHY.search(str(w["text"]))}
    return [(float(words[i]["start"]) - TOUCHY_S, float(words[i]["end"]) + TOUCHY_S) for i in sorted(near)]


def plan_graphics(
    words: Sequence[dict],
    duration: float,
    *,
    place: Callable[[float, float, float], tuple[int, int, int, int] | None],
    busy_times: Sequence[tuple[float, float]] = (),
) -> tuple[list[Graphic], list[str]]:
    """(the pictures of a clip, names of pictures that were wanted but cannot be used).

    `place(a, b, height over width)` gives a place that is free all that time. `busy_times`: hook, cards, other pictures.
    The plan with the most pictures wins, and of those the one that spreads them best. Feelings come second. Plain words ("the morning") only
    fill up a clip that has too few without them.
    """
    known = cutout_set()
    if known is None:
        return [], [CUTOUT_LIST]
    spoiled = _spoiled(words)
    if spoiled is None:
        return [], []
    broken: list[str] = []
    files: dict[str, tuple[Path, float] | None] = {}
    spots: dict[tuple[float, float, str], tuple[int, int, int, int] | None] = {}
    things = [t for t in named_things(words, known) if not any(a < t.end and t.start < b for a, b in spoiled)]

    def shown(thing: Named, taken: Sequence[Graphic], gap: float) -> Graphic | None:
        """This picture beside the ones already chosen, or None."""
        start = round(thing.start, 3)
        if any(abs(start - g.start) < gap or g.name == thing.name for g in taken):
            return None
        left = duration * SHARE_OF_CLIP - sum(g.end - g.start for g in taken)
        end = round(min(start + SHOW_S, duration - END_CLEAR_S, start + left), 3)
        end = min([end, *(a for a, b in busy_times if a >= start)])
        if end - start < SHOW_MIN_S or any(a < end and start < b for a, b in busy_times):
            return None
        if thing.name not in files:
            files[thing.name] = cutout_file(thing.name)
            if files[thing.name] is None:
                broken.append(thing.name)
        file = files[thing.name]
        if file is None:
            return None
        key = (start, end, thing.name)
        if key not in spots:
            spots[key] = place(start, end, file[1])
        return None if spots[key] is None else Graphic(thing.name, file[0], start, end, *spots[key], thing.words)

    most_here = min(MOST, int(duration * SHARE_OF_CLIP + 1e-9))      # HS7 also holds as a number of pictures

    def chosen(gap: float) -> list[Graphic]:
        out: list[Graphic] = []
        for thing in things:
            if not thing.plain and "face" not in thing.name and len(out) < most_here and (got := shown(thing, out, gap)) is not None:
                out.append(got)
        return out

    best: list[Graphic] = []
    for gap in sorted({BETWEEN_S, *(max(BETWEEN_S, duration / k) for k in (4, 5, 6))}, reverse=True):
        got = chosen(gap)
        if len(got) > len(best):
            best = got
    enough = int(min(ENOUGH, duration / 8.0))
    # a feeling after the things ("happy 19th birthday" is a cake), a plain word last and only up to `enough`
    for plain, most in ((False, most_here), (True, min(enough, most_here))):
        for thing in things:
            if len(best) < most and thing.plain == plain and (got := shown(thing, best, BETWEEN_S)) is not None:
                best = sorted([*best, got], key=lambda g: g.start)
    return best, broken


def may_show(text: str) -> bool:
    """Does the speech name a thing of the set, so that a picture may come if there is a place for it?"""
    known = cutout_set()
    if known is None:
        return False
    words = [{"text": t, "start": 0.0, "end": 0.0} for t in text.split()]
    return _spoiled(words) is not None and any(cutout_file(thing.name) for thing in named_things(words, known))


def graphics_for_clip(
    words: Sequence[dict], duration: float, *, media: str, pieces: Sequence[Piece], trajectories: Sequence[dict],
    src_w: int, src_h: int, bottom: float, under: float | None = None, taken: Sequence[Box] = (), busy_times: Sequence[tuple[float, float]] = (),
) -> tuple[list[Graphic], list[str]]:
    def place(a: float, b: float, shape: float):
        faces = faces_on_screen(pieces, trajectories, a - FACE_SLACK_S, b + FACE_SLACK_S)
        if faces is None:
            return None
        return find_place(shape, faces, taken, _looks(media, pieces, trajectories, src_w, src_h, a, b), bottom, under)

    return plan_graphics(words, duration, place=place, busy_times=busy_times)


def overlay_filters(index: int, k: int, graphic: Graphic, fps: float, v_in: str, v_out: str) -> tuple[list[str], list[str]]:
    """(input arguments, filter chains) that draw one picture with a short pop in and a quick fade out."""
    length = graphic.end - graphic.start
    size = f"if(lt(t,{POP_S * 0.6:.3f}),0.6+{(POP_OVER - 0.6) / (POP_S * 0.6):.4f}*t,if(lt(t,{POP_S}),{POP_OVER}-{(POP_OVER - 1) / (POP_S * 0.4):.4f}*(t-{POP_S * 0.6:.3f}),1))"
    return (
        ["-loop", "1", "-framerate", f"{fps:g}", "-t", f"{length:.3f}", "-i", str(graphic.path)],
        [
            f"[{index}:v]format=rgba,fade=out:st={max(0.0, length - 0.1):.3f}:d=0.1:alpha=1,scale=w='trunc({graphic.w}*({size})/2)*2':h='trunc({graphic.h}*({size})/2)*2'"
            f":eval=frame:flags=bicubic,setpts=PTS+{graphic.start:.3f}/TB[gr{k}]",
            f"[{v_in}][gr{k}]overlay=x='{graphic.x}-w/2':y='{graphic.y}-h/2':eval=frame:eof_action=pass"
            f":enable='between(t,{graphic.start:.3f},{graphic.end:.3f})'[{v_out}]",
        ],
    )
