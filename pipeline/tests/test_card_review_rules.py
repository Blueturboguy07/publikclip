"""The card rules changed after review (CARD2, the number rules, CARD9, CARD10, CARD11, CARD13, CARD14, CARD15).

Expectations come from the text of docs/INVARIANTS.md. The judge is reached through `originality.validate_card`,
everything about a clip through the real AutoclipStage and RenderStage with the harness of
test_card_planning_shapes.py, where only the language model, the voice engine, the frame reader and the encoder
are replaced.
"""

from __future__ import annotations

import copy
import json
import re
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from hypothesis import assume, example, given, settings, strategies as st

from publikclip_pipeline.autoclip_profile import cards, finished
from publikclip_pipeline.autoclip_profile import originality as orig
from publikclip_pipeline.autoclip_profile import render as ac_render
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.autoclip_profile import stage as stage_mod
from publikclip_pipeline.jobs.queue import StageError
from publikclip_pipeline.scoring import rubric

import test_card_planning_shapes as shapes_h
import test_score_batching as score_h
from test_card_after_hook import SEEDED, _context_layers, _dialogues, _unit
from test_card_planning_shapes import HOOKS, NUMBERS, VO_LINE, Shape, _plan, _render
from test_card_says_only_the_clip import NEUTRAL, PLAIN, PLANNED, Writer, _item, _proof_of, judge
from test_finished_edit import PLAN as FINISHED_PLAN
from test_finished_edit import PROBE as FINISHED_PROBE

GEN = settings(max_examples=300, **SEEDED)
STAGE = settings(max_examples=30, **SEEDED)

CURLY = "\u2019"


# ---------------------------------------------------------------------------
# Numbers (the comparison rules for CARD7 to CARD11)
# ---------------------------------------------------------------------------


def num(card: str, said: str, proof: str | None = None) -> str:
    return judge(card, said=said, proof=proof or " ".join(said.split()[-3:]))


@pytest.mark.parametrize("mark", [".", "?", "!", ":"])
def test_CARD8_a_sentence_mark_or_colon_ends_a_number(mark):
    said = f"He scored 5{mark} Thousand fans went home after that"
    assert num("the man scored 5,000 today", said) == "number_not_in_clip"
    assert num("the man scored 5 today", said) == ""


@GEN
@given(n=st.integers(2, 99), size=st.sampled_from([("thousand", 1_000), ("million", 1_000_000), ("billion", 1_000_000_000)]),
       mark=st.sampled_from([".", "?", "!", ":", ""]))
def test_CARD8_property_a_number_ends_at_a_mark_and_joins_without_one(n, size, mark):
    word, factor = size
    said = f"He scored {n}{mark} {word} fans went home after that"
    big, small = f"{n * factor:,}", str(n)
    if mark:
        assert num(f"the man scored {big} today", said) == "number_not_in_clip"
        assert num(f"the man scored {small} today", said) == ""
    else:
        assert num(f"the man scored {big} today", said) == ""
        assert num(f"the man scored {small} today", said) == "number_not_in_clip"


@pytest.mark.parametrize("card, said", [
    ("200,000", "we made 200 000, then we left"), ("200000", "it was 200 000, and no more"),
    ("100", "he ate a hundred of them"), ("100", "he ate hundred of them"), ("a hundred", "he ate 100 of them"),
    ("0.5", "the gap was .5 seconds there"), (".5", "the gap was 0.5 seconds there"),
    ("100m", "she ran the 100m in style"), ("16m", "it cost him 16m they say"),
    ("16 million", "it cost him 16M they say"), ("16M", "it cost him 16 million they say"),
])
def test_CARD8_the_new_spellings_are_the_same_value(card, said):
    assert num(f"the result was {card} there", said) == ""


@pytest.mark.parametrize("card, said", [
    ("100 million", "she ran the 100m in style"), ("100,000,000", "she ran the 100m in style"),
    ("100", "she ran the 100m in style"), ("100M", "she ran the 100m in style"),
    ("100m", "she ran 100 laps in style"), ("100m", "she won 100 million in style"),
    ("100m", "she won 100M in style"), ("16 million", "it took him 16m they say"),
    ("5", "the gap was .5 seconds there"), ("100", "he ate a thousand of them"),
])
def test_CARD8_a_small_m_number_and_other_values_refuse(card, said):
    assert num(f"the result was {card} there", said) == "number_not_in_clip"


@GEN
@given(n=st.integers(2, 999), other=st.sampled_from(["{n}", "{n} million", "{n}M", "{n} meters", "{n} minutes", "{n},000,000"]))
def test_CARD8_property_a_small_m_number_is_only_itself(n, other):
    written = other.format(n=n)
    said = f"she did {n}m before anyone else there"
    assert num(f"the result was {n}m there", said) == ""
    assert num(f"the result was {written} there", said) == "number_not_in_clip"
    assert num(f"the result was {n}m there", f"she did {written} before anyone else there") == "number_not_in_clip"


@GEN
@given(n=st.integers(2, 999), lead=st.sampled_from(["we made", "it was", "he counted"]))
def test_CARD8_property_spaced_thousands_before_a_comma(n, lead):
    said = f"{lead} {n} 000, then we all left"
    assert num(f"the total was {n},000 there", said) == ""


@pytest.mark.parametrize("said, proof", [
    ("he paid ten thousand dollars for that box", "he paid 10,000 dollars"),
    ("he paid 10,000 dollars for that box", "he paid ten thousand dollars"),
    ("she walked 16M miles on that trip", "walked 16 million miles"),
    ("the lap was 1.2x faster than before", "was 1.2 faster than"),
    ("we sold 200 000, then we left", "we sold 200"),
])
def test_CARD7_a_proof_with_other_words_of_the_same_value_is_wrong(said, proof):
    assert judge("somebody did something big there", said=said, proof=proof) == "no_proof"


@pytest.mark.parametrize("said, proof", [
    ("we sold 200 000, then we left", "we sold 200,000"),
    ("we sold 200,000 tickets that day", "sold 200 000 tickets"),
    ("She Carried The Heavy Box", "she carried the heavy box"),
    ("we don\u2019t open that box", "we don't open that"),
    ("well, she opened it. then left", "she opened it then left"),
])
def test_CARD7_a_proof_that_only_spells_the_words_differently_is_right(said, proof):
    assert judge("somebody did something big there", said=said, proof=proof) == ""


PROOF_WORDS = "she carried the heavy box across a frozen lake before anyone could stop her".split()


@GEN
@given(start=st.integers(0, len(PROOF_WORDS) - 4), length=st.integers(3, 4), seen=st.booleans())
def test_CARD7_property_a_true_proof_is_kept_and_a_wrong_one_refused(start, length, seen):
    said = " ".join(PROOF_WORDS)
    piece = PROOF_WORDS[start:start + length]
    check = lambda proof, s=seen: judge("somebody did something big there", said=said, proof=proof, seen=s)
    assert check(" ".join(piece)) == ""
    assert check("") == "no_proof"
    assert check(" ".join(piece[:2]), False) == "no_proof"                       # shorter than 3 words
    assert check(" ".join(reversed(piece)), False) == "no_proof"                 # not in that order
    assert check(" ".join([piece[0], "purple", *piece[1:]]), False) == "no_proof"  # not in one piece


@GEN
@given(a=st.sampled_from(["don't", "it's", "what's", "he's", "can't"]), swap=st.booleans(), name=st.sampled_from(["O'Brien", "D'Angelo"]))
def test_CARD9_property_curly_and_straight_apostrophes_are_the_same_name(a, swap, name):
    said_name, card_name = (name, name.replace("'", CURLY))
    if swap:
        said_name, card_name = card_name, said_name
    said = f"we {a} know what {said_name} keeps inside"
    assert judge(f"nobody knows what {card_name} keeps", said=said, proof=f"{a.replace(chr(39), CURLY)} know what") == ""


def test_CARD11_a_hook_with_curly_apostrophes_is_still_the_same_hook():
    card = "nobody can't guess what's inside"
    assert judge(card, said=card, proof=card, hooks=[card.replace("'", CURLY)]) == "repeats_hook"


# ---------------------------------------------------------------------------
# CARD9: every capitalised word but the first
# ---------------------------------------------------------------------------

MARKS = [".", ":", "!", "?", ";", "...", " -", ","]


@pytest.mark.parametrize("card", [
    "Watch this. Zanzibar walks up", "Watch this! Zanzibar walks up", "Really? Zanzibar walks up",
    "Studio update: Zanzibar walks up", "He waits. Then the door opens", "Marlow walks up. Nobody moves",
    "the vault (Zanzibar) stays shut", "he says \"Zanzibar\" at the door",
])
def test_CARD9_a_capital_after_any_mark_needs_a_source(card):
    assert judge(card) == "name_not_in_clip"


@pytest.mark.parametrize("card", ["Zanzibar walks up to the vault", "Nobody expected this at the vault",
                                  "he waits. then the door opens", "Marlow waits. I'm sure of it"])
def test_CARD9_the_first_word_small_letters_and_I_need_no_source(card):
    assert judge(card) == ""


NAMES = ["Zanzibar", "Quill", "Ramirez", "Okafor", "Belmont", "Tanaka", "Novak", "Ortiz", "Nobody", "Then"]


@GEN
@given(name=st.sampled_from(NAMES), mark=st.sampled_from(MARKS), lead=st.sampled_from(["the crowd waits", "he opens it"]),
       source=st.sampled_from(["nowhere", "said", "names", "proof_seen", "proof_unseen"]))
def test_CARD9_property_after_a_mark_a_capital_needs_a_source(name, mark, lead, source):
    card = f"{lead}{mark} {name} watches"
    said, names, proof, seen = " ".join(PLAIN), "", " ".join(PLAIN[:4]), False
    if source == "said":
        said = f"{said} {name.lower()}"
    elif source == "names":
        names = f"Vault Night {name}"
    elif source.startswith("proof"):
        proof, seen = f"a shirt that says {name}", source == "proof_seen"
    got = judge(card, said=said, proof=proof, seen=seen, names=names)
    if source == "proof_unseen":
        assert got == "no_proof"
    else:
        assert got == ("name_not_in_clip" if source == "nowhere" else "")


def _card_part(prompt: str) -> str:
    low = prompt.lower()
    return low[low.index("context_card"):][:120]


