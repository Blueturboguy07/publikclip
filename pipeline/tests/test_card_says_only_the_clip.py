"""What a context card may say (CARD6 to CARD13 in docs/INVARIANTS.md).

The expectations here come from the rule text. The judge is reached through `originality.validate_card`
(the public door of the rules), the writer through its public prompts, and the stage flow through the
real AutoclipStage with the harness of test_card_planning_shapes.py, where only the language model, the
voice engine and the frame reader are replaced.
"""

from __future__ import annotations

import json
import re
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import assume, example, given, settings, strategies as st

from publikclip_pipeline.autoclip_profile import finished
from publikclip_pipeline.autoclip_profile import originality as orig
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.autoclip_profile.text import Sentence

import test_card_planning_shapes as shapes_h
from test_card_planning_shapes import HOOKS, Shape, _Model, _plan, _render
from test_card_after_hook import SEEDED, _context_layers, _dialogues

GEN = settings(max_examples=300, **SEEDED)

SAID = "Okay so Marlow walks up to the vault and says I have ten thousand dollars in this box right now"
PROOF = "Marlow walks up to the vault"


def judge(card: str, said: str = SAID, proof: object = PROOF, seen: bool = False, names: str = "", hooks=()) -> str:
    """'' when the card is accepted, else the reason it is refused."""
    ok, text, why = orig.validate_card(card, said, proof=proof, seen=seen, names=names, hooks=tuple(hooks))
    assert ok == (why == ""), (ok, text, why)
    return why


# ---------------------------------------------------------------------------
# Words for generated cards: lower case, no numbers, no campaign words
# ---------------------------------------------------------------------------

PLAIN = [
    "vault", "host", "walks", "opens", "heavy", "golden", "door", "player", "trade", "mystery", "crowd", "stage",
    "money", "prize", "keys", "family", "silent", "watching", "final", "round", "champion", "sits", "floor", "laughs",
]
words_of = lambda low, high: st.lists(st.sampled_from(PLAIN), min_size=low, max_size=high)  # noqa: E731
punct = st.sampled_from(["", ",", ".", "!", "?", ";", ":", "..."])


@st.composite
def _noisy(draw, words):
    """The same words as a transcript might write them: other case, punctuation after some of them."""
    out = []
    for w in words:
        w = draw(st.sampled_from([w, w.upper(), w.capitalize()])) + draw(punct)
        out.append(w)
    return " ".join(out)


# ---------------------------------------------------------------------------
# CARD6: what the writer is told
# ---------------------------------------------------------------------------


def _item(index: int, sentences: list[str], before: str) -> dict:
    sents, t = [], 0.0
    for text in sentences:
        words = [{"word": w, "start": t + i * 0.3, "end": t + i * 0.3 + 0.2} for i, w in enumerate(text.split())]
        sents.append(Sentence(index=len(sents), words=words))
        t = words[-1]["end"] + 0.5
    return {"index": index, "sentences": sents, "before": before, "duration": t, "kind": "single"}


def _rules_say_sources_only(text: str) -> None:
    low = text.lower()
    assert "name" in low and "card_proof" in low, "no word on where names come from, or on the proof"
    assert re.search(r"only", low), "nothing limits the sources of the card"


def test_CARD6_the_planner_is_told_the_sources_of_a_card():
    prompt = orig.plan_prompt([_item(0, ["Marlow opens the box."], "Earlier the host promised a car.")],
                              "Vault Night", "Say the show gives away cars.", "game shows", False)
    low = prompt.lower()
    assert "earlier the host promised a car." in low, "the fixture has no context to speak of"
    card = low[low.index("context_card"):]
    _rules_say_sources_only(card)
    assert "brief" in card and "campaign" in card, "the writer is not told that the brief is no source"
    assert "not said in the clip" not in low and "not in the clip" not in card[:200], "it still asks for unsaid facts"


@pytest.mark.parametrize("name", [n for n in dir(finished) if n.endswith("_NOTE")])
def test_CARD6_writers_that_see_frames_are_told_the_same(name):
    note = getattr(finished, name)
    if "card" not in note.lower():
        pytest.skip("this note does not speak of the card")
    low = note.lower()
    _rules_say_sources_only(low)
    assert "brief" in low and "title" in low and "card_proof" in low


@GEN
@given(texts=st.lists(words_of(3, 12).map(" ".join), min_size=1, max_size=4), hooks=st.lists(words_of(3, 6).map(" ".join), max_size=3))
def test_CARD6_property_the_second_asking_carries_every_word_of_every_cut(texts, hooks):
    items = [{"index": i, "text": t, "hooks": hooks} for i, t in enumerate(texts)]
    prompt = orig.cards_prompt(items, "Vault Night", "brief text")
    for i, text in enumerate(texts):
        block = prompt[prompt.index(f"=== Clip {i} ==="):]
        assert text in block
    for hook in hooks:
        assert hook in prompt
    _rules_say_sources_only(prompt)


# ---------------------------------------------------------------------------
# CARD7: proof
# ---------------------------------------------------------------------------

GOOD = "Marlow walks up to the vault"


def test_CARD7_a_card_with_its_proof_is_accepted():
    assert judge(GOOD) == ""
    assert judge(GOOD, proof="marlow, WALKS up... to the vault!") == ""


@pytest.mark.parametrize("proof", [
    "", None, "   ", "...", "Marlow walks", "vault", "Marlow runs up to the vault", "Marlow walks to the vault",
    "the vault walks up", "Marlow walks up to the vault yesterday", 7, ["Marlow runs off"], {"a": 1},
    "Marlo walks up", "arlow walks up", "Marlow walks up to the vaul",
])
def test_CARD7_a_missing_empty_or_wrong_proof_refuses(proof):
    assert judge(GOOD, proof=proof) == "no_proof"


def test_CARD7_three_words_is_the_least():
    assert judge(GOOD, proof="Marlow walks up") == ""
    assert judge(GOOD, proof="walks up") == "no_proof"


def test_CARD7_a_clip_without_speech_needs_frames_to_back_the_card():
    assert judge("A chef plates a tiny dessert", said="", proof="chef plating a dessert", seen=True) == ""
    assert judge("A chef plates a tiny dessert", said="", proof="chef plating a dessert", seen=False) == "no_proof"
    assert judge("A chef plates a tiny dessert", said="", proof="", seen=True) == "no_proof"
    assert judge("A chef plates a tiny dessert", said="", proof="dessert", seen=True) == "", "frames: any proof that is not empty"


@GEN
@given(said=words_of(3, 30), data=st.data())
def test_CARD7_property_a_piece_of_the_clip_in_one_piece_is_a_proof(said, data):
    a = data.draw(st.integers(0, len(said) - 3))
    b = data.draw(st.integers(a + 3, len(said)))
    proof = data.draw(_noisy(said[a:b]))
    text = data.draw(_noisy(said))
    assert judge("the host opens a door", said=text, proof=proof) == ""


@GEN
@given(said=words_of(3, 30), proof=words_of(0, 8))
def test_CARD7_property_accepted_exactly_when_the_words_stand_together(said, proof):
    stands = len(proof) >= 3 and any(said[i:i + len(proof)] == proof for i in range(len(said) - len(proof) + 1))
    assert judge("the host opens a door", said=" ".join(said), proof=" ".join(proof)) == ("" if stands else "no_proof")


# ---------------------------------------------------------------------------
# CARD8: numbers
# ---------------------------------------------------------------------------


def num(card_number: str, said_number: str) -> str:
    said = f"He put {said_number} in the box and closed it"
    return judge(f"He put {card_number} in the box", said=said, proof="in the box and closed it")


@pytest.mark.parametrize("card, said", [
    ("60,000", "60000"), ("60000", "60,000"), ("1.2x", "1.2"), ("1.2", "1.2x"), ("7", "seven"), ("seven", "7"),
    ("two", "2"), ("12", "twelve"), ("0", "zero"), ("zero", "0"), ("16 million", "16M"), ("16M", "16,000,000"),
    ("16,000,000", "16 million"), ("200,000", "200 000"), ("200000", "200 000"),
    ("5k", "5,000"), ("5,000", "5K"), ("2 billion", "2B"), ("$500", "500 dollars"), ("1.5 million", "1,500,000"),
    ("60", "60%"), ("Seven", "seven"), ("12", "12."), ("3.50", "3.5"), ("9", "9,"),
])
def test_CARD8_the_same_value_written_another_way_is_accepted(card, said):
    assert num(card, said) == ""


