"""Requirement codes manual_only and creator_footage (SPEC.md, Part 2).

Written from SPEC.md and the public contract only: autoclip.requirements (unmet, CODES, describe),
autoclip.scout.score and autoclip.loop.campaign_block. Nothing here reads the implementation.

Groups:
  1. CODES membership, relative order of older codes, and describe() sentences
  2. manual_only: every listed phrase, realistic variations, formatting tolerance, and near misses (2.1)
  3. creator_footage: every listed phrase, realistic variations, formatting tolerance, and near misses (2.2)
  4. Exact live BroPacks document sentences as extra_text and brief_text (2.3)
  5. Ordinary briefs, existing codes unchanged, no cross-triggering, ordering, deduplication, purity (2.4)
  6. Integration with scout.score and loop.campaign_block
"""
from __future__ import annotations

import importlib
import re

import pytest

from conftest import make_campaign
from test_remote_visibility import NOW, world  # noqa: F401  (world is a pytest fixture)
from test_requirements_check import cfg, frozen, req_reasons, scored  # noqa: F401  (pytest fixtures and helpers)

MANUAL = "manual_only"
CREATOR = "creator_footage"
OLDER_CODES = [
    "required_sound",
    "music_campaign",
    "dedicated_account",
    "required_overlay",
    "required_logo",
    "caption_text",
    "ai_generated",
    "audience_requirement",
    "account_minimum",
]
# Added after manual_only and creator_footage, again at the end of the list.
LATER_CODES = ["pinned_comment", "paid_label", "bio_setup", "analytics_proof", "brand_end_card", "scripted_product"]

CLEAN_TITLE = "Clip the Daily Podcast"
CLEAN_BRIEF = "Clip the best moments of the podcast episode and add captions."
FAR_END = "2030-06-30T00:00:00+00:00"
CID = "cr-manual"

LIVE_SENTENCE_MANUAL = "Original, manually edited content only. No AI-generated videos and no automated clipping."
LIVE_SENTENCE_CREATOR = "Every clip must add creator footage: facecam, reaction, voiceover, gameplay or B-roll."


@pytest.fixture
def req():
    return importlib.import_module("autoclip.requirements")


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


def camp(title: str = CLEAN_TITLE, brief: str | None = CLEAN_BRIEF, kind: str = "clipping", **over):
    return make_campaign(title=title, brief_text=brief, kind=kind, ends_at=FAR_END, **over)


def wrap(line: str) -> str:
    """Surrounding sentences from a realistic campaign brief that trigger no code on their own."""
    return (
        "Earn $2.50 per 1,000 views clipping highlights from the podcast and live streams. "
        f"{line} "
        "Post on Instagram Reels or YouTube Shorts and submit your link for weekly review."
    )


def spaced(text: str) -> str:
    """Insert line breaks and extra spaces inside the phrase."""
    return text.replace(" ", " " + chr(10) + "  ")


# ================================================================================================================
# 1. CODES and describe()
# ================================================================================================================
def test_new_codes_are_in_codes_and_older_codes_keep_their_order(req):
    codes = list(req.CODES)
    assert MANUAL in codes
    assert CREATOR in codes
    assert len(codes) == len(set(codes))
    assert codes == [*OLDER_CODES, MANUAL, CREATOR, *LATER_CODES], "older codes keep their order, new ones come after"


@pytest.mark.parametrize("code, topic_words", [
    (MANUAL, ("manual", "human", "automat", "bot", "edit")),
    (CREATOR, ("footage", "facecam", "reaction", "voiceover", "commentary", "camera", "creator", "original")),
])
def test_describe_gives_a_distinct_plain_sentence_for_each_new_code(req, code, topic_words):
    text = req.describe(code)
    assert isinstance(text, str) and text.strip() == text and len(text) >= 15, (code, text)
    assert chr(10) not in text and "_" not in text and code not in text, (code, text)
    assert chr(0x2014) not in text, "no em dash"
    assert re.search(r"[A-Za-z]{3,}\s+[A-Za-z]{2,}\s+[A-Za-z]{2,}", text), (code, text)
    low = text.lower()
    assert any(w in low for w in topic_words), (code, text)
    other_texts = {req.describe(c) for c in req.CODES if c != code}
    assert text not in other_texts, (code, text)


def test_every_code_in_codes_has_its_own_describe_sentence(req):
    seen = [req.describe(c) for c in req.CODES]
    assert len(set(seen)) == len(req.CODES)


