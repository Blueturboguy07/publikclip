"""The context card from planning to the finished record, for every kind of clip (CARD1 to CARD5).

test_card_after_hook.py covers the drawing. Here each clip starts as speech (or as a wordless or
ready-made video), goes through the real AutoclipStage, is drawn by the real build_unit_ass and, for
the finished record, goes through the real RenderStage. Only the language model, the voice engine,
the frame reader, the encoder and the checks that read the encoded video are replaced.

What must come out is worked out here, from docs/INVARIANTS.md and nothing else, by `Expected`:

- T is the length of the whole clip in output seconds, F the length of its first piece. For a clip
  of one moment the first piece is the whole clip, so F = T, after tightening.
- The windows the rules start from are the published ones. Spoken clip: the hook is on [0, 2.4), at
  most until 0.1 s before the first piece ends; the card is planned on [0, 2.5), at most until 0.2 s
  before the first piece ends and never shorter than 1 s. Finished edits and clips written from
  their frames: hook for a third of the clip, at most 2.6 s; the card 0.3 s later for 4 s, at most
  until 0.2 s before the clip ends.
- CARD1: when both are shown and overlap, the card starts at the hook's end and keeps its length,
  cut at T. It is drawn only if at least 2.0 s of it are left. That is the drawn length after the
  move, measured on the decimal times, so a moved card planned shorter than 2.0 s is never drawn.
- CARD3: a card that does not move keeps its times and has no minimum.
- CARD2: `layers` and `layer_types` have the card if and only if it is drawn. A clip left with no
  layer that counts is refused with the same words as the same clip without a card.

Speech is placed on whole milliseconds and the expected values are worked out in whole milliseconds.
"""

from __future__ import annotations

import json
import re
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings, strategies as st

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import cards, finished, frame1
from publikclip_pipeline.autoclip_profile import probe as probe_mod
from publikclip_pipeline.autoclip_profile import render as ac_render
from publikclip_pipeline.autoclip_profile import voice
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin, qc, renderer
from publikclip_pipeline.render.stage import RenderStage
from publikclip_pipeline.scoring import llm as llm_mod
from test_card_after_hook import ASS_TOL, SEEDED, _card_window, _context_layers, _dialogues, _hook_window, _overlap
from card_proofs import proves_cards
from headline_answers import answers_headlines

CARD = "Live studio finals tonight, a big bonus prize round"
VO_LINE = "Producers confirmed backstage that three backup keys failed during afternoon rehearsal."
HOOKS = {
    "curiosity_gap": "Box seven mystery revealed live", "bold_claim": "Box seven changes the whole round",
    "relatable_pain": "Box seven left everyone speechless", "pattern_interrupt": "Box seven stopped the studio",
    "visual_shock": "Box seven shocked the entire crowd",
}
BAD_HOOKS = {name: "Nope" for name in HOOKS}  # one word: a hook text has 3 to 8
HEARD = "Nobody guessed which box still holds ten thousand dollars"   # said at the start of a spoken clip
NUMBERS = ["seven", "four", "twelve", "nine", "twenty", "eleven"]  # no two clips of a job may share a hook text

# Plain words without greetings, fillers, sponsor phrases or anything the card says.
POOLS = [
    "Nobody guessed which box still holds ten thousand dollars because every contestant thought number seven was "
    "empty until our host slowly opened that heavy golden lid while cameras rolled and people held their breath",
    "Then she traded her safe money for one mystery key and walked toward the giant vault where eleven locks "
    "waited under bright lights as her family watched from behind thick glass without saying anything at all",
    "Suddenly the door moved and inside stood a red sports car with her own name painted across both sides "
    "which made the whole crowd jump up shouting while the champion simply sat down on the floor laughing",
]
CONTEXT_POOL = (
    "He never told anyone which box still holds ten thousand dollars because every contestant thought number seven was "
    "empty until our host slowly opened that heavy golden lid while cameras rolled"
)


def _s(ms: int) -> float:
    return round(ms / 1000, 3)


def _say(text: str, start: int, end: int, sentences: int = 1) -> list[dict]:
    """`text` spoken evenly from start to end (ms), about 0.27 s a word, as one or two sentences."""
    pool = text.split()
    count = max(3, min(len(pool), round((end - start) / 270)))
    step = (end - start) / count
    middle = count // 2
    middle += pool[middle] == "ten" and pool[middle + 1] == "thousand"   # never a full stop inside a spoken number
    stops = {count - 1} if sentences == 1 else {middle, count - 1}
    words = []
    for i in range(count):
        a = round(start + i * step)
        b = end if i == count - 1 else round(start + i * step + 0.8 * step)
        words.append({"word": pool[i] + ("." if i in stops else ""), "start": _s(a), "end": _s(b)})
    return words


# ---------------------------------------------------------------------------
# A clip to plan
# ---------------------------------------------------------------------------

SHORT_TAIL = 250   # a one-moment clip under 20 s runs this long past its last word
PIECE_TAIL = 350   # and each piece of a storyline this long
LEAD = 120         # a trimmed start sits this long before its first word


@dataclass(frozen=True)
class Shape:
    """One clip. `pieces` are the output lengths of its pieces in ms. One piece is a clip of one moment."""

    pieces: tuple[int, ...]
    opening: str = "plain"      # "plain", "junk" (filler words cut), "dark" (dark start cut), "pause" (silence cut)
    hooks: str = "valid"        # "valid", "invalid", "off"
    card: str = CARD
    card_adds_info: bool = True
    vo: bool = False
    vo_position: str = "hook"
    leans_on_context: bool = False   # opens with "He ...": such a clip needs a card
    at: int = 2000              # where in the source it is said
    kind: str = "spoken"        # "spoken", "finished" (ready-made vertical edit), "frames" (texts from the frames)

    @property
    def total(self) -> int:
        return sum(self.pieces)


