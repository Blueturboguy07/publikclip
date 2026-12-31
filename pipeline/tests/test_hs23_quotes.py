"""HS23: quotation marks only around a made-up name (docs/INVARIANTS.md).

Derived word by word from HS23 and HS8 in docs/INVARIANTS.md:
- Adds quotation marks ONLY directly after:
    "made-up name", "fake name", "code name", "stage name", "pet name", "pen name",
    "nickname", "codename", "alias", or "made-up word"
  when 1 to 3 words follow that name something and then the text ends or goes on with
  a preposition, a conjunction, or a verb.
- Plain "name", "title", "word", "phrase", "label" and the like add nothing.
- In doubt none.
- Text that already has quotation marks is never changed.
- Idempotent: doing it twice gives the same as doing it once.
- Emoji and punctuation stay.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from publikclip_pipeline.autoclip_profile import cards, headline, render as render_mod
from publikclip_pipeline.camera import layouts
from publikclip_pipeline.config import Settings
from publikclip_pipeline.jobs.queue import StageContext

SEED = 20261229


def _prop(n: int = 40):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


# ---------------------------------------------------------------------------
# 1. Curated table of 77 headlines (>= 60 total, strictly more must-NOT-change than must-change)
#    25 MUST CHANGE  |  52 MUST NOT CHANGE
# ---------------------------------------------------------------------------

# Format: (input_text, expected_prefix, expected_quoted_words_ci, expected_suffix)
# Checking prefix + suffix verbatim and quoted words case-insensitively matches HS23's wording
# without over-constraining whether the quoted words are Title Cased or kept in original case.
MUST_QUOTE: list[tuple[str, str, str, str]] = [
    # --- All 6 "<modifier> name" introducers ---
    # 1. made-up name (2 words + preposition)
    ("Host invents made-up name suit knuckle with a straight face",
     "Host invents made-up name ", "suit knuckle", " with a straight face"),
    # 2. made-up name (1 word + end)
    ("Guest coins made-up name Flurb",
     "Guest coins made-up name ", "Flurb", ""),
    # 3. made-up name (3 words + verb)
    ("Comic invents made-up name Captain Crunch Berry shocks studio",
     "Comic invents made-up name ", "Captain Crunch Berry", " shocks studio"),
    # 4. fake name (2 words + preposition)
    ("Spy books hotel under fake name Rusty Shackleford in Vegas",
     "Spy books hotel under fake name ", "Rusty Shackleford", " in Vegas"),
    # 5. fake name (1 word + punctuation end)
    ("Prankster signs receipt with fake name McLovin!",
     "Prankster signs receipt with fake name ", "McLovin", "!"),
    # 6. fake name (3 words + conjunction)
    ("Actor checks in using fake name Johnny Velvet Boots and laughs",
     "Actor checks in using fake name ", "Johnny Velvet Boots", " and laughs"),
    # 7. code name (2 words + preposition)
    ("Pilot picks code name Iron Hawk for training",
     "Pilot picks code name ", "Iron Hawk", " for training"),
    # 8. code name (1 word + verb)
    ("Agent chose code name Viper was leaked",
     "Agent chose code name ", "Viper", " was leaked"),
    # 9. stage name (2 words + preposition)
    ("Rapper adopts stage name Lil Comet after viral clip",
     "Rapper adopts stage name ", "Lil Comet", " after viral clip"),
    # 10. stage name (1 word + question mark)
    ("Why did she pick stage name Nova?",
     "Why did she pick stage name ", "Nova", "?"),
    # 11. pet name (2 words + preposition)
    ("Couple shares bizarre pet name Sugar Pickle on live TV",
     "Couple shares bizarre pet name ", "Sugar Pickle", " on live TV"),
    # 12. pet name (1 word + conjunction)
    ("Dad hates pet name Bubbles but smiles",
     "Dad hates pet name ", "Bubbles", " but smiles"),
    # 13. pen name (2 words + preposition)
    ("Author writes thriller under pen name Clara Storm from cabin",
     "Author writes thriller under pen name ", "Clara Storm", " from cabin"),
    # 14. pen name (2 words + end)
    ("Writer reveals secret pen name Mark Twain",
     "Writer reveals secret pen name ", "Mark Twain", ""),

    # --- All 4 standalone introducers: nickname, codename, alias, made-up word ---
    # 15. nickname (2 words + preposition)
    ("Boxer earns nickname Iron Jaw in round one",
     "Boxer earns nickname ", "Iron Jaw", " in round one"),
    # 16. nickname (1 word + end)
    ("Teammates gave rookie nickname Diesel",
     "Teammates gave rookie nickname ", "Diesel", ""),
    # 17. nickname (3 words + preposition)
    ("Fans call striker nickname Big Bad Wolf at stadium",
     "Fans call striker nickname ", "Big Bad Wolf", " at stadium"),
    # 18. codename (1 word + verb)
    ("Hacker picked codename Ghost is legendary",
     "Hacker picked codename ", "Ghost", " is legendary"),
    # 19. codename (2 words + preposition)
    ("Team uses codename Blue Falcon during drills",
     "Team uses codename ", "Blue Falcon", " during drills"),
    # 20. alias (2 words + preposition)
    ("Thief traveled under alias Count Midnight across Europe",
     "Thief traveled under alias ", "Count Midnight", " across Europe"),
    # 21. alias (1 word + conjunction)
    ("Singer performed under alias Shadow or Phantom",
     "Singer performed under alias ", "Shadow", " or Phantom"),
    # 22. made-up word (1 word + preposition)
    ("Toddler invents made-up word Snarfle for broccoli",
     "Toddler invents made-up word ", "Snarfle", " for broccoli"),
    # 23. made-up word (2 words + end with exclamation)
    ("Host creates made-up word Bloop Zoop!",
     "Host creates made-up word ", "Bloop Zoop", "!"),
    # 24. made-up word (1 word + verb)
    ("Comedian coins made-up word Crunkle gets laughs",
     "Comedian coins made-up word ", "Crunkle", " gets laughs"),
    # 25. nickname with trailing comma + clause
    ("Coach gave goalie nickname Brick Wall, and crowd roared",
     "Coach gave goalie nickname ", "Brick Wall", ", and crowd roared"),
]

MUST_NOT_CHANGE: list[str] = [
    # --- Exact verbatim examples from docs/INVARIANTS.md ---
    "Guy forgets his name mid interview",
    "Fighter wins title unanimously",
    "Kid says a word perfectly",

    # --- Plain nouns forbidden by HS23: name, title, word, phrase, label, and the like ---
    "Host forgets guest name live on air",
    "Man tattoos his name across chest",
    "Champ defends title three times",
    "Player loses title overnight",
    "Host invents one word daily",
    "Crowd chants every word loudly",
    "Coach repeats phrase every practice",
    "Speaker uses phrase five times",
    "Singer drops label after tour",
    "Artist leaves label quietly",
    "Doctor explains term simply",
    "Band picks slogan overnight",
    "Singer coins motto quickly",
    "Author loves saying daily",
    "Actor shares expression online",
    "Streamer uses catchphrase daily",
    "Chef adopts moniker locally",
    "Gamer changes handle weekly",

    # --- Non-allowed modifier + noun pairs (NOT in HS23's exact list) ---
    "Company unveils new name Rocket Labs",
    "Agent reveals secret name Shadow Fox",
    "Athlete shares real name Marcus Bell",
    "Star signs first name Jordan cleanly",
    "Runner spells last name Kowalski fast",
    "Founder registers brand name Solar Drift",
    "Rockers picked band name Velvet Thunder",
    "League announced team name Iron Wolves",
    "Singer drops song title Midnight Rain",
    "Director leaks movie title Glass Horizon",
    "Coach repeats favorite phrase Stay Hungry",
    "Host coins made-up phrase Turbo Drift",
    "Wrestler claims fake title Iron Belt",
    "Kid invents fake word Blorf",

    # --- Allowed introducers followed by non-name continuations (preposition, pronoun, verb, article, 4+ words) ---
    "Comedian explains his stage name to the crowd",
    "Spy reveals his codename on live radio",
    "Host invents a made-up word for the show",
    "Author chooses a pen name and vanishes",
    "Rapper uses a fake name when booking hotels",
    "Dad keeps his pet name until retirement",
    "Friend drops his nickname after high school",
    "Actor hides his alias from paparazzi",
    "Pilot tests his code name in flight school",
    "Guest admits his made-up name is hilarious",
    "Host picks a nickname he regrets daily",
    "Comic invents a made-up name alpha beta gamma delta",

    # --- Already contains straight or curly quotation marks -> NEVER changed ---
    'Host invents made-up name "Suit Knuckle" with a straight face',
    "Boxer earns nickname \u201cIron Jaw\u201d in round one",
    'Guest laughs at "wild" nickname Thunder Bolt',
    "Author calls it \u201cweird\u201d pen name Mark Twain",
    'He said "no way" about his stage name Neon Fox',

    # --- Ordinary headlines with no introducer ---
    "Chef cooks ribeye steak inside active volcano",
    "Stray dog steals pepperoni pizza from delivery driver",
    "Tiny drone outflies pro racing car on track",
    "Grandma breaks deadlift record at age eighty",
    "Pilot lands tiny plane on narrow mountain ridge",
    "Diver spots glowing octopus beneath ice shelf",
]


def test_hs23_corpus_size_and_balance():
    """Meta-check: at least 60 headlines, strictly more that must NOT change than that must."""
    assert len(MUST_QUOTE) + len(MUST_NOT_CHANGE) >= 60
    assert len(MUST_NOT_CHANGE) > len(MUST_QUOTE)


@pytest.mark.parametrize("text, prefix, target, suffix", MUST_QUOTE, ids=[f"quote_{i}" for i in range(len(MUST_QUOTE))])
def test_hs23_must_quote(text: str, prefix: str, target: str, suffix: str):
    """Allowed introducer + 1 to 3 naming words + end/preposition/conjunction/verb -> quoted."""
    got = headline.quote_named_phrase(text)
    assert got.startswith(prefix), f"Prefix changed: input={text!r} expected_prefix={prefix!r} actual={got!r}"
    assert got.endswith(suffix), f"Suffix changed: input={text!r} expected_suffix={suffix!r} actual={got!r}"
    mid = got[len(prefix) : len(got) - len(suffix) if suffix else len(got)]
    assert len(mid) >= 3 and mid[0] == '"' and mid[-1] == '"', (
        f"Expected {target!r} wrapped in quotes: input={text!r} actual={got!r}"
    )
    inner = mid[1:-1]
    assert inner.lower() == target.lower(), (
        f"Quoted wrong span: input={text!r} expected={target!r} actual={inner!r} full={got!r}"
    )
    # Only one pair of quotation marks added.
    assert got.count('"') == 2, f"Unexpected extra quotes in {got!r}"
    # Idempotence: doing it twice gives the exact same output as doing it once.
    assert headline.quote_named_phrase(got) == got


@pytest.mark.parametrize("text", MUST_NOT_CHANGE, ids=[f"keep_{i}" for i in range(len(MUST_NOT_CHANGE))])
def test_hs23_must_not_change(text: str):
    """Plain nouns, non-allowed introducers, non-name continuations, already-quoted text, and normal headlines stay identical."""
    got = headline.quote_named_phrase(text)
    assert got == text, f"Must NOT change: input={text!r} expected={text!r} actual={got!r}"
    # Idempotence check as well.
    assert headline.quote_named_phrase(got) == text


# ---------------------------------------------------------------------------
# 2. Emoji and punctuation preservation (quote_named_phrase + headline.clean)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw, expected_emoji, expect_quoted_ci, trailing_punct",
    [
        ("Host invents made-up name suit knuckle with a straight face! \U0001f602", ["\U0001f602"], "suit knuckle", "!"),
        ("Why did she pick stage name Nova? \U0001f525", ["\U0001f525"], "Nova", "?"),
        ("Toddler invents made-up word Snarfle! \U0001f602\U0001f44f", ["\U0001f602", "\U0001f44f"], "Snarfle", "!"),
        ("Guy forgets his name mid interview! \U0001f633", ["\U0001f633"], None, "!"),
        ("Fighter wins title unanimously? \U0001f94a", ["\U0001f94a"], None, "?"),
    ],
)
def test_hs23_emoji_and_punctuation_stay_through_clean(
    raw: str,
    expected_emoji: list[str],
    expect_quoted_ci: str | None,
    trailing_punct: str,
):
    """Through headline.clean (higher-level wiring): emoji are preserved intact, punctuation stays,
    quoting happens ONLY for HS23 allowed cases, and cleaning twice is idempotent."""
    cleaned, emojis = headline.clean(raw)
    assert emojis == expected_emoji, f"Emoji altered: expected {expected_emoji}, got {emojis}"
    assert cleaned.endswith(trailing_punct), f"Trailing punctuation {trailing_punct!r} lost in {cleaned!r}"
    if expect_quoted_ci is not None:
        m = re.search(r'"([^"]+)"', cleaned)
        assert m is not None and m.group(1).lower() == expect_quoted_ci.lower(), (
            f"headline.clean did not quote {expect_quoted_ci!r}: got {cleaned!r}"
        )
    else:
        assert '"' not in cleaned, f"headline.clean wrongly added quotes to {raw!r}: got {cleaned!r}"

    # Idempotence of clean on the text part:
    cleaned2, emojis2 = headline.clean(cleaned + " " + "".join(emojis))
    assert cleaned2 == cleaned and emojis2 == emojis


def test_hs23_emoji_inside_quote_named_phrase_directly():
    """Calling quote_named_phrase directly on text containing emoji and punctuation keeps both intact."""
    s = "Boxer earns nickname Iron Jaw! \U0001f94a"
    got = headline.quote_named_phrase(s)
    assert "\U0001f94a" in got and "!" in got
    assert '"Iron Jaw"' in got or '"iron jaw"' in got.lower()
    assert headline.quote_named_phrase(got) == got


def test_hs23_determinism():
    """HS8: same input gives the exact same output twice."""
    for text, _, _, _ in MUST_QUOTE[:5]:
        assert headline.quote_named_phrase(text) == headline.quote_named_phrase(text)
    for text in MUST_NOT_CHANGE[:5]:
        assert headline.quote_named_phrase(text) == headline.quote_named_phrase(text)


# ---------------------------------------------------------------------------
# 3. Highest-level wiring test: headline text AS IT IS DRAWN in render.run_render
# ---------------------------------------------------------------------------

def _run_render_hook_ass(tmp_path: Path, monkeypatch, hook_text: str) -> str:
    """Run render.run_render with synthetic mocks and return the drawn hook .ass text."""
    from publikclip_pipeline.captions import ass as ass_mod, burned_detect
    from publikclip_pipeline.render import ffmpeg_bin, qc as qc_mod, renderer

    traj_path = tmp_path / "trajectory_00.json"
    traj_path.write_text(json.dumps({
        "clip_start": 0.0, "clip_end": 3.0, "fps": 25,
        "frames": [[0.0, 0.0, 1080.0, 1920.0]] * 75,
        "cuts": [], "punches": [], "union_locked": [],
        "meta": {"faces": {}, "layout": layouts.FULL},
    }))
    curves_path = tmp_path / "curves.json"
    curves_path.write_text(json.dumps({"rms": [0.1] * 30, "grid_sec": 0.1}))

    drawn_ass: list[str] = []

    def _fake_render_unit(media, out_path, segs, trajs, ass_path, fonts_dir, **kwargs):
        out_path.write_bytes(b"fake_mp4")
        drawn_ass.append(Path(ass_path).read_text(encoding="utf-8") if ass_path else "")
        return {"ok": True, "lufs": -14.0}

    monkeypatch.setattr(render_mod, "render_unit", _fake_render_unit)
    monkeypatch.setattr(ffmpeg_bin, "supports_captions", lambda: True)
    monkeypatch.setattr(ass_mod, "emoji_probe", lambda: False)
    monkeypatch.setattr(burned_detect, "detect_burned_captions", lambda *a, **kw: burned_detect.BurnedCaptionResult(has_burned_captions=False))
    monkeypatch.setattr(renderer, "verify_output", lambda p, d: {"ok": True, "duration": d, "width": 1080, "height": 1920})
    monkeypatch.setattr(render_mod.phash, "clip_phash", lambda *a, **kw: None)
    monkeypatch.setattr(qc_mod, "verify_burned_subtitles", lambda *a, **kw: type("R", (), {"ok": True, "reason": "ok", "to_json": lambda self: {"ok": True}})())

    unit = {
        "start": 0.0, "end": 3.0, "duration": 3.0,
        "segments": [{"start": 0.0, "end": 3.0}],
        "mode": "speech",
        "caption_preset": "classic",
        "hook_overlay": {
            "text": hook_text,
            "archetype": "curiosity_gap",
            "start": 0.0, "end": 2.4, "emoji": [],
        },
        "layer_types": ["hook"],
        "layers": [{"type": "text_info", "adds_info": True}],
        "prepublish_score": 80,
        "kind": "single",
    }
    prior = {
        "ingest": {"media_path": "fake.mp4", "probe": {"width": 1080, "height": 1920, "duration": 10.0, "fps": 25.0}},
        "diarize": {"segments": [{"speaker": "A", "words": [{"word": "hello", "start": 0.2, "end": 0.8}]}]},
        "events": {"timeline": [], "curves_path": str(curves_path)},
        "score": {"clips": [{"start": 0.0, "end": 3.0}]},
        "camera": {"trajectories": {"0": str(traj_path)}},
        "autoclip": {"order": [0], "units": {"0": unit}, "options_fingerprint": "fp"},
    }
    from types import SimpleNamespace
    opts_dict = {"info_card": False, "graphics": False, "sfx": False, "keyword_callouts": False, "visual_overlays": False}
    ctx = SimpleNamespace(
        job=SimpleNamespace(dir=tmp_path, id="q1"),
        job_dir=tmp_path,
        settings=Settings(profile="autoclip", autoclip=opts_dict),
        prior=prior,
        emit=lambda *a, **k: None,
    )
    render_mod.run_render(ctx)
    assert len(drawn_ass) == 1
    return drawn_ass[0]


def test_hs23_render_wiring_quotes_named_phrase_in_ass(tmp_path: Path, monkeypatch):
    """Unquoted made-up name entering render.run_render MUST be drawn with quotation marks in the .ass.
    Fails visibly if render.py removes its quote_named_phrase wiring."""
    ass1 = _run_render_hook_ass(tmp_path, monkeypatch, "Host invents made-up name suit knuckle with joy")
    assert '"Suit Knuckle"' in ass1 or '"suit knuckle"' in ass1.lower(), (
        f"render.run_render did not quote made-up name in drawn ASS: {ass1[-300:]}"
    )


def test_hs23_render_wiring_keeps_plain_noun_unquoted_in_ass(tmp_path: Path, monkeypatch):
    """Plain 'name' headline entering render.run_render MUST be drawn WITHOUT quotation marks in the .ass."""
    ass2 = _run_render_hook_ass(tmp_path, monkeypatch, "Guy forgets his name mid interview")
    assert '"Mid Interview"' not in ass2 and '"mid interview"' not in ass2.lower(), (
        f"render.run_render wrongly added quotation marks to plain 'name' headline: {ass2[-300:]}"
    )


# ---------------------------------------------------------------------------
# 4. Seeded Hypothesis property tests
# ---------------------------------------------------------------------------

_ALLOWED_INTROS = [
    "made-up name", "fake name", "code name", "stage name", "pet name", "pen name",
    "nickname", "codename", "alias", "made-up word",
]
_FORBIDDEN_PLAIN = ["name", "title", "word", "phrase", "label", "term", "slogan", "motto", "handle", "moniker"]
_COINS = ["Zorblax", "Snorkel", "Velvet", "Noodle", "Thunder", "Mochi", "Pixel", "Waffle"]
_TAILS = ["", "!", "?", " with pride", " in court", " for fun", " and laughs", " shocks fans"]


@seed(SEED)
@_prop(40)
@given(
    intro=st.sampled_from(_ALLOWED_INTROS),
    words=st.lists(st.sampled_from(_COINS), min_size=1, max_size=3),
    tail=st.sampled_from(_TAILS),
)
def test_hs23_property_allowed_introducers_quoted_and_idempotent(intro: str, words: list[str], tail: str):
    """Any allowed introducer + 1..3 naming words + valid tail gets quoted around those words and is idempotent."""
    span = " ".join(words)
    prefix = f"Host coins {intro} "
    text = f"{prefix}{span}{tail}"
    once = headline.quote_named_phrase(text)
    twice = headline.quote_named_phrase(once)
    assert once == twice, f"Not idempotent: {once!r} -> {twice!r}"
    assert once.startswith(prefix) and once.endswith(tail)
    mid = once[len(prefix) : len(once) - len(tail) if tail else len(once)]
    assert mid.startswith('"') and mid.endswith('"')
    assert mid[1:-1].lower() == span.lower()


@seed(SEED)
@_prop(40)
@given(
    noun=st.sampled_from(_FORBIDDEN_PLAIN),
    words=st.lists(st.sampled_from(_COINS), min_size=1, max_size=3),
    tail=st.sampled_from(_TAILS),
)
def test_hs23_property_plain_nouns_never_quoted(noun: str, words: list[str], tail: str):
    """Plain nouns (name, title, word, phrase, label, ...) are NEVER quoted."""
    text = f"Host drops his {noun} {' '.join(words)}{tail}"
    assert headline.quote_named_phrase(text) == text


@seed(SEED)
@_prop(35)
@given(
    intro=st.sampled_from(_ALLOWED_INTROS),
    q=st.sampled_from([('"', '"'), ("\u201c", "\u201d")]),
    words=st.lists(st.sampled_from(_COINS), min_size=1, max_size=3),
)
def test_hs23_property_already_quoted_never_changed(intro: str, q: tuple[str, str], words: list[str]):
    """Text that already has straight or curly quotation marks anywhere is never changed."""
    text = f"Host laughs at {q[0]}wild{q[1]} {intro} {' '.join(words)}"
    assert headline.quote_named_phrase(text) == text