@pytest.mark.parametrize("card, said", [
    ("60,000", "6,000"), ("60,000", "600,000"), ("1.2", "12"), ("12", "1.2"), ("7", "eight"), ("seven", "six"),
    ("16 million", "16 thousand"), ("16 million", "16"), ("16", "16 million"), ("200,000", "200"), ("5k", "5m"),
    ("2 billion", "2 million"), ("$501", "500 dollars"), ("0.5", "5"), ("100", "1,000"), ("2026", "2025"),
    ("10", "one"), ("1", "one"),  # "one" is not taken as a number, so it backs no digit
])
def test_CARD8_another_number_refuses(card, said):
    assert num(card, said) == "number_not_in_clip"


@pytest.mark.parametrize("card_phrase, said_phrase", [
    ("ten million", "ten thousand"),
    ("five million", "five dollars"),
    ("two billion", "two million"),
])
def test_CARD8_a_spelled_number_keeps_its_size(card_phrase, said_phrase):
    """A viewer reads another number: "ten million" is not what was said in "ten thousand"."""
    assert num(card_phrase, said_phrase) == "number_not_in_clip"


@pytest.mark.parametrize("card, said", [("10,000", "ten thousand"), ("ten thousand", "10,000"), ("2 million", "two million")])
def test_CARD8_a_spelled_number_with_its_size_is_the_digits(card, said):
    assert num(card, said) == ""


def test_CARD8_one_and_digits_inside_names_are_no_numbers():
    assert judge("Only one of them survives", said="only one of them survives the night", proof="one of them") == ""
    assert judge("One of them survives", said="only that of them survives", proof="of them survives") == ""
    assert judge("He reviews the S9 camera", said="he reviews the S9 camera today", proof="reviews the S9 camera") == ""
    assert judge("He reviews the S9 camera", said="he reviews the new camera today", proof="reviews the new camera",
                 names="Samsung S9 launch") == "", "the 9 belongs to the name"
    assert judge("He reviews 9 cameras today", said="he reviews the S9 camera today",
                 proof="reviews the S9 camera") == "number_not_in_clip"


@pytest.mark.parametrize("card", ["He wins 500 dollars tonight", "The prize is $2,000,000", "Round 3 begins now"])
def test_CARD8_a_number_from_title_brief_or_before_the_clip_refuses(card):
    names = "Vault Night 500 $2,000,000 Round 3 the host offers 500"
    assert judge(card, names=names) == "number_not_in_clip"


def test_CARD8_seen_clips_take_numbers_from_the_proof_or_the_speech():
    assert judge("The sign shows 40 dollars", said="", proof="price sign reading 40", seen=True) == ""
    assert judge("The sign shows 40 dollars", said="", proof="price sign", seen=True) == "number_not_in_clip"
    assert judge("The sign shows 40 dollars", said="that costs 40 dollars", proof="price sign", seen=True) == ""
    assert judge("The sign shows 40 dollars", said="", proof="price sign", seen=True,
                 names="40 dollar deal") == "number_not_in_clip"


@pytest.mark.parametrize("card, said", [
    ("He won twenty thousand dollars", "he won ten thousand dollars tonight"),
    ("She waited thirty years for this", "she waited ten years for this"),
    ("He has a hundred cars", "he has a few cars"),
])
def test_CARD8_a_bigger_spelled_number_is_a_number_too(card, said):
    assert judge(card, said=said, proof=" ".join(said.split()[:3])) == "number_not_in_clip"


values = st.one_of(st.integers(2, 12), st.integers(13, 10_000_000))
WORDS = ["zero", None, "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve"]


@st.composite
def _written(draw, value: int, heard: bool = False):
    """One of the ways the rule says a value may be written."""
    forms = [str(value), f"{value:,}"]
    if value < len(WORDS) and WORDS[value]:
        forms += [WORDS[value]] * 2
    for size, long, short in ((1_000_000, "million", "M"), (1_000, "thousand", "k")):
        if value >= size and value % (size // 10) == 0:
            head = f"{value / size:g}"
            forms += [f"{head} {long}", f"{head}{short}"]
            break
    if heard and 1000 <= value < 1_000_000:
        forms.append(f"{value:,}".replace(",", " "))
    return draw(st.sampled_from(forms))


@GEN
@given(data=st.data(), value=values)
def test_CARD8_property_one_value_two_spellings(data, value):
    assert num(data.draw(_written(value)), data.draw(_written(value, heard=True))) == ""


@GEN
@given(data=st.data(), value=values, other=values)
@example(data=None, value=10, other=11)
def test_CARD8_property_two_values_never_pass(data, value, other):
    assume(value != other and data is not None)
    assert num(data.draw(_written(value)), data.draw(_written(other))) == "number_not_in_clip"


# ---------------------------------------------------------------------------
# CARD9: names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("card", [
    "Watch Zanzibar walk up", "the host is Zanzibar", "He meets Marlow and Zanzibar", "Marlow plays for Liverpool",
    "the host visits NASA today", "Marlow walks up. then Zanzibar Quill speaks", "Meet the new iPhone from Zed",
    "the winner is Élodie", "Marlow faces Marlowe tonight", "she calls him \"Zanzibar\" now",
])
def test_CARD9_a_name_from_nowhere_refuses(card):
    assert judge(card) == "name_not_in_clip"


def test_CARD9_names_may_come_from_the_clip_or_the_campaign_or_source():
    assert judge("Today Marlow walks up to the vault") == ""
    assert judge("the host is Zanzibar", names="Zanzibar Vault Night") == ""
    assert judge("the host is zanzibar", said=SAID) == "", "no capital letter, no name"
    assert judge("Zanzibar walks up to the vault") == "", "the first word of a sentence is not judged as a name"
    assert judge("Watch this. Zanzibar walks up") == "name_not_in_clip"
    assert judge("Watch this! Zanzibar walks up") == "name_not_in_clip"
    assert judge("Really? Zanzibar walks up") == "name_not_in_clip"


@pytest.mark.parametrize("form", ["I", "I'm", "I'll", "I've", "I'd", "I\u2019m", "I\u2019ll"])
def test_CARD9_I_and_its_short_forms_are_no_names(form):
    assert judge(f"the man says {form} done here", said="the man says he is done here", proof="the man says") == ""


def test_CARD9_frames_back_a_name_only_when_the_clip_was_seen():
    args = dict(said="", proof="jersey with Ramirez on it", card="a player named Ramirez scores")
    assert judge(seen=True, **args) == ""
    assert judge("a player named Ramirez scores", said="watch this shot go in", proof="watch this shot",
                 seen=False) == "name_not_in_clip"


def test_CARD9_a_name_said_with_another_case_or_punctuation_is_said():
    said = "and then MARLOW, walks up to the vault"
    assert judge("then Marlow walks up to the vault", said=said) == ""


def test_CARD9_a_possessive_of_a_said_name_is_that_name():
    assert judge("this is Marlow's last chance", said=SAID) == ""


NAMES = ["Zanzibar", "Quill", "Ramirez", "Okafor", "Belmont", "Tanaka", "Élodie", "Novak", "Zoë", "Ortiz"]


@GEN
@given(name=st.sampled_from(NAMES), before=words_of(1, 5), after=words_of(0, 5), mark=st.sampled_from(["", ",", ".", "!"]),
       source=st.sampled_from(["nowhere", "said", "names", "proof_seen"]))