# ================================================================================================================
# 2. Part 2.1: manual_only
# ================================================================================================================
MANUAL_LISTED = [
    "manually edited content only",
    "manual editing only",
    "must be manually edited",
    "manually edited only",
    "no automated clipping",
    "no auto clipping",
    "no auto-clipping",
    "no automated clips",
    "automated clipping is not allowed",
    "automated clips are not allowed",
    "no bot clipping",
    "no clipping bots",
    "no bots or automation",
    "bot made clips are rejected",
    "no automated tools",
    "human edited only",
    "human-edited only",
    "edited by hand",
    "hand-edited",
    "hand edited clips only",
    "No AI-generated clips.",
    "no AI made edits",
    "AI edited clips are not accepted",
]

MANUAL_VARIATIONS = [
    "Original, manually edited content only.",
    "Manually edited clips only.",
    "Manually edited videos only.",
    "Manually-edited content only.",
    "Manual edits only.",
    "Only manual editing.",
    "All clips must be manually edited.",
    "Every video must be manually edited.",
    "Only manually edited clips.",
    "No auto clips.",
    "No auto-clips.",
    "Do not use automated clipping.",
    "Auto-clipping is not allowed.",
    "Auto clipping is not allowed.",
    "Automated clipping not allowed.",
    "Automated clips not allowed.",
    "No bot clipping allowed.",
    "Bot-made clips are rejected.",
    "No automated clipping tools.",
    "No automated tool.",
    "Automated tools are not allowed.",
    "Human-edited content only.",
    "Human edited clips only.",
    "Human-edited videos only.",
    "Clips must be edited by hand.",
    "Hand-edited clips only.",
    "Clips must be hand-edited.",
    "No AI generated clips.",
    "AI-generated clips are not allowed.",
    "Do not submit AI-generated clips.",
    "No AI-made clips.",
    "AI-made clips will be rejected.",
    "No AI-made edits.",
    "No AI-generated edits.",
    "No AI-edited clips.",
    "AI-edited clips are not allowed.",
]

MANUAL_POSITIVES = MANUAL_LISTED + MANUAL_VARIATIONS

# Near misses for manual_only (strictly more than MANUAL_POSITIVES)
MANUAL_NEAR_MISSES = [
    # Ordinary clipping instructions (from 2.1 + realistic variations)
    "edit the clips to keep them engaging",
    "Edit the clips to keep them engaging.",
    "clean editing",
    "Clean editing with crisp captions.",
    "good editing gets more views",
    "Good editing gets more views and higher retention.",
    "no lazy edits",
    "No lazy edits or dead air.",
    "no low-effort clips",
    "No low-effort clips will be approved.",
    "no raw unedited reuploads",
    "No raw unedited reuploads of the whole podcast.",
    "no spam",
    "No spam posts or duplicate uploads.",
    "Fast-paced editing with captions works best.",
    "Keep your edits tight and punchy.",
    "Light editing and jump cuts are fine.",
    "Make sure the clips are well edited.",
    "Clips only, no full episodes.",
    "Clipping only, keep each video under 60 seconds.",
    "Original clips from the provided episodes.",
    "Read the creator manual before posting.",
    "Check the brand manual for fonts and colors.",
    "Hand-picked moments from the live stream.",
    "Clip the funniest human moments from the interview.",
    "Human interest stories from the podcast perform best.",
    "Auto captions are fine to use.",
    "You can use auto-captions for subtitles.",
    "Auto-generated captions are acceptable.",
    "Automatic payouts every Friday.",
    "Automated payouts happen weekly once approved.",
    "Use any editing tools you like.",
    "Do not repost clips made by other clippers.",
    "No copyright strikes or stolen clips.",
    # Anti-botting of views and bare "no bots" (from 2.1 + Clarification 1 C1)
    "no bots",
    "No bots.",
    "No bots allowed.",
    "Bots are not allowed.",
    "no view botting",
    "No view botting.",
    "botting views",
    "Botting views will get you banned.",
    "no fake views",
    "No fake views or paid traffic.",
    "bot views",
    "Bot views are disqualified from payouts.",
    "view bots",
    "View bots are not allowed.",
    "No view bots or engagement pods.",
    "No view-botting.",
    "No bot views or fake likes.",
    "Do not buy bot followers or bot views.",
    "Botting views, AI-generated content, or any attempt to game the system removes you from every campaign.",
    # AI bans on videos, content, images, voices, or music alone (from 2.1 + Clarification 1 C2)
    "no AI-generated videos",
    "No AI-generated videos.",
    "no AI content",
    "No AI content.",
    "AI-generated videos are not allowed.",
    "Do not submit AI-generated videos.",
    "No AI-generated content.",
    "AI-generated content is not allowed.",
    "No AI-generated images.",
    "AI images are not allowed.",
    "No AI voices.",
    "No AI-generated voices.",
    "No AI voiceover.",
    "No AI avatars or synthetic voices.",
    "No AI music.",
    "AI-generated music is not allowed.",
]