def test_CARD9_the_writer_is_told_a_card_is_one_sentence():
    item = _item(0, ["Marlow opens the box."], "")
    planned = orig.plan_prompt([item], "Vault Night", "brief", "game shows", False)
    again = orig.cards_prompt([{"index": 0, "text": "Marlow opens the box.", "hooks": []}], "Vault Night", "brief")
    for prompt in (planned, again):
        assert re.search(r"(one|single) (short |plain )?sentence", _card_part(prompt)), _card_part(prompt)[:600]


# ---------------------------------------------------------------------------
# CARD10: pay per views, in every way of writing it
# ---------------------------------------------------------------------------


def pay(card: str) -> str:
    return judge(card, said=f"{card} is what he says to the camera", proof="what he says to the camera")


@pytest.mark.parametrize("card", [
    "Editors get $2k per 1M views", "Editors get $2 per 1 000 views", "Editors get $2 per view",
    "Editors get 2 dollars per view", "He is paid 3 cents a view", "He earns two dollars for every view",
    "Editors get $5 per 10,000 views", "Editors get $2 per 1,000,000 views", "He makes 5 bucks per 100k views",
    "Pays $20 for every 20,000 views", "He earns 2 for every thousand views", "Paid 1.5 per 1K views there",
    "Editors get $2 per ten thousand views",
])
def test_CARD10_every_way_of_writing_pay_per_views_is_refused(card):
    assert pay(card) == "campaign_talk"


@pytest.mark.parametrize("card", [
    "This clip gets 10 likes per 1,000 views", "Only 3 comments per 100 views there", "He drops 2 subscribers per view",
    "About 5 shares for every 1,000 views", "He spent $500 and got 1,000 views", "The video has 1 million views now",
])
def test_CARD10_a_rate_without_money_or_pay_is_kept(card):
    assert pay(card) == ""


AMOUNTS = ["$2", "$2.50", "$2k", "2 dollars", "two dollars", "50 cents", "3 bucks"]
VIEWS = ["view", "1,000 views", "1 000 views", "1000 views", "1k views", "thousand views", "1M views", "million views",
         "10,000 views", "100K views", "500 views"]


@GEN
@given(amount=st.sampled_from(AMOUNTS), views=st.sampled_from(VIEWS), per=st.sampled_from(["per", "for every", "for each", "every", "/"]),
       verb=st.sampled_from(["Editors get", "He earns", "She is paid", "They pay", "He makes"]))
def test_CARD10_property_money_per_views_is_always_refused(amount, views, per, verb):
    assume(not (per == "/" and amount.endswith(("dollars", "cents", "bucks"))))
    card = f"{verb} {amount}{per}{views}" if per == "/" else f"{verb} {amount} {per} {views}"
    assert pay(card) == "campaign_talk", card


@GEN
@given(thing=st.sampled_from(["likes", "comments", "shares", "saves", "follows", "laughs"]), n=st.integers(2, 90),
       views=st.sampled_from(VIEWS[1:]), per=st.sampled_from(["per", "for every"]))
def test_CARD10_property_a_rate_without_money_is_no_pay(thing, n, views, per):
    card = f"This gets {n} {thing} {per} {views}"
    assert pay(card) == "", card


# ---------------------------------------------------------------------------
# The stage harness for this file
# ---------------------------------------------------------------------------


class Scripted(Writer):
    """Writer whose planner and muted-judge answers a test can change before the stage reads them."""

    def __init__(self, src, log, cards=None, again=None, plan_hook=None, judge_hook=None, story_hook=None):
        super().__init__(src, log, cards, again)
        self.plan_hook, self.judge_hook, self.story_hook = plan_hook, judge_hook, story_hook

    def generate_json(self, prompt, schema, images=None):
        items = schema.get("properties", {}).get("clips", {}).get("items", {}).get("properties", {})
        asked = [int(n) for n in re.findall(r"=== Clip (\d+)", prompt)]
        if self.story_hook and "edits" in schema.get("properties", {}):
            return self.story_hook(self.src, super().generate_json(prompt, schema, images))
        if "understandable" in items:
            self.log.append(("judge", asked, prompt))
            return self.judge_hook(asked) if self.judge_hook else {}
        answer = super().generate_json(prompt, schema, images)
        if self.plan_hook and ("sendability" in items or "sendability" in schema.get("properties", {})):
            return self.plan_hook(asked, copy.deepcopy(answer))
        return answer


def run(root: Path, *shapes: Shape, cards=None, again=None, plan_hook=None, judge_hook=None, story_hook=None, log=None,
        **options):
    log = [] if log is None else log
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(shapes_h, "_Model", lambda src: Scripted(src, log, cards, again, plan_hook, judge_hook, story_hook))
        job = _plan(root, *shapes, **{"info_card": True, **options})  # HS1
    return job, log


def text_of(unit) -> str | None:
    return unit["card"]["text"] if unit and unit["card"] else None


def hook_of(unit) -> str:
    return unit["hook_overlay"]["text"]


def shown(clip) -> tuple:
    """What a neighbour's broken answer must not change. Which of its own hook variants and looks a clip gets
    rotates with the clips before it, so the hook is held to the clip's own texts and not to one of them."""
    u = clip.unit
    if u is None:
        return ("refused", clip.refusal)
    assert hook_of(u) in {_hook_text(u["index"], a) for a in HOOKS}, ("not this clip's own hook text", hook_of(u))
    return (text_of(u), u["card_reject"], tuple(u["layer_types"]), u["duration"],
            (u["card"]["start"], u["card"]["end"]) if u["card"] else None,
            u["vo"] and u["vo"]["script_text"])


# ---------------------------------------------------------------------------
# CARD11: hooks that are not shown, and hooks rewritten after the card was judged
# ---------------------------------------------------------------------------


def _hook_text(n: int, archetype="curiosity_gap") -> str:
    return HOOKS[archetype].replace("seven", NUMBERS[n])


@pytest.mark.parametrize("shape, proof", [
    (Shape((8000,), hooks="off"), PLANNED[1]), (Shape((8000,), hooks="off", vo=True), PLANNED[1]),
    (Shape((14000,), kind="frames", hooks="off"), "box seven on the screen"),
    (Shape((33000,), kind="finished", hooks="off"), "box seven on the screen"),
], ids=["spoken", "voice", "frames", "finished"])
def test_CARD11_with_hook_overlay_off_no_hook_text_counts(tmp_path, shape, proof):
    card = _hook_text(0)
    job, _ = run(tmp_path, shape, cards={0: (card, proof)})
    unit = job.clips[0].unit
    assert unit is not None, job.clips[0].refusal
    assert text_of(unit) == card and unit["card_reject"] is None, unit["card_reject"]
    final = _render(tmp_path, job)[0]
    assert [x["text"] for x in _context_layers(final["layers"])] == [card] and not final["excluded"]


REWRITE_CARD = "golden mystery prize still waits inside"
REPEATS = "golden mystery prize still waits inside there"
FRESH = "What happens next surprised everyone there"


def _rewrites(by_clip: dict[int, object]):
    def answer(asked):
        return {"clips": [{"index": n, "understandable": False, "reason": "unclear", "rewrite": by_clip[n]} if n in by_clip
                          else {"index": n, "understandable": True, "reason": "ok", "rewrite": ""} for n in asked]}
    return answer


def test_CARD11_a_rewritten_hook_that_the_card_repeats_takes_the_card_off(tmp_path):
    job, _ = run(tmp_path, Shape((8000,), vo=True), Shape((8000,), vo=True),
                 cards={0: (REWRITE_CARD, PLANNED[1]), 1: (REWRITE_CARD, PLANNED[1])}, judge_hook=_rewrites({0: REPEATS}))
    hit, other = (c.unit for c in job.clips)
    assert hook_of(hit) == REPEATS
    assert hit["card"] is None and hit["card_reject"] == "repeats_hook", (hit["card"], hit["card_reject"])
    assert _context_layers(hit["layers"]) == [] and hit["layer_types"] == ["vo"]
    assert text_of(other) == REWRITE_CARD and other["card_reject"] is None
    finals = _render(tmp_path, job)
    assert _dialogues(finals[0]["doc"], "Card_") == [] and _context_layers(finals[0]["layers"]) == []
    assert not finals[0]["excluded"]
    assert [x["text"] for x in _context_layers(finals[1]["layers"])] == [REWRITE_CARD]


def test_CARD11_a_clip_that_loses_its_only_layer_to_a_rewrite_is_refused(tmp_path):
    job, _ = run(tmp_path, Shape((8000,)), Shape((8000,)),
                 cards={0: (REWRITE_CARD, PLANNED[1]), 1: (REWRITE_CARD, PLANNED[1])}, judge_hook=_rewrites({0: REPEATS}))
    assert job.clips[0].unit is None, job.clips[0].unit and job.clips[0].unit["layers"]
    assert text_of(job.clips[1].unit) == REWRITE_CARD


def test_CARD11_a_rewritten_hook_the_card_does_not_repeat_keeps_the_card(tmp_path):
    job, _ = run(tmp_path, Shape((8000,), vo=True), cards={0: (REWRITE_CARD, PLANNED[1])}, judge_hook=_rewrites({0: FRESH}))
    unit = job.clips[0].unit
    assert hook_of(unit) == FRESH and text_of(unit) == REWRITE_CARD and unit["card_reject"] is None


@STAGE
@given(shared=st.integers(0, 6), vo=st.booleans())
def test_CARD11_property_a_rewritten_hook_is_judged_again(shared, vo):
    words = REWRITE_CARD.split()                     # six words of four letters or more
    rewrite = " ".join(words[:shared] + ["zebra", "quartz", "ember"][: max(1, 3 - shared)])
    assume(3 <= len(rewrite.split()) <= 8)
    with tempfile.TemporaryDirectory() as folder:
        job, _ = run(Path(folder), Shape((8000,), vo=vo), Shape((8000,), vo=True),
                     cards={0: (REWRITE_CARD, PLANNED[1]), 1: PLANNED}, judge_hook=_rewrites({0: rewrite}))
    hit, other = job.clips
    assert text_of(other.unit) == NEUTRAL
    if shared / 6 <= 0.6:
        assert text_of(hit.unit) == REWRITE_CARD and hook_of(hit.unit) == rewrite
    elif vo:
        assert hit.unit["card"] is None and hit.unit["card_reject"] == "repeats_hook"
        assert _context_layers(hit.unit["layers"]) == [] and "card" not in hit.unit["layer_types"]
    else:
        assert hit.unit is None