def test_CARD9_property_a_name_needs_a_source(name, before, after, mark, source):
    card = " ".join(before + [name + mark] + after)
    assume(len(card.split()) >= 3)
    said, names, proof, seen = " ".join(PLAIN), "", " ".join(PLAIN[:4]), False
    if source == "said":
        said += " " + name.upper() + "."
    elif source == "names":
        names = f"Vault Night {name.lower()}"
    elif source == "proof_seen":
        proof, seen = f"a shirt that says {name}", True
    assert judge(card, said=said, proof=proof, seen=seen, names=names) == ("name_not_in_clip" if source == "nowhere" else "")


# ---------------------------------------------------------------------------
# CARD10: never the campaign
# ---------------------------------------------------------------------------

CAMPAIGN = ["campaign", "clipping", "clipper", "payout", "CPM", "brief", "submission"]


@GEN
@given(word=st.sampled_from(CAMPAIGN), plural=st.booleans(), case=st.sampled_from([str.lower, str.upper, str.title]),
       before=words_of(1, 5), after=words_of(1, 5), mark=punct)
def test_CARD10_property_a_campaign_word_refuses_and_no_name_excuses_it(word, plural, case, before, after, mark):
    w = case(word + ("s" if plural else ""))
    card = " ".join(before + [w + mark] + after)
    assert judge(card, said=SAID, names=f"the {w} {word} brief") == "campaign_talk"


@GEN
@given(word=st.sampled_from(CAMPAIGN), card_plural=st.booleans(), said_plural=st.booleans(), before=words_of(1, 4))
def test_CARD10_property_a_word_the_clip_says_may_be_on_the_card(word, card_plural, said_plural, before):
    """The word, "singular or plural as written or without its s", is in `said`."""
    card_word = word + ("s" if card_plural else "")
    said_word = word + ("s" if said_plural else "")
    assume(card_plural or not said_plural)  # card "brief" with only "briefs" said is not spelled out by the rule
    said = f"{SAID} and the {said_word} was long"
    # "CPMs" next to a said "CPM" is a capitalised word that was never said, so CARD9 may still refuse it.
    allowed = ("", "name_not_in_clip") if card_word == "CPMs" and said_word == "CPM" else ("",)
    assert judge(" ".join(before + [card_word, "here"]), said=said, names="") in allowed


@pytest.mark.parametrize("card", [
    "Clippers get $2 per 1,000 views", "Earn $2 per 1,000 views", "Earn $2 per 1k views", "Earn $2 for every 1000 views",
    "Get 3 dollars every 1,000 views", "Paid $1.50/1,000 views", "Paid $3 per million views",
    "Earn $2 per thousand views", "He makes $5 per 100K views",
])
def test_CARD10_pay_per_views_is_always_refused(card):
    said = f"{card} is what he says to the camera"
    proof = "what he says to the camera"
    assert judge(card, said=said, proof=proof) == "campaign_talk"


@pytest.mark.parametrize("card", [
    "Earn $2 every time you hit 1,000 views", "Paid $2 for each thousand views", "Paid $2 a thousand views",
    "He makes two dollars per thousand views",
])
def test_CARD10_pay_per_views_in_other_words(card):
    assert judge(card, said=f"{card} he says to the camera", proof="he says to the camera") == "campaign_talk"


def test_CARD10_views_without_pay_are_no_pay():
    said = "this video got 1,000,000 views in a day"
    assert judge("this got 1,000,000 views in a day", said=said, proof="views in a day") == ""


@pytest.mark.parametrize("card", [
    "a briefcase full of cash", "the briefly stunned host", "a campaigner speaks to the crowd", "he wears boxer briefs",
])
def test_CARD10_other_words_are_not_the_campaign(card):
    why = judge(card, said=SAID)
    if card.endswith("briefs"):
        assert why == "campaign_talk"   # "brief" in the plural, as the rule lists it
    else:
        assert why == ""


# ---------------------------------------------------------------------------
# CARD11: something new next to the hook
# ---------------------------------------------------------------------------


def test_CARD11_repeating_the_clip_is_allowed():
    assert judge(SAID.split(" and ")[0], said=SAID) == ""


def test_CARD11_repeating_the_hook_is_not():
    assert judge("Marlow walks toward golden vault", said=SAID + " toward golden",
                 hooks=["Marlow walks toward golden vault"]) == "repeats_hook"
    assert judge("Marlow walks toward golden vault", said=SAID + " toward golden",
                 hooks=["nothing in common here", "MARLOW WALKS toward, golden vault!"]) == "repeats_hook"
    assert judge("Marlow walks toward golden vault", said=SAID + " toward golden", hooks=[]) == ""


def test_CARD11_sixty_percent_is_the_edge():
    said = "alpha bravo delta gamma sigma omega kappa"
    card = "alpha bravo delta gamma sigma"
    assert judge(card, said=said, proof=said, hooks=["alpha bravo delta"]) == "", "3 of 5 is not more than 60 %"
    assert judge(card, said=said, proof=said, hooks=["alpha bravo delta gamma"]) == "repeats_hook", "4 of 5"
    assert judge(card, said=said, proof=said, hooks=["alpha bravo", "delta gamma"]) == "", "one hook at a time"


def test_CARD11_fewer_than_three_long_words_are_not_judged():
    said = "we are at the big vault now ok"
    assert judge("at the big vault now", said=said, proof=said, hooks=["big vault now"]) == ""
    assert judge("big vault over the hill", said=said + " over the hill", proof=said, hooks=["vault over hill"]) == "repeats_hook"


long_words = st.sampled_from([w for w in PLAIN if len(w) >= 4])


@GEN
@given(card=st.lists(long_words, min_size=1, max_size=8, unique=True), data=st.data(),
       short=st.lists(st.sampled_from(["a", "the", "is", "at", "up"]), min_size=2, max_size=4))
def test_CARD11_property_more_than_sixty_percent_of_the_long_words(card, data, short):
    k = data.draw(st.integers(0, len(card)))
    hook = " ".join(card[:k] + ["zebra", "quartz"])
    text = " ".join(short + card)
    said = " ".join(PLAIN + ["a", "the", "is", "at", "up"])
    want = "repeats_hook" if len(card) >= 3 and k / len(card) > 0.6 else ""
    assert judge(text, said=said, proof=" ".join(PLAIN[:3]), hooks=[data.draw(_noisy(hook.split()))]) == want


# ---------------------------------------------------------------------------
# CARD12: order of the reasons
# ---------------------------------------------------------------------------


def test_CARD12_the_reasons_come_in_their_order():
    hooks = ["campaign Zanzibar offers 999 dollars"]
    bad = "our campaign Zanzibar offers 999 dollars"
    assert judge(bad, proof="", hooks=hooks) == "campaign_talk"
    bad = "our partner Zanzibar offers 999 dollars"
    hooks = [bad]
    assert judge(bad, proof="", hooks=hooks) == "no_proof"
    assert judge(bad, hooks=hooks) == "number_not_in_clip"
    assert judge(bad.replace("999", "many"), hooks=hooks) == "name_not_in_clip"
    assert judge(bad.replace("999", "many").replace("Zanzibar", "zanzibar"), hooks=hooks) == "repeats_hook"


@pytest.mark.parametrize("card, why", [
    ("Campaign", "too_short"), ("$999", "too_short"), ("Zanzibar " * 30 + "campaign 999", "too_long"),
    ("According to the video our campaign paid Zanzibar 999", "meta_leak"),
])
def test_CARD12_the_existing_checks_come_first(card, why):
    assert judge(card, proof="", hooks=[card]) == why


@GEN
@given(campaign=st.booleans(), proof=st.booleans(), number=st.booleans(), name=st.booleans(), repeat=st.booleans())
def test_CARD12_property_the_first_fault_in_order_is_the_reason(campaign, proof, number, name, repeat):
    card = ["golden", "vault", "opens", "slowly", "tonight"]
    said = "golden vault opens slowly tonight and crowd goes quiet"
    hooks = [" ".join(card)] if repeat else ["something entirely different"]
    extra = (["campaign"] if campaign else []) + (["999"] if number else []) + (["Zanzibar"] if name else [])
    text = " ".join(card + extra)
    want = next((why for on, why in ((campaign, "campaign_talk"), (proof, "no_proof"), (number, "number_not_in_clip"),
                                     (name, "name_not_in_clip"), (repeat, "repeats_hook")) if on), "")
    assert judge(text, said=said, proof="nothing like it at all" if proof else "golden vault opens", hooks=hooks) == want