@dataclass
class Source:
    words: list[dict] = field(default_factory=list)
    clips: list[dict] = field(default_factory=list)
    silent: list[tuple[int, int]] = field(default_factory=list)
    dark: list[tuple[int, int]] = field(default_factory=list)
    edits: list[dict] = field(default_factory=list)
    shape_of: dict[int, Shape] = field(default_factory=dict)   # by the clip's number in the job
    end: int = 0


def _scored(start: int, end: int, score: float) -> dict:
    return {"start": _s(start), "end": _s(end), "score": score, "final_score": score, "summary": "box seven", "hook": 9,
            "hook_type": "claim", "funniness": 5, "shock": 7, "curiosity_gap": 8, "value": 6, "self_contained": True,
            "bait_phrases": [], "punchline_index": -1, "best_platform": "shorts"}


def _add_spoken(src: Source, shape: Shape) -> None:
    """Speech whose pieces come out of the planner exactly as long as the shape says."""
    story, moments = len(shape.pieces) > 1, []
    src.shape_of[len(src.clips)] = shape
    at = max(src.end, shape.at)
    for n, length in enumerate(shape.pieces):
        tail = PIECE_TAIL if story else SHORT_TAIL
        pool = CONTEXT_POOL if (n == 0 and shape.leans_on_context) else POOLS[n]
        # A storyline takes no piece said in under 2.5 s (use 2.51 s where float error must not matter).
        # Its first piece gets shorter when a dark start is cut, a later one when its filler words are.
        opening = shape.opening if n == 0 else ("junk" if length < 2500 else "plain")
        start, sentences = at, 1 + story
        if opening == "junk":
            src.words += [{"word": "Um,", "start": _s(at), "end": _s(at + 300)},
                          {"word": "so", "start": _s(at + 350), "end": _s(at + 600)}]
            at += 800
        elif opening == "dark":
            src.words += _say("Look here now", at, at + 900)
            src.dark.append((at - 1000, at + 1000))
            at += 1100
            sentences += 1
        first = at + LEAD if opening in ("junk", "dark") else at
        last = at + length - tail
        if opening == "pause":
            # 1.4 s of speech, a silence, the rest. Tightening leaves 0.12 s of silence at each side, and takes
            # out no more than about a third of what was said, so a short clip gets a shorter silence.
            silence = 2000 if length >= 3900 else 1000
            src.words += _say(pool, first, first + 1400)
            src.silent.append((first + 1400, first + 1640 + silence))
            src.words += _say(POOLS[1], first + 1640 + silence, last + silence)
            last += silence
        else:
            src.words += _say(pool, first, last, 1 + story)
        moments.append({"moment": len(src.clips), "first_sentence": 0, "last_sentence": sentences - 1})
        src.clips.append(_scored(start, last + tail + 50, round(0.95 - 0.02 * len(src.clips), 2)))
        at = -(-(last + 30000) // 1000) * 1000
    src.end = at
    if story:
        src.edits.append({"relation": "setup_payoff", "reason": "The trade explains the shocked crowd later.",
                          "segments": moments})


def _source(shapes: list[Shape]) -> Source:
    src = Source()
    for shape in shapes:
        if shape.kind == "spoken":
            _add_spoken(src, shape)
        else:
            start = 0 if shape.kind == "finished" else src.end
            src.shape_of[len(src.clips)] = shape
            src.clips.append(_scored(start, start + shape.total, round(0.95 - 0.02 * len(src.clips), 2)))
            src.end = start + shape.total + (0 if shape.kind == "finished" else 30000)
    return src


class _Model:
    """The language model: proposes the storylines of the job and writes the texts of each clip."""

    backend, model = "gemini", "fake-model"

    def __init__(self, src: Source):
        self.src = src

    def _entry(self, index: int) -> dict:
        shape = self.src.shape_of[index]
        hooks = BAD_HOOKS if shape.hooks == "invalid" else HOOKS
        number = NUMBERS[list(self.src.shape_of).index(index)]
        return {
            "sendability": 9, "niche_fit": 9, "payoff_complete": 9, "payoff_sentence": -1, "violates_brief": False,
            "violation_reason": "", "sponsor_read": False, "sensitive_topic": False, "context_card": shape.card,
            "card_adds_info": shape.card_adds_info, "vo_line": VO_LINE if shape.vo else "",
            "vo_position": shape.vo_position, "keep_pauses": [],
            "hook_variants": {name: text.replace("seven", number) for name, text in hooks.items()},
        }

    @answers_headlines
    @proves_cards
    def generate_json(self, prompt, schema, images=None):
        props = (schema or {}).get("properties", {})
        asked = [int(n) for n in re.findall(r"=== Clip (\d+)", prompt)]
        if "edits" in props:
            return {"edits": [dict(edit) for edit in self.src.edits]}
        if "sendability" in props:
            return self._entry(asked[0])
        if "sendability" in props.get("clips", {}).get("items", {}).get("properties", {}):
            return {"clips": [{"index": n, **self._entry(n)} for n in asked]}
        return {}


@dataclass
class Clip:
    """What the planner made of one shape: a kept clip, or the reason it refused it."""

    unit: dict | None
    refusal: str


@dataclass
class Job:
    clips: list[Clip]
    out: dict | None       # the planner's answer, None when no clip of the job was kept
    prior: dict
    settings: object


def _offline(*_a, **_k):
    raise RuntimeError("offline")


def _speak(_text, out_wav, engine="kokoro", voice="af_heart"):
    Path(out_wav).parent.mkdir(parents=True, exist_ok=True)
    Path(out_wav).write_bytes(b"not a sound")
    return {"engine": engine, "voice": voice, "duration": 3.0}


def _refusals(error: str) -> dict[int, str]:
    """The reasons in the planner's "no clip passed" message, by clip number."""
    whole = re.search(r"finished edit: ([\w,]+)", error)
    return {0: whole[1]} if whole else {int(n): why for n, why in re.findall(r"clip (\d+): ([\w,]+)", error)}


def _plan(root: Path, *shapes: Shape, **options) -> Job:
    """Plan one job with the real AutoclipStage. All shapes are of one kind. Files go under `root`."""
    src, kind = _source(list(shapes)), shapes[0].kind
    grid = 0.05
    rms = np.full(int(src.end / 1000 / grid) + 200, 0.1)
    for a, b in src.silent:
        rms[int(a / 1000 / grid):int(b / 1000 / grid)] = 0.0
    root.mkdir(parents=True, exist_ok=True)
    curves, media = root / "curves.json", root / "show.mp4"
    curves.write_text(json.dumps({"rms": rms.tolist(), "grid_sec": grid, "arousal": [0.1] * len(rms), "arousal_grid_sec": grid}))
    media.write_bytes(b"")

    def look(_cls, path, start, end):
        times = start + np.arange(int(round((end - start) * probe_mod.FPS))) / probe_mod.FPS
        luma = np.full(len(times), 120.0)
        for a, b in src.dark:
            luma[(times >= a / 1000) & (times < b / 1000)] = 0.0
        return probe_mod.Probe(media=path, start=start, frames=np.zeros((len(times), 2, 2), np.uint8), luma=luma)

    width, height = (1080, 1920) if kind == "finished" else (1280, 720)
    # HS1: info_card is off unless requested; these tests exercise CARD1-CARD13 info-card shapes.
    settings_ = config.Settings(profile="autoclip", autoclip={
        "title": "Game Show Live", "min_length_s": 0.5, "two_layer_share": 0.0, "hook_overlay": shapes[0].hooks != "off",
        "vo": any(shape.vo for shape in shapes), "finished_edit": kind == "finished", "action_text_from_frames": kind == "frames",
        "info_card": True,
        **options,
    })
    segments = [{"start": 0.0, "end": src.end / 1000, "speaker": 0, "words": src.words}] if src.words else []
    prior = {
        "ingest": {"media_path": str(media), "title": "Game Show Live",
                   "probe": {"duration_sec": src.end / 1000, "width": width, "height": height}},
        "asr": {"mode": "action" if kind == "frames" else "speech", "segments": segments, "word_count": len(src.words)},
        "diarize": {"segments": segments},
        "events": {"timeline": [], "curves_path": str(curves)},
        "candidates": {"candidates": []},
        "score": {"clips": src.clips},
    }
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("PUBLIKCLIP_HOME", str(root / "home"))
        mp.setattr(llm_mod, "make_client", lambda *_a, **_k: _Model(src))
        mp.setattr(registry, "ensure", _offline)
        mp.setattr(probe_mod.Probe, "load", classmethod(look))
        mp.setattr(frame1, "check_frame1", lambda *_a, **_k: {"checked": False, "face": None, "motion": 0.0, "ok": True})
        mp.setattr(frame1, "load_face_detector", lambda *_a, **_k: None)
        mp.setattr(finished, "sample_frames", lambda *_a, **_k: [np.zeros((192, 108, 3), np.uint8)])
        mp.setattr(voice, "available", lambda _engine: True)
        mp.setattr(voice, "synthesize", _speak)
        job = queue.create_job("file", str(media), json.dumps(settings_.to_json()))
        ctx = queue._StageScopedContext(  # noqa: SLF001
            job=job, settings=settings_, progress=lambda *_a, **_k: None, stage_name="autoclip", prior=prior)
        try:
            out, refused = AutoclipStage().run(ctx), {}
        except queue.StageError as err:
            out, refused = None, _refusals(str(err))
            assert refused, f"not a refusal of a clip: {err}"
    if out is not None:
        refused = {int(n): ",".join(entry["reasons"]) for n, entry in out["rejected"].items()}
    clips = [Clip((out or {"units": {}})["units"].get(str(n)), refused.get(n, "")) for n in src.shape_of]
    for shape, clip in zip(shapes, clips):
        if clip.unit is not None:
            # The clip is the one that was asked for. Everything below rests on this.
            assert round(clip.unit["duration"] * 1000) == shape.total, (shape, clip.unit["duration"])
            assert len(clip.unit["segments"]) == len(shape.pieces)
            assert clip.unit["kind"] == ("storyline" if len(shape.pieces) > 1 else "single")
    return Job(clips, out, prior, settings_)


class _Fixed(queue.Stage):
    schema_version = 1

    def __init__(self, name: str, data: dict):
        self.name, self._data = name, data

    def run(self, ctx) -> dict:
        return self._data


def _render(root: Path, job: Job) -> dict[int, dict]:
    """The finished records of a planned job from the real RenderStage, each with its subtitle file as `doc`."""

    def no_encoding(*args, **kwargs):
        Path(kwargs["out_path"] if "out_path" in kwargs else args[1]).write_bytes(b"not a video")

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("PUBLIKCLIP_HOME", str(root / "home"))
        mp.setattr(ffmpeg_bin, "ensure_capable", lambda progress=None: True)
        mp.setattr(ffmpeg_bin, "supports_captions", lambda: True)
        mp.setattr(ac_render, "render_unit", no_encoding)
        mp.setattr(renderer, "verify_output",
                   lambda _p, d, *_a, **_k: {"ok": True, "streams": True, "width": 1080, "height": 1920, "duration": d})
        mp.setattr(qc, "verify_burned_subtitles",
                   lambda *_a, **_k: qc.SubtitleQCResult(ok=True, reason="", non_black_start=True))
        queued = queue.create_job("file", job.prior["ingest"]["media_path"], json.dumps(job.settings.to_json()))
        trajectories = {}
        for n, unit in job.out["units"].items():
            for k, piece in enumerate(unit["segments"]):
                key = n if k == 0 else f"{n}.{k}"
                path = queued.dir / f"camera_{key}.json"
                frames = int((piece["end"] - piece["start"]) * 25 + 25)
                path.write_text(json.dumps({"fps": 25, "frames": [[0.0, 0.0, 405.0, 720.0]] * frames, "cuts": [], "punches": []}))
                trajectories[key] = str(path)
        prior = {**job.prior, "autoclip": job.out, "camera": {"trajectories": trajectories}}
        stages = [_Fixed(name, data) for name, data in prior.items()] + [RenderStage()]
        result = queue.run_stages(queued, stages, lambda *_a, **_k: None)["render"]
        return {o["clip"]: {**o, "doc": Path(o["ass"]).read_text()} for o in result["outputs"]}


# ---------------------------------------------------------------------------
# What the rules say (a small model, in whole milliseconds)
# ---------------------------------------------------------------------------


def _windows(shape: Shape) -> tuple[tuple[int, int], tuple[int, int]]:
    """The published hook and card windows of a clip, before the rules."""
    if shape.kind == "spoken":
        first = shape.pieces[0]
        return (0, min(2400, first - 100)), (0, max(1000, min(2500, first - 200)))
    hook_end = min(2600, round(shape.total / 3))
    return (0, hook_end), (hook_end + 300, min(hook_end + 4300, shape.total - 200))


def _hook_should_be(shape: Shape) -> tuple[int, int] | None:
    return _windows(shape)[0] if shape.hooks == "valid" else None


def _adds_info(shape: Shape) -> bool:
    """CARD13: a clip whose words were cut is asked again, and then what the plan said of its card no longer counts."""
    cut = shape.kind == "spoken" and shape.opening == "dark"   # filler words come before what the writer saw
    return shape.card_adds_info or cut


def _card_should_be(shape: Shape) -> tuple[int, int] | None:
    """When the card is on screen, or None when it is not."""
    if shape.card not in (CARD, HEARD) or not _adds_info(shape):
        return None                                        # refused for its wording
    hook, (start, end) = _hook_should_be(shape), _windows(shape)[1]
    if hook is None or not (max(start, hook[0]) < min(end, hook[1])):
        return start, end                                  # CARD3: nothing to move away from
    moved = (hook[1], min(hook[1] + (end - start), shape.total))
    return moved if moved[1] - moved[0] >= 2000 else None  # CARD1


def _other_layers(shape: Shape) -> set[str]:
    return ({"storyline"} if len(shape.pieces) > 1 else set()) | ({"vo"} if shape.vo else set())


def _near(window, expected: tuple[int, int] | None) -> bool:
    if window is None or expected is None:
        return window is None and expected is None
    return all(abs(got - want / 1000) <= ASS_TOL for got, want in zip(window, expected))


def _recorded(layers: list[dict]) -> tuple[float, float] | None:
    """The one context card in a layer list, or None."""
    found = _context_layers(layers)
    assert len(found) <= 1, f"the card is recorded more than once: {found}"
    if not found:
        return None
    assert found[0]["text"] in (CARD, HEARD) and found[0]["adds_info"] is True
    return found[0]["start_s"], found[0]["end_s"]


def _check_kept(shape: Shape, unit: dict, final: dict) -> None:
    """Plan, picture and finished record all show the card the rules ask for, and nothing else."""
    if unit["card"]:
        assert unit["card"]["text"] == shape.card
    card, hook = _card_should_be(shape), _hook_should_be(shape)
    counted = _other_layers(shape) | ({"card"} if card else set())
    assert counted, "a clip without a layer that counts was kept"

    planned = unit["card"] and (unit["card"]["start"], unit["card"]["end"])
    assert _near(planned or None, card), f"planned {planned}, the rules say {card}"
    assert _near(_recorded(unit["layers"]), card), f"plan records {unit['layers']}, the rules say {card}"
    assert set(unit["layer_types"]) == counted

    drawn, hook_drawn = _card_window(final["doc"]), _hook_window(final["doc"])
    assert _near(hook_drawn, hook), f"hook drawn {hook_drawn}, planned {hook}"
    assert _near(drawn, card), f"drawn {drawn}, the rules say {card}"
    if card:
        shown = " ".join(text for _, _, text in _dialogues(final["doc"], "Card_"))
        assert all(word in shown for word in shape.card.replace(",", "").split()), shown
        assert not (hook and _overlap(drawn, hook_drawn)), "CARD4: hook and card together"

    for layers in (final["layers"], final["evidence"]["layers"]):
        assert _near(_recorded(layers), card), f"finished clip records {layers}, the rules say {card}"
    assert set(final["originality"]) == counted
    assert final["excluded"] is False, final["exclude_reason"]


def _without_card(shape: Shape) -> Shape:
    return replace(shape, card="", card_adds_info=False)


def _check(shape: Shape, **options) -> Clip:
    """Plan and finish one clip and hold everything it says about its card against the rules."""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        job = _plan(root / "a", shape, **options)
        clip = job.clips[0]
        if _card_should_be(shape) is None:
            # Kept or refused exactly as the same clip without a card (CARD2).
            bare = _plan(root / "b", _without_card(shape), **options).clips[0]
            assert (clip.unit is None, clip.refusal) == (bare.unit is None, bare.refusal)
            if not _other_layers(shape):
                assert clip.unit is None, f"kept with no layer that counts: {clip.unit['layers']}"
                # The card is the only thing wrong with it: given another layer, or a good card, it is kept.
                fixed = replace(shape, vo=True) if shape.kind == "spoken" else replace(shape, card=CARD, card_adds_info=True)
                assert _plan(root / "c", fixed, **options).clips[0].unit is not None
            elif not shape.leans_on_context and not options:
                assert clip.unit is not None, f"another layer counts, but the clip is refused: {clip.refusal}"
        else:
            assert clip.unit is not None, f"the card fits, but the clip is refused: {clip.refusal}"
        if clip.unit is not None:
            _check_kept(shape, clip.unit, _render(root / "a", job)[0])
        return clip


# ---------------------------------------------------------------------------
# Every kind of clip, with the times written out
# ---------------------------------------------------------------------------

HOOK = (0, 2400)
FULL = (2400, 4900)

# (shape, hook, card): None for a card that must be missing. Written by hand from the rules.
KEPT = {
    "one_moment": (Shape((8000,)), HOOK, FULL),
    "one_moment_card_ends_with_the_clip": (Shape((4900,)), HOOK, FULL),
    "one_moment_card_cut_at_the_end": (Shape((4890,)), HOOK, (2400, 4890)),
    "one_moment_two_seconds_left": (Shape((4400,)), HOOK, (2400, 4400)),
    "one_moment_long": (Shape((15000,)), HOOK, FULL),
    "filler_words_cut": (Shape((5000,), opening="junk"), HOOK, FULL),
    "filler_words_cut_two_seconds_left": (Shape((4400,), opening="junk"), HOOK, (2400, 4400)),
    "dark_start_cut": (Shape((5000,), opening="dark"), HOOK, FULL),
    "dark_start_cut_two_seconds_left": (Shape((4400,), opening="dark"), HOOK, (2400, 4400)),
    "silence_cut": (Shape((5000,), opening="pause"), HOOK, FULL),
    "silence_cut_two_seconds_left": (Shape((4400,), opening="pause"), HOOK, (2400, 4400)),
    "storyline_short_first_long_rest": (Shape((2500, 8000)), HOOK, (2400, 4700)),
    "storyline_short_first_short_rest": (Shape((2500, 1900)), HOOK, (2400, 4400)),
    "storyline_middling_first_long_rest": (Shape((3500, 8000)), HOOK, FULL),
    "storyline_middling_first_short_rest": (Shape((3500, 1900)), HOOK, FULL),
    "storyline_long_first_long_rest": (Shape((9000, 6000)), HOOK, FULL),
    "storyline_long_first_short_rest": (Shape((9000, 1900)), HOOK, FULL),
    "storyline_card_over_the_join": (Shape((2600, 3000)), HOOK, (2400, 4800)),
    "storyline_three_pieces": (Shape((2500, 2500, 2500)), HOOK, (2400, 4700)),
    "storyline_three_pieces_long": (Shape((4000, 1900, 3000)), HOOK, FULL),
    "storyline_first_piece_cut_to_2_3s": (Shape((2300, 5000), opening="dark"), (0, 2200), (2200, 4300)),
    "storyline_first_piece_cut_to_2_2s": (Shape((2200, 5000), opening="dark"), (0, 2100), (2100, 4100)),
    "storyline_first_piece_cut_short_rest": (Shape((2200, 1900), opening="dark"), (0, 2100), (2100, 4100)),
    "storyline_filler_words_cut": (Shape((4600, 3000), opening="junk"), HOOK, FULL),
    # A card planned under 2.0 s that has to move is not drawn. The storyline keeps the clip.
    "storyline_first_piece_cut_to_2_19s": (Shape((2190, 5000), opening="dark"), (0, 2090), None),
    "storyline_first_piece_cut_to_2s": (Shape((2000, 9000), opening="dark"), (0, 1900), None),
    "storyline_rest_too_short": (Shape((2500, 1890)), HOOK, None),
    "voice": (Shape((8000,), vo=True), HOOK, FULL),
    "voice_at_the_payoff": (Shape((8000,), vo=True, vo_position="payoff"), HOOK, FULL),
    "voice_two_seconds_left": (Shape((4400,), vo=True), HOOK, (2400, 4400)),
    "voice_too_short_for_the_card": (Shape((4390,), vo=True), HOOK, None),
    "voice_silence_cut_too_short": (Shape((4390,), vo=True, opening="pause"), HOOK, None),
    "voice_dark_start_too_short": (Shape((4390,), vo=True, opening="dark"), HOOK, None),
    "voice_very_short": (Shape((2300,), vo=True), (0, 2200), None),
    "voice_on_a_storyline": (Shape((2500, 5000), vo=True), HOOK, (2400, 4700)),
    "voice_on_a_storyline_without_room": (Shape((2500, 1890), vo=True), HOOK, None),
    # Hooks turned off: nothing is in the way, so the card opens the clip and has no minimum.
    "no_hook": (Shape((8000,), hooks="off"), None, (0, 2500)),
    "no_hook_short": (Shape((3000,), hooks="off"), None, (0, 2500)),
    "no_hook_very_short": (Shape((2000,), hooks="off"), None, (0, 1800)),
    "no_hook_silence_cut": (Shape((4000,), hooks="off", opening="pause"), None, (0, 2500)),
    "no_hook_silence_cut_to_2_5s": (Shape((2500,), hooks="off", opening="pause"), None, (0, 2300)),
    "no_hook_silence_cut_to_2_1s": (Shape((2100,), hooks="off", opening="pause"), None, (0, 1900)),
    "no_hook_storyline": (Shape((2500, 5000), hooks="off"), None, (0, 2300)),
    "no_hook_storyline_first_piece_cut": (Shape((2000, 5000), hooks="off", opening="dark"), None, (0, 1800)),
    "no_hook_voice": (Shape((4000,), hooks="off", vo=True), None, (0, 2500)),
    # Ready-made edits and clips written from their frames: the card is planned after the hook already.
    "finished_edit": (Shape((33000,), kind="finished"), (0, 2600), (2900, 6900)),
    "finished_edit_6s": (Shape((6000,), kind="finished"), (0, 2000), (2300, 5800)),
    "finished_edit_short": (Shape((3000,), kind="finished"), (0, 1000), (1300, 2800)),
    "finished_edit_1s": (Shape((990,), kind="finished"), (0, 330), (630, 790)),
    "finished_edit_no_hook": (Shape((33000,), kind="finished", hooks="off"), None, (2900, 6900)),
    "frames": (Shape((14000,), kind="frames"), (0, 2600), (2900, 6900)),
    "frames_short": (Shape((3000,), kind="frames"), (0, 1000), (1300, 2800)),
    "frames_no_hook": (Shape((14000,), kind="frames", hooks="off"), None, (2900, 6900)),
}


@pytest.mark.parametrize("name", KEPT)
def test_clip_shows_and_records_the_card_the_rules_ask_for(name):
    shape, hook, card = KEPT[name]
    assert (_hook_should_be(shape), _card_should_be(shape)) == (hook, card), "the model disagrees with the table"
    assert _check(shape).unit is not None


@pytest.mark.parametrize("shape", [
    Shape((4390,)),
    Shape((3000,)),
    Shape((2400,)),
    Shape((2000,)),
    Shape((4390,), opening="junk"),
    Shape((4390,), opening="dark"),
    Shape((2200,), opening="dark"),
    Shape((4390,), opening="pause"),
    Shape((3900,), opening="pause"),
], ids=["just_under", "3s", "hook_almost_fills_it", "2s", "filler_words_cut", "dark_start_cut", "dark_start_cut_2_2s",
        "silence_cut", "silence_cut_3_9s"])
def test_one_moment_without_room_for_the_card_is_refused_like_one_without_a_card(shape):
    assert _card_should_be(shape) is None
    clip = _check(shape)
    assert clip.unit is None and clip.refusal


@pytest.mark.parametrize("kind", ["finished", "frames"])
@pytest.mark.parametrize("total", [750, 600])
def test_card_that_is_on_screen_for_no_time_does_not_count(kind, total):
    """In a clip of 0.75 s or less the card would end when it starts, or before. Nobody sees it (CARD2)."""
    shape = Shape((total,), kind=kind)
    start, end = _windows(shape)[1]
    assert end <= start
    with tempfile.TemporaryDirectory() as folder:
        clip, bare = (_plan(Path(folder) / name, s).clips[0] for name, s in (("a", shape), ("b", _without_card(shape))))
    assert clip.unit is None and clip.refusal, f"kept with a card nobody sees: {clip}"
    assert (clip.unit is None, clip.refusal) == (bare.unit is None, bare.refusal)


@pytest.mark.parametrize("stacked", [False, True], ids=["not_stacked", "stacked"])
@pytest.mark.parametrize("hook", [None, (0.0, 0.25), (0.0, 0.55), (0.0, 0.7), (0.65, 0.7)],
                         ids=["no_hook", "hook_before", "hook_touches", "hook_over_the_card", "hook_after"])
@pytest.mark.parametrize("card", [(0.55, 0.55), (0.55, 0.54), (0.55, 0.4), (0.0, 0.0)],
                         ids=["ends_as_it_starts", "ends_just_before", "ends_well_before", "empty_at_zero"])
@pytest.mark.parametrize("total", [0.75, 12.0])
def test_card_whose_end_is_not_after_its_start_is_never_placed(total, card, hook, stacked):
    """CARD2 has no exception: not without a hook, not next to one, not with stacking allowed, not in a long clip."""
    assert cards.place_card(card, hook, total, stacked=stacked) is None


@pytest.mark.parametrize("hook, stacked", [(None, False), (None, True), ((0.0, 0.25), False), ((0.0, 0.25), True), ((0.0, 0.7), True)],
                         ids=["no_hook", "no_hook_stacked", "hook_before", "hook_before_stacked", "hook_over_the_card_stacked"])
def test_card_that_is_on_screen_for_any_time_keeps_its_place(hook, stacked):
    """The other side of the edge: a card that does not move has no minimum (CARD3, CARD4)."""
    assert cards.place_card((0.55, 0.56), hook, 0.76, stacked=stacked) == (0.55, 0.56)


def test_the_length_that_counts_is_after_the_cuts():
    """6.3 s of source is room enough, but only 4.3 s are left once the silence is out."""
    with tempfile.TemporaryDirectory() as folder:
        clip = _plan(Path(folder), Shape((4300,), opening="pause", vo=True)).clips[0]
    source = clip.unit["end"] - clip.unit["start"]
    assert source > 5.0 > clip.unit["duration"], (source, clip.unit["duration"])
    assert clip.unit["card"] is None and clip.unit["layer_types"] == ["vo"]


# ---------------------------------------------------------------------------
# Exactly 2.0 s: decimal times, wherever in the source the clip is said
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("first", range(2200, 2510, 10))
def test_exactly_two_seconds_after_the_join(first):
    """The hook ends 0.1 s before the first piece does, so a rest of 1.9 s leaves exactly 2.0 s."""
    opening = "dark" if first < 2500 else "plain"
    assert _card_should_be(Shape((first, 1900), opening)) == (first - 100, first + 1900)
    _check(Shape((first, 1900), opening))
    assert _card_should_be(Shape((first, 1890), opening)) is None
    _check(Shape((first, 1890), opening))


@pytest.mark.parametrize("at", [2000, 7300, 33100, 61700, 100900, 3599300])
def test_the_edge_does_not_depend_on_where_the_clip_is_said(at):
    """The same lengths come out of different subtractions. 2.0 s is 2.0 s in all of them."""
    for shape in (Shape((2200, 5000), "dark", at=at), Shape((2200, 1900), "dark", at=at), Shape((4400,), at=at),
                  Shape((2510, 1890), at=at)):
        assert _card_should_be(shape) is not None
        _check(shape)
    for shape in (Shape((2190, 5000), "dark", at=at), Shape((4390,), at=at), Shape((2510, 1880), at=at)):
        assert _card_should_be(shape) is None
        _check(shape)


# ---------------------------------------------------------------------------
# A card refused for its wording is not drawn and not recorded
# ---------------------------------------------------------------------------

BAD_CARDS = {
    "too_short": ("Hi", True),
    "too_long": (" ".join(["Backstage"] + ["notes about regional qualifiers"] * 8), True),
    "talks_about_the_prompt": ("According to the video they raised twenty million", True),
    "says_what_is_heard": (HEARD, True),   # accepted since CARD11
    "adds_nothing": (CARD, False),
    "empty": ("", True),
}
CARRIERS = {
    "one_moment": Shape((8000,)),
    "one_moment_no_hook": Shape((8000,), hooks="off"),
    "voice": Shape((8000,), vo=True),
    "storyline": Shape((3500, 5000)),
    "finished_edit": Shape((33000,), kind="finished"),
    "frames": Shape((14000,), kind="frames"),
}


@pytest.mark.parametrize("carrier, wording", [
    (carrier, wording) for carrier in CARRIERS for wording in BAD_CARDS
    if wording != "says_what_is_heard" or CARRIERS[carrier].kind == "spoken"   # nothing is heard in the others
])
def test_card_refused_for_its_wording(carrier, wording):
    text, adds_info = BAD_CARDS[wording]
    shape = replace(CARRIERS[carrier], card=text, card_adds_info=adds_info)
    clip = _check(shape)
    if wording == "says_what_is_heard":
        # CARD11 replaced `restates_audio`: the card may say what the clip says, so it counts and the clip is kept.
        assert clip.unit is not None and clip.unit["card"]["text"] == HEARD and clip.unit["card_reject"] is None
    else:
        assert (clip.unit is not None) == bool(_other_layers(shape))


# ---------------------------------------------------------------------------
# No valid hook text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", [
    Shape((8000,)), Shape((3000,)), Shape((3500, 5000)), Shape((2000, 5000), "dark"), Shape((8000,), vo=True),
    Shape((3000,), vo=True), Shape((33000,), kind="finished"), Shape((14000,), kind="frames"),
    Shape((3000,), leans_on_context=True),   # it needs its card, and has it: no hook takes the room
], ids=["one_moment", "one_moment_3s", "storyline", "storyline_first_piece_cut", "voice", "voice_3s", "finished_edit", "frames",
        "needs_its_card_3s"])
