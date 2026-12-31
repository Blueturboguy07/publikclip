"""HS25 removes leading filler from displayed quote headlines and preserves their basis."""

import pytest

from publikclip_pipeline.autoclip_profile import headline

try:
    from hypothesis import given, seed, settings, strategies as st
except ImportError:
    given = None


def _clip(said):
    words = [
        {"word": word, "start": i * 0.4, "end": i * 0.4 + 0.3}
        for i, word in enumerate(said.split())
    ]
    return words, headline.Facts(said=said)


def _assert_quote(quote, shown, *, said=None):
    words, facts = _clip(quote if said is None else said)
    candidates, why = headline.quotes_of([quote], words, facts)
    assert why == ""
    assert len(candidates) == 1
    assert candidates[0]["text"] == shown
    assert candidates[0]["basis"] == quote
    assert candidates[0]["source"] == "quote"


@pytest.mark.parametrize(
    ("quote", "shown"),
    [
        ("Um, if that foot is still fractured, that would be a no",
         "“If that foot is still fractured, that would be a no”"),
        ("uM Uh we took the long route", "“We took the long route”"),
        ("Er, we took the long route", "“We took the long route”"),
        ("Hm. we took the long route", "“We took the long route”"),
        ("Ah - we took the long route", "“We took the long route”"),
        ("Uh er, hm. ah- we waited, um, all day", "“We waited, um, all day”"),
        ("Um, McKenna packed the bags", "“McKenna packed the bags”"),
        ("Uh, Umbrella sales picked up", "“Umbrella sales picked up”"),
        ("Uh, ER doctor called again", "“ER doctor called again”"),
        ("Um, Uh-huh, we heard it", "“Uh-huh, we heard it”"),
    ],
)
def test_hs25_trims_only_the_leading_run(quote, shown):
    _assert_quote(quote, shown, said=f"The talk began. {quote}. Then we left.")


@pytest.mark.parametrize(
    ("quote", "shown"),
    [
        ("Umbrella sales picked up", "“Umbrella sales picked up”"),
        ("ER doctor called again", "“ER doctor called again”"),
        ("Uh-huh, we heard it", "“Uh-huh, we heard it”"),
        ("Hm we heard it", "“Hm we heard it”"),
        ("Ah we heard it", "“Ah we heard it”"),
        ("We waited, um, all day", "“We waited, um, all day”"),
        ("Um, uh, er, hm, um", "“Um, uh, er, hm, um”"),
    ],
)
def test_hs25_preserves_existing_quotes(quote, shown):
    _assert_quote(quote, shown)


def test_hs25_accepts_twelve_displayed_words_after_long_filler_run():
    quote = (
        "Um uh um uh um uh um uh um uh um uh um "
        "we took the long trail to the lake before the sun rose"
    )
    _assert_quote(quote, "“We took the long trail to the lake before the sun rose”")


@pytest.mark.parametrize(
    ("quote", "said"),
    [
        ("Um, we left", "Um, we left"),
        ("Um, we took the long trail to the lake well before the sun rose",
         "Um, we took the long trail to the lake well before the sun rose"),
        ("Um, we took the long route", "Um, we took the long route home"),
        ("Um, we took the long route", "We took the long route"),
        ("We took the long route", "Um, we took the long route"),
    ],
    ids=[
        "two-displayed-words",
        "thirteen-displayed-words",
        "partial-quote",
        "unspoken-prefix",
        "omitted-prefix",
    ],
)
def test_hs25_still_checks_display_size_and_full_quote(quote, said):
    words, facts = _clip(said)
    candidates, _ = headline.quotes_of([quote], words, facts)
    assert candidates == []


def test_hs25_settle_checks_and_returns_the_display_quote_with_original_basis():
    quote = "Um, if that foot is still fractured, that would be a no"
    shown = "“If that foot is still fractured, that would be a no”"
    words, facts = _clip(quote)
    checked = []

    def write(_refused):
        return {"quotes": [quote]}

    def check(texts):
        checked.extend(texts)
        verdict = {"why": "", "odd": False, "pull": 8.0, "proof": [quote]}
        return [verdict for _ in texts], []

    settled = headline.settle(write, check, ["curiosity_gap"], words, facts)

    assert checked == [shown]
    assert settled.why == ""
    record = settled.records["curiosity_gap"]
    assert record["text"] == shown
    assert record["basis"] == quote
    assert record["source"] == "quote"


_FILLERS = ("um", "Uh", "UM,", "uh,", "er,", "Hm.", "ah-", "er -")
_QUOTE_ENDINGS = (
    ("we left early", "“We left early”"),
    ("the dog ran past the gate", "“The dog ran past the gate”"),
    ("we stayed, um, until noon", "“We stayed, um, until noon”"),
)


if given is not None:

    @seed(2501)
    @settings(max_examples=60, database=None, deadline=None)
    @given(
        prefix=st.lists(st.sampled_from(_FILLERS), min_size=1, max_size=40),
        ending=st.sampled_from(_QUOTE_ENDINGS),
    )
    def test_hs25_generated_filler_runs_preserve_quote_basis(prefix, ending):
        spoken, shown = ending
        _assert_quote(" ".join([*prefix, spoken]), shown)

else:

    def test_hs25_generated_filler_runs_preserve_quote_basis():
        from random import Random

        random = Random(2501)
        for _ in range(60):
            prefix = random.choices(_FILLERS, k=random.randint(1, 40))
            spoken, shown = random.choice(_QUOTE_ENDINGS)
            _assert_quote(" ".join([*prefix, spoken]), shown)
