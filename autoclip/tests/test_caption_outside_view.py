"""SC2 behavior at clip text generation, platform handoff, and pre-post compliance."""

import pytest
from hypothesis import given, seed, settings, strategies as st

from autoclip.clip import caption_for_entry
from autoclip.compliance import check_clip_and_caption_compliance
from autoclip.post import paid_text
from conftest import make_campaign


RUNNER_SUMMARY = (
    "A pregnant runner asks a foot specialist to evaluate her feet, and the specialist notes "
    "healthy structure with no bunions or hammer toes before the clip cuts off mid-sentence."
)
RUNNER_HOOK = "What can you tell immediately from looking at my feet?"
EPISODE_URL = "https://www.youtube.com/watch?v=AbCdEf12345"

SURFACES = ("caption", "title", "hook", "card")
CUT_COMPLAINTS = (
    "The clip cuts off mid-sentence.",
    "This video ends early.",
    "The excerpt is cut short.",
    "The clip ends before we hear the answer.",
    'The transcript reads, "I changed my running shoes."',
    'Quoting the transcript: "I changed my running shoes."',
)


def _reasons(surface, text):
    campaign = make_campaign(required_tags=[], required_mentions=[])
    neutral = "I switched shoes last summer."
    bundle = {"caption": neutral, "title": neutral, "hashtags": []}
    meta = {
        "hook_overlay": {"text": neutral},
        "layers": [{"type": "card", "role": "context_card", "text": neutral}],
    }
    if surface in ("caption", "title"):
        bundle[surface] = text
    elif surface == "hook":
        meta["hook_overlay"]["text"] = text
    else:
        meta["layers"][0]["text"] = text
    return check_clip_and_caption_compliance(campaign, meta, bundle, "youtube")


def _refuses_cut(reasons):
    return any(reason.partition(":")[0] == "talks_about_the_cut" for reason in reasons)


def _youtube_text(entry, score, campaign, *, episode_url=""):
    bundle = caption_for_entry(entry, score, campaign, "youtube", episode_url=episode_url)
    return paid_text("youtube", bundle["caption"], bundle["hashtags"], None, campaign)


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("text", CUT_COMPLAINTS)
def test_sc2_refuses_cut_commentary_on_each_surface(surface, text):
    reasons = _reasons(surface, text)
    assert _refuses_cut(reasons), reasons


def test_sc2_checks_past_the_first_caption_line():
    reasons = _reasons("caption", "I switched shoes last summer.\n\nThe clip cuts off mid-sentence.")
    assert _refuses_cut(reasons), reasons


@pytest.mark.parametrize(
    "line",
    [
        "She cut off the passing lane",
        "We cut the deficit to two points",
        "Practice ended early when lightning hit the field",
        "The race ended before she could catch the leader",
        "Please clip that buzzer beater",
        "I clipped the wall on the last lap",
        "They cut off our escape route",
        "The round ended early after their team forfeited",
        "I edited the highlight video on my phone",
        "My favorite clip is the final boss fight",
        "He cut off his hair",
        "This video changed my life",
        "I reread the transcript of yesterday's hearing",
        "My brother cut me off mid-sentence at dinner",
        "I had to end the interview early to catch my flight",
    ],
)
def test_sc2_allows_ordinary_lines(line):
    for surface in SURFACES:
        assert _reasons(surface, line) == [], surface
    campaign = make_campaign(platforms=["youtube"])
    caption, title = _youtube_text({"clip": 0}, {"summary": line}, campaign)
    assert (caption.splitlines()[0], title) == ("#ad " + line, line)


def test_sc2_runner_regression_uses_spoken_hook_and_keeps_required_footer():
    campaign = make_campaign(
        title="Trackside Health Podcast",
        brief_text="Credit the Trackside Health Podcast in your caption and link the full episode.",
        platforms=["youtube"],
        required_tags=["#TracksideHealth"],
        required_mentions=["@tracksidehealth"],
    )
    caption, title = _youtube_text(
        {"clip": 0, "spoken_hook": {"text": RUNNER_HOOK}},
        {"index": 0, "summary": RUNNER_SUMMARY},
        campaign,
        episode_url=EPISODE_URL,
    )
    assert "Credit: Trackside Health Podcast" in caption.splitlines()
    assert "Full episode: https://www.youtube.com/watch?v=AbCdEf12345" in caption.splitlines()
    assert "@tracksidehealth" in caption.split()
    assert "#tracksidehealth" in caption.lower().split()
    assert (caption.splitlines()[0], title.removesuffix("?")) == (
        "#ad What can you tell immediately from looking at my feet?",
        "What can you tell immediately from looking at my feet",
    )
    assert "cuts off mid-sentence" not in caption.lower()


@pytest.mark.parametrize(
    "card",
    [
        "A runner asks a doctor about her foot shape.",
        "A runner asks a doctor about her foot shape before the video ends early.",
    ],
)
def test_sc2_observer_card_uses_spoken_hook_without_summary(card):
    campaign = make_campaign(platforms=["youtube"])
    caption, title = _youtube_text(
        {"clip": 0, "context_card": {"text": card}, "spoken_hook": {"text": RUNNER_HOOK}},
        {"index": 0},
        campaign,
    )
    assert (caption.splitlines()[0], title.removesuffix("?")) == (
        "#ad What can you tell immediately from looking at my feet?",
        "What can you tell immediately from looking at my feet",
    )
    assert "A runner asks a doctor" not in caption


@pytest.mark.parametrize("hook_text", ["", "And then you can..."], ids=["missing", "unfinished"])
def test_sc2_without_a_whole_hook_drops_only_the_cut_clause(hook_text):
    campaign = make_campaign(platforms=["youtube"])
    caption, title = _youtube_text(
        {"clip": 0, "spoken_hook": {"text": hook_text}},
        {"index": 0, "summary": "A runner asks about arch support before the clip ends early."},
        campaign,
    )
    assert (caption.splitlines()[0].removesuffix("."), title.removesuffix(".")) == (
        "#ad A runner asks about arch support",
        "A runner asks about arch support",
    )
    assert "ends early" not in caption.lower()


@seed(20261229)
@settings(max_examples=48, deadline=None, database=None)
@given(
    surface=st.sampled_from(SURFACES),
    subject=st.sampled_from(("This clip", "The video", "This excerpt")),
    ending=st.sampled_from(("cuts off in the middle of a sentence", "ends too soon")),
    casing=st.sampled_from((str.lower, str.upper, str.capitalize)),
)
def test_SC2_cut_refusal_applies_with_case_and_wording_variations(surface, subject, ending, casing):
    reasons = _reasons(surface, casing(f"{subject} {ending}."))
    assert _refuses_cut(reasons), reasons