def test_manual_only_has_at_least_as_many_near_misses_as_positives():
    assert len(MANUAL_NEAR_MISSES) >= len(MANUAL_POSITIVES)


@pytest.mark.parametrize("line", MANUAL_POSITIVES, ids=[f"{i:02d}-{s[:32]}" for i, s in enumerate(MANUAL_POSITIVES)])
def test_manual_only_phrases_and_variations_trigger_exactly_manual_only(req, line):
    assert req.unmet(camp(brief=line)) == [MANUAL], f"bare: {line!r}"
    assert req.unmet(camp(brief=wrap(line))) == [MANUAL], f"wrapped: {line!r}"
    assert req.unmet(camp(brief=line.upper())) == [MANUAL], f"upper: {line!r}"
    assert req.unmet(camp(brief=line.lower())) == [MANUAL], f"lower: {line!r}"
    assert req.unmet(camp(brief=spaced(line))) == [MANUAL], f"line breaks: {line!r}"
    assert req.unmet(camp(brief=wrap(spaced(line)))) == [MANUAL], f"wrapped line breaks: {line!r}"
    assert req.unmet(camp(), extra_text=line) == [MANUAL], f"extra_text: {line!r}"
    assert req.unmet(camp(), extra_text=wrap(spaced(line.upper()))) == [MANUAL], f"extra_text upper/breaks: {line!r}"


@pytest.mark.parametrize("title", [
    "BroPacks Clips | Manually Edited Content Only",
    "Podcast Clipping (No Automated Clipping)",
    "Gaming Highlights - Human-Edited Only",
    "Stream Clips | NO CLIPPING BOTS",
    "Daily Highlights | No AI-Generated Clips",
])
def test_manual_only_is_also_detected_in_title(req, title):
    assert req.unmet(camp(title=title, brief=CLEAN_BRIEF)) == [MANUAL], title


@pytest.mark.parametrize("line", MANUAL_NEAR_MISSES, ids=[f"{i:02d}-{s[:32]}" for i, s in enumerate(MANUAL_NEAR_MISSES)])
def test_manual_only_near_misses_trigger_nothing(req, line):
    assert req.unmet(camp(brief=line)) == [], f"bare: {line!r}"
    assert req.unmet(camp(brief=wrap(line))) == [], f"wrapped: {line!r}"
    assert req.unmet(camp(brief=line.upper())) == [], f"upper: {line!r}"
    assert req.unmet(camp(brief=spaced(line))) == [], f"line breaks: {line!r}"
    assert req.unmet(camp(), extra_text=line) == [], f"extra_text: {line!r}"


def test_manual_only_near_miss_does_not_hide_a_real_demand_in_same_brief(req):
    brief = "No view botting. No AI-generated videos. Clean editing. No automated clipping."
    assert req.unmet(camp(brief=brief)) == [MANUAL]
    assert req.unmet(camp(), extra_text=brief) == [MANUAL]


# ================================================================================================================
# 3. Part 2.2: creator_footage
# ================================================================================================================
CREATOR_LISTED = [
    "must add creator footage",
    "must include creator footage",
    "add your own footage",
    "include your own footage",
    "facecam required",
    "must include facecam",
    "must have facecam",
    "reaction required",
    "must include a reaction",
    "must add reactions",
    "add your own reaction",
    "must include commentary",
    "voiceover required",
    "must include voiceover",
    "must add voiceover",
    "every clip must add creator footage",
    "clips must feature your face",
    "show your face",
    "must be on camera",
    "appear on camera",
]