def test_clip_without_a_valid_hook_text_is_refused_for_that_and_not_for_its_card(shape):
    """No hook is in the way, so the card keeps its place and counts (CARD3). What is missing is the hook text."""
    with tempfile.TemporaryDirectory() as folder:
        clip = _plan(Path(folder), replace(shape, hooks="invalid")).clips[0]
    assert clip.unit is None
    assert clip.refusal == "no_valid_hook_text"


@pytest.mark.parametrize("pieces, card", [((8000,), (2.4, 4.9)), ((2500, 5000), (2.4, 4.7))])
def test_one_valid_hook_text_is_enough_to_move_the_card(monkeypatch, pieces, card):
    monkeypatch.setitem(BAD_HOOKS, "visual_shock", HOOKS["visual_shock"])
    with tempfile.TemporaryDirectory() as folder:
        job = _plan(Path(folder), Shape(pieces, hooks="invalid"))
        final = _render(Path(folder), job)[0]
    assert job.clips[0].unit["hook_overlay"]["archetype"] == "visual_shock"
    assert _hook_window(final["doc"]) == (0.0, 2.4)
    assert _card_window(final["doc"]) == _recorded(job.clips[0].unit["layers"]) == card


# ---------------------------------------------------------------------------
# What a lost card costs the clip
# ---------------------------------------------------------------------------