# ---------------------------------------------------------------------------
# The stage: proof from the clip as it is cut, costs only the card, written again for the cut
# ---------------------------------------------------------------------------


class Writer(_Model):
    """The planner's model. Its card carries a proof, and it can be asked for a card a second time.

    `cards` gives the planned card per clip number as (card, proof). `again` answers the second asking:
    a function of (asked numbers, prompt) giving the whole answer, or an exception to raise.
    """

    def __init__(self, src, log, cards=None, again=None, payoff=-1):
        super().__init__(src)
        self.log, self.cards, self.again, self.payoff = log, cards or {}, again, payoff

    def _entry(self, index):
        entry = super()._entry(index)
        card, proof = self.cards.get(index, (entry["context_card"], None))
        return {**entry, "context_card": card, "card_proof": proof, "payoff_sentence": self.payoff}

    def generate_json(self, prompt, schema, images=None):
        props = (schema or {}).get("properties", {})
        items = props.get("clips", {}).get("items", {}).get("properties", {})
        asked = [int(n) for n in re.findall(r"=== Clip (\d+)", prompt)]
        self.log.append(("again" if "context_card" in items and "sendability" not in items else "plan", asked, prompt))
        if "context_card" in items and "sendability" not in items:
            if isinstance(self.again, BaseException):
                raise self.again
            return self.again(asked, prompt)
        return super().generate_json(prompt, schema, images)


def _proof_of(prompt: str, n: int) -> str:
    """Five words that stand together in clip n's block of the second asking."""
    block = prompt.split(f"=== Clip {n} ===")[1].split("=== Clip")[0]
    text = block.split("Every word of the clip:\n")[1].strip().split("\n")[0]
    return " ".join(text.split()[:5])


def _good_again(card="Somebody is about to learn what the box holds"):
    return lambda asked, prompt: {"clips": [{"index": n, "context_card": card, "card_proof": _proof_of(prompt, n)} for n in asked]}


NEUTRAL = "Somebody is about to learn what happens here"


PAYOFF_END = 6171   # a 12 s moment of two sentences, ended at its first one


def plan(monkeypatch, root: Path, *shapes: Shape, cards=None, again=None, **options):
    log: list = []
    payoff = -1
    if any(s.opening == "payoff" for s in shapes):
        # One clip only. The source holds 12 s in two sentences; the planner names the first as the payoff, so
        # the clip is cut there, after the writer has seen both.
        assert len(shapes) == 1
        say, source = shapes_h._say, shapes_h._source
        monkeypatch.setattr(shapes_h, "_say", lambda text, a, b, sentences=1: say(text, a, b, 2))
        monkeypatch.setattr(shapes_h, "_source", lambda all_: source([replace(x, pieces=(12000,), opening="plain") for x in all_]))
        shapes = (replace(shapes[0], pieces=(PAYOFF_END,), opening="plain"),)
        payoff = 0
    monkeypatch.setattr(shapes_h, "_Model", lambda src: Writer(src, log, cards, again, payoff))
    job = _plan(root, *shapes, **{"info_card": True, **options})  # HS1
    return job, log


def card_of(unit) -> str | None:
    return unit["card"]["text"] if unit["card"] else None


# "Nobody guessed which box still holds ten thousand dollars ..." is the speech of a one-moment clip.
PLANNED = (NEUTRAL, "guessed which box still")


def test_CARD13_an_uncut_clip_keeps_its_planned_card(monkeypatch, tmp_path):
    job, log = plan(monkeypatch, tmp_path, Shape((8000,), vo=True), cards={0: PLANNED}, again=AssertionError("asked again"))
    assert [kind for kind, _, _ in log].count("again") == 0
    unit = job.clips[0].unit
    assert card_of(unit) == NEUTRAL and unit["card_reject"] is None
    assert unit["plan"]["card_proof"] == PLANNED[1]


@pytest.mark.parametrize("opening", ["junk", "pause"])
def test_CARD13_cuts_the_writer_already_saw_need_no_second_asking(monkeypatch, tmp_path, opening):
    job, log = plan(monkeypatch, tmp_path, Shape((5000,), opening=opening, vo=True), cards={0: PLANNED},
                    again=AssertionError("asked again"))
    assert not [k for k, _, _ in log if k == "again"]
    assert card_of(job.clips[0].unit) == NEUTRAL, job.clips[0].unit["card_reject"]


@pytest.mark.parametrize("opening, gone", [("dark", "Look here now"), ("payoff", "slowly opened that heavy golden lid")])
def test_CARD13_a_cut_clip_is_asked_again_from_the_words_of_the_cut(monkeypatch, tmp_path, opening, gone):
    new = "Somebody will soon find out what the box holds"
    job, log = plan(monkeypatch, tmp_path, Shape((5000,), opening=opening, vo=True), cards={0: PLANNED}, again=_good_again(new))
    first = next(p for k, _, p in log if k == "plan" and "=== Clip 0" in p)
    assert gone in first, "the fixture does not cut these words after planning"
    second = [p for k, _, p in log if k == "again"]
    assert len(second) == 1, [k for k, _, _ in log]
    unit = job.clips[0].unit
    assert card_of(unit) == new and unit["card_reject"] is None
    hook_line = second[0].split("=== Clip 0 ===")[1].split("Hook text:")[1].split("\n")[0]
    assert all(text in hook_line for text in HOOKS.values()), "the writer cannot avoid a hook it is not shown (CARD11)"
    block = second[0].split("=== Clip 0 ===")[1].split("Every word of the clip:")[1]
    assert gone not in block, "words that were cut off are still shown to the writer"
    assert "Nobody guessed which box still holds" in block


@pytest.mark.parametrize("card, proof, why", [
    ("Somebody lifts the golden lid to look", "heavy golden lid while", "no_proof"),
    ("Somebody lifts the golden lid to look", "guessed which box still", ""),
])
def test_CARD7_a_card_of_a_shortened_clip_needs_proof_from_what_is_left(monkeypatch, tmp_path, card, proof, why):
    answer = lambda a, p: {"clips": [{"index": n, "context_card": card, "card_proof": proof} for n in a]}  # noqa: E731
    job, _ = plan(monkeypatch, tmp_path, Shape((5000,), opening="payoff", vo=True), cards={0: PLANNED}, again=answer)
    assert (job.clips[0].unit["card_reject"] or "") == why


@pytest.mark.parametrize("name, answer", [
    ("raises", RuntimeError("model down")),
    ("times_out", TimeoutError("slow")),
    ("empty", lambda a, p: {}),
    ("no_clips", lambda a, p: {"clips": []}),
    ("other_clip", lambda a, p: {"clips": [{"index": 99, "context_card": NEUTRAL, "card_proof": "guessed which box"}]}),
    ("none_clips", lambda a, p: {"clips": None}),
    ("text_answer", lambda a, p: "sorry"),
    ("none_answer", lambda a, p: None),
    ("empty_card", lambda a, p: {"clips": [{"index": n, "context_card": "", "card_proof": ""} for n in a]}),
    ("null_card", lambda a, p: {"clips": [{"index": n, "context_card": None, "card_proof": None} for n in a]}),
    ("junk_entries", lambda a, p: {"clips": ["x", None, {}]}),
])
def test_CARD13_a_failed_second_asking_leaves_no_card_never_the_planned_one(monkeypatch, tmp_path, name, answer):
    job, log = plan(monkeypatch, tmp_path, Shape((5000,), opening="dark", vo=True), cards={0: PLANNED}, again=answer)
    assert any(kind == "again" for kind, _, _ in log)
    unit = job.clips[0].unit
    assert unit is not None, f"a card may cost only the card, got {job.clips[0].refusal}"
    assert unit["card"] is None and unit["card_reject"] == "too_short"
    assert unit["plan"]["context_card"] != NEUTRAL
    assert _context_layers(unit["layers"]) == [] and unit["layer_types"] == ["vo"]
    final = _render(tmp_path, job)[0]
    assert _dialogues(final["doc"], "Card_") == [] and _context_layers(final["layers"]) == []
    assert final["excluded"] is False