# ---------------------------------------------------------------------------
# CARD2: clips written from their frames, and times beyond the clip
# ---------------------------------------------------------------------------

SEEN_CARD = "A contestant stands beside a golden box"
SEEN_PROOF = "golden box on a table"
FRAMES = Shape((14000,), kind="frames")


@pytest.mark.parametrize("card, proof", [
    ("", ""), (SEEN_CARD, ""), ("A contestant wins 999 dollars today", SEEN_PROOF),
    ("A campaign box sits beside a player", SEEN_PROOF),
], ids=["empty", "no_proof", "number", "campaign"])
def test_CARD2_a_frames_clip_whose_card_is_refused_is_refused(tmp_path, card, proof):
    job, _ = run(tmp_path, FRAMES, FRAMES, cards={0: (card, proof), 1: (SEEN_CARD, SEEN_PROOF)})
    assert job.clips[0].unit is None and job.clips[0].refusal
    other = job.clips[1].unit
    assert text_of(other) == SEEN_CARD and other["layer_types"] == ["card"]


def _render_with_window(root: Path, window: tuple[float, float] | None, *, hooks="valid"):
    """A planned frames clip (T = 14 s) whose stored card window is then changed, as an older plan would have it."""
    shape = Shape((14000,), kind="frames", hooks=hooks)
    job, _ = run(root, shape, shape, cards={0: (SEEN_CARD, SEEN_PROOF), 1: (SEEN_CARD, SEEN_PROOF)})
    unit, other = job.out["units"]["0"], job.out["units"]["1"]
    planned = (other["card"]["start"], other["card"]["end"])
    assert unit["text_from_frames"]
    assert _context_layers(unit["layers"]), "the fixture plans no card layer"
    if window is None:
        unit["card"] = None            # the stale plan still lists a card layer that nothing can draw
    else:
        unit["card"]["start"], unit["card"]["end"] = window
        for layer in _context_layers(unit["layers"]):
            layer["start_s"], layer["end_s"] = window
    finals = _render(root, job)
    _check_record(finals[1], planned)                                    # the neighbour is untouched
    assert [x["text"] for x in _context_layers(finals[1]["layers"])] == [SEEN_CARD]
    return finals[0]


def _check_record(final, window: tuple[float, float] | None):
    for layers in (final["layers"], final["evidence"]["layers"]):
        found = _context_layers(layers)
        if window is None:
            assert found == [], found
        else:
            assert len(found) == 1, found
            assert found[0]["start_s"] == pytest.approx(window[0], abs=0.011)
            assert found[0]["end_s"] == pytest.approx(window[1], abs=0.011)
    drawn = _dialogues(final["doc"], "Card_")
    assert bool(drawn) == (window is not None), drawn
    if window is None:
        assert final["excluded"] is True and "card" not in final["originality"], final["originality"]
    else:
        assert final["excluded"] is False, final["exclude_reason"]
        assert all(end <= 14.0 + 0.011 for _, end, _ in drawn), drawn


@pytest.mark.parametrize("window", [None, (5.0, 5.0), (5.0, 4.0), (14.0, 18.0), (15.0, 19.0)],
                         ids=["no_card", "empty", "backwards", "starts_at_the_end", "starts_after_the_end"])
def test_CARD2_at_rendering_a_frames_clip_with_no_drawable_card_is_refused(tmp_path, window):
    _check_record(_render_with_window(tmp_path, window), None)


@pytest.mark.parametrize("hooks", ["valid", "off"])
def test_CARD2_recorded_and_drawn_times_never_exceed_the_clip(tmp_path, hooks):
    _check_record(_render_with_window(tmp_path, (11.0, 20.0), hooks=hooks), (11.0, 14.0))


@STAGE
@given(start=st.integers(30, 180), length=st.integers(-20, 80), hooks=st.sampled_from(["valid", "off"]))
def test_CARD2_property_rendering_a_frames_clip(start, length, hooks):
    a, b = start / 10, (start + length) / 10
    assume(not (13.0 < a < 14.0))   # a sliver at the very end: the rules set no minimum for a card that does not move
    with tempfile.TemporaryDirectory() as folder:
        final = _render_with_window(Path(folder), (a, b), hooks=hooks)
    _check_record(final, (a, min(b, 14.0)) if a < min(b, 14.0) else None)


@settings(max_examples=500, **SEEDED)
@given(total=st.integers(1, 3000), start=st.integers(0, 3500), length=st.integers(-200, 1500),
       hook=st.one_of(st.none(), st.tuples(st.integers(0, 500), st.integers(1, 500))), stacked=st.booleans())
def test_CARD2_property_a_placed_card_never_exceeds_the_clip(total, start, length, hook, stacked):
    span = None if hook is None else (hook[0] / 100, (hook[0] + hook[1]) / 100)
    placed = cards.place_card((start / 100, (start + length) / 100), span, total / 100, stacked=stacked)
    if placed is not None:
        assert placed[0] < placed[1] <= total / 100 + 1e-9, placed


@pytest.mark.parametrize("window", [(11.0, 20.0), (15.0, 19.0)])
def test_CARD2_the_render_decision_never_exceeds_the_clip(window):
    unit = _unit(14000, card=(int(window[0] * 1000), int(window[1] * 1000)))
    got = ac_render.drawn_card(unit)
    assert got is None if window[0] >= 14.0 else tuple(got) == (11.0, 14.0), got


# ---------------------------------------------------------------------------
# CARD14: broken answers
# ---------------------------------------------------------------------------

NEW_CARD = "Somebody will soon find out what the box holds"
CUT = Shape((5000,), opening="dark", vo=True)
NOT_TEXT = [7, 1.5, True, ["Somebody", "opens", "the", "golden", "box"], {"text": "Somebody opens the golden box today"}]


def _good_entry(n, prompt, card=NEW_CARD):
    return {"index": n, "context_card": card, "card_proof": _proof_of(prompt, n)}


BROKEN_ENTRIES = {
    "not_an_object": lambda good: "clip one",
    "list_entry": lambda good: [good],
    "null_entry": lambda good: None,
    "no_index": lambda good: {k: v for k, v in good.items() if k != "index"},
    "index_word": lambda good: {**good, "index": "one"},
    "index_null": lambda good: {**good, "index": None},
    "index_fraction": lambda good: {**good, "index": 1.5},
    "index_true": lambda good: {**good, "index": True},
    "index_list": lambda good: {**good, "index": [1]},
    "index_object": lambda good: {**good, "index": {"n": 1}},
    "card_number": lambda good: {**good, "context_card": 1234567},
    "card_list": lambda good: {**good, "context_card": NOT_TEXT[3]},
    "card_object": lambda good: {**good, "context_card": NOT_TEXT[4]},
    "card_true": lambda good: {**good, "context_card": True},
}


def _cut_job(root: Path, again):
    return run(root, CUT, CUT, CUT, cards={0: PLANNED, 1: PLANNED, 2: PLANNED}, again=again)[0]


def _assert_only_middle_has_no_card(job):
    a, b, c = (x.unit for x in job.clips)
    assert text_of(a) == NEW_CARD and text_of(c) == NEW_CARD, (a["card_reject"], c["card_reject"])
    assert b["card"] is None and b["card_reject"] == "too_short", (text_of(b), b["card_reject"])
    assert _context_layers(b["layers"]) == []


@pytest.mark.parametrize("kind", BROKEN_ENTRIES)
def test_CARD14_a_broken_entry_of_the_second_asking_costs_only_its_own_clip(tmp_path, kind):
    def again(asked, prompt):
        entries = [_good_entry(n, prompt) for n in asked]
        return {"clips": [BROKEN_ENTRIES[kind](e) if e["index"] == 1 else e for e in entries]}

    _assert_only_middle_has_no_card(_cut_job(tmp_path, again))


@pytest.mark.parametrize("proof", [7, True, ["guessed", "which", "box"], {"a": "b"}])
def test_CARD14_a_proof_that_is_no_text_costs_only_its_own_card(tmp_path, proof):
    def again(asked, prompt):
        return {"clips": [{**_good_entry(n, prompt), **({"card_proof": proof} if n == 1 else {})} for n in asked]}

    job = _cut_job(tmp_path, again)
    a, b, c = (x.unit for x in job.clips)
    assert text_of(a) == NEW_CARD and text_of(c) == NEW_CARD
    assert b["card"] is None and b["card_reject"] in ("too_short", "no_proof"), (text_of(b), b["card_reject"])


@pytest.mark.parametrize("answer", [5, "sorry", [], {"clips": 5}, {"clips": "none"}, {"clips": {"index": 0}}, {"clips": True}])
def test_CARD14_an_answer_without_a_list_of_clips_is_no_answer(tmp_path, answer):
    job = _cut_job(tmp_path, lambda a, p: answer)
    for clip in job.clips:
        assert clip.unit is not None, clip.refusal
        assert clip.unit["card"] is None and clip.unit["card_reject"] == "too_short"


def test_CARD14_an_index_written_as_text_counts(tmp_path):
    job = _cut_job(tmp_path, lambda asked, p: {"clips": [{**_good_entry(n, p), "index": str(n)} for n in asked]})
    assert [text_of(c.unit) for c in job.clips] == [NEW_CARD] * 3, [c.unit["card_reject"] for c in job.clips]


def test_CARD14_of_two_entries_the_first_usable_one_counts(tmp_path):
    second = "Nobody at all expects what the box will hold"

    def again(asked, prompt):
        out = []
        for n in asked:
            if n == 1:
                out += [{"index": 1, "context_card": 99, "card_proof": _proof_of(prompt, 1)}, "junk"]
            out += [_good_entry(n, prompt), _good_entry(n, prompt, second)]
        return {"clips": out}

    job = _cut_job(tmp_path, again)
    assert [text_of(c.unit) for c in job.clips] == [NEW_CARD] * 3