def test_clip_that_needs_its_card_is_refused_when_the_card_has_no_room():
    """Such an opening ("He never told anyone...") is only kept with a card, voice over or not."""
    assert _check(Shape((4400,), vo=True, leans_on_context=True)).unit is not None
    lost = _check(Shape((4390,), vo=True, leans_on_context=True))
    assert lost.unit is None
    assert _check(Shape((4390,), vo=True)).unit is not None, "without that opening the voice over keeps it"


@pytest.mark.parametrize("with_room, without", [
    (Shape((4400,), vo=True), Shape((4390,), vo=True)),
    (Shape((2500, 1900)), Shape((2500, 1890))),
    (Shape((2200, 5000), "dark"), Shape((2190, 5000), "dark")),
], ids=["voice", "storyline_rest", "storyline_first_piece"])
def test_a_lost_card_does_not_count_for_the_two_layer_share(with_room, without):
    """With every clip asked to carry two layers, the card is the second one. Lost, the clip has one."""
    both = {"two_layer_share": 1.0, "two_layer_floor_keep": 0}
    assert _check(with_room, **both).unit is not None
    lost = _check(without, **both)
    assert lost.unit is None and lost.refusal == "originality_two_layer_share"


@pytest.mark.parametrize("shape, seconds", [
    (Shape((8000,)), 2.5), (Shape((4500,)), 2.1), (Shape((8000,), hooks="off"), 2.5), (Shape((2000,), hooks="off"), 1.8),
    (Shape((33000,), kind="finished"), 4.0), (Shape((3000,), kind="frames"), 1.5),
], ids=["moved", "moved_and_cut", "no_hook", "no_hook_short", "finished_edit", "frames"])
def test_added_value_is_the_time_the_card_is_on_screen(shape, seconds):
    """The card is the only layer that adds something, so its drawn time is all there is."""
    with tempfile.TemporaryDirectory() as folder:
        job = _plan(Path(folder), shape)
        final = _render(Path(folder), job)[0]
    start, end = _card_window(final["doc"])
    assert end - start == pytest.approx(seconds, abs=2 * ASS_TOL)
    for record in (job.clips[0].unit, final["evidence"]):
        assert record["added_value_seconds"] == pytest.approx(seconds, abs=0.051)
        assert record["added_value_ratio"] == pytest.approx(seconds / (shape.total / 1000), abs=0.011)


