"""PD5 tests: spoken titles are whole phrases <= 69 chars, never cut, never observer summaries.

Derived strictly from PD5 in autoclip/docs/INVARIANTS.md and public signatures.
"""
from __future__ import annotations

import re

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import clip
from autoclip.post import captions as post_captions
from autoclip.post import lines as post_lines
from conftest import make_campaign

SEED = 20261227
ELLIPSIS_RE = re.compile(r"(?:\.\.\.|\u2026)\s*$")
DANGLING_TAIL = frozenset({
    "a", "an", "the", "and", "or", "but", "of", "to", "in", "on", "for", "with", "at", "by", "from",
    "that", "which", "who", "because", "if", "when", "while", "into", "about", "as", "is", "are", "was",
})
OBSERVER_PREFIX_RE = re.compile(
    r"^\s*(?:(?:a|an|the|one|two|this)\s+)?"
    r"(?:speaker|host|guest|podcast\s+host|podcaster|interviewer|creator|person|man|woman|guy|girl|panelist|comedian)\s+"
    r"(?:asks|explains|describes|discusses|talks|shares|reacts|tells|reveals|says|recalls|admits|jokes|argues|breaks\s+down)\b",
    re.I,
)


def _prop(n: int = 50):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


def _assert_pd5_title(title: str) -> None:
    assert isinstance(title, str) and title.strip(), f"empty title: {title!r}"
    assert len(title) <= 69, f"title exceeds 69 chars ({len(title)}): {title!r}"
    assert not ELLIPSIS_RE.search(title), f"title ends with ellipsis: {title!r}"
    assert not OBSERVER_PREFIX_RE.search(title), f"third-person observer summary leaked into title: {title!r}"
    assert not post_lines.is_third_person_summary(title), f"observer summary detected: {title!r}"
    last_word = re.sub(r"[^a-zA-Z0-9']+$", "", title.split()[-1]).lower()
    assert last_word not in DANGLING_TAIL, f"title cut mid-phrase on dangling word {last_word!r}: {title!r}"


OBSERVER_SUMMARIES = [
    "A guest explains why he walked out of the studio during the live recording",
    "The host asks about the wildest backstage story from last summer's tour",
    "One speaker describes how he lost forty thousand dollars in one night",
    "Two speakers discuss whether loyalty still matters in the music business",
    "A podcast host reacts to the shocking confession about the record deal",
    "The interviewer talks about why artists rarely read their own contracts",
]


@pytest.mark.parametrize("observer_summary", OBSERVER_SUMMARIES)
def test_pd5_caption_for_entry_prefers_checked_headline_over_observer_summary(observer_summary: str):
    camp = make_campaign(id="pd5-hl", title="Lick The Rapper Podcast")
    checked_headline = "He walked out mid-interview!"
    entry = {
        "clip": 0,
        "headline": checked_headline,
        "hook_overlay": {"text": checked_headline, "archetype": "bold_claim"},
        "layers": [],
        "caption_preset": "viral_gold",
    }
    clip_score = {
        "index": 0,
        "summary": observer_summary,
        "title": observer_summary,
        "quote": "I stood up and walked straight out the door.",
        "hashtags": ["#podcast", "#comedy", "#clips"],
    }
    res = clip.caption_for_entry(entry, clip_score, camp, "youtube")
    _assert_pd5_title(res["title"])
    assert "walked out" in res["title"].lower() or "stood up" in res["title"].lower(), (
        f"expected checked headline or quote, got: {res['title']!r}"
    )
    yt_title = post_captions.youtube_title(res["caption"])
    _assert_pd5_title(yt_title)


@pytest.mark.parametrize("observer_summary", OBSERVER_SUMMARIES)
def test_pd5_caption_for_entry_uses_quote_when_no_headline_and_summary_is_observer(observer_summary: str):
    camp = make_campaign(id="pd5-quote", title="Lick The Rapper Podcast")
    spoken_quote = "I lost forty thousand dollars before midnight."
    entry = {"clip": 0, "layers": []}
    clip_score = {
        "index": 0,
        "summary": observer_summary,
        "title": observer_summary,
        "quote": spoken_quote,
        "hashtags": ["#podcast", "#stories", "#clips"],
    }
    res = clip.caption_for_entry(entry, clip_score, camp, "instagram")
    _assert_pd5_title(res["title"])
    assert "forty thousand" in res["title"].lower(), (
        f"expected spoken quote in place of observer summary, got: {res['title']!r}"
    )