@STAGE
@given(kinds=st.lists(st.sampled_from(["good", "text_index", *BROKEN_ENTRIES]), min_size=3, max_size=3))
def test_CARD14_property_each_entry_of_the_second_asking_stands_alone(kinds):
    def again(asked, prompt):
        out = []
        for n in asked:
            good = _good_entry(n, prompt)
            if kinds[n] == "text_index":
                out.append({**good, "index": str(n)})
            elif kinds[n] == "good":
                out.append(good)
            else:
                out.append(BROKEN_ENTRIES[kinds[n]](good))
        return {"clips": out}

    with tempfile.TemporaryDirectory() as folder:
        job = _cut_job(Path(folder), again)
    for kind, clip in zip(kinds, job.clips):
        assert clip.unit is not None, clip.refusal
        if kind in ("good", "text_index"):
            assert text_of(clip.unit) == NEW_CARD, (kinds, clip.unit["card_reject"])
        else:
            assert clip.unit["card"] is None and clip.unit["card_reject"] == "too_short", (kinds, text_of(clip.unit))


def _plan_breaker(target: int, broken):
    """Changes the planner's entry for clip `target`, in a batched or a single answer."""
    def hook(asked, answer):
        if "clips" in answer:
            answer["clips"] = [broken(e) if e["index"] == target else e for e in answer["clips"]]
            return answer
        return broken({"index": target, **answer}) if asked and asked[0] == target else answer
    return hook


PLAN_BROKEN = {
    **BROKEN_ENTRIES,
    "hook_variants_text": lambda e: {**e, "hook_variants": "Box seven mystery revealed live"},
    "hook_variants_list": lambda e: {**e, "hook_variants": ["Box seven mystery revealed live"]},
    "hook_texts_lists": lambda e: {**e, "hook_variants": {k: v.split() for k, v in e["hook_variants"].items()}},
    "hook_texts_objects": lambda e: {**e, "hook_variants": {k: {"text": v} for k, v in e["hook_variants"].items()}},
    "hook_texts_numbers": lambda e: {**e, "hook_variants": {k: 123456 for k in e["hook_variants"]}},
    "vo_list": lambda e: {**e, "vo_line": VO_LINE.split()},
    "vo_object": lambda e: {**e, "vo_line": {"line": VO_LINE}},
}


def _strings_on_screen(job, finals) -> list[str]:
    out = []
    for n, unit in job.out["units"].items():
        out += [re.sub(r"\{[^}]*\}|^[^{}]*\}", "", text) for _, _, text in _dialogues(finals[int(n)]["doc"], "Card_", "Hook_")]
        out += [unit["hook_overlay"]["text"]] + ([unit["card"]["text"]] if unit["card"] else [])
        out += [str(unit["vo"]["script_text"])] if unit.get("vo") else []
    return out


def _check_plan_break(root: Path, kind: str):
    shapes = [Shape((8000,), vo=True)] * 3
    cards_ = {i: PLANNED for i in range(3)}
    clean, _ = run(root / "clean", *shapes, cards=cards_)
    job, _ = run(root / "broken", *shapes, cards=cards_, plan_hook=_plan_breaker(1, PLAN_BROKEN[kind]))
    for i in (0, 2):
        assert shown(job.clips[i]) == shown(clean.clips[i]), (kind, i)
    broken = job.clips[1].unit
    if broken is not None:
        assert text_of(broken) in (None, NEUTRAL), (kind, text_of(broken))
        assert hook_of(broken) in {_hook_text(1, a) for a in HOOKS}, (kind, hook_of(broken))
        assert broken.get("vo") is None or broken["vo"]["script_text"] == VO_LINE, broken["vo"]
    for text in _strings_on_screen(job, _render(root / "broken", job)):
        assert not re.search(r"[\[\]{}]|123456|\bTrue\b", text), (kind, text)


@pytest.mark.parametrize("kind", PLAN_BROKEN)
def test_CARD14_a_broken_planner_entry_leaves_the_neighbours_alone(tmp_path, kind):
    _check_plan_break(tmp_path, kind)


@settings(max_examples=12, **SEEDED)
@given(kind=st.sampled_from(sorted(PLAN_BROKEN)), target=st.integers(0, 2))
def test_CARD14_property_a_broken_planner_entry_changes_no_other_clip(kind, target):
    shapes = [Shape((8000,), vo=True)] * 3
    cards_ = {i: PLANNED for i in range(3)}
    with tempfile.TemporaryDirectory() as folder:
        clean, _ = run(Path(folder) / "a", *shapes, cards=cards_)
        job, _ = run(Path(folder) / "b", *shapes, cards=cards_, plan_hook=_plan_breaker(target, PLAN_BROKEN[kind]))
    for i in range(3):
        if i != target:
            assert shown(job.clips[i]) == shown(clean.clips[i]), (kind, i)
    broken = job.clips[target].unit
    if broken is not None:
        assert text_of(broken) in (None, NEUTRAL), (kind, text_of(broken))
        assert hook_of(broken) in {_hook_text(target, a) for a in HOOKS}, (kind, hook_of(broken))


@pytest.mark.parametrize("answer", [None, "sorry", 5, [], {}, {"clips": None}, {"clips": 5}, {"clips": ["x", None, 3]}])
def test_CARD14_a_broken_planner_batch_does_not_stop_the_run(tmp_path, answer):
    """Five clips are planned in more than one call. The call that holds clip 0 answers badly."""
    hook = lambda asked, good: answer if 0 in asked else good  # noqa: E731
    shapes = [Shape((8000,), vo=True)] * 5
    job, log = run(tmp_path, *shapes, cards={i: PLANNED for i in range(5)}, plan_hook=hook)
    lost = next(asked for kind, asked, _ in log if kind == "plan" and 0 in asked)
    assert 4 not in lost, f"the fixture plans all clips in one call: {lost}"
    for i, clip in enumerate(job.clips):
        if i not in lost:
            assert text_of(clip.unit) == NEUTRAL, (i, clip.refusal)
        else:
            assert clip.unit is None or text_of(clip.unit) in (None, NEUTRAL)


def test_CARD14_a_planner_index_written_as_text_counts(tmp_path):
    def hook(asked, answer):
        for e in answer.get("clips", []):
            e["index"] = str(e["index"])
        return answer

    job, _ = run(tmp_path, *[Shape((8000,), vo=True)] * 3, cards={i: PLANNED for i in range(3)}, plan_hook=hook)
    assert [text_of(c.unit) for c in job.clips] == [NEUTRAL] * 3, [c.refusal for c in job.clips]


def test_CARD14_the_first_usable_planner_entry_counts(tmp_path):
    def hook(asked, answer):
        out = []
        for e in answer.get("clips", []):
            out += ["junk", e, {**e, "context_card": "Another card that came second for this clip"}]
        return {"clips": out} if out else answer

    job, _ = run(tmp_path, *[Shape((8000,), vo=True)] * 3, cards={i: PLANNED for i in range(3)}, plan_hook=hook)
    assert [text_of(c.unit) for c in job.clips] == [NEUTRAL] * 3


@pytest.mark.parametrize("broken", [
    None, "sorry", [1], {"context_card": NOT_TEXT[3]}, {"context_card": 1234567}, {"hook_variants": {"bold_claim": NOT_TEXT[3]}},
], ids=["none", "text", "list", "card_list", "card_number", "hook_list"])
def test_CARD14_a_broken_frames_answer_costs_only_its_own_clip(tmp_path, broken):
    def hook(asked, answer):
        if asked and asked[0] != 0:
            return answer
        return {**answer, **broken} if isinstance(broken, dict) else broken

    job, _ = run(tmp_path, FRAMES, FRAMES, cards={0: (SEEN_CARD, SEEN_PROOF), 1: (SEEN_CARD, SEEN_PROOF)}, plan_hook=hook)
    assert text_of(job.clips[1].unit) == SEEN_CARD, job.clips[1].refusal
    first = job.clips[0].unit
    if first is not None:
        assert text_of(first) == SEEN_CARD
        assert hook_of(first) in {_hook_text(0, a) for a in HOOKS}, hook_of(first)


BROKEN_VERDICTS = {
    "not_an_object": lambda e: "fine",
    "no_index": lambda e: {k: v for k, v in e.items() if k != "index"},
    "index_word": lambda e: {**e, "index": "one"},
    "index_null": lambda e: {**e, "index": None},
    "index_fraction": lambda e: {**e, "index": 1.5},
    "index_true": lambda e: {**e, "index": True},
    "index_list": lambda e: {**e, "index": [1]},
    "rewrite_number": lambda e: {**e, "rewrite": 123456},
    "rewrite_list": lambda e: {**e, "rewrite": ["what", "happens", "next", "here"]},
    "rewrite_object": lambda e: {**e, "rewrite": {"text": "what happens next here"}},
    "understandable_text": lambda e: {**e, "understandable": "false"},
    "understandable_word": lambda e: {**e, "understandable": "no"},
    "understandable_zero": lambda e: {**e, "understandable": 0},
    "understandable_null": lambda e: {**e, "understandable": None},
    "understandable_list": lambda e: {**e, "understandable": [False]},
    "understandable_object": lambda e: {**e, "understandable": {"value": False}},
    "understandable_missing": lambda e: {k: v for k, v in e.items() if k != "understandable"},
}


def _verdicts(kinds: list[str]):
    def answer(asked):
        out = []
        for n in asked:
            good = {"index": n, "understandable": False, "reason": "unclear", "rewrite": f"{FRESH} {NUMBERS[n]}"}
            if kinds[n] == "good":
                out.append(good)
            elif kinds[n] == "text_index":
                out.append({**good, "index": str(n)})
            else:
                out.append(BROKEN_VERDICTS[kinds[n]](good))
        return {"clips": out}
    return answer


def _check_verdicts(root: Path, kinds: list[str]):
    shapes = [Shape((8000,), vo=True)] * 3
    job, log = run(root, *shapes, cards={i: PLANNED for i in range(3)}, judge_hook=_verdicts(kinds))
    assert any(k == "judge" for k, _, _ in log)
    for n, (kind, clip) in enumerate(zip(kinds, job.clips)):
        assert clip.unit is not None, (kind, clip.refusal)
        assert text_of(clip.unit) == NEUTRAL, (kind, clip.unit["card_reject"])
        if kind in ("good", "text_index"):
            assert hook_of(clip.unit) == f"{FRESH} {NUMBERS[n]}", (kinds, n)
        else:
            assert hook_of(clip.unit) in {_hook_text(n, a) for a in HOOKS}, (kinds, n, hook_of(clip.unit))


@pytest.mark.parametrize("kind", ["text_index", *BROKEN_VERDICTS])
def test_CARD14_a_broken_verdict_of_the_judge_costs_only_its_own_clip(tmp_path, kind):
    _check_verdicts(tmp_path, ["good", kind, "good"])