# ---------------------------------------------------------------------------
# Several clips in one job
# ---------------------------------------------------------------------------


def _check_job(shapes: list[Shape]) -> None:
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        job = _plan(root, *shapes)
        finals = _render(root, job) if job.out else {}
        for shape, clip in zip(shapes, job.clips):
            if _card_should_be(shape) or _other_layers(shape):
                assert clip.unit is not None, (shape, clip.refusal)
                _check_kept(shape, clip.unit, finals[clip.unit["index"]])
            else:
                assert clip.unit is None, (shape, clip.unit["layers"])


def test_each_clip_of_a_job_gets_its_own_card():
    _check_job([
        Shape((4390,)), Shape((4400,)), Shape((2500, 6000)), Shape((2500, 1890)), Shape((6000,), "pause"), Shape((8000,), card="Hi"),
    ])


def test_each_wordless_clip_of_a_job_gets_its_own_card():
    _check_job([Shape((14000,), kind="frames"), Shape((3000,), kind="frames", card="Hi"), Shape((3000,), kind="frames")])


# ---------------------------------------------------------------------------
# Generated clips against the model
# ---------------------------------------------------------------------------


def _hundredths(low: int, high: int):
    return st.integers(low // 10, high // 10).map(lambda n: n * 10)


@st.composite
def _one_moment(draw):
    opening, shortest = draw(st.sampled_from([("plain", 1900), ("dark", 2000), ("junk", 4380), ("pause", 2300)]))
    too_short, tight = _hundredths(shortest, 4390), _hundredths(4400, 4900)
    return Shape((draw(st.one_of(too_short, too_short, tight, st.just(4400), _hundredths(4900, 16000))),), opening)


@st.composite
def _storyline(draw):
    opening = draw(st.sampled_from(["plain", "dark", "dark", "junk"]))
    if opening == "dark":
        first = draw(st.one_of(_hundredths(2000, 2190), _hundredths(2200, 2600), _hundredths(2600, 9000)))
    else:
        first = draw(_hundredths(2510 if opening == "plain" else 4500, 9000))
    piece = st.one_of(_hundredths(1850, 2100), _hundredths(1850, 2490), _hundredths(2510, 9000))
    rest = draw(st.one_of(st.lists(piece, min_size=1, max_size=2), st.tuples(_hundredths(1850, 2100))))
    return Shape((first, *rest), opening)


@st.composite
def _whole_video(draw):
    kind, longest = draw(st.sampled_from([("finished", 1300), ("frames", 460)]))
    # Thirds of these lengths are whole hundredths. Under 0.8 s see test_card_that_is_on_screen_for_no_time_does_not_count.
    return Shape((30 * draw(st.one_of(st.integers(27, 150), st.integers(27, longest))),), kind=kind)


@st.composite
def _with_texts(draw, lengths, vo):
    shape = draw(lengths)
    if shape.kind == "spoken":
        shape = replace(shape, vo=draw(vo), vo_position=draw(st.sampled_from(["hook", "payoff"])),
                        at=draw(_hundredths(2000, 90000)))
    text, adds_info = draw(st.sampled_from([(CARD, True)] * 6 + [BAD_CARDS["too_short"], BAD_CARDS["adds_nothing"]]))
    return replace(shape, card=text, card_adds_info=adds_info, hooks=draw(st.sampled_from(["valid", "valid", "off"])))


def _outcome(shape: Shape) -> str:
    card, planned = _card_should_be(shape), _windows(shape)[1]
    if shape.card != CARD or not _adds_info(shape):
        return "wording"
    if card is None:
        return "no room, kept" if _other_layers(shape) else "no room, refused"
    if card == planned:
        return "stays, under 2 s" if card[1] - card[0] < 2000 else "stays"
    return "moved whole" if card[1] - card[0] == planned[1] - planned[0] else "moved and cut"


GENERATED = {
    # what is generated, with a voice over or not, and what must come up often enough for the run to mean something
    "one_moment": (_one_moment(), st.just(False), {"wording", "no room, refused", "stays", "moved whole", "moved and cut"}),
    "one_moment_voice": (_one_moment(), st.just(True), {"wording", "no room, kept", "stays", "moved whole", "moved and cut"}),
    "storyline": (_storyline(), st.booleans(), {"wording", "no room, kept", "stays", "stays, under 2 s", "moved whole", "moved and cut"}),
    "whole_video": (_whole_video(), st.just(False), {"wording", "stays", "stays, under 2 s"}),
}


@pytest.mark.parametrize("kind", GENERATED)
def test_generated_clips_follow_the_rules_from_plan_to_record(kind):
    lengths, vo, wanted = GENERATED[kind]
    seen = dict.fromkeys(wanted, 0)

    @settings(max_examples=100, **SEEDED)
    @given(shape=_with_texts(lengths, vo))
    def follows(shape):
        seen[_outcome(shape)] = seen.get(_outcome(shape), 0) + 1
        _check(shape)

    follows()
    assert min(seen.values()) >= 3, f"too few clips of some kind: {seen}"