CREATOR_VARIATIONS = [
    "Clips must add creator footage.",
    "Videos must include creator footage.",
    "You must add your own footage.",
    "Please include your own footage in every clip.",
    "Facecam is required.",
    "A facecam is required on every clip.",
    "Must have a facecam.",
    "Must include a facecam.",
    "Face cam required.",
    "Reaction is required.",
    "Reactions required.",
    "Must include reactions.",
    "Must add a reaction.",
    "Every clip must include a reaction.",
    "You must add your own reaction.",
    "Commentary required.",
    "Commentary is required.",
    "Must add commentary.",
    "Voiceover is required.",
    "Voice-over required.",
    "Voice over required.",
    "Must include a voiceover.",
    "Must have voiceover.",
    "Every video must feature your face.",
    "Clips must show your face.",
    "You must show your face.",
    "Must show your face in the video.",
    "Show your face in every clip.",
    "You must be on camera.",
    "Creators must appear on camera.",
    "You must appear on camera.",
    "Must appear on camera in every clip.",
]

CREATOR_POSITIVES = CREATOR_LISTED + CREATOR_VARIATIONS

# Near misses for creator_footage (strictly more than CREATOR_POSITIVES)
CREATOR_NEAR_MISSES = [
    # Gameplay-only and B-roll-only demands (Clarification 1 C3)
    "must include gameplay",
    "Gameplay required.",
    "Gameplay is required.",
    "Must add gameplay.",
    "Must have gameplay.",
    "must add b-roll",
    "must include b-roll",
    "B-roll required.",
    "B-roll is required.",
    "Must add B-Roll.",
    "Must include b roll.",
    # Optional suggestions (from 2.2 + realistic variations)
    "you can add gameplay",
    "You can add gameplay underneath the clip if you want.",
    "feel free to add voiceover",
    "Feel free to add voiceover or subtitles.",
    "optional facecam",
    "Optional facecam for extra engagement.",
    "b-roll is welcome",
    "B-roll is welcome if it fits the moment.",
    "reaction clips welcome",
    "Reaction clips welcome on Reels and Shorts.",
    "clip the streamer's reaction",
    "Clip the streamer's reaction to the final boss.",
    "best reactions from the stream",
    "Find the best reactions from the stream.",
    "Facecam is optional.",
    "Voiceover is optional.",
    "Commentary is optional but welcome.",
    "Gameplay is optional.",
    "B-roll is optional.",
    "You may include your own commentary if you want.",
    "Adding B-roll is encouraged but not required.",
    "Feel free to include gameplay underneath.",
    "You can add your own B-roll if you like.",
    "Showing your face is optional.",
    "You do not have to be on camera.",
    "No need to be on camera.",
    "No need to appear on camera.",
    "Facecam not required.",
    "Facecam is not required.",
    "Voiceover not required.",
    "Voiceover is not required.",
    "Commentary not required.",
    "Reaction not required.",
    "B-roll not required.",
    "Gameplay not required.",
    # Bans (from 2.2 + realistic variations)
    "no gameplay",
    "No gameplay footage below the video.",
    "no split-screen gameplay",
    "No split-screen gameplay like Subway Surfers.",
    "no voiceover",
    "No voiceover over the speaker.",
    "no AI voiceover",
    "No AI voiceover allowed.",
    "do not add your own footage",
    "Do not add your own footage to the clip.",
    "only use provided footage",
    "Only use provided footage from the Drive folder.",
    "use only the source footage",
    "Use only the source footage supplied in the brief.",
    "No facecam.",
    "No B-roll allowed.",
    "Do not add commentary or voiceover.",
    "Do not include gameplay clips.",
    "Do not include your own footage.",
    "No reaction videos.",
    "No creator footage, only raw stream clips.",
    # Ordinary references to the creator's own footage (from 2.2 + realistic variations)
    "clip the creator's footage",
    "Clip the creator's footage into 30 second highlights.",
    "download creator footage from Drive",
    "Download creator footage from Drive using the link below.",
    "gameplay from the stream",
    "Highlight the funniest gameplay from the stream.",
    "the creator's facecam",
    "Keep the creator's facecam visible in the crop.",
    "voiceover from the video",
    "Keep the original voiceover from the video.",
    "Use the provided creator footage in the folder.",
    "Original footage is in the Google Drive folder.",
    "Clip his live commentary during the match.",
    "Cut the B-roll between interview answers.",
    "Funny moments caught on camera during the podcast.",
    "The host speaks on camera about the upcoming release.",
    "Zoom in on the host's face when he laughs.",
    "Show the streamer's reaction to the clutch play.",
]