@STAGE
@given(kinds=st.lists(st.sampled_from(["good", "text_index", *BROKEN_VERDICTS]), min_size=3, max_size=3))
def test_CARD14_property_each_verdict_of_the_judge_stands_alone(kinds):
    with tempfile.TemporaryDirectory() as folder:
        _check_verdicts(Path(folder), kinds)


@pytest.mark.parametrize("answer", [None, "sorry", 5, [], {"clips": None}, {"clips": 5}, {"clips": True}])
def test_CARD14_a_judge_answer_without_a_list_changes_nothing(tmp_path, answer):
    job, _ = run(tmp_path, *[Shape((8000,), vo=True)] * 2, cards={0: PLANNED, 1: PLANNED}, judge_hook=lambda asked: answer)
    for n, clip in enumerate(job.clips):
        assert clip.unit is not None, clip.refusal
        assert text_of(clip.unit) == NEUTRAL and hook_of(clip.unit) in {_hook_text(n, a) for a in HOOKS}


def test_CARD14_the_first_usable_verdict_counts(tmp_path):
    def answer(asked):
        out = []
        for n in asked:
            base = {"index": n, "understandable": False, "reason": "unclear"}
            out += [{**base, "index": None, "rewrite": "a broken entry comes first"},
                    {**base, "rewrite": FRESH}, {**base, "rewrite": "this one came too late"}]
        return {"clips": out}

    job, _ = run(tmp_path, Shape((8000,), vo=True), cards={0: PLANNED}, judge_hook=answer)
    assert hook_of(job.clips[0].unit) == FRESH


# ---------------------------------------------------------------------------
# CARD15: seen only when a frame was really given
# ---------------------------------------------------------------------------

SPEECH = "today we open the golden box in front of everybody who came out here"
TALK_CARD = "Somebody is about to open a box here"


def _finished(root: Path, frames: int, card: str, proof: str, speech: str = SPEECH):
    """A finished edit through the real stage. Returns (unit or None, refusal text, images the writer got)."""
    given_images = []

    class Client:
        def generate_json(self, prompt, schema, images=None):
            props = schema.get("properties", {})
            if "sendability" in props:
                given_images.append(len(images or []))
                return dict(FINISHED_PLAN, context_card=card, card_proof=proof)
            return {}

    words = [{"word": w, "start": 1 + i * 0.4, "end": 1.3 + i * 0.4} for i, w in enumerate(speech.split())]
    segments = [{"start": 0.0, "end": 30.0, "speaker": 0, "words": words}] if words else []
    curves = root / "curves.json"
    root.mkdir(parents=True, exist_ok=True)
    curves.write_text(json.dumps({"rms": [0.1] * 800, "grid_sec": 0.05, "arousal": [0.1] * 800, "arousal_grid_sec": 0.05}))
    prior = {
        "ingest": {"media_path": "x/vault_night.mp4", "probe": FINISHED_PROBE},
        "asr": {"mode": "speech", "segments": segments, "word_count": len(words)},
        "diarize": {"segments": segments}, "events": {"timeline": [], "curves_path": str(curves)},
        "score": {"clips": [{"start": 0, "end": 30, "score": 0.6}]},
    }
    # HS1: these cases judge a card written from a finished edit.
    ctx = SimpleNamespace(
        prior=prior, job_dir=root, emit=lambda *a, **k: None,
        settings=SimpleNamespace(autoclip={"finished_edit": True, "title": "Vault Night",
                                           "two_layer_share": 0.0, "info_card": True},
                                 llm_mode="claude", caption_preset=""))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(stage_mod, "_make_client", lambda *_: Client())
        mp.setattr(finished, "sample_frames", lambda *a, **k: [np.zeros((192, 108, 3), np.uint8)] * frames)
        try:
            out = stage_mod.AutoclipStage().run(ctx)
        except StageError as err:
            return None, str(err), given_images
    return out["units"].get("0"), "", given_images


def test_CARD15_an_edit_with_frames_is_judged_as_seen(tmp_path):
    unit, why, images = _finished(tmp_path, 3, SEEN_CARD, SEEN_PROOF)
    assert unit and text_of(unit) == SEEN_CARD, (why, unit and unit["card_reject"])
    assert images and min(images) >= 1


@pytest.mark.parametrize("card, proof, why", [
    (SEEN_CARD, SEEN_PROOF, "no_proof"),
    (TALK_CARD, "open the golden box", ""),
    ("Somebody is about to win 999 dollars here", "open the golden box", "number_not_in_clip"),
    ("here the host Zanzibar opens a box", "open the golden box", "name_not_in_clip"),
    (TALK_CARD, "golden box", "no_proof"),
], ids=["frame_proof", "spoken_proof", "number", "name", "short_proof"])
def test_CARD15_an_edit_whose_frames_cannot_be_read_is_judged_like_a_spoken_clip(tmp_path, card, proof, why):
    unit, error, images = _finished(tmp_path, 0, card, proof)
    assert not any(images), "the fixture gave frames"
    if why:
        assert unit is None and "originality_gate" in error, (text_of(unit), error)
    else:
        assert unit is not None, error
        assert text_of(unit) == card and unit["card_reject"] is None and _context_layers(unit["layers"])