def test_CARD13_one_call_for_all_cut_clips_of_a_source(monkeypatch, tmp_path):
    job, log = plan(monkeypatch, tmp_path, Shape((5000,), opening="dark", vo=True), Shape((8000,), vo=True),
                    Shape((5000,), opening="dark", vo=True),
                    cards={0: PLANNED, 1: PLANNED, 2: PLANNED}, again=_good_again())
    second = [asked for kind, asked, _ in log if kind == "again"]
    assert second == [[0, 2]] or second == [[2, 0]], second
    assert [card_of(c.unit) for c in job.clips] == ["Somebody is about to learn what the box holds",
                                                    NEUTRAL, "Somebody is about to learn what the box holds"]


def test_CARD13_answers_go_to_their_own_clips_whatever_their_order(monkeypatch, tmp_path):
    texts = {0: "Somebody waits to hear about the box", 2: "Somebody wonders what the host will open"}

    def backwards(asked, prompt):
        return {"clips": [{"index": n, "context_card": texts[n], "card_proof": _proof_of(prompt, n)} for n in reversed(asked)]}

    job, _ = plan(monkeypatch, tmp_path, Shape((5000,), opening="dark", vo=True), Shape((8000,), vo=True),
                  Shape((5000,), opening="dark", vo=True), cards={0: PLANNED, 1: PLANNED, 2: PLANNED}, again=backwards)
    assert [card_of(c.unit) for c in job.clips] == [texts[0], NEUTRAL, texts[2]]


def test_CARD13_one_clip_left_out_of_the_answer_has_no_card_the_other_keeps_its_own(monkeypatch, tmp_path):
    only_first = lambda a, p: {"clips": [{"index": 0, "context_card": NEUTRAL, "card_proof": _proof_of(p, 0)}]}  # noqa: E731
    job, _ = plan(monkeypatch, tmp_path, Shape((5000,), opening="dark", vo=True), Shape((5000,), opening="dark", vo=True),
                  cards={0: PLANNED, 1: PLANNED}, again=only_first)
    a, b = (c.unit for c in job.clips)
    assert card_of(a) == NEUTRAL
    assert b["card"] is None and b["card_reject"] == "too_short"


def test_CARD12_a_refused_card_costs_only_the_card(monkeypatch, tmp_path):
    with_bad, _ = plan(monkeypatch, tmp_path / "a", Shape((8000,), vo=True),
                       cards={0: ("Zanzibar pays 999 dollars tonight", PLANNED[1])})
    without, _ = plan(monkeypatch, tmp_path / "b", Shape((8000,), vo=True, card="", card_adds_info=False), cards={0: ("", "")})
    a, b = with_bad.clips[0].unit, without.clips[0].unit
    assert a["card"] is None and a["card_reject"] == "number_not_in_clip"
    assert {k: v for k, v in a["vo"].items() if k != "wav"} == {k: v for k, v in b["vo"].items() if k != "wav"}
    for key in ("hook_overlay", "layers", "layer_types", "start", "end", "duration", "added_value_seconds"):
        assert a.get(key) == b.get(key), key


@pytest.mark.parametrize("card, proof, why", [
    (NEUTRAL, "", "no_proof"),
    ("Somebody won 999 dollars in that box", PLANNED[1], "number_not_in_clip"),
    ("the host Zanzibar knows what is inside", PLANNED[1], "name_not_in_clip"),
    ("the campaign box is still a mystery", PLANNED[1], "campaign_talk"),
    ("Box seven mystery revealed live", PLANNED[1], "repeats_hook"),
])
def test_CARD12_the_stage_records_why(monkeypatch, tmp_path, card, proof, why):
    job, _ = plan(monkeypatch, tmp_path, Shape((8000,), vo=True), cards={0: (card, proof)})
    unit = job.clips[0].unit
    assert unit["card"] is None and unit["card_reject"] == why
    assert _context_layers(unit["layers"]) == [] and "card" not in unit["layer_types"]
    assert _dialogues(_render(tmp_path, job)[0]["doc"], "Card_") == []


def test_CARD9_the_stage_takes_names_from_the_title_and_the_brief(monkeypatch, tmp_path):
    card = "the host Zanzibar knows what is inside"
    for name, options in (("title", {"title": "Zanzibar Vault Night"}), ("brief", {"brief_text": "Always tag Zanzibar."})):
        job, _ = plan(monkeypatch, tmp_path / name, Shape((8000,), vo=True), cards={0: (card, PLANNED[1])}, **options)
        assert card_of(job.clips[0].unit) == card, (name, job.clips[0].unit["card_reject"])


def test_CARD8_the_stage_takes_no_number_from_the_brief(monkeypatch, tmp_path):
    job, _ = plan(monkeypatch, tmp_path, Shape((8000,), vo=True),
                  cards={0: ("Somebody may walk away with 999 dollars", PLANNED[1])},
                  title="Win 999 dollars", brief_text="The prize is 999 dollars.")
    assert job.clips[0].unit["card_reject"] == "number_not_in_clip"


def test_CARD13_the_new_card_is_the_one_drawn_and_recorded(monkeypatch, tmp_path):
    new = "Somebody will soon find out what the box holds"
    job, _ = plan(monkeypatch, tmp_path, Shape((5000,), opening="dark", vo=True), cards={0: PLANNED}, again=_good_again(new))
    final = _render(tmp_path, job)[0]
    shown = " ".join(text for _, _, text in _dialogues(final["doc"], "Card_"))
    assert all(w in shown for w in new.split()), shown
    for layers in (final["layers"], final["evidence"]["layers"]):
        assert [layer["text"] for layer in _context_layers(layers)] == [new]


def test_CARD11_a_hook_text_that_is_not_valid_does_not_count(monkeypatch, tmp_path):
    card = "somebody is about to learn which golden box holds the mystery prize"   # 12 words: fine as a card
    monkeypatch.setitem(HOOKS, "visual_shock", card)                              # but too long for a hook text
    job, _ = plan(monkeypatch, tmp_path, Shape((8000,), vo=True), cards={0: (card, PLANNED[1])})
    unit = job.clips[0].unit
    assert card_of(unit) == card, unit["card_reject"]


def test_CARD11_any_one_of_the_valid_hook_texts_counts(monkeypatch, tmp_path):
    monkeypatch.setitem(HOOKS, "visual_shock", "golden mystery prize waits")
    job, _ = plan(monkeypatch, tmp_path, Shape((8000,), vo=True),
                  cards={0: ("the golden mystery prize still waits", PLANNED[1])})
    assert job.clips[0].unit["card_reject"] == "repeats_hook"


def test_CARD12_a_clip_refused_for_want_of_layers_records_why_its_card_was(monkeypatch, tmp_path):
    job, _ = plan(monkeypatch, tmp_path, Shape((8000,)), Shape((8000,)),
                  cards={0: ("Somebody won 999 dollars in that box", PLANNED[1]), 1: PLANNED})
    assert job.clips[0].unit is None and job.clips[0].refusal == "originality_gate"
    assert job.out["rejected"]["0"]["card_reject"] == "number_not_in_clip"


def test_CARD7_clips_written_from_frames_keep_a_card_the_frames_carry(monkeypatch, tmp_path):
    for kind, length in (("finished", 33000), ("frames", 14000)):
        job, log = plan(monkeypatch, tmp_path / kind, Shape((length,), kind=kind),
                        cards={0: ("A contestant stands beside a golden box", "golden box on a table")},
                        again=AssertionError("asked again"))
        assert card_of(job.clips[0].unit) == "A contestant stands beside a golden box", kind
        assert not [k for k, _, _ in log if k == "again"], kind


def test_CARD7_clips_written_from_frames_without_proof_have_no_card(monkeypatch, tmp_path):
    for kind, length in (("finished", 33000), ("frames", 14000)):
        job, _ = plan(monkeypatch, tmp_path / kind, Shape((length,), kind=kind, vo=False),
                      cards={0: ("A contestant stands beside a golden box", "")})
        assert job.clips[0].unit is None and job.clips[0].refusal, kind