LONG_LINES = [
    (
        "Nobody in the studio believed him at first. "
        "Then he pulled out the receipts from the 2019 tour and everyone went completely silent.",
        "Nobody in the studio believed him at first.",
    ),
    (
        "That contract cost him everything he built! "
        "Every young artist needs to hear the exact clause that trapped his masters for ten years.",
        "That contract cost him everything he built!",
    ),
    (
        "Why would you sign that without a lawyer? "
        "He literally handed over eighty percent of his publishing rights in a hotel lobby.",
        "Why would you sign that without a lawyer?",
    ),
    (
        "He turned down two million dollars on the spot and walked right back into his garage to build it himself...",
        None,
    ),
]


@pytest.mark.parametrize("raw_line,expected_first", LONG_LINES)
def test_pd5_long_quote_yields_whole_phrase_at_most_69_chars(raw_line: str, expected_first: str | None):
    camp = make_campaign(id="pd5-long", title="Founder Show")
    entry = {"clip": 0, "layers": []}
    clip_score = {
        "index": 0,
        "summary": "A guest explains a contract story.",
        "quote": raw_line,
        "hashtags": ["#podcast", "#founders", "#clips"],
    }
    res = clip.caption_for_entry(entry, clip_score, camp, "youtube")
    _assert_pd5_title(res["title"])
    if expected_first is not None:
        assert res["title"].rstrip(".!?") == expected_first.rstrip(".!?")


def test_pd5_whole_title_never_cuts_mid_word_or_adds_ellipsis():
    text = (
        "You cannot fake real chemistry on a microphone. "
        "When two people genuinely disagree on air the entire room feels it immediately."
    )
    got = post_lines.whole_title(text, 69)
    _assert_pd5_title(got)
    assert got.rstrip(".!?") == "You cannot fake real chemistry on a microphone"


def test_pd5_single_overlong_sentence_with_ellipsis_does_not_keep_mid_sentence_cut():
    camp = make_campaign(id="pd5-cut", title="Lick The Rapper Podcast")
    entry = {
        "clip": 0,
        "headline": "Never split the check on a first date",
        "hook_overlay": {"text": "Never split the check on a first date", "archetype": "bold_claim"},
        "layers": [],
    }
    clip_score = {
        "index": 0,
        "summary": "A guest explains why she refuses to split the bill on a first date and immediately regrets...",
        "quote": "Never split the check on a first date. That tells you everything you need to know about a man.",
        "hashtags": ["#podcast", "#dating", "#clips"],
    }
    res = clip.caption_for_entry(entry, clip_score, camp, "tiktok")
    _assert_pd5_title(res["title"])
    assert "regrets" not in res["title"].lower()


_FIRST_SENTS = [
    "He walked out right in the middle!",
    "Nobody expected that answer.",
    "Why would anyone sign that deal?",
    "I turned down half a million cash.",
    "That was the loudest silence ever.",
    "She exposed the whole scam live!",
]
_SECOND_SENTS = [
    "Everyone at the table froze for ten full seconds while the cameras kept rolling in the dark studio.",
    "He pulled out his phone and read the exact message word for word in front of the entire crew.",
    "After that night nobody in the industry ever invited him back to another private label dinner.",
]
_HEADLINES = [
    "He walked out mid-show",
    "She turned down $500K cash",
    "Why nobody reads contracts",
    "Exposed live on air!",
]


@seed(SEED)
@_prop(50)
@given(
    has_headline=st.booleans(),
    headline=st.sampled_from(_HEADLINES),
    s1=st.sampled_from(_FIRST_SENTS),
    s2=st.sampled_from(_SECOND_SENTS),
    observer=st.sampled_from(OBSERVER_SUMMARIES),
    platform=st.sampled_from(["tiktok", "instagram", "youtube"]),
)
def test_pd5_property_title_invariants_hold(
    has_headline: bool,
    headline: str,
    s1: str,
    s2: str,
    observer: str,
    platform: str,
):
    camp = make_campaign(id="pd5-prop", title="Unfiltered Show")
    entry = {"clip": 0, "layers": []}
    if has_headline:
        entry["headline"] = headline
        entry["hook_overlay"] = {"text": headline, "archetype": "bold_claim"}
    clip_score = {
        "index": 0,
        "summary": observer,
        "title": observer,
        "quote": f"{s1} {s2}",
        "hashtags": ["#podcast", "#clips", "#comedy"],
    }

    res = clip.caption_for_entry(entry, clip_score, camp, platform)
    _assert_pd5_title(res["title"])
    yt_t = post_captions.youtube_title(res["caption"])
    _assert_pd5_title(yt_t)
