"""SC1 on longer, realistic text: voice codes are refused wherever a viewer reads them; seasons, phones and products
are not. Checked through the compliance check that stands before every post, and through a stored clip's posting.
"""
from __future__ import annotations

import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st

from conftest import make_campaign
from unpaidkit import CARD, HOOK_LAYER, World

PLACES = ["caption", "title", "hook", "card"]


def refused(text: str, place: str = "caption") -> list[str]:
    from autoclip import compliance
    from autoclip.types import ClipRecord

    kw = dict(id="x", campaign_id="cr-1", source_sha256="0", path="/nonexistent.mp4", duration_s=24.0,
              caption_text="A calm first line", hashtags=[], title="Knife skills")
    bundle = {"caption": "A calm first line", "title": "Knife skills", "hashtags": []}
    meta = ClipRecord(**kw)
    if place == "caption":
        bundle["caption"] = f"A calm first line\n\n{text}"
    elif place == "title":
        bundle["title"] = text
    elif place == "hook":
        bundle["caption"] = text
    else:
        meta = {"layers": [{"type": "card", "text": text, "start_s": 3.0, "end_s": 6.0}]}
    out = compliance.check_clip_and_caption_compliance(make_campaign(), meta, bundle, "instagram")
    return [r for r in out if r.startswith("speaker_code:")]


VOICES = [
    "S1 says the oven was never on.",
    "S2: no way.",
    "[S1] I quit that night.",
    "(S2) laughs for a full minute.",
    "When S1 hears the price, the room goes quiet.",
    "S3 cannot stop laughing.",
    "S1 and S2 argue about salt.",
    "S1 vs S2 on the only knife you need.",
    "S0 explains the trick.",
    "Then SPEAKER_1 walks out.",
    "speaker 2 has never measured salt.",
    "Speaker_02 is wrong about this.",
    "The Office S2 finale was loud. S1 thinks it is overrated.",
    "I filmed this on a Galaxy S9.\nS2 admits the sauce was bought.",
    "Season 2 is out, and S4 has already seen all of it.",
    "He drives an Audi S4, S1 reveals.",
    "WHEN S1 HEARS THE PRICE",
    "THE CHEF TELLS S2 TO LEAVE",
    "Nobody Expected S1 To Leave",
    "Nobody Expected S1 to walk out.",
    "Everybody Blamed S2 for the burnt pan.",
    "You can hear it in S2's voice.",
    "Watch the panic in S1's eyes when the pan catches.",
    "THE LOOK IN S1'S EYES",
    "Look at the S1 and S2 standoff.",
    "What happens next shocks everyone, S5 included!",
]


@pytest.mark.parametrize("text", VOICES)
@pytest.mark.parametrize("place", PLACES)
def test_sc1_a_voice_code_is_refused_wherever_it_is_read(text, place):
    assert refused(text, place), f"a viewer would read a transcript voice code in the {place}: {text!r}"


HARMLESS = [
    "I filmed this on a Galaxy S9.",
    "Shot on the Samsung S8+ in one take.",
    "The S2 finale still hurts.",
    "Clip from S1 E3 of the show.",
    "S1, episode 5 is where it starts.",
    "Tag it #S1 and follow @s1.",
    "The Office (S2) has the best cold open.",
    "S1 of The Office is slow.",
    "Season S2 starts in May.",
    "We store the footage on Amazon S3.",
    "He drives an Audi S4 to the market.",
    "Nothing changed in S3 for the cast.",
    "My old S7 still records fine.",
    "S9 vs iPhone, which one holds up?",
    "THE S2 FINALE, EXPLAINED",
    "The speaker is loud in this room.",
    "Model S3 orders are open.",
]


@pytest.mark.parametrize("text", HARMLESS)
@pytest.mark.parametrize("place", PLACES)
def test_sc1_seasons_phones_and_products_are_not_refused(text, place):
    assert refused(text, place) == [], f"refused although it names no voice: {text!r}"


CODES = [f"S{i}" for i in range(10)] + ["SPEAKER_1", "speaker 2"]
SPOKEN = ["{c} says that is wrong.", "{c}: no way.", "({c}) laughs out loud.", "Then {c} walks out.",
          "{c} cannot believe it."]
harmless = st.lists(st.sampled_from(HARMLESS), min_size=1, max_size=5)


@seed(20261222)
@settings(max_examples=150, deadline=None, database=None)
@given(parts=harmless, seps=st.lists(st.sampled_from([" ", "\n", "\n\n"]), min_size=6, max_size=6),
       place=st.sampled_from(PLACES), code=st.sampled_from(CODES), frame=st.sampled_from(SPOKEN), at=st.integers(0, 5))
def test_sc1_property_harmless_text_passes_and_one_voice_code_refuses_it(parts, seps, place, code, frame, at):
    def join(ps):
        return "".join(p + (seps[i] if i < len(ps) - 1 else "") for i, p in enumerate(ps))

    assert refused(join(parts), place) == [], join(parts)
    with_code = list(parts)
    with_code.insert(min(at, len(parts)), frame.format(c=code))
    assert refused(join(with_code), place), join(with_code)


@pytest.mark.parametrize("before_paid", [True, False])
@pytest.mark.parametrize("where", ["caption", "card", "hook"])
def test_sc1_a_stored_clip_with_a_code_is_not_posted_and_the_next_one_is(make_env, monkeypatch, tmp_path, where,
                                                                         before_paid):
    w = World(make_env, monkeypatch, tmp_path)
    kw = dict(before_paid=before_paid)
    if where == "caption":
        kw["caption"] = w.caption() + "\nFilmed on a Galaxy S9. S2 says it was luck."
    else:
        layer = {**(CARD if where == "card" else HOOK_LAYER), "text": "THE S2 FINALE. THEN S1 WALKS OUT"}
        kw["layers"] = [HOOK_LAYER, layer] if where == "card" else [layer, CARD]
    w.add_unpaid("bad", "ig1", **kw)
    w.add_unpaid("good", "ig1", before_paid=before_paid,
                 caption=w.caption() + "\nThe S2 finale, filmed on a Galaxy S9.")
    w.run(72, stages=("post",))
    assert w.order() == ["good"]