def test_CARD13_a_storyline_of_several_pieces_is_judged_by_the_words_of_all_pieces(monkeypatch, tmp_path):
    """Proof from the second piece stands in the words of the clip."""
    card = (NEUTRAL, "she traded her safe money")
    job, log = plan(monkeypatch, tmp_path, Shape((4000, 5000)), cards={0: card}, again=_good_again())
    unit = job.clips[0].unit
    if not [k for k, _, _ in log if k == "again"]:
        assert card_of(unit) == NEUTRAL, unit["card_reject"]
    else:
        prompt = next(p for k, _, p in log if k == "again")
        assert "traded" in prompt and "guessed" in prompt, "a piece is missing from the words of the cut"
        assert card_of(unit) == "Somebody is about to learn what the box holds", unit["card_reject"]


@settings(max_examples=25, **SEEDED)
@given(openings=st.lists(st.sampled_from(["plain", "junk", "dark", "pause"]), min_size=1, max_size=3),
       works=st.booleans())
def test_CARD13_property_cut_clips_are_asked_once_together_and_uncut_ones_keep_theirs(openings, works):
    shapes = [Shape((5000,), opening=o, vo=True) for o in openings]
    new = "Somebody will soon find out what the box holds"
    with tempfile.TemporaryDirectory() as folder, pytest.MonkeyPatch.context() as mp:
        job, log = plan(mp, Path(folder), *shapes, cards={i: PLANNED for i in range(len(shapes))},
                        again=_good_again(new) if works else RuntimeError("down"))
    cut = [i for i, o in enumerate(openings) if o == "dark"]
    second = [sorted(asked) for k, asked, _ in log if k == "again"]
    assert second == ([cut] * (1 if works else 2) if cut else [])   # no usable answer: one more call
    for i, clip in enumerate(job.clips):
        assert clip.unit is not None, clip.refusal
        if i not in cut:
            assert card_of(clip.unit) == NEUTRAL
        elif works:
            assert card_of(clip.unit) == new
        else:
            assert clip.unit["card"] is None and clip.unit["card_reject"] == "too_short"


# ---------------------------------------------------------------------------
# Odd and non-English transcripts, numbers stuck to other letters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("card_number", ["200mph", "50kg", "9pm", "1990s", "1st", "3rd"])
def test_CARD8_a_number_with_letters_stuck_to_it_is_still_a_number(card_number):
    said = "he drives the car very fast around the track"
    assert judge(f"he drives it at {card_number} today", said=said, proof="around the track") == "number_not_in_clip"


@pytest.mark.parametrize("card", ["he meets Dr. Zanzibar today", "it is him vs. Zanzibar tonight", "a trip to St. Zanzibar today"])
def test_CARD9_the_word_after_an_abbreviation_is_no_sentence_start(card):
    assert judge(card) == "name_not_in_clip"


def test_CARD9_an_accented_name_written_in_two_ways_is_one_name():
    said = "and then Jose\u0301 walks up to the vault"
    assert judge("then Jos\u00e9 walks up to the vault", said=said, proof="walks up to the vault") == ""


def test_CARD7_one_hindi_word_is_not_three_words():
    said = "\u092e\u0948\u0902 \u0906\u091c \u092c\u0939\u0941\u0924 \u0916\u0941\u0936 \u0939\u0942\u0901 \u0926\u094b\u0938\u094d\u0924\u094b\u0902"
    assert judge("the man greets his friends", said=said, proof=said.split()[-1]) == "no_proof"
    assert judge("the man greets his friends", said=said, proof=" ".join(said.split()[:3])) == ""


@pytest.mark.parametrize("said_as, proof_as", [("10000", "10,000"), ("10,000", "10000")])
def test_CARD7_punctuation_inside_a_number_does_not_matter(said_as, proof_as):
    said = f"I have {said_as} dollars in this box"
    assert judge("he has money in this box", said=said, proof=f"have {proof_as} dollars") == ""


@pytest.mark.parametrize("said, proof", [
    ("\u00c9L ABRI\u00d3 LA CAJA Y GRIT\u00d3", "\u00e9l abri\u00f3 la caja"),
    ("um the the box it it opens opens now", "the the box it it opens"),
    ("wait... what?! the box -- it's OPEN", "what the box it's open"),
])
def test_CARD7_odd_and_non_english_transcripts(said, proof):
    assert judge("somebody opens the box", said=said, proof=proof) == ""


def test_CARD6_the_second_asking_limits_the_sources_of_a_card():
    prompt = orig.cards_prompt([{"index": 0, "text": "Marlow opens the box.", "hooks": []}],
                               "Vault Night", "Say the show gives away cars.")
    sentences = [x.strip() for x in re.split(r"\.\s+", prompt.lower())]
    assert any("only" in x and "clip" in x and ("say" in x or "word" in x) for x in sentences), "the clip is not the only source"
    assert any("title" in x and "brief" in x and "name" in x and "nothing else" in x for x in sentences), "title and brief give more than names"
    assert re.search(r"\b(no|never a|never any) numbers?\b", prompt.lower()), "a number from the title or brief is not ruled out"


def test_CARD6_what_was_said_before_the_clip_is_no_source_for_the_card():
    prompt = orig.plan_prompt([_item(0, ["Marlow opens the box."], "Earlier the host promised a car.")],
                              "Vault Night", "brief text", "game shows", False).lower()
    sentences = re.split(r"\.\s+", prompt)
    assert any(("earlier" in x or "before" in x) and "card" in x and re.search(r"\b(never|not)\b", x) for x in sentences)


def test_CARD8_a_proof_number_counts_only_for_a_clip_that_was_seen():
    said = "He won 200,000 dollars in the box tonight"
    proof = "won 200 000 dollars"   # the same words; written apart it also reads as 200
    assert judge("They open 200 boxes", said=said, proof=proof, seen=False) == "number_not_in_clip"


def test_CARD8_digits_with_the_word_thousand():
    assert num("5 thousand", "5,000") == "" and num("5,000", "5 thousand") == ""
    assert num("5 thousand", "5") == "number_not_in_clip"


def test_CARD8_digits_on_a_card_do_not_hide_a_number_in_words():
    assert num("two of the 5", "5") == "number_not_in_clip"


@pytest.mark.parametrize("said_mark, proof_mark", [("'", "\u2019"), ("\u2019", "'"), ("'", "\u2018"), ("\u2018", "'")])
def test_CARD7_a_curly_and_a_straight_apostrophe_are_the_same(said_mark, proof_mark):
    said = f"I don{said_mark}t know what{said_mark}s inside the box"
    proof = f"don{proof_mark}t know what{proof_mark}s inside"
    assert judge("he has no idea about the box", said=said, proof=proof) == ""


def test_CARD10_a_said_word_may_be_on_the_card_in_the_plural():
    said = "he hands me the brief and walks off"
    assert judge("the briefs change hands here", said=said, proof="hands me the brief") == ""


def test_CARD13_a_lost_punctuation_mark_is_no_new_wording():
    """"When the words of the cut clip differ": a mark on its own is not a word. Reached through the private
    step, because no public fixture cuts a lone mark after planning."""
    class NoCall:
        def json(self, *args, **kwargs):
            raise AssertionError("asked again although the words are the same")

    units = {0: {"plan": {"card_adds_info": True, "context_card": "a card", "card_proof": "p"},
                 "_words": [{"word": "Look"}, {"word": "here"}]}}
    AutoclipStage._cards_from_cut(None, NoCall(), units, {0: "... Look here"}, "Vault Night", None)
    assert units[0]["plan"]["context_card"] == "a card"


# ---------------------------------------------------------------------------
# Realistic clips: streamers, podcasters, musicians (interruptions, numbers,
# names, negations) covering every rule CARD6 to CARD13
# ---------------------------------------------------------------------------