@pytest.mark.parametrize("proof", [SEEN_PROOF, "box"])
def test_CARD15_a_frames_clip_without_readable_frames_has_no_card_from_them(tmp_path, proof):
    """No picture reaches the writer (the jpeg step gives nothing), so there is nothing a proof could come from."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(finished, "jpegs", lambda *_a, **_k: [])
        try:
            job, _ = run(tmp_path, FRAMES, cards={0: (SEEN_CARD, proof)})
        except AssertionError as err:
            assert "not a refusal of a clip" in str(err), err
        else:
            assert job.clips[0].unit is None, job.clips[0].unit["card"]


@STAGE
@given(frames=st.integers(0, 3), proof=st.sampled_from([SEEN_PROOF, "open the golden box", "golden box", "box", ""]),
       speech=st.sampled_from([SPEECH, ""]))
def test_CARD15_property_seen_only_with_a_frame(frames, proof, speech):
    with tempfile.TemporaryDirectory() as folder:
        unit, error, _ = _finished(Path(folder), frames, TALK_CARD, proof, speech)
    in_speech = len(proof.split()) >= 3 and proof in speech
    accepted = bool(proof) if frames else in_speech
    if accepted:
        assert unit is not None, error
        assert text_of(unit) == TALK_CARD and unit["card_reject"] is None
    else:
        assert unit is None and "originality_gate" in error, (text_of(unit), error)


# ---------------------------------------------------------------------------
# CARD13: storylines
# ---------------------------------------------------------------------------


def _again_with(card: str, proof: str | None):
    def again(asked, prompt):
        return {"clips": [{"index": n, "context_card": card, "card_proof": proof or _proof_of(prompt, n)} for n in asked]}
    return again


def _block(prompt: str, n: int = 0) -> str:
    return prompt.split(f"=== Clip {n} ===")[1].split("=== Clip")[0]


def _story(root: Path, shape: Shape, again):
    job, log = run(root, shape, cards={0: PLANNED}, again=again)
    unit = job.clips[0].unit
    assert unit is not None, job.clips[0].refusal
    assert len(unit["segments"]) == len(shape.pieces)
    return job, unit, log


@pytest.mark.parametrize("pieces", [(5000, 4000), (5000, 4000, 3000)])
def test_CARD13_a_storyline_with_a_trimmed_opening_is_asked_again_from_all_pieces(tmp_path, pieces):
    job, unit, log = _story(tmp_path, Shape(pieces, opening="dark"), _again_with(NEW_CARD, None))
    planned = next(p for k, _, p in log if k == "plan" and "=== Clip 0" in p)
    assert "Look here now" in planned, "the fixture does not trim these words after planning"
    asked = [p for k, _, p in log if k == "again"]
    assert len(asked) == 1, "the words of the cut differ and no second asking was made"
    words = _block(asked[0])
    assert "Look here now" not in words
    for marker in ("Nobody guessed", "Then she", "Suddenly the")[: len(pieces)]:
        assert marker in words, f"a piece is missing: {marker}"
    assert text_of(unit) == NEW_CARD, unit["card_reject"]


@pytest.mark.parametrize("card, proof, why", [
    (NEW_CARD, "Look here now", "no_proof"),
    (NEW_CARD, "Then she traded her safe", ""),
    ("Somebody will soon find out what Look holds", None, "name_not_in_clip"),
])
def test_CARD13_a_storyline_card_is_judged_by_the_words_left(tmp_path, card, proof, why):
    _, unit, log = _story(tmp_path, Shape((5000, 4000), opening="dark"), _again_with(card, proof))
    assert any(k == "again" for k, _, _ in log), "no second asking"
    assert (unit["card_reject"] or "") == why, (text_of(unit), unit["card_reject"])


def test_CARD13_the_planned_card_of_a_trimmed_storyline_is_not_kept_when_the_asking_fails(tmp_path):
    _, unit, _ = _story(tmp_path, Shape((5000, 4000), opening="dark"), RuntimeError("down"))
    assert unit["card"] is None and unit["card_reject"] == "too_short", (text_of(unit), unit["card_reject"])


@STAGE
@given(first=st.integers(35, 60), rest=st.lists(st.integers(30, 50), min_size=1, max_size=2),
       opening=st.sampled_from(["plain", "dark"]), source=st.sampled_from(["kept", "trimmed", "invented"]))
def test_CARD13_property_a_storyline_proof_comes_from_the_words_left(first, rest, opening, source):
    shape = Shape((first * 100, *[r * 100 for r in rest]), opening=opening)
    proof = {"kept": "Then she traded her", "trimmed": "Look here now", "invented": "the roof fell in"}[source]
    planned = (NEW_CARD, proof)
    with tempfile.TemporaryDirectory() as folder:
        job, log = run(Path(folder), shape, cards={0: planned}, again=_again_with(*planned))
    unit = job.clips[0].unit
    assert unit is not None, job.clips[0].refusal
    for kind, _, prompt in log:
        if kind == "again":
            assert "Look here now" not in _block(prompt)
    if opening == "dark":
        assert any(k == "again" for k, _, _ in log), "a trimmed storyline was not asked again"
    accepted = source == "kept"
    assert text_of(unit) == (NEW_CARD if accepted else None), (opening, source, unit["card_reject"])
    assert (unit["card_reject"] or "") == ("" if accepted else "no_proof")


# ---------------------------------------------------------------------------
# CARD13: an end trim inside a storyline segment
# ---------------------------------------------------------------------------


def _planned_out(root: Path, *shapes: Shape, **kwargs):
    """The planner's own answer, also when it holds other clips than the shapes asked for (the harness insists on
    those). Returns (answer, log)."""
    seen, log = {}, []

    class Recording(stage_mod.AutoclipStage):
        def run(self, ctx):
            seen["out"] = super().run(ctx)
            return seen["out"]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(shapes_h, "AutoclipStage", Recording)
        try:
            run(root, *shapes, log=log, **kwargs)
        except (AssertionError, ValueError):
            if "out" not in seen:
                raise
    return seen["out"], log


def _end_trimmed(root: Path, card: str, proof: str):
    """A storyline whose first piece goes dark, with nothing said, and then says three more words. The opening guard
    ends that piece where the dark starts, so those words are cut at the END of a segment."""
    build = shapes_h._source

    def source(shapes):
        src = build(shapes)
        start = src.words[0]["start"]
        last = max(w["end"] for w in src.words if w["start"] < start + 9.0)
        kept = [w for w in src.words if w["end"] <= start + 6.4]
        kept[-1] = {**kept[-1], "word": kept[-1]["word"].rstrip(".") + "."}
        step = 0.3
        tail = [{"word": w, "start": round(last - 0.9 + i * step, 3), "end": round(last - 0.9 + i * step + 0.25, 3)}
                for i, w in enumerate(["Look", "here", "now."])]
        rest = [w for w in src.words if w["start"] >= start + 9.0]
        src.words = kept + tail + rest
        assert 0.9 < last - 0.9 - kept[-1]["end"] < 1.8, "the gap is dark for too short, or too long for the clip to open"
        src.dark.append((int((kept[-1]["end"] + 0.05) * 1000), int((last - 0.92) * 1000)))
        src.edits[0]["segments"][0]["last_sentence"] = sum(w["word"].endswith(".") for w in kept + tail) - 1
        return src

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(shapes_h, "_source", source)
        out, log = _planned_out(root, Shape((9000, 4000)), cards={0: PLANNED}, again=_again_with(card, proof or None))
    unit = out["units"]["0"]
    assert unit["kind"] == "storyline", unit["kind"]
    planned = next(p for k, _, p in log if k == "plan" and "=== Clip 0" in p)
    assert "Look here now" in planned, "the writer never saw the words that are cut"
    assert unit["duration"] < 12.0, ("the fixture does not trim the end of the first piece", unit["segments"])
    return unit, log


@pytest.mark.parametrize("card, proof, why", [
    (NEW_CARD, "Look here now", "no_proof"),
    (NEW_CARD, "", ""),
    ("Somebody will soon find out what Look holds", "", "name_not_in_clip"),
], ids=["proof_cut_away", "proof_left", "name_cut_away"])
def test_CARD13_a_storyline_with_a_trimmed_end_is_judged_by_the_words_left(tmp_path, card, proof, why):
    unit, log = _end_trimmed(tmp_path, card, proof)
    asked = [p for k, _, p in log if k == "again"]
    assert len(asked) == 1, "the words of the cut differ and no second asking was made"
    words = _block(asked[0])
    assert "Look here now" not in words and "Nobody guessed" in words and "Then she" in words, words
    assert (unit["card_reject"] or "") == why, (text_of(unit), unit["card_reject"])
    assert text_of(unit) == (None if why else card)


# ---------------------------------------------------------------------------
# CARD14: the answer that proposes storylines
# ---------------------------------------------------------------------------


def _segment(change):
    """A proposal whose first segment is broken. It names the moments of the good ones."""
    def make(good):
        first, second = (dict(s) for s in good["segments"])
        return {**good, "segments": [change(first), second]}
    return make


def _without(key):
    return lambda entry: {k: v for k, v in entry.items() if k != key}


BROKEN_PROPOSALS = {
    "null": lambda g: None, "text": lambda g: "join them", "number": lambda g: 7, "list": lambda g: [g],
    "empty": lambda g: {}, "no_segments": _without("segments"),
    "segments_null": lambda g: {**g, "segments": None}, "segments_number": lambda g: {**g, "segments": 2},
    "segments_object": lambda g: {**g, "segments": {"a": 1}},
    "segment_text": _segment(lambda s: "first"), "segment_null": _segment(lambda s: None),
    "no_moment": _segment(_without("moment")), "no_last": _segment(_without("last_sentence")),
    "moment_word": _segment(lambda s: {**s, "moment": "one"}), "moment_null": _segment(lambda s: {**s, "moment": None}),
    "moment_list": _segment(lambda s: {**s, "moment": [0]}), "moment_true": _segment(lambda s: {**s, "moment": True}),
    "moment_fraction": _segment(lambda s: {**s, "moment": 0.5}),
    "sentence_word": _segment(lambda s: {**s, "first_sentence": "start"}),
    "sentence_huge": _segment(lambda s: {**s, "last_sentence": float("inf")}),
    "sentence_object": _segment(lambda s: {**s, "last_sentence": {}}),
    "reason_list": lambda g: {**g, "reason": ["the", "trade", "explains", "it"]},
    "reason_number": lambda g: {**g, "reason": 12345},
}


SECOND_PIECE = (NEUTRAL, "traded her safe money")   # a proof from the words of a second piece, for when it stands alone
STORY_CARDS = {0: PLANNED, 1: SECOND_PIECE, 2: PLANNED, 3: SECOND_PIECE}


def _two_stories(root: Path, change):
    """Two storyline clips of two moments each. `change` rewrites the list of proposals."""
    shapes = (Shape((5000, 5000)), Shape((5000, 5000)))   # 5 s: a card still fits a piece on its own

    def hook(src, answer):
        proposals = change(answer["edits"])
        for n in range(len(src.clips)):
            src.shape_of.setdefault(n, Shape((5000,)))       # the writer can be asked about a moment on its own
        return {"edits": proposals}

    return _planned_out(root, *shapes, cards=STORY_CARDS, story_hook=hook)


def _kinds(out) -> dict[int, str]:
    return {u["index"]: u["kind"] for u in out["units"].values()}


@pytest.mark.parametrize("kind", list(BROKEN_PROPOSALS))
def test_CARD14_a_broken_storyline_proposal_is_dropped_and_the_others_stay(tmp_path, kind):
    broken = BROKEN_PROPOSALS[kind]
    out, _ = _two_stories(tmp_path, lambda good: [broken(good[0]), good[0], broken(good[1]), good[1]])
    assert _kinds(out) == {0: "storyline", 2: "storyline"}, (kind, _kinds(out), out["rejected"])


@pytest.mark.parametrize("kind", list(BROKEN_PROPOSALS))
def test_CARD14_the_moments_of_a_broken_storyline_proposal_stay_as_clips(tmp_path, kind):
    out, _ = _two_stories(tmp_path, lambda good: [BROKEN_PROPOSALS[kind](good[0]), good[1]])
    assert _kinds(out) == {0: "single", 1: "single", 2: "storyline"}, (kind, _kinds(out), out["rejected"])


@pytest.mark.parametrize("answer", [None, "sorry", 5, [], {}, {"edits": None}, {"edits": 5}, {"edits": "join"},
                                    {"edits": {"a": 1}}])
def test_CARD14_a_broken_storyline_answer_stops_nothing_and_loses_no_clip(tmp_path, answer):
    def hook(src, good):
        for n in range(len(src.clips)):
            src.shape_of.setdefault(n, Shape((5000,)))
        return answer

    out, _ = _planned_out(tmp_path, Shape((5000, 5000)), cards=STORY_CARDS, story_hook=hook)
    assert _kinds(out) == {0: "single", 1: "single"}, (_kinds(out), out["rejected"])


@settings(max_examples=20, **SEEDED)
@given(extra=st.lists(st.tuples(st.sampled_from(sorted(BROKEN_PROPOSALS)), st.integers(0, 2), st.integers(0, 1)),
                      min_size=1, max_size=4))
def test_CARD14_property_broken_storyline_proposals_never_cost_a_good_one(extra):
    def change(good):
        out = list(good)
        for kind, at, of in extra:
            out.insert(at, BROKEN_PROPOSALS[kind](good[of]))
        return out

    with tempfile.TemporaryDirectory() as folder:
        out, _ = _two_stories(Path(folder), change)
    assert _kinds(out) == {0: "storyline", 2: "storyline"}, (extra, _kinds(out))


# ---------------------------------------------------------------------------
# CARD14: violates_brief of the wrong type
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["false", "no", "true", 0, 1, None, [], [True], {}, {"a": 1}])
def test_CARD14_a_violates_brief_of_the_wrong_type_stays_with_its_own_clip(tmp_path, value):
    shapes = [Shape((8000,), vo=True)] * 3
    cards_ = {i: PLANNED for i in range(3)}
    clean, _ = run(tmp_path / "a", *shapes, cards=cards_)
    job, _ = run(tmp_path / "b", *shapes, cards=cards_, plan_hook=_plan_breaker(1, lambda e: {**e, "violates_brief": value}))
    for i in (0, 2):
        assert shown(job.clips[i]) == shown(clean.clips[i]), i
    broken = job.clips[1].unit
    if broken is not None:
        assert text_of(broken) in (None, NEUTRAL) and hook_of(broken) in {_hook_text(1, a) for a in HOOKS}
    else:
        assert job.clips[1].refusal


# ---------------------------------------------------------------------------
# Found by the mutation run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("said, proof", [
    ("she ran 100m before anyone else there", "she ran 100M before"),
    ("she walked 16M miles on that trip", "walked 16m miles"),
])
def test_CARD7_a_small_m_and_a_big_m_are_not_the_same_word(said, proof):
    assert judge("somebody did something big there", said=said, proof=proof) == "no_proof"


def test_CARD7_a_blank_proof_from_the_frames_is_no_proof():
    assert judge("somebody did something big there", said="", proof="   \t ", seen=True) == "no_proof"


def test_CARD8_a_proof_cannot_join_a_number_the_clip_keeps_apart():
    """The proof stands in the clip word for word, but its numbers are not a source unless the writer saw frames."""
    said = "He scored 5. Thousand fans went home after that"
    assert judge("the man scored 5,000 today", said=said, proof="scored 5 thousand fans") == "number_not_in_clip"


@pytest.mark.parametrize("said, value", [
    ("there were two thousand and five people inside", "2,005"),
    ("there were three million and forty people inside", "3,000,040"),
])
def test_CARD8_and_joins_the_parts_of_one_number(said, value):
    assert num(f"the crowd held {value} people", said) == ""


def test_CARD8_two_numbers_of_the_same_size_are_not_added_up():
    said = "we counted five thousand six thousand and then stopped"
    assert num("the count hit 11,000 there", said) == "number_not_in_clip"
    assert num("the count hit 5,000 there", said) == ""


def test_CARD8_a_count_of_hundred_dollar_bills_is_not_multiplied():
    said = "he handed out 500 hundred dollar bills to them"
    assert num("he gave out 500 bills there", said) == ""
    assert num("he gave out 50,000 bills there", said) == "number_not_in_clip"


@pytest.mark.parametrize("said, names", [
    ("this is Marlow's golden box right here", ""),
    ("this is the golden box right here", "Marlow's Vault Night"),
])
def test_CARD9_a_name_heard_with_a_possessive_is_the_same_name(said, names):
    assert judge("here Marlow opens a golden box", said=said, proof=" ".join(said.split()[-3:]), names=names) == ""


@pytest.mark.parametrize("count, why", [(22, ""), (23, "too_long")])
def test_CARD12_the_existing_length_limit_still_holds(count, why):
    card = " ".join(["somebody"] + ["quietly"] * (count - 1))
    assert judge(card) == why


def test_CARD2_a_recorded_time_is_never_rounded_past_the_clip(tmp_path):
    """A clip of 4.506 s: the card moves behind the hook and is cut to the clip's end, which rounds up to 4.51."""
    job, _ = run(tmp_path, Shape((4506,)), cards={0: (NEUTRAL, PLANNED[1])})
    unit = job.clips[0].unit
    assert unit is not None, job.clips[0].refusal
    assert unit["card"]["end"] <= unit["duration"], (unit["card"], unit["duration"])
    assert all(layer["end_s"] <= unit["duration"] for layer in _context_layers(unit["layers"]))


