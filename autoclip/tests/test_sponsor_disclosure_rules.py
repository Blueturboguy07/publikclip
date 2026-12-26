"""Rules seen on live campaigns that the bot cannot meet: a gambling sponsor, a disclosure of sponsored content, and
audience analytics as a condition."""
from types import SimpleNamespace

import pytest

from autoclip import requirements
from autoclip.scout import scoring


def unmet(text):
    return requirements.unmet(SimpleNamespace(title="", brief_text=text))


@pytest.mark.parametrize("text", [
    "Every clip must show the branding. Properly disclose sponsored content.",
    "You must disclose the paid partnership.",
])
def test_disclosing_a_sponsor_needs_the_paid_label(text):
    assert "paid_label" in unmet(text)


def test_audience_analytics_as_a_condition_is_analytics_proof():
    assert "analytics_proof" in unmet("Audience-location analytics are required.")
    assert "analytics_proof" not in unmet("Audience analytics are not required.")


def test_a_named_betting_brand_is_gambling():
    hits = scoring._matches(scoring.GAMBLING_ADULT_PATTERNS, "GATTOUZ x 1WIN", skip_negated=True)
    assert hits
    assert not scoring._matches(scoring.GAMBLING_ADULT_PATTERNS, "Clip 1 winning moment", skip_negated=True)


def test_a_fixed_font_and_an_analytics_recording_are_not_ours_to_give():
    assert "required_overlay" in unmet("All on-screen text must use TikTok's Classic 2 font.")
    assert "analytics_proof" in unmet("Screen record the Reel and its analytics.")
    assert unmet("On-screen text is optional. Aesthetic fonts are fine.") == []


def test_add_link_in_bio_is_bio_setup():
    assert "bio_setup" in unmet("- Add link in bio: https://apps.example.com/x")
    assert unmet("Do not add link in bio.") == []


@pytest.mark.parametrize("text", [
    "Read this first - don't skip your clip must have the Acme watermark",
    "Every clip needs the Acme watermark.",
    "The watermark (required)",
    "Watermark required: Acme watermark on every clip",
])
def test_a_demanded_brand_watermark_is_a_required_overlay(text):
    assert "required_overlay" in unmet(text)


@pytest.mark.parametrize("text", [
    "No watermark on any clip.", "Do not put a watermark on every clip.", "Clips with no watermark on the video only.",
    "Watermark required? No.  Watermarks are optional.", "Remove any TikTok watermark on the video.",
])
def test_a_watermark_ban_is_not_a_demand(text):
    assert "required_overlay" not in unmet(text)


def test_ai_edited_videos_in_a_rejection_list_is_manual_only():
    assert "manual_only" in unmet("Rejection reasons * Uses other footage. * AI edited videos. * Too short.")
    assert unmet("What we like * AI edited videos are fine. * Fun hooks.") == []


def test_a_quoted_line_every_piece_of_content_must_have_is_fixed_caption_text():
    assert "caption_text" in unmet("All pieces of content should have \u201cFollow and meet Sam for more @.....\u201d in the caption")
    assert "caption_text" not in unmet("All pieces of content should have a strong hook and captions.")