STREAMER_SAID = (
    "Wait, hold on -- chat, chill, no I didn't hit 50k yet, we're at 12,500 subs on Twitch right now, "
    "Kai isn't even online and Valorant just suspended my alt for 7 days."
)
PODCAST_SAID = (
    "Hold on, stop right there -- you're telling me Rogan never paid 100k for that studio mic? "
    "No, it was 4,000 dollars, ask Jamie, and Alex didn't quit Spotify over a payout after 3 seasons."
)
MUSICIAN_SAID = (
    "No no, wait -- cut the drums there. We didn't record Midnight Echo in Nashville, "
    "we cut all 8 tracks in a garage in Austin with Maya on bass before the album campaign dropped "
    "and Drake never cleared those 2 SoundCloud demos in 2022."
)


def test_CARD6_realistic_streamer_podcaster_musician_prompts():
    """CARD6 on realistic clips: prompts carry the clip words with interruptions, numbers, names and negations,
    while forbidding earlier context, brief claims and title claims as card sources."""
    cases = [
        (
            "streamer",
            [STREAMER_SAID],
            "Earlier Kai promised chat 500k subs if they beat Elden Ring.",
            "Twitch Live Marathon",
            "Say the streamer broke every record and pays $2 per 1,000 views.",
        ),
        (
            "podcaster",
            [PODCAST_SAID],
            "Before this segment the host claimed Spotify paid ten million for the podcast.",
            "Late Night Studio Talk",
            "Highlight that guests get huge brand deals.",
        ),
        (
            "musician",
            [MUSICIAN_SAID],
            "Earlier the interviewer said the band recorded in London with three producers.",
            "Austin Garage Sessions",
            "Say the album debuted at number one on Billboard.",
        ),
    ]
    for _label, lines, before, title, brief in cases:
        prompt = orig.plan_prompt([_item(0, lines, before)], title, brief, "creator clips", False)
        assert lines[0] in prompt
        assert before in prompt
        card_section = prompt.lower()[prompt.lower().index("context_card"):]
        _rules_say_sources_only(card_section)
        assert "never use the earlier context for the card" in card_section
        reask = orig.cards_prompt([{"index": 0, "text": lines[0], "hooks": ["Wait until he checks the count"]}], title, brief)
        assert lines[0] in reask
        _rules_say_sources_only(reask)


@pytest.mark.parametrize("card, said, proof, want", [
    # Streamer interruption + contraction + negation
    ("Streamer says he didn't hit 50,000 subs on Twitch yet", STREAMER_SAID, "Wait, hold on -- chat, chill", ""),
    ("Streamer says Valorant suspended his alt for 7 days", STREAMER_SAID, "didn't hit 50k yet", ""),
    ("Streamer says he hit 50,000 subs on Twitch", STREAMER_SAID, "I hit 50k yet", "no_proof"),
    # Podcaster interruption + question + negation
    ("Host corrects claim that Rogan paid 100,000 for the mic", PODCAST_SAID, "stop right there -- you're telling me", ""),
    ("Guest says the studio mic cost 4,000 dollars", PODCAST_SAID, "No, it was 4,000 dollars", ""),
    ("Guest says Rogan paid 100,000 for the studio mic", PODCAST_SAID, "Rogan paid 100k for", "no_proof"),
    # Musician studio interruption + negation
    ("Band says they didn't record Midnight Echo in Nashville", MUSICIAN_SAID, "No no, wait -- cut the drums", ""),
    ("Band cut all 8 tracks in Austin with Maya on bass", MUSICIAN_SAID, "we cut all 8 tracks", ""),
    ("Band recorded all 8 tracks in Nashville", MUSICIAN_SAID, "record in Nashville", "no_proof"),
])
def test_CARD7_realistic_streamer_podcaster_musician_proofs(card, said, proof, want):
    assert judge(card, said=said, proof=proof) == want


@pytest.mark.parametrize("card, said, proof, names, want", [
    # Streamer: 50k == 50,000, 12,500 == 12500, 7 == seven; invented 100k or 14 refused even if in title/brief
    ("Streamer clarifies he is at 12500 subs, not 50,000", STREAMER_SAID, "at 12,500 subs on Twitch", "", ""),
    ("Valorant banned his alt account for seven days", STREAMER_SAID, "suspended my alt for 7 days", "", ""),
    ("Streamer celebrates hitting 100,000 subs on Twitch", STREAMER_SAID, "at 12,500 subs on Twitch", "100,000 sub special", "number_not_in_clip"),
    ("Valorant suspended his alt for 14 days", STREAMER_SAID, "suspended my alt for 7 days", "14 day ban", "number_not_in_clip"),
    # Podcaster: 100k == 100,000, 4,000 == 4000, 3 == three; invented 5000 refused
    ("Podcaster says the mic was 4000 dollars, not 100,000", PODCAST_SAID, "it was 4,000 dollars, ask Jamie", "", ""),
    ("Alex left Spotify after three seasons on the show", PODCAST_SAID, "after 3 seasons", "", ""),
    ("Host argues the studio mic cost 5,000 dollars", PODCAST_SAID, "it was 4,000 dollars, ask Jamie", "5,000 dollar gear", "number_not_in_clip"),
    # Musician: 8 == eight, 2 == two, 2022 == 2022; invented 12 or 2024 refused
    ("They cut eight tracks in Austin and two demos in 2022", MUSICIAN_SAID, "we cut all 8 tracks", "", ""),
    ("They cut 12 tracks in Austin back in 2024", MUSICIAN_SAID, "we cut all 8 tracks", "2024 album 12 tracks", "number_not_in_clip"),
])
def test_CARD8_realistic_clips_numbers_and_negations(card, said, proof, names, want):
    assert judge(card, said=said, proof=proof, names=names) == want


@pytest.mark.parametrize("card, said, proof, names, want", [
    # Streamer: Twitch, Kai, Valorant said; Kick from names; I'm allowed; YouTube invented -> refused
    ("He tells chat Kai isn't online on Twitch during Valorant", STREAMER_SAID, "Kai isn't even online", "", ""),
    ("I'm still on Twitch and not streaming on Kick today", STREAMER_SAID, "subs on Twitch right now", "Kick vs Twitch", ""),
    ("He tells chat Kai moved to YouTube after Valorant", STREAMER_SAID, "Kai isn't even online", "Twitch Live", "name_not_in_clip"),
    # Podcaster: Rogan's possessive, Jamie, Alex, Spotify said; Apple invented -> refused
    ("Guest pushes back on Rogan's mic price with Jamie and Alex", PODCAST_SAID, "ask Jamie, and Alex", "", ""),
    ("Guest says Alex didn't leave Spotify for Apple", PODCAST_SAID, "Alex didn't quit Spotify", "Late Night Talk", "name_not_in_clip"),
    # Musician: Midnight Echo, Nashville, Austin, Maya's possessive, Drake, SoundCloud said; Coachella from names; Miami invented -> refused
    ("Maya's band cut Midnight Echo in Austin, not Nashville", MUSICIAN_SAID, "record Midnight Echo in Nashville", "", ""),
    ("Drake never cleared the SoundCloud demos before Coachella", MUSICIAN_SAID, "Drake never cleared those 2", "Coachella spotlight", ""),
    ("They skipped Nashville and recorded Midnight Echo in Miami", MUSICIAN_SAID, "record Midnight Echo in Nashville", "Austin Sessions", "name_not_in_clip"),
])
def test_CARD9_realistic_clips_names_across_creator_types(card, said, proof, names, want):
    assert judge(card, said=said, proof=proof, names=names) == want