def _listed_proof_first(answer: dict) -> dict:
    """Every entry twice: first with a proof that is a list, then as it was."""
    return {"clips": [x for e in answer["clips"] for x in ({**e, "card_proof": ["guessed", "which", "box"]}, e)]}


def test_CARD14_a_planner_entry_with_a_proof_that_is_no_text_is_not_the_usable_one(tmp_path):
    hook = lambda asked, answer: _listed_proof_first(answer) if "clips" in answer else answer  # noqa: E731
    job, _ = run(tmp_path, *[Shape((8000,), vo=True)] * 3, cards={i: PLANNED for i in range(3)}, plan_hook=hook)
    assert [text_of(c.unit) for c in job.clips] == [NEUTRAL] * 3, [c.unit and c.unit["card_reject"] for c in job.clips]


def test_CARD14_a_second_answer_with_a_proof_that_is_no_text_is_not_the_usable_one(tmp_path):
    def again(asked, prompt):
        return _listed_proof_first({"clips": [_good_entry(n, prompt) for n in asked]})

    job, log = run(tmp_path, Shape((8000,), opening="dark", vo=True), cards={0: PLANNED}, again=again)
    assert any(k == "again" for k, _, _ in log), "the fixture asks no second time"
    unit = job.clips[0].unit
    assert text_of(unit) == NEW_CARD, unit["card_reject"]


def test_CARD2_a_card_taken_off_after_judging_is_not_counted_towards_two_layers(tmp_path):
    """Every clip must have two layers here. Clip 0 loses its card to a rewritten hook, so it is refused as a clip
    without a card is; clip 1 keeps both of its layers."""
    job, _ = run(tmp_path, Shape((8000,), vo=True), Shape((8000,), vo=True),
                 cards={0: (REWRITE_CARD, PLANNED[1]), 1: (REWRITE_CARD, PLANNED[1])}, judge_hook=_rewrites({0: REPEATS}),
                 two_layer_share=1.0, two_layer_floor_keep=0)
    assert job.clips[0].unit is None, job.clips[0].unit["layer_types"]
    assert "two_layer" in job.clips[0].refusal, job.clips[0].refusal
    assert text_of(job.clips[1].unit) == REWRITE_CARD


@pytest.mark.parametrize("text", ["", "   "])
def test_CARD2_a_card_with_no_words_is_not_drawn(text):
    unit = _unit(14000, card=(1000, 5000))
    assert ac_render.drawn_card(unit), "the fixture draws no card"
    unit["card"]["text"] = text
    assert ac_render.drawn_card(unit) is None


def test_CARD2_the_drawn_card_of_a_unit_comes_after_its_hook():
    """The recorded times are the drawn times, and a card that overlaps the hook is drawn after it (CARD1)."""
    assert ac_render.drawn_card(_unit(14000, hook=(0, 2400), card=(0, 4000))) == pytest.approx((2.4, 6.4))


# ---------------------------------------------------------------------------
# CARD10: the further wordings of pay per views, and facts that are not one
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("card", [
    "Editors get $2 on every 1000 views", "Now 1,000 views pays $2 there", "He says 1000 views for $2",
    "Editors get \u20b92 per 1000 views",
])
def test_CARD10_more_wordings_of_pay_per_views_are_refused(card):
    assert pay(card) == "campaign_talk"


@GEN
@given(amount=st.sampled_from(["$2", "$2.50", "2 dollars", "\u20b92", "\u20ac3"]), n=st.sampled_from(["1000", "1,000", "1 000", "1k", "500", "1M"]),
       form=st.sampled_from(["Editors get {a} on every {n} views", "Now {n} views pays {a} there",
                             "He says {n} views for {a}", "Editors get {a} per {n} views"]))
def test_CARD10_property_the_further_wordings_are_refused(amount, n, form):
    card = form.format(a=amount, n=n)
    assert pay(card) == "campaign_talk", card


@pytest.mark.parametrize("card", [
    "He got 5 million views and earned $3,000", "She earned $3,000 after 5 million views",
    "That video hit 2 million views and won $500", "He spent $40 before getting 9 views",
    "A $40,000 car appears as views hit 9 million", "With 10,000 views he still owes $200",
])
def test_CARD10_a_fact_with_views_and_money_is_kept(card):
    assert pay(card) == ""


@GEN
@given(views=st.sampled_from(["5 million", "900", "40,000", "2M"]), money=st.sampled_from(["$3,000", "$40", "500 dollars"]),
       form=st.sampled_from(["He got {v} views and earned {m}", "She earned {m} after {v} views",
                             "That video hit {v} views and won {m}"]))
def test_CARD10_property_totals_of_views_and_money_are_kept(views, money, form):
    card = form.format(v=views, m=money)
    assert pay(card) == "", card


# ---------------------------------------------------------------------------
# CARD13: one second call for the clips without a usable answer
# ---------------------------------------------------------------------------


FIRST_CALL = ["good", "left_out", "broken", "no_list", "raises", "empty", "refused"]
NO_ANSWER = {"left_out", "broken", "no_list", "raises"}


def _turns(*turns):
    """The second asking answering call by call. A turn maps a clip number to what its entry is."""
    calls = []

    def again(asked, prompt):
        turn = turns[min(len(calls), len(turns) - 1)]
        calls.append(sorted(asked))
        if turn == "raises":
            raise RuntimeError("the call failed")
        if turn == "no_list":
            return {"clips": "none"}
        out = []
        for n in asked:
            kind = turn.get(n, "good")
            if kind == "good":
                out.append(_good_entry(n, prompt))
            elif kind == "broken":
                out.append({**_good_entry(n, prompt), "context_card": 5})
            elif kind == "empty":
                out.append(_good_entry(n, prompt, ""))
            elif kind == "refused":
                out.append(_good_entry(n, prompt, "Somebody will soon win 999 dollars here"))
        return {"clips": out}

    return again, calls


def test_CARD13_the_clip_left_out_is_asked_once_more_alone(tmp_path):
    again, calls = _turns({1: "left_out"}, {})
    job = _cut_job(tmp_path, again)
    assert calls == [[0, 1, 2], [1]]
    assert [text_of(c.unit) for c in job.clips] == [NEW_CARD] * 3, [c.unit["card_reject"] for c in job.clips]


@pytest.mark.parametrize("first", ["raises", "no_list", {0: "broken", 1: "broken", 2: "left_out"}], ids=["raises", "no_list", "entries"])
def test_CARD13_all_clips_without_an_answer_share_one_second_call(tmp_path, first):
    again, calls = _turns(first, {})
    job = _cut_job(tmp_path, again)
    assert calls == [[0, 1, 2], [0, 1, 2]]
    assert [text_of(c.unit) for c in job.clips] == [NEW_CARD] * 3


@pytest.mark.parametrize("turn", ["raises", "no_list", {0: "left_out", 1: "broken", 2: "left_out"}], ids=["raises", "no_list", "entries"])
def test_CARD13_there_is_no_third_call(tmp_path, turn):
    again, calls = _turns(turn, turn, {})
    job = _cut_job(tmp_path, again)
    assert len(calls) == 2, calls
    for clip in job.clips:
        assert clip.unit["card"] is None and clip.unit["card_reject"] == "too_short"


@pytest.mark.parametrize("kind", ["empty", "refused"])
def test_CARD13_an_answer_that_is_usable_is_not_asked_again(tmp_path, kind):
    again, calls = _turns({1: kind}, {})
    job = _cut_job(tmp_path, again)
    assert calls == [[0, 1, 2]]
    assert job.clips[1].unit["card"] is None and job.clips[1].unit["card_reject"]


@STAGE
@given(first=st.lists(st.sampled_from(FIRST_CALL), min_size=3, max_size=3), then=st.lists(st.sampled_from(["good", "left_out", "broken"]), min_size=3, max_size=3))
def test_CARD13_property_exactly_the_clips_without_an_answer_are_asked_once_more(first, then):
    if "raises" in first:
        first = ["raises"] * 3
    elif "no_list" in first:
        first = ["no_list"] * 3
    opening = first[0] if first[0] in ("raises", "no_list") else dict(enumerate(first))
    again, calls = _turns(opening, dict(enumerate(then)), {})
    with tempfile.TemporaryDirectory() as folder:
        job = _cut_job(Path(folder), again)
    missing = [n for n, kind in enumerate(first) if kind in NO_ANSWER]
    assert calls == [[0, 1, 2]] + ([missing] if missing else []), (first, calls)
    for n, clip in enumerate(job.clips):
        final = then[n] if n in missing else first[n]
        assert text_of(clip.unit) == (NEW_CARD if final == "good" else None), (first, then, n)


