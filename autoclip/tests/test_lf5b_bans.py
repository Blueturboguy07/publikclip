"""LF5b: paid briefs that forbid additions switch the like effect off (docs/INVARIANTS.md)."""
from __future__ import annotations

import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st

from autoclip import likefx
from conftest import make_campaign

SEED = 20261229
REFUSED = (False, "rules_forbid_graphics_or_edits")

FORBIDDING = [
    "Use native audio only",
    "Original audio only",
    "Only use the original audio from the video.",
    "Keep the native audio only, please",
    "No outside visual elements",
    "No outside visuals",
    "Do not add any visual elements to the clip",
    "No added visuals",
    "Do not add graphics",
    "No added graphics or overlays",
    "Do not add music or sound effects",
    "No music",
    "No added music.",
    "Don't add music to the clips",
    "No sound effects",
    "No sounds may be added",
    "Do not add any sounds",
    "Adding music is not allowed",
    "Sound effects are not allowed",
]

ALLOWED = [
    "No TikTok watermarks",
    "No watermarks from other platforms",
    "Videos with a CapCut or TikTok watermark will be rejected",
    "You can add music",
    "Feel free to add music and sound effects",
    "Adding trending music is encouraged",
    "We suggest adding background music",
    "Add captions and a hook on screen",
    "Clip the best moments and tag @creator.",
]

SURROUND = ["", "Clip the best moments from the episode.", "Keep clips under 45 seconds.",
            "Tag @creator in the caption."]


def gate(text, where):
    brief, rules = ("Post vertical clips.", text) if where == "rules" else (text, "Follow brand tone.")
    campaign = make_campaign(id="lf5b", title="Creator Show", brief_text=brief)
    return likefx.campaign_allows_like_fx(campaign, rules, paid=True)


@pytest.mark.parametrize("where", ["rules", "brief"])
@pytest.mark.parametrize("sentence", FORBIDDING)
def test_LF5b_brief_that_forbids_additions_is_refused(sentence, where):
    assert gate(sentence, where) == REFUSED


@pytest.mark.parametrize("where", ["rules", "brief"])
@pytest.mark.parametrize("sentence", ALLOWED)
def test_LF5b_watermark_or_suggestion_only_brief_is_allowed(sentence, where):
    allowed, reason = gate(sentence, where)
    assert allowed is True, reason


THINGS = ["graphics", "visuals", "visual elements", "outside visual elements", "music", "sounds",
          "sound effects", "music or sound effects"]
BAN_FORMS = ["No {}", "No added {}", "Do not add {}", "Do not add any {}", "Please don't add {}"]


def dress(sentence, case, before, after, end, newline):
    sentence = {"as is": sentence, "upper": sentence.upper(), "lower": sentence.lower()}[case]
    parts = [p for p in (before, sentence + end, after) if p]
    return ("\n" if newline else " ").join(parts)


dressing = dict(case=st.sampled_from(["as is", "upper", "lower"]), before=st.sampled_from(SURROUND),
                after=st.sampled_from(SURROUND), end=st.sampled_from([".", "!", ""]).map(lambda s: s or "."),
                newline=st.booleans(), where=st.sampled_from(["rules", "brief"]))


@seed(SEED)
@settings(max_examples=250, deadline=None, database=None, derandomize=True)
@given(sentence=st.one_of(
    st.builds(str.format, st.sampled_from(BAN_FORMS), st.sampled_from(THINGS)),
    st.sampled_from(FORBIDDING),
), **dressing)
def test_property_LF5b_any_ban_wording_is_refused(sentence, case, before, after, end, newline, where):
    text = dress(sentence.rstrip("."), case, before, after, end, newline)
    assert gate(text, where) == REFUSED, text


@seed(SEED)
@settings(max_examples=150, deadline=None, database=None, derandomize=True)
@given(sentence=st.one_of(
    st.sampled_from(ALLOWED),
    st.builds(str.format, st.sampled_from(["You can add {}", "Feel free to add {}"]),
              st.sampled_from(["music", "sound effects", "graphics"])),
    st.builds("No {} watermarks".format, st.sampled_from(["TikTok", "CapCut", "Instagram", "Snapchat"])),
), **dressing)
def test_property_LF5b_watermark_or_suggestion_wording_is_allowed(sentence, case, before, after, end, newline, where):
    text = dress(sentence.rstrip("."), case, before, after, end, newline)
    allowed, reason = gate(text, where)
    assert allowed is True, (text, reason)