@pytest.mark.parametrize("card, said, proof, names, want", [
    # Podcaster actually says "payout" -> allowed in singular or plural
    ("Guest says Alex didn't quit Spotify over a payout", PODCAST_SAID, "quit Spotify over a payout", "", ""),
    ("Guest denies Spotify payouts caused Alex to leave", PODCAST_SAID, "quit Spotify over a payout", "", ""),
    # Musician actually says "campaign" -> allowed
    ("Band dropped demos on SoundCloud before the album campaign", MUSICIAN_SAID, "before the album campaign dropped", "", ""),
    # Streamer never says clipping / CPM / submission / brief -> refused even when present in names
    ("Streamer explains his clipping rules to Twitch chat", STREAMER_SAID, "chat, chill, no I didn't", "Twitch clipping CPM brief", "campaign_talk"),
    ("Streamer explains his CPM rates on Twitch live", STREAMER_SAID, "chat, chill, no I didn't", "CPM payout brief", "campaign_talk"),
    # Pay per views always refused even when clip has numbers
    ("Streamer earns $2 per 1,000 views on Twitch clips", STREAMER_SAID, "subs on Twitch right now", "", "campaign_talk"),
    ("Podcaster pays $3/1k views for Spotify studio clips", PODCAST_SAID, "Alex didn't quit Spotify", "", "campaign_talk"),
])
def test_CARD10_realistic_clips_campaign_words_spoken_vs_invented(card, said, proof, names, want):
    assert judge(card, said=said, proof=proof, names=names) == want


@pytest.mark.parametrize("card, said, proof, hooks, want", [
    # Repeating spoken audio on realistic clips is allowed (CARD11: restates_audio is gone)
    (
        "We didn't record Midnight Echo in Nashville, we cut all 8 tracks in Austin",
        MUSICIAN_SAID,
        "record Midnight Echo in Nashville",
        ("The truth about this garage album",),
        "",
    ),
    (
        "No I didn't hit 50k yet, we're at 12,500 subs on Twitch right now",
        STREAMER_SAID,
        "didn't hit 50k yet",
        ("Why chat freaked out tonight",),
        "",
    ),
    # Repeating >60% of a valid hook's 4+ letter words is refused
    (
        "Rogan never paid 100k for that studio mic",
        PODCAST_SAID,
        "Rogan never paid 100k",
        ("Rogan never paid 100k for that studio mic",),
        "repeats_hook",
    ),
    (
        "Valorant suspended his alt account for seven days",
        STREAMER_SAID,
        "suspended my alt for 7 days",
        ("Why chat panicked", "Valorant suspended his alt account for seven days"),
        "repeats_hook",
    ),
])
def test_CARD11_realistic_clips_audio_repeat_allowed_hook_repeat_refused(card, said, proof, hooks, want):
    assert judge(card, said=said, proof=proof, hooks=hooks) == want


def test_CARD12_realistic_clips_fault_order():
    """CARD12: when a realistic clip card breaks several rules at once, the first fault in rule order wins."""
    hook = ("Band cut Midnight Echo in Austin with Maya",)
    # Existing check (too_short) beats campaign_talk, no_proof, number_not_in_clip, name_not_in_clip, repeats_hook
    assert judge("campaign 999", said=MUSICIAN_SAID, proof="missing", hooks=hook) == "too_short"
    # Existing check (meta_leak) beats campaign_talk
    assert judge("According to the video this clipping band cut 999 tracks in Miami", said=MUSICIAN_SAID, proof="missing", hooks=hook) == "meta_leak"
    # CARD10 (campaign_talk) beats CARD7 (no_proof), CARD8, CARD9, CARD11
    assert judge("Band clipping Midnight Echo 999 in Miami with Maya", said=MUSICIAN_SAID, proof="missing", hooks=hook) == "campaign_talk"
    # CARD7 (no_proof) beats CARD8, CARD9, CARD11
    assert judge("Band cut Midnight Echo 999 in Miami with Maya", said=MUSICIAN_SAID, proof="recorded in Miami", hooks=hook) == "no_proof"
    # CARD8 (number_not_in_clip) beats CARD9, CARD11
    assert judge("Band cut Midnight Echo 999 in Miami with Maya", said=MUSICIAN_SAID, proof="record Midnight Echo in Nashville", hooks=hook) == "number_not_in_clip"
    # CARD9 (name_not_in_clip) beats CARD11 (repeats_hook)
    assert judge("Band cut Midnight Echo in Austin with Maya and Miami", said=MUSICIAN_SAID, proof="record Midnight Echo in Nashville", hooks=hook) == "name_not_in_clip"
    # CARD11 (repeats_hook) fires once CARD10, CARD7, CARD8, CARD9 all pass
    assert judge("Band cut Midnight Echo in Austin with Maya", said=MUSICIAN_SAID, proof="record Midnight Echo in Nashville", hooks=hook) == "repeats_hook"


def test_CARD13_realistic_cut_clip_reasks_and_drops_cut_number_and_name(monkeypatch, tmp_path):
    """CARD13 on a realistic podcaster/musician opening cut: words cut after planning (a name and number)
    are absent from the second asking, and a card referencing those cut words is refused."""
    # Replace the dark-opening speech with realistic interrupted podcaster lines:
    # opening (cut away by dark start_guard) says "Wait -- Rogan paid 100k", surviving cut says "No, it was 4,000 dollars, ask Jamie...".
    orig_say = shapes_h._say
    def realistic_say(text, a, b, sentences=1):
        if "Look here now" in text:
            text = "Wait -- Rogan never paid 100k for that mic."
        elif "Nobody guessed" in text:
            text = "No, it was 4,000 dollars, ask Jamie, and Alex didn't quit Spotify after 3 seasons."
        return orig_say(text, a, b, sentences)

    monkeypatch.setattr(shapes_h, "_say", realistic_say)
    planned = ("Guest says Rogan never paid 100,000 for that mic", "Rogan never paid 100k")
    # Case 1: second asking returns an honest card backed by the surviving cut -> kept
    honest = "Guest says the mic cost 4,000 dollars and Alex stayed 3 seasons"
    job, log = plan(monkeypatch, tmp_path / "honest", Shape((5000,), opening="dark", vo=True),
                    cards={0: planned}, again=_good_again(honest))
    second = [p for k, _, p in log if k == "again"]
    assert len(second) == 1
    assert "Rogan" not in second[0] and "100k" not in second[0]
    assert "4,000" in second[0] and "Jamie" in second[0] and "Spotify" in second[0]
    assert card_of(job.clips[0].unit) == honest and job.clips[0].unit["card_reject"] is None

    # Case 2: second asking stubbornly cites the cut-off number (100,000) with surviving proof -> refused by CARD8, clip survives via VO
    stale_num = "Guest says the mic did not cost 100,000 dollars"
    job2, _ = plan(monkeypatch, tmp_path / "stale", Shape((5000,), opening="dark", vo=True),
                   cards={0: planned}, again=_good_again(stale_num))
    assert job2.clips[0].unit is not None
    assert job2.clips[0].unit["card"] is None and job2.clips[0].unit["card_reject"] == "number_not_in_clip"


def test_CARD7_plan_and_cards_schemas_require_card_proof():
    """CARD7: every writer schema requires card_proof alongside context_card."""
    assert "card_proof" in orig.PLAN_SCHEMA["properties"]["clips"]["items"]["required"]
    assert "card_proof" in orig.SINGLE_PLAN_SCHEMA["required"]
    assert "card_proof" in orig.CARDS_SCHEMA["properties"]["clips"]["items"]["required"]


def test_CARD9_word_after_colon_needs_a_source_like_any_other():
    """CARD9: "This also holds for a word after a period, a colon or any other mark"."""
    assert judge("Studio update: Nobody expected 12,500 subs on Twitch", said=STREAMER_SAID,
                 proof="at 12,500 subs on Twitch") == "name_not_in_clip"


def test_CARD13_a_cut_clip_without_a_planned_card_is_asked_too(monkeypatch, tmp_path):
    """CARD13: a clip whose words changed is asked also when the plan said that its card adds nothing."""
    orig_entry = Writer._entry

    def no_card_entry(self, index):
        entry = orig_entry(self, index)
        return {**entry, "card_adds_info": False, "context_card": "", "card_proof": ""}

    monkeypatch.setattr(Writer, "_entry", no_card_entry)
    job, log = plan(monkeypatch, tmp_path, Shape((5000,), opening="dark", vo=True), again=_good_again(NEUTRAL))
    assert [asked for k, asked, _ in log if k == "again"] == [[0]]
    assert job.clips[0].unit is not None and card_of(job.clips[0].unit) == NEUTRAL
