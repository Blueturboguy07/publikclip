"""Behavioral tests for person-led posting steps on YouTube, TikTok, and Instagram (CB2, TS5, TS6).

Written from docs/INVARIANTS.md and public signatures of requirements.needs_you_instructions,
requirements.needs_you_actions, and requirements.needs_you_flag.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from autoclip import requirements
from autoclip.scout import clipster
from autoclip.types import Campaign


NOW_ISO = datetime(2026, 12, 28, 18, 0, 0, tzinfo=timezone.utc).isoformat()
EM_DASH = "\u2014"


def _music_sound_payload(
    *,
    cid: str = "cmp-yt-sound-01",
    guidelines: list[dict[str, str]] | None = None,
    sounds: list[dict[str, Any]] | None = None,
    require_sound_usage: bool = True,
    description: str = (
        "Edit high-energy vertical highlights from the official Midnight Drive music video "
        "by Sienna Vale. Attach the official campaign sound on every platform before publishing."
    ),
) -> dict[str, Any]:
    return {
        "id": cid,
        "title": "Sienna Vale - Midnight Drive (Official Single Clipping)",
        "category": "MUSIC",
        "reward_per_1k_views": 3.25,
        "budget_total": 15000.0,
        "budget_spent": 1200.0,
        "max_earnings_per_submission": 300.0,
        "minimum_views_for_earnings": 1000,
        "minimum_submission_views": 1000,
        "minimum_submission_duration_seconds": 15,
        "minimum_engagement_percentage": 0,
        "allowed_platforms": ["YOUTUBE", "TIKTOK", "INSTAGRAM"],
        "require_sound_usage": require_sound_usage,
        "sounds": sounds if sounds is not None else [
            {
                "sound_platform": "YOUTUBE",
                "sound_id": "yt-snd-901122",
                "sound_name": "Midnight Drive - Sienna Vale",
                "sound_url": "https://www.youtube.com/source/yt901122/shorts",
                "audio_url": "",
            },
            {
                "sound_platform": "TIKTOK",
                "sound_id": "tt-snd-901122",
                "sound_name": "Midnight Drive - Sienna Vale",
                "sound_url": "https://www.tiktok.com/music/Midnight-Drive-749011223344",
                "audio_url": "",
            },
            {
                "sound_platform": "INSTAGRAM",
                "sound_id": "ig-snd-901122",
                "sound_name": "Midnight Drive - Sienna Vale",
                "sound_url": "https://www.instagram.com/reels/audio/884422119900/",
                "audio_url": "",
            },
        ],
        "description": description,
        "guidelines": guidelines if guidelines is not None else [
            {"kind": "DO", "content": "Attach the official Midnight Drive sound when posting on YouTube Shorts, TikTok, and Instagram Reels."},
            {"kind": "DO", "content": "Keep edits between 18 and 35 seconds with clear beat cuts."},
            {"kind": "DONT", "content": "Do not include unrelated footage from other artists."},
        ],
        "asset_links": ["https://f.io/midnightDriveAssets01"],
        "caption_requirements": {"hashtags": ["#SiennaVale", "#MidnightDrive"], "mentions": ["@siennavale"]},
        "post_examples": [],
        "geo_rules": {},
        "ends_at": "2027-02-15T00:00:00+00:00",
    }


def _assert_no_em_dash(info: dict[str, Any], actions: list[str]) -> None:
    assert EM_DASH not in info.get("flag", "")
    for step in info.get("steps", []):
        assert EM_DASH not in step
    for act in actions:
        assert EM_DASH not in act


@pytest.mark.parametrize("platform,label", [
    ("youtube", "youtube"),
    ("tiktok", "tiktok"),
    ("instagram", "instagram"),
])
def test_official_sound_gives_youtube_tiktok_and_instagram_steps_by_platform(platform, label):
    """A campaign asking to attach an official sound produces a YouTube step as well as
    TikTok and Instagram steps in needs_you_instructions and matching actions in needs_you_actions."""
    camp = clipster.campaign_from_api(_music_sound_payload(), NOW_ISO)

    actions = requirements.needs_you_actions(camp, platform=platform)
    assert actions, f"expected sound action in needs_you_actions for {platform}"
    assert any("sound" in a.lower() for a in actions), f"no sound action for {platform}: {actions}"

    info = requirements.needs_you_instructions(camp, platform=platform)
    assert info["flag"].startswith("needs you:"), f"unexpected flag for {platform}: {info['flag']!r}"
    assert info["steps"], f"expected non-empty steps for {platform}"
    assert any(label in s.lower() and ("sound" in s.lower() or "audio" in s.lower()) for s in info["steps"]), (
        f"missing {label} official-sound step in needs_you_instructions(platform={platform!r}): {info['steps']}"
    )
    _assert_no_em_dash(info, actions)


def test_official_sound_prose_brief_gives_youtube_tiktok_and_instagram_steps_by_platform():
    """Even when a campaign brief only states the official sound demand in prose without
    structured sound URLs, YouTube, TikTok, and Instagram each get sound steps and actions."""
    camp = Campaign(
        id="cmp-yt-sound-prose-02",
        source="clipster",
        title="Kael Brooks - Solar Flare Clipping Campaign",
        url="https://clipster.gg/campaigns/cmp-yt-sound-prose-02",
        platforms=["youtube", "tiktok", "instagram"],
        cpm_by_platform={"youtube": 2.5, "tiktok": 2.5, "instagram": 2.5},
        brief_text=(
            "Cut the chorus drop from Solar Flare by Kael Brooks. "
            "You must attach the official sound from the artist library when uploading to "
            "YouTube Shorts, TikTok, or Instagram Reels."
        ),
        must_use_provided_sound=True,
    )

    for plat, label in [("youtube", "youtube"), ("tiktok", "tiktok"), ("instagram", "instagram")]:
        actions = requirements.needs_you_actions(camp, platform=plat)
        assert any("sound" in a.lower() for a in actions), f"missing sound action for {plat}: {actions}"
        info = requirements.needs_you_instructions(camp, platform=plat)
        assert info["flag"].startswith("needs you:")
        assert any(label in s.lower() and ("sound" in s.lower() or "audio" in s.lower()) for s in info["steps"]), (
            f"missing {label} step for prose-only sound brief: {info['steps']}"
        )
        _assert_no_em_dash(info, actions)


def test_official_sound_platform_unspecified_includes_youtube_tiktok_and_instagram_steps():
    """Calling needs_you_instructions without a platform filter on a YouTube/TikTok/Instagram
    official-sound campaign must include a YouTube step alongside TikTok and Instagram."""
    camp = clipster.campaign_from_api(_music_sound_payload(), NOW_ISO)

    all_actions = requirements.needs_you_actions(camp)
    assert any("sound" in a.lower() for a in all_actions)

    all_info = requirements.needs_you_instructions(camp)
    assert all_info["flag"].startswith("needs you:")
    steps_lower = [s.lower() for s in all_info["steps"]]
    assert any("tiktok" in s and ("sound" in s or "audio" in s) for s in steps_lower), (
        f"missing TikTok step when platform='': {all_info['steps']}"
    )
    assert any("instagram" in s and ("sound" in s or "audio" in s) for s in steps_lower), (
        f"missing Instagram step when platform='': {all_info['steps']}"
    )
    assert any("youtube" in s and ("sound" in s or "audio" in s) for s in steps_lower), (
        f"missing YouTube step when platform='': {all_info['steps']}"
    )
    _assert_no_em_dash(all_info, all_actions)


@pytest.mark.parametrize("platform", ["youtube", "tiktok", "instagram", ""])
def test_comment_song_name_quoted_colon_gives_step_with_exact_text(platform):
    """A campaign brief asking to comment the song name with a quoted value produces a
    comment step with that exact text and a matching action."""
    quoted_comment = "Midnight Drive - Sienna Vale"
    payload = _music_sound_payload(
        cid="cmp-yt-comment-colon-03",
        require_sound_usage=False,
        sounds=[],
        description="Clip the best live studio moments from Sienna Vale's release session.",
        guidelines=[
            {"kind": "DO", "content": "Keep the clip under 40 seconds with crisp subtitles."},
            {
                "kind": "DO",
                "content": f'Comment the song name + like your own comment: "{quoted_comment}"',
            },
        ],
    )
    camp = clipster.campaign_from_api(payload, NOW_ISO)

    actions = requirements.needs_you_actions(camp, platform=platform)
    assert any("comment" in a.lower() for a in actions), f"expected comment action: {actions}"

    info = requirements.needs_you_instructions(camp, platform=platform)
    assert info["flag"].startswith("needs you:")
    assert any("comment" in s.lower() and quoted_comment in s for s in info["steps"]), (
        f"expected comment step with exact quoted text {quoted_comment!r} for {platform!r}, got: {info['steps']}"
    )
    assert info.get("required_comment") is not None
    assert info["required_comment"].get("text") == quoted_comment
    _assert_no_em_dash(info, actions)


@pytest.mark.parametrize("platform", ["youtube", "tiktok", "instagram", ""])
def test_quoted_comment_in_prose_brief_gives_step_with_exact_quoted_text(platform):
    """A realistic campaign brief quoting a required comment directly in prose gives a
    comment step containing that exact quoted text."""
    quoted_comment = "Midnight Drive by Sienna Vale is finally out"
    payload = _music_sound_payload(
        cid="cmp-yt-comment-prose-04",
        require_sound_usage=False,
        sounds=[],
        description="Clip the best live studio moments from Sienna Vale's release session.",
        guidelines=[
            {"kind": "DO", "content": "Keep the clip under 40 seconds with crisp subtitles."},
            {
                "kind": "DO",
                "content": (
                    f'Right after publishing, comment "{quoted_comment}" under your post '
                    "and like your own comment."
                ),
            },
        ],
    )
    camp = clipster.campaign_from_api(payload, NOW_ISO)

    actions = requirements.needs_you_actions(camp, platform=platform)
    assert any("comment" in a.lower() for a in actions), f"expected comment action: {actions}"

    info = requirements.needs_you_instructions(camp, platform=platform)
    assert info["flag"].startswith("needs you:")
    assert any("comment" in s.lower() and quoted_comment in s for s in info["steps"]), (
        f"expected comment step with exact quoted text {quoted_comment!r} for {platform!r}, got: {info['steps']}"
    )
    _assert_no_em_dash(info, actions)


def test_quoted_comment_in_extra_rules_text_gives_step_with_exact_quoted_text():
    """Quoted comment text coming from linked rules text (extra_text) also produces a
    YouTube comment step containing the exact quoted string."""
    quoted_comment = "Solar Flare by Kael Brooks goes crazy at 0:42"
    camp = Campaign(
        id="cmp-yt-extra-comment-05",
        source="clipster",
        title="Kael Brooks Studio Behind The Scenes",
        url="https://clipster.gg/campaigns/cmp-yt-extra-comment-05",
        platforms=["youtube", "tiktok", "instagram"],
        cpm_by_platform={"youtube": 2.0, "tiktok": 2.0, "instagram": 2.0},
        brief_text="Clip the studio breakdown and include #KaelBrooks in the caption.",
    )
    extra_rules = (
        "Campaign Posting Checklist:\n"
        f'1. Post a first comment saying "{quoted_comment}" and like your own comment immediately.\n'
        "2. Do not mention rival labels.\n"
    )

    actions = requirements.needs_you_actions(camp, extra_rules, platform="youtube")
    assert any("comment" in a.lower() for a in actions), f"missing comment action: {actions}"

    info = requirements.needs_you_instructions(camp, extra_rules, platform="youtube")
    assert info["flag"].startswith("needs you:")
    assert any("comment" in s.lower() and quoted_comment in s for s in info["steps"]), (
        f"missing exact quoted comment {quoted_comment!r} in steps: {info['steps']}"
    )
    _assert_no_em_dash(info, actions)


def test_combined_official_sound_and_comment_gives_both_on_youtube():
    """When a campaign requires both an official sound and a comment, YouTube gets both
    the YouTube sound step and the verbatim comment step, plus both actions."""
    quoted_comment = "Midnight Drive - Sienna Vale"
    payload = _music_sound_payload(
        cid="cmp-yt-both-06",
        guidelines=[
            {"kind": "DO", "content": "Attach the official Midnight Drive sound on YouTube Shorts, TikTok, and Instagram Reels."},
            {"kind": "DO", "content": f'Comment the song name + like your own comment: "{quoted_comment}"'},
        ],
    )
    camp = clipster.campaign_from_api(payload, NOW_ISO)

    actions = requirements.needs_you_actions(camp, platform="youtube")
    assert any("sound" in a.lower() for a in actions), f"missing sound action: {actions}"
    assert any("comment" in a.lower() for a in actions), f"missing comment action: {actions}"

    info = requirements.needs_you_instructions(camp, platform="youtube")
    assert info["flag"].startswith("needs you:")
    assert any("youtube" in s.lower() and ("sound" in s.lower() or "audio" in s.lower()) for s in info["steps"]), (
        f"missing YouTube sound step: {info['steps']}"
    )
    assert any("comment" in s.lower() and quoted_comment in s for s in info["steps"]), (
        f"missing comment step with exact text: {info['steps']}"
    )
    _assert_no_em_dash(info, actions)


@pytest.mark.parametrize("platform", ["", "youtube", "tiktok", "instagram"])
def test_brief_asking_for_neither_sound_nor_comment_gives_none(platform):
    """A realistic campaign brief that asks for neither official sound attachment nor a
    required comment returns empty actions, empty flag, and empty steps on all platforms."""
    podcast_payload = {
        "id": "cmp-neither-podcast-07",
        "title": "Weekend Tech Builders Podcast Clips",
        "category": "ENTERTAINMENT",
        "reward_per_1k_views": 2.0,
        "budget_total": 8000.0,
        "budget_spent": 500.0,
        "max_earnings_per_submission": 200.0,
        "minimum_views_for_earnings": 1000,
        "minimum_submission_views": 1000,
        "minimum_submission_duration_seconds": 20,
        "minimum_engagement_percentage": 0,
        "allowed_platforms": ["YOUTUBE", "TIKTOK", "INSTAGRAM"],
        "require_sound_usage": False,
        "sounds": [],
        "description": (
            "Clip sharp founder stories from episodes 40 through 52 of the Weekend Tech Builders podcast. "
            "Focus on crisp spoken audio and engaging hooks so viewers enjoy the discussion."
        ),
        "guidelines": [
            {"kind": "DO", "content": "Add clean word-by-word captions and keep the clip between 25 and 55 seconds."},
            {"kind": "DO", "content": "Include #WeekendTech in the caption."},
            {"kind": "DONT", "content": "Do not cut off the speaker mid-sentence."},
        ],
        "asset_links": ["https://f.io/weekendTechFolder07"],
        "caption_requirements": {"hashtags": ["#WeekendTech"], "mentions": ["@weekendtech"]},
        "post_examples": [],
        "geo_rules": {},
        "ends_at": "2027-03-01T00:00:00+00:00",
    }
    camp = clipster.campaign_from_api(podcast_payload, NOW_ISO)

    assert requirements.needs_you_actions(camp, platform=platform) == []
    assert requirements.needs_you_flag(camp, platform=platform) == ""
    info = requirements.needs_you_instructions(camp, platform=platform)
    assert info["flag"] == ""
    assert info["steps"] == []
