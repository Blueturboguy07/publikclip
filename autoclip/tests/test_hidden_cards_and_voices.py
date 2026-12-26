"""Rules HC1, HC2 (a card under the opening hook) and SC1 (transcript voice codes) of docs/INVARIANTS.md."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from conftest import make_campaign
from unpaidkit import CARD, HIDDEN_CARD, HOOK_LAYER, LICENCE, STORY, World, distinct_line

SETTINGS = dict(deadline=None, derandomize=True, database=None,
                suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])


@pytest.fixture
def world(make_env, monkeypatch, tmp_path):
    return World(make_env, monkeypatch, tmp_path)


def clip_with(tmp_path: Path, layers, originality=("card",), **over):
    from autoclip.types import ClipRecord

    p = tmp_path / "clip.mp4"
    p.write_bytes(b"video")
    p.with_suffix(".evidence.json").write_text(json.dumps({"layers": layers}), encoding="utf-8")
    kw = dict(id="c", campaign_id="cr-1", source_sha256="s", path=str(p), duration_s=30.0, score=80.0,
              best_platform="instagram", originality=list(originality), caption_text="Nobody holds a knife like this",
              hashtags=["#acme"], title="Nobody holds a knife like this")
    kw.update(over)
    return ClipRecord(**kw)


# ================================================================================================================
# HC1
# ================================================================================================================
def layer(kind: str, start: float, end: float) -> dict:
    return {"type": kind, "start_s": start, "end_s": end, "text": "Rae Holt has cooked for thirty years.", "adds_info": True}


@pytest.mark.parametrize("card_from, card_to, counts", [
    (0.0, 2.5, False),   # with the hook
    (0.0, 1.0, False),   # gone before the hook goes
    (2.3, 6.0, False),   # starts in the last moment of the hook, visible for seconds after it
    (2.4, 6.0, True),    # starts as the hook ends
    (2.41, 6.0, True),
    (15.0, 19.0, True),
])
def test_hc1_a_card_counts_only_when_it_starts_after_the_hook(tmp_path, card_from, card_to, counts):
    from autoclip import loop

    clip = clip_with(tmp_path, [HOOK_LAYER, layer("card", card_from, card_to)])
    assert loop.originality_layers(clip) == int(counts)


def test_hc1_the_order_in_the_evidence_does_not_matter(tmp_path):
    from autoclip import loop

    assert loop.originality_layers(clip_with(tmp_path, [HIDDEN_CARD, HOOK_LAYER])) == 0
    assert loop.originality_layers(clip_with(tmp_path, [CARD, STORY, HOOK_LAYER, HIDDEN_CARD])) == 2


@pytest.mark.parametrize("end", [None, 1.0, 2.5, 9.0])
def test_hc1_a_card_without_a_stored_start_counts_as_visible(world, tmp_path, end):
    """Ruling of 2026-12-22. On its own and in a clip that is really posted."""
    from autoclip import loop

    card = {k: v for k, v in CARD.items() if k not in ("start_s", "end_s")} | ({} if end is None else {"end_s": end})
    assert loop.originality_layers(clip_with(tmp_path, [HOOK_LAYER, card])) == 1
    assert loop.originality_layers(clip_with(tmp_path, [HOOK_LAYER, {**card, "start_s": None}])) == 1
    assert loop.originality_layers(clip_with(tmp_path, [HOOK_LAYER, card, HIDDEN_CARD])) == 1
    paid = world.add_paid("p1", layers=[HOOK_LAYER, card])
    world.add_unpaid("u1", "yt1", layers=[HOOK_LAYER, card])
    world.run(30)
    assert sorted(world.order()) == sorted([paid, "u1"])


def test_hc1_other_layers_under_the_hook_still_count(tmp_path):
    """Only info cards are covered by the hook text: a voice-over, B-roll or a storyline under it is heard and seen."""
    from autoclip import loop

    for kind in ("voiceover", "broll", "storyline"):
        assert loop.originality_layers(clip_with(tmp_path, [HOOK_LAYER, layer(kind, 0.0, 2.5)])) == 1, kind


SPAN = st.tuples(st.integers(0, 80), st.integers(1, 60)).map(lambda t: (t[0] / 10, (t[0] + t[1]) / 10))


@settings(max_examples=300, **SETTINGS)
@given(hook=st.one_of(st.none(), SPAN), cards=st.lists(SPAN, max_size=4),
       others=st.lists(st.tuples(st.sampled_from(["storyline", "voiceover", "broll"]), SPAN), max_size=2, unique_by=lambda t: t[0]),
       order=st.randoms(use_true_random=False))
def test_hc1_property_hidden_iff_it_overlaps_and_starts_before_the_hook_ends(tmp_path, hook, cards, others, order):
    from autoclip import loop

    if hook:
        assume(all(c[1] != hook[0] for c in cards))  # a card that ends at the instant the hook starts: not decided
    hidden = [c for c in cards if hook and min(c[1], hook[1]) > max(c[0], hook[0]) and c[0] < hook[1]]
    layers = [layer("card", *c) for c in cards] + [layer(k, *s) for k, s in others]
    if hook:
        layers.append({**HOOK_LAYER, "start_s": hook[0], "end_s": hook[1]})
    order.shuffle(layers)
    got = loop.originality_layers(clip_with(tmp_path, layers))
    visible = len(cards) - len(hidden) + len(others)
    assert (got > 0) is (visible > 0), f"hook {hook}, cards {cards}, others {others}"
    without = [x for x in layers if not (x["type"] == "card" and (x["start_s"], x["end_s"]) in hidden)]
    assert got == loop.originality_layers(clip_with(tmp_path, without)), "a hidden card must count as if it was not there"


# ================================================================================================================
# HC2
# ================================================================================================================
def test_hc2_the_clip_waits_and_goes_out_once_its_copy_is_repaired(world):
    waiting = world.add_paid("p1", layers=[HOOK_LAYER, HIDDEN_CARD])
    other = world.add_paid("p2", score=1, layers=[HOOK_LAYER, CARD])
    world.run(72)
    assert world.order() == [other]
    path, status = world.rows("SELECT path, status FROM clips WHERE id=?", (waiting,))[0]
    assert status == "ready" and Path(path).is_file()
    Path(path).with_suffix(".evidence.json").write_text(json.dumps({"layers": [HOOK_LAYER, CARD]}), encoding="utf-8")
    world.run(48)
    assert world.order() == [other, waiting]


def test_hc2_a_clip_without_any_layer_is_excluded_as_before(world):
    none = world.add_paid("p1", layers=[HOOK_LAYER])
    hidden_but_empty = world.add_paid("p2", layers=[HOOK_LAYER, {**HIDDEN_CARD, "adds_info": False}])
    world.run(30)
    assert world.site.attempts == []
    assert world.rows("SELECT id, status FROM clips ORDER BY id") == sorted([(none, "excluded"), (hidden_but_empty, "excluded")])


@settings(max_examples=60, **SETTINGS)
@given(layers=st.lists(st.sampled_from(["card", "hidden", "story", "empty"]), max_size=4))
def test_hc2_property_posted_kept_or_excluded(make_env, monkeypatch, tmp_path_factory, layers):
    d = tmp_path_factory.mktemp("hc2")
    w = World(make_env, monkeypatch, d, name=f"h-{d.name}")
    known = {"card": CARD, "hidden": HIDDEN_CARD, "story": STORY, "empty": {**CARD, "adds_info": False}}
    cid = w.add_paid("p1", layers=[HOOK_LAYER, *(known[x] for x in layers)])
    w.run(30, 60)
    want = "posted" if {"card", "story"} & set(layers) else "ready" if "hidden" in layers else "excluded"
    assert w.rows("SELECT status FROM clips WHERE id=?", (cid,)) == [(want,)]
    assert len(w.live(cid)) == int(want == "posted")
    w.conn.close()


# ================================================================================================================
# SC1
# ================================================================================================================
VOICES = [
    "S0 never saw it coming", "Then S0 laughed", "S1: I never said that", "S1 says the oven was off", "S2 asks S1 about the money",
    "When S3 told S1 to leave", "S9: that is not true", "SPEAKER_1 owns the restaurant", "SPEAKER_00 walks out", "SPEAKER_12 laughs",
    "speaker 2 explains the cut", "Speaker 2 is wrong", "Speaker 1: Watch this", "What Speaker 3 said next",
]
ORDINARY = [
    "Galaxy S9 against the new one", "The S2 finale nobody expected", "S1 E3 is the best one", "Best of #S1", "Ask @s1 about it",
    "The Galaxy S8 still works", "Why the S3 finale failed", "S2 E10 broke the internet", "The speaker never saw it coming",
    "Every speaker in the room laughed", "This speaker costs 2 dollars", "Speakers 20 years apart", "He was 1 of 9 people",
    "US1 at midnight", "Class of S2026", "S10 battery test", "Loudspeaker 101", "The keynote speaker was late", "MRS1 and MRS2",
    "Watch season 1 first",
]


def problems(tmp_path, *, caption="Nobody holds a knife like this", title="Nobody holds a knife like this", hook=None,
             card=None, tags=("#acme",), as_dict=False) -> set[str]:
    from autoclip import compliance

    layers = [{**HOOK_LAYER, "text": hook or HOOK_LAYER["text"]}, {**CARD, "text": card or CARD["text"]}]
    clip = clip_with(tmp_path, layers)
    bundle = {"caption": caption + "\n" + " ".join([*tags, "@acmepod"]), "hashtags": list(tags), "title": title}
    return set(compliance.check_clip_and_caption_compliance(make_campaign(), clip.to_dict() if as_dict else clip, bundle,
                                                            "instagram"))


PLACES = ["caption", "caption, second line", "title", "hook", "card"]


def put(tmp_path, place: str, text: str, **kw) -> set[str]:
    if place == "caption, second line":
        return problems(tmp_path, caption=f"Nobody holds a knife like this\n\n{text}", **kw)
    return problems(tmp_path, **{place: text}, **kw)


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("text", VOICES)
def test_sc1_a_voice_code_is_refused_wherever_a_viewer_reads_it(tmp_path, place, text):
    assert put(tmp_path, place, text) - problems(tmp_path), f"{text!r} in the {place} would be posted"


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("text", ORDINARY)
def test_sc1_ordinary_sentences_pass(tmp_path, place, text):
    assert problems(tmp_path) == set(), "control: the plain clip has no problem"
    assert put(tmp_path, place, text) == set(), f"{text!r} in the {place} must not be refused"


@pytest.mark.parametrize("text", [
    "Samsung's S9 is back", "Is the S9 better than the iPhone 8", "S9+ camera test", "Amazon S3 went down for a day",
    "S1 of The Office is the best one", "S2, episode 5 broke the internet", "The Office (S2) has the best scene",
])
def test_sc1_products_and_seasons_in_other_common_spellings_pass(tmp_path, text):
    """A paid clip refused here is thrown away for good, so a phone or a season must not be taken for a voice."""
    assert put(tmp_path, "caption", text) == set(), f"{text!r} must not be refused"


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("text", ["S1: I never said that", "SPEAKER_1 owns the restaurant"])
def test_sc1_an_unpaid_clip_with_a_voice_code_is_not_posted(world, place, text):
    kw: dict = {}
    if place == "caption":
        kw["caption"] = world.caption(text)
    elif place == "caption, second line":
        kw["caption"] = f"{distinct_line(3)}\n{text}\n{LICENCE}"
    elif place == "title":
        kw["title"] = text
    elif place == "hook":
        kw["layers"] = [{**HOOK_LAYER, "text": text}, CARD]
    else:
        kw["layers"] = [HOOK_LAYER, {**CARD, "text": text}]
    for acct in ("ig1", "yt1"):
        try:
            world.add_unpaid(f"u-{acct}", acct, before_paid=True, **kw)
        except Exception:
            pass
    world.run(48)
    assert world.site.attempts == []


@pytest.mark.parametrize("place", ["hook", "card", "caption"])
def test_sc1_a_paid_clip_with_a_voice_code_is_not_posted(world, place):
    text = "SPEAKER_1 owns the restaurant"
    layers = [{**HOOK_LAYER, "text": text if place == "hook" else HOOK_LAYER["text"]},
              {**CARD, "text": text if place == "card" else CARD["text"]}]
    bad = world.add_paid("p1", score=99, layers=layers, hook=text if place == "caption" else None)
    good = world.add_paid("p2", score=1, layers=[HOOK_LAYER, CARD])
    world.run(48)
    assert world.tries(bad) == []
    assert world.order() == [good]


PLAIN = "he waits for the oven because nobody salts it twice and dinner is late again".split()
CODE = st.one_of(st.just("S0"), st.integers(0, 20).map(lambda n: f"SPEAKER_{n}"), st.integers(0, 20).map(lambda n: f"SPEAKER_{n:02d}"),
                 st.tuples(st.sampled_from(["speaker", "Speaker"]), st.integers(1, 9)).map(lambda t: f"{t[0]} {t[1]}"),
                 st.integers(1, 9).map(lambda n: f"S{n}:"),
                 st.tuples(st.integers(1, 9), st.sampled_from(["says", "said", "asks"])).map(lambda t: f"S{t[0]} {t[1]}"))
NORMAL = st.one_of(st.integers(1, 9).map(lambda n: f"Galaxy S{n}"), st.integers(1, 9).map(lambda n: f"#S{n}"),
                   st.integers(1, 9).map(lambda n: f"@s{n}"), st.integers(1, 9).map(lambda n: f"S{n} finale"),
                   st.tuples(st.integers(1, 9), st.integers(1, 24)).map(lambda t: f"S{t[0]} E{t[1]}"))


@settings(max_examples=250, **SETTINGS)
@given(before=st.lists(st.sampled_from(PLAIN), max_size=5), after=st.lists(st.sampled_from(PLAIN), min_size=1, max_size=5),
       code=CODE, place=st.sampled_from(PLACES), as_dict=st.booleans())
def test_sc1_property_a_code_anywhere_in_a_sentence_is_refused(tmp_path, before, after, code, place, as_dict):
    text = " ".join([*before, code, *after])
    assert put(tmp_path, place, text, as_dict=as_dict), f"{text!r} in the {place} would be posted"


@settings(max_examples=250, **SETTINGS)
@given(before=st.lists(st.sampled_from(PLAIN), max_size=5), after=st.lists(st.sampled_from(PLAIN), min_size=1, max_size=5),
       word=NORMAL, place=st.sampled_from(PLACES))
def test_sc1_property_products_seasons_and_tags_pass(tmp_path, before, after, word, place):
    text = " ".join([*before, word, *after])
    assert put(tmp_path, place, text) == set(), f"{text!r} in the {place} must not be refused"