def test_creator_footage_has_at_least_as_many_near_misses_as_positives():
    assert len(CREATOR_NEAR_MISSES) >= len(CREATOR_POSITIVES)


@pytest.mark.parametrize("line", CREATOR_POSITIVES, ids=[f"{i:02d}-{s[:32]}" for i, s in enumerate(CREATOR_POSITIVES)])
def test_creator_footage_phrases_and_variations_trigger_exactly_creator_footage(req, line):
    assert req.unmet(camp(brief=line)) == [CREATOR], f"bare: {line!r}"
    assert req.unmet(camp(brief=wrap(line))) == [CREATOR], f"wrapped: {line!r}"
    assert req.unmet(camp(brief=line.upper())) == [CREATOR], f"upper: {line!r}"
    assert req.unmet(camp(brief=line.lower())) == [CREATOR], f"lower: {line!r}"
    assert req.unmet(camp(brief=spaced(line))) == [CREATOR], f"line breaks: {line!r}"
    assert req.unmet(camp(brief=wrap(spaced(line)))) == [CREATOR], f"wrapped line breaks: {line!r}"
    assert req.unmet(camp(), extra_text=line) == [CREATOR], f"extra_text: {line!r}"
    assert req.unmet(camp(), extra_text=wrap(spaced(line.upper()))) == [CREATOR], f"extra_text upper/breaks: {line!r}"


@pytest.mark.parametrize("title", [
    "BroPacks Campaign | Facecam Required",
    "Gaming Clips - Must Include Commentary",
    "Product Review Clips (Voiceover Required)",
    "Creator Clips | Must Be On Camera",
])
def test_creator_footage_is_also_detected_in_title(req, title):
    assert req.unmet(camp(title=title, brief=CLEAN_BRIEF)) == [CREATOR], title


@pytest.mark.parametrize("line", CREATOR_NEAR_MISSES, ids=[f"{i:02d}-{s[:32]}" for i, s in enumerate(CREATOR_NEAR_MISSES)])
def test_creator_footage_near_misses_trigger_nothing(req, line):
    assert req.unmet(camp(brief=line)) == [], f"bare: {line!r}"
    assert req.unmet(camp(brief=wrap(line))) == [], f"wrapped: {line!r}"
    assert req.unmet(camp(brief=line.upper())) == [], f"upper: {line!r}"
    assert req.unmet(camp(brief=spaced(line))) == [], f"line breaks: {line!r}"
    assert req.unmet(camp(), extra_text=line) == [], f"extra_text: {line!r}"


def test_creator_footage_near_miss_does_not_hide_a_real_demand_in_same_brief(req):
    brief = "Download creator footage from Drive. Optional facecam. Must include voiceover."
    assert req.unmet(camp(brief=brief)) == [CREATOR]
    assert req.unmet(camp(), extra_text=brief) == [CREATOR]


# ================================================================================================================
# 4. Part 2.3: exact live BroPacks document sentences
# ================================================================================================================
def test_live_doc_sentence_one_alone_produces_only_manual_only_not_ai_generated(req):
    assert req.unmet(camp(), extra_text=LIVE_SENTENCE_MANUAL) == [MANUAL]
    assert req.unmet(camp(brief=LIVE_SENTENCE_MANUAL)) == [MANUAL]
    assert req.unmet(camp(), extra_text=LIVE_SENTENCE_MANUAL.upper()) == [MANUAL]
    assert req.unmet(camp(), extra_text=spaced(LIVE_SENTENCE_MANUAL)) == [MANUAL]


def test_live_doc_sentence_two_alone_produces_only_creator_footage(req):
    assert req.unmet(camp(), extra_text=LIVE_SENTENCE_CREATOR) == [CREATOR]
    assert req.unmet(camp(brief=LIVE_SENTENCE_CREATOR)) == [CREATOR]
    assert req.unmet(camp(), extra_text=LIVE_SENTENCE_CREATOR.upper()) == [CREATOR]
    assert req.unmet(camp(), extra_text=spaced(LIVE_SENTENCE_CREATOR)) == [CREATOR]