@pytest.mark.parametrize("card, why", [(NEW_CARD, None), ("Somebody will soon win 999 dollars here", "number_not_in_clip")])
def test_CARD13_a_cut_clip_whose_plan_said_nothing_new_is_asked_and_judged_by_the_rules(tmp_path, card, why):
    asked = []

    def again(numbers, prompt):
        asked.append(sorted(numbers))
        return {"clips": [_good_entry(n, prompt, card) for n in numbers]}

    job, _ = run(tmp_path, replace(CUT, card_adds_info=False), cards={0: PLANNED}, again=again)
    unit = job.clips[0].unit
    assert asked == [[0]]
    assert text_of(unit) == (card if why is None else None) and unit["card_reject"] == why, unit["card_reject"]


@STAGE
@given(adds=st.lists(st.booleans(), min_size=2, max_size=4))
def test_CARD13_property_what_the_plan_said_of_its_card_does_not_decide_who_is_asked(adds):
    again, calls = _turns({})
    with tempfile.TemporaryDirectory() as folder:
        job, _ = run(Path(folder), *[replace(CUT, card_adds_info=a) for a in adds],
                     cards={n: PLANNED for n in range(len(adds))}, again=again)
    assert calls == [list(range(len(adds)))]
    assert [text_of(c.unit) for c in job.clips] == [NEW_CARD] * len(adds)


NO_NEW_CARD = ["raises", "no_list", "left_out", "broken", "empty"]


def _turn(kind: str):
    return kind if kind in ("raises", "no_list") else {0: kind}


@pytest.mark.parametrize("kind", NO_NEW_CARD)
def test_CARD13_no_card_planned_and_none_new_is_no_refusal(tmp_path, kind):
    again, calls = _turns(_turn(kind))
    job, _ = run(tmp_path, replace(CUT, card_adds_info=False), cards={0: PLANNED}, again=again)
    unit = job.clips[0].unit
    assert unit is not None, job.clips[0].refusal
    assert calls and unit["card"] is None
    assert unit["card_reject"] is None, unit["card_reject"]


@STAGE
@given(adds=st.booleans(), kind=st.sampled_from(["raises", "no_list", "left_out", "broken"]))
def test_CARD13_property_too_short_only_when_a_card_was_tried(adds, kind):
    again, _ = _turns(_turn(kind))
    with tempfile.TemporaryDirectory() as folder:
        job, _ = run(Path(folder), replace(CUT, card_adds_info=adds), cards={0: PLANNED}, again=again)
    unit = job.clips[0].unit
    assert unit["card"] is None and unit["card_reject"] == ("too_short" if adds else None), unit["card_reject"]


# ---------------------------------------------------------------------------
# CARD14: the scores of a moment
# ---------------------------------------------------------------------------


SCORE_KEYS = ["hook", "funniness", "shock", "curiosity_gap", "value"]
NO_NUMBER = [None, "high", "", [7], [], {"score": 7}, 10 ** 400]


def _scores(root: Path, broken: dict[int, dict], n: int = 4) -> dict[float, dict]:
    """The real ScoreStage, where `broken` overrides fields of some moments in every answer. By start time."""

    class Client(score_h.FakeClient):
        def generate_json(self, prompt, schema, images=None):
            answer = super().generate_json(prompt, schema, images)
            if schema is rubric.T1_BATCH_SCHEMA:
                return {"moments": [{**e, **broken.get(e["index"], {})} for e in answer["moments"]]}
            if schema is rubric.T1_SCHEMA:
                asked = [i for i in range(n) if re.search(rf"\bw{i * 50}\b", prompt)]
                return {**answer, **broken.get(asked[0], {})}
            return answer

    root.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("PUBLIKCLIP_HOME", str(root / "home"))
        out, _, _ = score_h._run(mp, root, Client(), n)
    return {c["start"]: c for c in out["clips"]}


@pytest.mark.parametrize("value", NO_NUMBER, ids=["null", "text", "blank", "list", "empty_list", "object", "huge"])
@pytest.mark.parametrize("key", SCORE_KEYS)
def test_CARD14_a_score_that_is_no_number_is_0_for_its_own_moment(tmp_path, key, value):
    clean = _scores(tmp_path / "a", {})
    got = _scores(tmp_path / "b", {1: {key: value}})
    assert set(got) == set(clean) and len(got) == 4
    for start in (0.0, 50.0, 75.0):
        assert got[start]["subscores"] == clean[start]["subscores"], start
    assert got[25.0]["subscores"] == {**clean[25.0]["subscores"], key: 0}


@STAGE
@given(broken=st.dictionaries(st.integers(0, 3), st.dictionaries(st.sampled_from(SCORE_KEYS), st.sampled_from(NO_NUMBER), min_size=1), max_size=4))
def test_CARD14_property_broken_scores_change_no_other_score(broken):
    with tempfile.TemporaryDirectory() as folder:
        clean = _scores(Path(folder) / "a", {})
        got = _scores(Path(folder) / "b", broken)
    for n in range(4):
        expect = {**clean[n * 25.0]["subscores"], **{k: 0 for k in broken.get(n, {})}}
        assert got[n * 25.0]["subscores"] == expect, (n, broken)


def _rescored(root: Path, key: str, value, again_broken: bool):
    """Moment 1 is broken in the shared call, and on its own gets a 9 or is broken again. Gives the scores and the calls."""
    singles = []

    class Client(score_h.FakeClient):
        def generate_json(self, prompt, schema, images=None):
            answer = super().generate_json(prompt, schema, images)
            if schema is rubric.T1_BATCH_SCHEMA:
                return {"moments": [{**e, key: value} if e["index"] == 1 else e for e in answer["moments"]]}
            if schema is rubric.T1_SCHEMA:
                singles.append([i for i in range(4) if re.search(rf"\bw{i * 50}\b", prompt)])
                return {**answer, key: value if again_broken else 9}
            return answer

    root.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("PUBLIKCLIP_HOME", str(root / "home"))
        out, _, _ = score_h._run(mp, root, Client(), 4)
    return {c["start"]: c["subscores"] for c in out["clips"]}, singles


@pytest.mark.parametrize("value", [None, "high", 10 ** 400], ids=["null", "text", "huge"])
@pytest.mark.parametrize("again_broken", [False, True], ids=["good_on_its_own", "broken_on_its_own"])
def test_CARD14_a_broken_score_of_a_shared_call_is_scored_once_more_on_its_own(tmp_path, value, again_broken):
    clean = {start: c["subscores"] for start, c in _scores(tmp_path / "a", {}).items()}
    got, singles = _rescored(tmp_path / "b", "hook", value, again_broken)
    assert singles == [[1]], "only the broken moment is asked again, once"
    assert got == {**clean, 25.0: {**clean[25.0], "hook": 0 if again_broken else 9}}


# ---------------------------------------------------------------------------
# CARD16: taking a card off never stops the run
# ---------------------------------------------------------------------------


TAKEN_CARDS = [
    "golden mystery prize still waits inside", "silent family watches behind thick glass",
    "heavy vault door slowly starts moving", "brave player trades safe money today",
    "bright lights shine over heavy locks", "happy champion sits down laughing loudly",
]


def _taken_job(root: Path, vo: list[bool], taken: set[int], **options):
    """Spoken clips that each plan their own card; the muted judge rewrites the hook of the `taken` ones into it."""
    return run(root, *[Shape((8000,), vo=v) for v in vo], cards={n: (TAKEN_CARDS[n], PLANNED[1]) for n in range(len(vo))},
               judge_hook=_rewrites({n: f"{TAKEN_CARDS[n]} there" for n in taken}), **options)[0]


def _every_clip_is_accounted_for(job, taken: set[int], vo: list[bool]):
    for n, clip in enumerate(job.clips):
        assert clip.unit is not None or clip.refusal, f"clip {n} is gone without a reason"
        if clip.unit is not None and n in taken:
            assert clip.unit["card"] is None and clip.unit["card_reject"] == "repeats_hook", n
        if n in taken and not vo[n]:
            assert clip.unit is None, f"clip {n} has no layer left"


@pytest.mark.parametrize("count", [3, 5])
@pytest.mark.parametrize("hit", [0, -1], ids=["first", "last"])
@pytest.mark.parametrize("vo", [False, True], ids=["card_only", "with_voice"])
def test_CARD16_one_card_taken_off_on_default_options(tmp_path, count, hit, vo):
    taken, voices = {hit % count}, [vo] * count
    job = _taken_job(tmp_path, voices, taken, two_layer_share=AutoclipOptions().two_layer_share)
    _every_clip_is_accounted_for(job, taken, voices)
    if not vo:
        assert [n for n, c in enumerate(job.clips) if c.unit is not None], "the other clips went too"
        for n, clip in enumerate(job.clips):
            if n not in taken and clip.unit is not None:
                assert text_of(clip.unit) == TAKEN_CARDS[n]


@STAGE
@given(vo=st.lists(st.booleans(), min_size=1, max_size=6), taken=st.sets(st.integers(0, 5)),
       share=st.sampled_from([0.0, 0.3, 0.5, 0.7, 1.0]), limit=st.integers(1, 7), floor=st.integers(0, 4))
@example(vo=[False] * 3, taken={0}, share=0.7, limit=12, floor=3)
@example(vo=[False] * 5, taken={0, 1, 2, 3, 4}, share=0.7, limit=12, floor=3)
def test_CARD16_property_the_stage_ends_and_accounts_for_every_clip(vo, taken, share, limit, floor):
    taken = {n for n in taken if n < len(vo)}
    with tempfile.TemporaryDirectory() as folder:
        job = _taken_job(Path(folder), vo, taken, two_layer_share=share, max_clips=limit, two_layer_floor_keep=floor)
    _every_clip_is_accounted_for(job, taken, vo)
    kept = [n for n, c in enumerate(job.clips) if c.unit is not None]
    assert len(kept) <= limit
    if share == 0.0 and limit >= len(vo):
        assert kept == [n for n in range(len(vo)) if vo[n] or n not in taken]