def test_both_live_doc_sentences_together_as_extra_text_produce_both_new_codes_and_nothing_else(req):
    combined = LIVE_SENTENCE_MANUAL + " " + LIVE_SENTENCE_CREATOR
    expected = [c for c in req.CODES if c in {MANUAL, CREATOR}]
    assert len(expected) == 2

    assert req.unmet(camp(), extra_text=combined) == expected
    assert req.unmet(camp(), extra_text=LIVE_SENTENCE_CREATOR + chr(10) + LIVE_SENTENCE_MANUAL) == expected
    assert req.unmet(camp(), extra_text=wrap(combined)) == expected
    assert req.unmet(camp(), extra_text=combined.upper()) == expected
    assert req.unmet(camp(), extra_text=spaced(combined)) == expected
    assert req.unmet(camp(brief=combined)) == expected


# ================================================================================================================
# 5. Part 2.4: ordinary briefs, existing codes unchanged, ordering, deduplication, purity
# ================================================================================================================
ORDINARY_BRIEFS = [
    "",
    None,
    CLEAN_BRIEF,
    "Earn $3 per 1,000 views clipping the weekly podcast. Add dynamic captions and post on Reels or Shorts.",
    "Download the latest VOD from Google Drive, cut the funniest 20 to 45 second moments, and upload to Instagram.",
    "Keep edits clean and engaging. No spam, no view botting, and no AI-generated videos. Payouts every Friday.",
    "Clip the streamer's best reactions from the stream. Optional facecam or B-roll is welcome but not required.",
    "Use only the source footage from the folder. No split-screen gameplay and no voiceover. Keep captions readable.",
    "Min Views 10,000 per clip. The creator has 2M followers. No minimum followers required.",
]


@pytest.mark.parametrize("brief", ORDINARY_BRIEFS, ids=lambda b: repr(b)[:38])
def test_ordinary_briefs_trigger_neither_new_code_nor_existing_codes(req, brief):
    assert req.unmet(camp(brief=brief)) == []
    if brief:
        assert req.unmet(camp(), extra_text=brief) == []


EXISTING_CODE_CONTROLS = [
    ("Official sound at 100% volume.", "clipping", ["required_sound"]),
    (CLEAN_BRIEF, "music", ["music_campaign"]),
    ("Post on a dedicated account.", "clipping", ["dedicated_account"]),
    ("Twitch.tv/skiimasktimmy overlay on every clip.", "clipping", ["required_overlay"]),
    ('"Lola Lee by Rare Americans" in every caption.', "clipping", ["caption_text"]),
    ("Creative AI videos where TapCap is the star of the story.", "clipping", ["ai_generated"]),
    ("60%+ Tier 1 audience.", "clipping", ["audience_requirement"]),
    ("Account must be at least 30 days old.", "clipping", ["account_minimum"]),
    ("Minimum 1,000 followers.", "clipping", []),
]


@pytest.mark.parametrize("brief, kind, expected", EXISTING_CODE_CONTROLS, ids=lambda x: str(x)[:28])
def test_existing_codes_still_trigger_only_themselves_and_not_the_new_codes(req, brief, kind, expected):
    assert req.unmet(camp(brief=brief, kind=kind)) == expected


def test_all_codes_combined_follow_req_codes_order_without_duplicates(req):
    all_text = " ".join([
        "Facecam required. Must add creator footage.",
        "No automated clipping. Manually edited content only.",
        "Account must be at least 30 days old.",
        "60%+ Tier 1 audience.",
        "Creative AI videos where TapCap is the star of the story.",
        '"Lola Lee by Rare Americans" in every caption.',
        "Twitch.tv/skiimasktimmy overlay on every clip.",
        "Include the campaign logo on every clip.",
        "Post on a dedicated account.",
        "Official sound at 100% volume.",
        "You must pin the first comment on your video. Turn on the paid partnership label on Instagram.",
        "Must add the game link to your channel description/bio. Include an analytics screenshot with your submission.",
        "Name CoreAgeRx at the end of your video (verbal, on-screen text, or end card).",
        "Say the full product name clearly and keep the product visible for at least 50% of the video.",
    ])
    got = req.unmet(camp(brief=all_text, kind="music"), extra_text=LIVE_SENTENCE_MANUAL + " " + LIVE_SENTENCE_CREATOR)
    assert MANUAL in got and CREATOR in got
    assert got == list(req.CODES)


def test_new_codes_are_never_duplicated_across_title_brief_and_extra_text(req):
    got = req.unmet(
        camp(
            title="Manually Edited Content Only | Facecam Required",
            brief="No automated clipping. Edited by hand. Must include voiceover. Show your face.",
        ),
        extra_text=LIVE_SENTENCE_MANUAL + " " + LIVE_SENTENCE_CREATOR,
    )
    expected = [c for c in req.CODES if c in {MANUAL, CREATOR}]
    assert len(expected) == 2 and got == expected


def test_empty_extra_text_gives_same_result(req):
    for brief in (CLEAN_BRIEF, LIVE_SENTENCE_MANUAL, LIVE_SENTENCE_CREATOR, None):
        c = camp(brief=brief)
        assert req.unmet(c, extra_text="") == req.unmet(c)


def test_checker_stays_pure_for_new_codes(req, guards):
    c = camp(brief=LIVE_SENTENCE_MANUAL + " " + LIVE_SENTENCE_CREATOR)
    first = req.unmet(c)
    assert set(first) == {MANUAL, CREATOR}
    first.append("tampered")
    assert req.unmet(c) == [c_code for c_code in req.CODES if c_code in {MANUAL, CREATOR}]
    assert guards.net == [] and guards.proc == []


# ================================================================================================================
# 6. Integration with scout.score and loop.campaign_block
# ================================================================================================================
@pytest.mark.parametrize("brief, code", [
    (wrap("No automated clipping."), MANUAL),
    (wrap("Manually edited content only."), MANUAL),
    (wrap("Facecam required."), CREATOR),
    (wrap("Every clip must add creator footage."), CREATOR),
])
def test_scoring_gate_zeroes_campaigns_with_new_codes(cfg, brief, code):
    c = scored(cfg, brief_text=brief, ends_at=FAR_END)
    assert c.score == 0.0, c.score_factors
    assert c.score_factors["gated"] is True
    assert req_reasons(c) == [f"requirements_unmet:{code}"]


@pytest.mark.parametrize("brief", [
    wrap("Clean editing. No view botting. No AI-generated videos."),
    wrap("Download creator footage from Drive. Optional facecam. You can add gameplay."),
])
def test_scoring_gate_does_not_gate_near_misses(cfg, brief):
    c = scored(cfg, brief_text=brief, ends_at=FAR_END)
    assert c.score > 0 and not c.score_factors.get("gated") and req_reasons(c) == []


def test_campaign_block_reports_new_codes_and_stays_open_for_near_misses(world, loop, req):
    from autoclip import db

    world.podcast("cr-man", "Podcast Manual", status="picked", brief=wrap("No automated clipping."), ends_at=FAR_END)
    assert loop.campaign_block(world.env.conn, db.get_campaign(world.env.conn, "cr-man"), NOW) == f"requirements: {MANUAL}"

    world.podcast("cr-cre", "Podcast Creator", status="picked", brief=wrap("Facecam required."), ends_at=FAR_END)
    assert loop.campaign_block(world.env.conn, db.get_campaign(world.env.conn, "cr-cre"), NOW) == f"requirements: {CREATOR}"

    both_brief = wrap(LIVE_SENTENCE_MANUAL + " " + LIVE_SENTENCE_CREATOR)
    world.podcast("cr-both", "Podcast Both", status="picked", brief=both_brief, ends_at=FAR_END)
    expected = ", ".join(c for c in req.CODES if c in {MANUAL, CREATOR})
    assert loop.campaign_block(world.env.conn, db.get_campaign(world.env.conn, "cr-both"), NOW) == f"requirements: {expected}"

    clean_brief = wrap("No view botting. No AI-generated videos. Download creator footage from Drive. Optional facecam.")
    world.podcast("cr-ok", "Podcast Clean", status="picked", brief=clean_brief, ends_at=FAR_END)
    assert loop.campaign_block(world.env.conn, db.get_campaign(world.env.conn, "cr-ok"), NOW) is None


def test_follower_minimum_wording_sets_floor_and_refuses_only_accounts_below_it(req):
    """CR12: a follower minimum is read by follower_floor and enforced per account, not as account_minimum."""
    from pathlib import Path
    from autoclip import compliance
    from autoclip.config import Account

    c = camp(brief="Minimum 1,000 followers.")
    assert req.unmet(c) == []
    assert req.follower_floor("Minimum 1,000 followers.") == 1000
    acct = Account(id="ig_test", platform="instagram", niche="general", handle="ig_test", profile_dir=Path("/tmp/ig_test"))
    assert "min_followers_unmet:999<1000" in compliance.check_campaign_for_account(c, acct, follower_count=999)
    assert not any(
        r.startswith("min_followers_unmet:")
        for r in compliance.check_campaign_for_account(c, acct, follower_count=1000)
    )
