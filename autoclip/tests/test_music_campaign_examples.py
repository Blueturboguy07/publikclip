"""Realistic example tests for music video campaigns (rules TS1 to TS6).

Covers marketplace-shaped Clipster API responses (structured guidelines,
markdown links, required sounds per platform, minimum views, minimum
engagement, focus time, required comments), multiple artists and songs,
close non-music campaigns, Frame.io deterministic ordering, engine option
and caption propagation, and the TS5 unpaid/warmup exception.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from autoclip import approval_policy, clip, clipsterbrief, compliance, db, disclosure, fetch, requirements
from autoclip.scout import clipster
from autoclip.types import Campaign, Source


NOW_ISO = "2026-12-28T12:00:00+00:00"
EM_DASH = "\u2014"


def _travis_scott_api_payload(**overrides: Any) -> dict[str, Any]:
    """Realistic Clipster API response shaped like the Travis Scott music video campaign."""
    raw: dict[str, Any] = {
        "id": "cmp-travis-btsd-001",
        "slug": "travis-scott-burn-this-shit-down",
        "title": "Burn This Shit Down - Travis Scott [CLIPPING]",
        "category": "CAMPAIGN_CATEGORY_MUSIC",
        "status": "ACTIVE",
        "rate_per_one_thousand_views": 2.50,
        "max_earnings": 50000.0,
        "budget_spent": 12000.0,
        "max_earnings_per_submission": 500.0,
        "minimum_views_for_earnings": 5000,
        "minimum_submission_views": 5000,
        "minimum_submission_duration_seconds": 15,
        "minimum_engagement_percentage": 4.5,
        "allowed_platforms": ["SOCIAL_MEDIA_PLATFORM_TIKTOK", "SOCIAL_MEDIA_PLATFORM_INSTAGRAM"],
        "require_sound_usage": True,
        "sounds": [
            {
                "sound_platform": "TIKTOK",
                "sound_id": "tt-74419988776655",
                "sound_name": "Burn This Shit Down - Travis Scott",
                "sound_url": "https://www.tiktok.com/music/Burn-This-Shit-Down-74419988776655",
                "audio_url": "https://cdn.example.com/audio/travis_btsd.mp3",
            },
            {
                "sound_platform": "INSTAGRAM",
                "sound_id": "ig-99112233445566",
                "sound_name": "Burn This Shit Down - Travis Scott",
                "sound_url": "https://www.instagram.com/reels/audio/99112233445566/",
                "audio_url": "https://cdn.example.com/audio/travis_btsd_ig.mp3",
            },
        ],
        "description": (
            "Content seed the music video for Burn This Shit Down by Travis Scott. "
            "Use the official sound on TikTok and Instagram Reels."
        ),
        "guidelines": [
            {"kind": "DO", "content": "Use the song from 0:30 onwards for high-energy edits."},
            {"kind": "DO", "content": "Focus on TRAVIS SCOTT front and center in all text and captions."},
            {
                "kind": "DO",
                "content": (
                    "Comment the song name + like your own comment: "
                    "Burn This Shit Down - Travis Scott"
                ),
            },
            {"kind": "DO", "content": "All text on screen in English."},
            {"kind": "DO", "content": "Download raw clips from the [Frame.io folder](https://f.io/travisRaw01)."},
            {"kind": "DO", "content": "Read the [full brief doc](https://docs.google.com/document/d/travisBrief1/edit)."},
            {"kind": "DONT", "content": "No footage that isn't from the music video."},
            {
                "kind": "DONT",
                "content": "No negative text or captions about Travis Scott or the music video. Posts with any negativity will be declined.",
            },
        ],
        "asset_links": ["https://f.io/travisRaw01"],
        "caption_requirements": {
            "hashtags": ["#TravisScott", "#BurnThisShitDown"],
            "mentions": ["@travisscott"],
        },
        "post_examples": ["https://www.tiktok.com/@example/video/123456"],
        "geo_rules": {"allowed_countries": ["US", "CA", "UK"]},
        "ends_at": "2027-01-20T00:00:00+00:00",
    }
    raw.update(overrides)
    return raw


def _playboi_carti_api_payload(**overrides: Any) -> dict[str, Any]:
    """Second artist & song (also includes a swear in the required song title)."""
    raw: dict[str, Any] = {
        "id": "cmp-carti-typeshit-002",
        "slug": "playboi-carti-type-shit",
        "title": "Type Shit - Playboi Carti [CLIPPING]",
        "category": "CAMPAIGN_CATEGORY_MUSIC",
        "status": "ACTIVE",
        "rate_per_one_thousand_views": 3.00,
        "max_earnings": 30000.0,
        "budget_spent": 4000.0,
        "max_earnings_per_submission": 400.0,
        "minimum_views_for_earnings": 10000,
        "minimum_submission_views": 10000,
        "minimum_submission_duration_seconds": 15,
        "minimum_engagement_percentage": 6.0,
        "allowed_platforms": ["TIKTOK", "INSTAGRAM", "YOUTUBE"],
        "require_sound_usage": True,
        "sounds": [
            {
                "sound_platform": "TIKTOK",
                "sound_id": "tt-882233445566",
                "sound_name": "Type Shit - Playboi Carti",
                "sound_url": "https://www.tiktok.com/music/Type-Shit-882233445566",
                "audio_url": "https://cdn.example.com/audio/carti_typeshit.mp3",
            },
            {
                "sound_platform": "INSTAGRAM",
                "sound_id": "ig-773344556677",
                "sound_name": "Type Shit - Playboi Carti",
                "sound_url": "https://www.instagram.com/reels/audio/773344556677/",
                "audio_url": "https://cdn.example.com/audio/carti_typeshit_ig.mp3",
            },
        ],
        "description": "Seed the official music video for Type Shit by Playboi Carti.",
        "guidelines": [
            {"kind": "DO", "content": "Cut from 1:10 to 2:05 where the beat drops."},
            {"kind": "DO", "content": "Keep PLAYBOI CARTI on screen throughout the clip."},
            {"kind": "DO", "content": "Comment the song title + like your own comment: Type Shit - Playboi Carti"},
            {"kind": "DO", "content": "English only for all on-screen text."},
            {"kind": "DO", "content": "Raw clips folder: [Master Assets](https://f.io/cartiRaw02)."},
            {"kind": "DONT", "content": "Only use footage from the music video."},
            {"kind": "DONT", "content": "No negative text about Playboi Carti or his music."},
        ],
        "asset_links": ["https://f.io/cartiRaw02"],
        "caption_requirements": {
            "hashtags": ["#PlayboiCarti", "#TypeShit"],
            "mentions": ["@playboicarti"],
        },
        "post_examples": [],
        "geo_rules": {"allowed_countries": ["US"]},
        "ends_at": "2027-02-01T00:00:00+00:00",
    }
    raw.update(overrides)
    return raw


def _kendrick_api_payload(**overrides: Any) -> dict[str, Any]:
    """Third artist & song with clean title and required comment without like_own."""
    raw: dict[str, Any] = {
        "id": "cmp-kdot-nlu-003",
        "slug": "kendrick-lamar-not-like-us",
        "title": "Not Like Us - Kendrick Lamar",
        "category": "CAMPAIGN_CATEGORY_MUSIC",
        "status": "ACTIVE",
        "rate_per_one_thousand_views": 2.00,
        "max_earnings": 40000.0,
        "budget_spent": 5000.0,
        "max_earnings_per_submission": 300.0,
        "minimum_views_for_earnings": 3000,
        "minimum_submission_views": 3000,
        "minimum_submission_duration_seconds": 15,
        "minimum_engagement_percentage": 3.5,
        "allowed_platforms": ["INSTAGRAM", "TIKTOK"],
        "require_sound_usage": True,
        "sounds": [
            {
                "sound_platform": "TIKTOK",
                "sound_id": "tt-5511223344",
                "sound_name": "Not Like Us - Kendrick Lamar",
                "sound_url": "https://www.tiktok.com/music/Not-Like-Us-5511223344",
                "audio_url": "https://cdn.example.com/audio/kdot_nlu.mp3",
            },
        ],
        "description": "Content seed the music video for Not Like Us.",
        "guidelines": [
            {"kind": "DO", "content": "Use the song starting at 0:45 onwards."},
            {"kind": "DO", "content": "Focus on Kendrick Lamar front and center."},
            {"kind": "DO", "content": "Comment the track name: Not Like Us - Kendrick Lamar"},
            {"kind": "DO", "content": "Allowed language: English"},
            {"kind": "DONT", "content": "No footage not from the music video."},
        ],
        "asset_links": ["https://f.io/kdotRaw03"],
        "caption_requirements": {"hashtags": ["#KendrickLamar"], "mentions": ["@kendricklamar"]},
        "post_examples": [],
        "geo_rules": {},
        "ends_at": "2027-02-15T00:00:00+00:00",
    }
    raw.update(overrides)
    return raw


class _FakeResponse:
    def __init__(self, status_code: int = 200, *, json_data: Any = None, content: bytes = b"", headers: dict[str, str] | None = None):
        self.status_code = status_code
        self._json = json_data
        self.content = content
        self.headers = headers or {}

    def json(self) -> Any:
        return self._json

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_bytes(self, chunk_size: int = 65536):
        yield self.content

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeFrameioClient:
    """Offline GraphQL + download client for testing fetch._download_frameio without network."""

    def __init__(self, items: list[dict[str, Any]], share_id: str = "11111111-2222-3333-4444-555555555555"):
        self.items = items
        self.share_id = share_id
        self.download_order: list[str] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        return _FakeResponse(200, headers={"location": f"https://next.frame.io/share/{self.share_id}"})

    def post(self, url: str, *, json: dict[str, Any] | None = None, **kwargs: Any) -> _FakeResponse:
        payload = {
            "data": {
                "share": {
                    "id": self.share_id,
                    "name": "Music Video Master Slides",
                    "access": "PUBLIC",
                    "downloadingEnabled": True,
                    "assets": {
                        "nodes": [
                            {
                                "__typename": "VideoAsset",
                                "id": item["id"],
                                "name": item["name"],
                                "media": {
                                    "duration": item["media"]["duration"],
                                    "mimeType": item["media"]["mimeType"],
                                    "filesize": item["fileSize"],
                                    "original": {
                                        "downloadUrl": item["downloadUrl"],
                                        "filesizeInBytes": item["fileSize"],
                                    },
                                },
                            }
                            for item in self.items
                        ],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    },
                }
            }
        }
        return _FakeResponse(200, json_data=payload)

    def stream(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        self.download_order.append(url)
        return _FakeResponse(200, content=b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ---------------------------------------------------------------------------
# TS1 realistic examples
# ---------------------------------------------------------------------------

def test_ts1_travis_scott_marketplace_api_parsing():
    camp = clipster.campaign_from_api(_travis_scott_api_payload(), NOW_ISO)

    assert camp.source == "clipster"
    assert camp.kind == "music"
    assert camp.must_use_provided_sound is True
    assert camp.min_views == 5000
    assert camp.min_engagement_pct == pytest.approx(4.5)
    assert set(camp.platforms) == {"tiktok", "instagram"}
    assert "#TravisScott" in camp.required_tags
    assert "@travisscott" in camp.required_mentions

    sounds = camp.score_factors.get("official_sounds")
    assert isinstance(sounds, dict)
    assert set(sounds.keys()) == {"tiktok", "instagram"}
    assert sounds["tiktok"]["sound_id"] == "tt-74419988776655"
    assert sounds["tiktok"]["sound_name"] == "Burn This Shit Down - Travis Scott"
    assert sounds["tiktok"]["sound_url"] == "https://www.tiktok.com/music/Burn-This-Shit-Down-74419988776655"
    assert sounds["tiktok"]["audio_url"] == "https://cdn.example.com/audio/travis_btsd.mp3"
    assert sounds["instagram"]["sound_id"] == "ig-99112233445566"
    assert sounds["instagram"]["sound_url"] == "https://www.instagram.com/reels/audio/99112233445566/"

    # URLs extracted from markdown links must not be corrupted with trailing ')' or ']'.
    assert "https://f.io/travisRaw01" in camp.source_footage_urls
    assert "https://docs.google.com/document/d/travisBrief1/edit" in clipsterbrief.rule_links(camp)
    for u in camp.source_footage_urls:
        assert not u.endswith(")")
        assert not u.endswith("]")


def test_ts1_playboi_carti_and_kendrick_marketplace_parsing():
    carti = clipster.campaign_from_api(_playboi_carti_api_payload(), NOW_ISO)
    assert carti.kind == "music"
    assert carti.must_use_provided_sound is True
    assert carti.min_views == 10000
    assert carti.min_engagement_pct == pytest.approx(6.0)
    assert set(carti.platforms) == {"tiktok", "instagram", "youtube"}
    assert carti.score_factors["official_sounds"]["tiktok"]["sound_name"] == "Type Shit - Playboi Carti"
    assert carti.score_factors["official_sounds"]["instagram"]["sound_id"] == "ig-773344556677"
    assert "https://f.io/cartiRaw02" in carti.source_footage_urls

    kdot = clipster.campaign_from_api(_kendrick_api_payload(), NOW_ISO)
    assert kdot.kind == "music"
    assert kdot.must_use_provided_sound is True
    assert kdot.min_views == 3000
    assert kdot.min_engagement_pct == pytest.approx(3.5)
    assert "tiktok" in kdot.score_factors["official_sounds"]
    assert kdot.score_factors["official_sounds"]["tiktok"]["sound_name"] == "Not Like Us - Kendrick Lamar"


def test_ts1_structured_guideline_do_and_dont_prefixes():
    camp = clipster.campaign_from_api(_travis_scott_api_payload(), NOW_ISO)
    assert "Do: Use the song from 0:30 onwards" in camp.brief_text
    assert "Don't: No footage that isn't from the music video." in camp.brief_text


def test_ts1_markdown_links_unwrapped_in_brief_text():
    camp = clipster.campaign_from_api(_travis_scott_api_payload(), NOW_ISO)
    assert "[Frame.io folder](https://f.io/travisRaw01)" not in camp.brief_text
    assert "[full brief doc](https://docs.google.com/document/d/travisBrief1/edit)" not in camp.brief_text
    assert "Frame.io folder: https://f.io/travisRaw01" in camp.brief_text
    assert "full brief doc: https://docs.google.com/document/d/travisBrief1/edit" in camp.brief_text


def test_ts1_close_non_music_campaigns_stay_non_music():
    # 1. Podcast/commentary campaign discussing a music video without seeding it or requiring a sound.
    podcast_raw = {
        "id": "cmp-nonmusic-podcast-01",
        "title": "Hip Hop Breakdown Podcast - Album Review Clips",
        "category": "CAMPAIGN_CATEGORY_CLIPPING",
        "status": "ACTIVE",
        "rate_per_one_thousand_views": 2.0,
        "max_earnings": 10000.0,
        "budget_spent": 1000.0,
        "minimum_views_for_earnings": 2000,
        "minimum_submission_views": 2000,
        "minimum_submission_duration_seconds": 15,
        "minimum_engagement_percentage": 2.0,
        "allowed_platforms": ["INSTAGRAM", "YOUTUBE", "TIKTOK"],
        "require_sound_usage": False,
        "sounds": [],
        "description": "Clip host commentary reacting to Travis Scott and Kendrick Lamar album news.",
        "guidelines": [
            {"kind": "DO", "content": "Keep the host dialogue clear and add subtitles."},
            {"kind": "DONT", "content": "Do not add copyrighted background tracks."},
        ],
        "asset_links": ["https://drive.google.com/drive/folders/podEp44"],
        "caption_requirements": {"hashtags": ["#PodcastClips"]},
        "post_examples": [],
        "geo_rules": {},
    }
    pod = clipster.campaign_from_api(podcast_raw, NOW_ISO)
    assert pod.kind != "music"
    assert pod.must_use_provided_sound is False
    assert "official_sounds" not in pod.score_factors
    pod_rules = compliance.extract_campaign_rules(pod)
    assert pod_rules["music_video"] is False
    assert pod_rules["official_sound_required"] is False
    assert requirements.needs_you_actions(pod) == []
    assert requirements.needs_you_flag(pod) == ""

    # 2. Music-category documentary/interview campaign with NO music video seeding and NO sound requirement.
    doc_raw = {
        "id": "cmp-nonmusic-doc-02",
        "title": "Studio Sessions Behind The Scenes Interview",
        "category": "CAMPAIGN_CATEGORY_MUSIC",
        "status": "ACTIVE",
        "rate_per_one_thousand_views": 1.8,
        "max_earnings": 8000.0,
        "budget_spent": 500.0,
        "minimum_views_for_earnings": 1000,
        "minimum_submission_views": 1000,
        "minimum_submission_duration_seconds": 15,
        "minimum_engagement_percentage": 1.5,
        "allowed_platforms": ["INSTAGRAM", "YOUTUBE"],
        "require_sound_usage": False,
        "sounds": [],
        "description": "Clip the producer interview talking about mixing drums and microphones in the studio.",
        "guidelines": [
            {"kind": "DO", "content": "Highlight funny studio stories from the interview."},
            {"kind": "DONT", "content": "Do not cut off the speaker mid-sentence."},
        ],
        "asset_links": ["https://f.io/studioInterview01"],
        "caption_requirements": {},
        "post_examples": [],
        "geo_rules": {},
    }
    doc = clipster.campaign_from_api(doc_raw, NOW_ISO)
    assert doc.kind != "music"
    assert doc.must_use_provided_sound is False
    doc_rules = compliance.extract_campaign_rules(doc)
    assert doc_rules["music_video"] is False
    assert doc_rules["official_sound_required"] is False
    assert requirements.needs_you_flag(doc) == ""

    # 3. Brand/UGC campaign mentioning background music casually (no official sound required).
    brand_raw = {
        "id": "cmp-nonmusic-brand-03",
        "title": "Headphones Launch Reaction Clips",
        "category": "CAMPAIGN_CATEGORY_BRANDS",
        "status": "ACTIVE",
        "rate_per_one_thousand_views": 3.5,
        "max_earnings": 20000.0,
        "budget_spent": 2000.0,
        "minimum_views_for_earnings": 5000,
        "minimum_submission_views": 5000,
        "minimum_submission_duration_seconds": 15,
        "minimum_engagement_percentage": 3.0,
        "allowed_platforms": ["TIKTOK", "INSTAGRAM"],
        "require_sound_usage": False,
        "sounds": [],
        "description": "Clip creators unboxing the new studio headphones and testing bass response.",
        "guidelines": [
            {"kind": "DO", "content": "Keep pacing snappy and clean."},
            {"kind": "DONT", "content": "No need to attach any official sound or pinned comment."},
        ],
        "asset_links": ["https://f.io/headphonesRaw"],
        "caption_requirements": {"hashtags": ["#Headphones"]},
        "post_examples": [],
        "geo_rules": {},
    }
    brand = clipster.campaign_from_api(brand_raw, NOW_ISO)
    assert brand.kind != "music"
    assert brand.must_use_provided_sound is False
    assert requirements.needs_you_flag(brand) == ""


# ---------------------------------------------------------------------------
# TS2 realistic example: Frame.io natural sorting & full-length ahead of trailers
# ---------------------------------------------------------------------------

def test_ts2_frameio_natural_sort_and_raw_ahead_of_trailer(tmp_path: Path, monkeypatch):
    items = [
        {
            "id": "id-trailer",
            "name": "A Official Trailer.mp4",
            "type": "FILE",
            "fileSize": 1024,
            "media": {"duration": 95.0, "mimeType": "video/mp4"},
            "downloadUrl": "https://cdn.frame.io/A_Official_Trailer.mp4",
        },
        {
            "id": "id-s10",
            "name": "Slide 10.mp4",
            "type": "FILE",
            "fileSize": 2048,
            "media": {"duration": 180.0, "mimeType": "video/mp4"},
            "downloadUrl": "https://cdn.frame.io/Slide_10.mp4",
        },
        {
            "id": "id-s2",
            "name": "Slide 2.mp4",
            "type": "FILE",
            "fileSize": 2048,
            "media": {"duration": 180.0, "mimeType": "video/mp4"},
            "downloadUrl": "https://cdn.frame.io/Slide_2.mp4",
        },
        {
            "id": "id-s1",
            "name": "Slide 1.mp4",
            "type": "FILE",
            "fileSize": 2048,
            "media": {"duration": 180.0, "mimeType": "video/mp4"},
            "downloadUrl": "https://cdn.frame.io/Slide_1.mp4",
        },
        {
            "id": "id-teaser",
            "name": "00 Teaser.mp4",
            "type": "FILE",
            "fileSize": 1024,
            "media": {"duration": 25.0, "mimeType": "video/mp4"},
            "downloadUrl": "https://cdn.frame.io/00_Teaser.mp4",
        },
        {
            "id": "id-s3",
            "name": "Slide 3.mp4",
            "type": "FILE",
            "fileSize": 2048,
            "media": {"duration": 180.0, "mimeType": "video/mp4"},
            "downloadUrl": "https://cdn.frame.io/Slide_3.mp4",
        },
    ]
    fake_client = _FakeFrameioClient(items)
    monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: fake_client)
    monkeypatch.setattr(fetch, "_drop_if_short", lambda path, used=None, **kw: False)

    dest = tmp_path / "frameio_out"
    dest.mkdir()
    paths = fetch._download_frameio("https://next.frame.io/share/11111111-2222-3333-4444-555555555555", dest, max_items=6)
    names = [p.name for p in paths]

    # Full-length raw videos come first in natural order (Slide 1, 2, 3, 10), then trailers/teasers.
    assert names[:4] == ["Slide 1.mp4", "Slide 2.mp4", "Slide 3.mp4", "Slide 10.mp4"]
    assert set(names[4:]) == {"00 Teaser.mp4", "A Official Trailer.mp4"}
    assert fake_client.download_order[:4] == [
        "https://cdn.frame.io/Slide_1.mp4",
        "https://cdn.frame.io/Slide_2.mp4",
        "https://cdn.frame.io/Slide_3.mp4",
        "https://cdn.frame.io/Slide_10.mp4",
    ]

def test_ts2_underscore_separated_trailer_deprioritized_behind_raw_videos(tmp_path: Path, monkeypatch):
    items = [
        {
            "id": "id-tr",
            "name": "A_Official_Trailer.mp4",
            "type": "FILE",
            "fileSize": 1024,
            "media": {"duration": 95.0, "mimeType": "video/mp4"},
            "downloadUrl": "https://cdn.frame.io/A_Official_Trailer.mp4",
        },
        {
            "id": "id-raw1",
            "name": "Slide 1.mp4",
            "type": "FILE",
            "fileSize": 2048,
            "media": {"duration": 180.0, "mimeType": "video/mp4"},
            "downloadUrl": "https://cdn.frame.io/Slide_1.mp4",
        },
    ]
    fake_client = _FakeFrameioClient(items)
    monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: fake_client)
    monkeypatch.setattr(fetch, "_drop_if_short", lambda path, used=None, **kw: False)
    dest = tmp_path / "frameio_u"
    dest.mkdir()
    paths = fetch._download_frameio("https://next.frame.io/share/11111111-2222-3333-4444-555555555555", dest, max_items=2)
    assert [p.name for p in paths] == ["Slide 1.mp4", "A_Official_Trailer.mp4"]



# ---------------------------------------------------------------------------
# TS3 realistic examples
# ---------------------------------------------------------------------------

def test_ts3_extract_campaign_rules_travis_scott():
    camp = clipster.campaign_from_api(_travis_scott_api_payload(), NOW_ISO)
    rules = compliance.extract_campaign_rules(camp)

    assert set(rules["platforms"]) == {"tiktok", "instagram"}
    assert rules["music_video"] is True
    assert rules["artist"] == "Travis Scott"
    assert rules["song_title"] == "Burn This Shit Down"
    assert rules["full_song_name"] == "Burn This Shit Down - Travis Scott"
    assert rules["focus_segment"] is not None
    assert rules["focus_segment"]["start_s"] == pytest.approx(30.0)
    assert rules["focus_segment"]["end_s"] is None
    assert rules["required_comment"] == {
        "text": "Burn This Shit Down - Travis Scott",
        "like_own": True,
    }
    assert rules["no_foreign_footage"] is True
    assert rules["required_language"] == "en"
    assert rules["official_sound_required"] is True
    assert "tiktok" in rules["official_sounds"]
    assert "instagram" in rules["official_sounds"]
    assert rules["positive_only"] is True
    assert "Travis Scott" in rules["no_negativity_about"]
    # Mixed-case preferred even though the brief wrote "TRAVIS SCOTT".
    assert rules["focus_subject"] == "Travis Scott"
    assert "Burn This Shit Down" in rules["keep_exact"]
    assert "Burn This Shit Down - Travis Scott" in rules["keep_exact"]

    # Deterministic: calling twice yields identical output.
    assert compliance.extract_campaign_rules(camp) == rules


def test_ts3_extract_campaign_rules_playboi_carti_and_kendrick():
    carti = clipster.campaign_from_api(_playboi_carti_api_payload(), NOW_ISO)
    c_rules = compliance.extract_campaign_rules(carti)
    assert c_rules["music_video"] is True
    assert c_rules["artist"] == "Playboi Carti"
    assert c_rules["song_title"] == "Type Shit"
    assert c_rules["full_song_name"] == "Type Shit - Playboi Carti"
    assert c_rules["focus_segment"]["start_s"] == pytest.approx(70.0)
    assert c_rules["focus_segment"]["end_s"] == pytest.approx(125.0)
    assert c_rules["required_comment"] == {"text": "Type Shit - Playboi Carti", "like_own": True}
    assert c_rules["no_foreign_footage"] is True
    assert c_rules["required_language"] == "en"
    assert c_rules["positive_only"] is True
    assert c_rules["focus_subject"] == "Playboi Carti"
    assert "Playboi Carti" in c_rules["no_negativity_about"]
    assert "Type Shit" in c_rules["keep_exact"]

    kdot = clipster.campaign_from_api(_kendrick_api_payload(), NOW_ISO)
    k_rules = compliance.extract_campaign_rules(kdot)
    assert k_rules["music_video"] is True
    assert k_rules["artist"] == "Kendrick Lamar"
    assert k_rules["song_title"] == "Not Like Us"
    assert k_rules["focus_segment"]["start_s"] == pytest.approx(45.0)
    assert k_rules["focus_segment"]["end_s"] is None
    assert k_rules["required_comment"] == {"text": "Not Like Us - Kendrick Lamar", "like_own": False}
    assert k_rules["no_foreign_footage"] is True
    assert k_rules["required_language"] == "en"
    assert k_rules["focus_subject"] == "Kendrick Lamar"
    assert "Not Like Us" in k_rules["keep_exact"]


def test_ts3_no_negativity_about_stops_at_sentence_period_and_newline():
    camp = Campaign(
        id="cmp-noneg-period",
        source="clipster",
        url="https://www.clipster.com/campaigns/cmp-noneg-period",
        title="Burn This Shit Down - Travis Scott",
        kind="music",
        platforms=["tiktok"],
        cpm_by_platform={"tiktok": 2.0},
        min_views=1000,
        max_payout_per_clip=200.0,
        budget_total=5000.0,
        budget_spent=0.0,
        ends_at=None,
        requires_application=False,
        brief_text="No negative text about Travis Scott. Posts with any negativity will be declined.",
        source_footage_urls=[],
    )
    rules = compliance.extract_campaign_rules(camp)
    assert rules["no_negativity_about"] == ["Travis Scott"]


def test_ts3_all_caps_artist_name_without_mixed_case_not_mangled():
    camp = Campaign(
        id="cmp-sza",
        source="clipster",
        url="https://www.clipster.com/campaigns/cmp-sza",
        title="Kill Bill - SZA",
        kind="music",
        platforms=["tiktok"],
        cpm_by_platform={"tiktok": 2.0},
        min_views=1000,
        max_payout_per_clip=200.0,
        budget_total=5000.0,
        budget_spent=0.0,
        ends_at=None,
        requires_application=False,
        brief_text="Content seed the music video. Focus on SZA front and center.",
        source_footage_urls=[],
    )
    rules = compliance.extract_campaign_rules(camp)
    assert rules["focus_subject"] == "SZA"
    assert rules["artist"] == "SZA"


@pytest.mark.parametrize(
    "artist,brief_text",
    [
        ("J. Cole", "No negative text about J. Cole. Posts with any negativity will be declined."),
        ("Dr. Dre", "No negative text about Dr. Dre.\nAll text on screen in English."),
    ],
)
def test_ts3_names_with_periods_stay_whole_at_sentence_end(artist: str, brief_text: str):
    """Names with abbreviation periods like 'J. Cole' and 'Dr. Dre' stay whole at a sentence end."""
    camp = Campaign(
        id=f"cmp-period-{artist.lower().replace(' ', '-').replace('.', '')}",
        source="clipster",
        url="https://www.clipster.com/campaigns/cmp-period",
        title=f"Classic Track - {artist}",
        kind="music",
        platforms=["tiktok"],
        cpm_by_platform={"tiktok": 2.0},
        min_views=1000,
        max_payout_per_clip=200.0,
        budget_total=5000.0,
        budget_spent=0.0,
        ends_at=None,
        requires_application=False,
        brief_text=brief_text,
        source_footage_urls=[],
    )
    rules = compliance.extract_campaign_rules(camp)
    assert rules["no_negativity_about"] == [artist]
    assert rules["focus_subject"] == artist


# ---------------------------------------------------------------------------
# TS4 realistic examples: build_options, build_caption, disclosure.keep_exact_of
# ---------------------------------------------------------------------------

def test_ts4_build_options_and_build_caption_preserve_exact_song_titles(make_env, tmp_path: Path):
    env = make_env()
    for payload, expected_artist, expected_song, expected_start, expected_end in [
        (_travis_scott_api_payload(), "Travis Scott", "Burn This Shit Down", 30.0, None),
        (_playboi_carti_api_payload(), "Playboi Carti", "Type Shit", 70.0, 125.0),
    ]:
        camp = clipster.campaign_from_api(payload, NOW_ISO)
        db.save_campaign(env.conn, camp, status="joined")
        src_path = tmp_path / f"{camp.id}.mp4"
        src_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024)
        source = Source(
            campaign_id=camp.id,
            path=str(src_path),
            sha256="a" * 64,
        )

        opts = clip.build_options(env.conn, env.cfg, camp, source)
        # Must serialize cleanly to --autoclip-config JSON.
        roundtrip = json.loads(json.dumps(opts))

        assert roundtrip["music_video"] is True
        assert roundtrip["track_artist"] == expected_artist
        assert roundtrip["track_song"] == expected_song
        assert roundtrip["focus_start_s"] == pytest.approx(expected_start)
        if expected_end is None:
            assert "focus_end_s" not in roundtrip or roundtrip["focus_end_s"] is None
        else:
            assert roundtrip["focus_end_s"] == pytest.approx(expected_end)
        assert roundtrip["positive_only"] is True
        assert roundtrip["no_foreign_footage"] is True
        assert roundtrip["beat_cut"] is True
        assert roundtrip["preserve_source_fps"] is True
        assert roundtrip["hook_must_contain"] == expected_artist
        assert expected_song in roundtrip["keep_exact"]

        # disclosure.keep_exact_of lists the exact song title.
        kept = disclosure.keep_exact_of(camp, "tiktok")
        assert expected_song in kept

        # build_caption ensures focus_subject appears AND preserves the exact song title unmasked
        # (including strong swears inside the song title) while masking unrelated swears.
        out = clip.build_caption(
            hook=f"{expected_song} goes wild, what the fuck",
            tags=["#music", "#newmusic"],
            campaign=camp,
            platform="tiktok",
            niche="music",
            music=True,
        )
        assert expected_artist in out["caption"]
        assert expected_song in out["caption"]
        assert "Sh*t" not in out["caption"]
        assert "sh*t" not in out["caption"]
        # Unrelated strong swear outside keep_exact is still masked.
        assert "fuck" not in out["caption"].lower()
        assert EM_DASH not in out["caption"]
        assert EM_DASH not in out["title"]


# ---------------------------------------------------------------------------
# TS5 & TS6 realistic examples + unpaid/warmup exception via public functions
# ---------------------------------------------------------------------------

def test_ts5_and_ts6_needs_you_flag_instructions_and_verbatim_titles(make_env):
    env = make_env()
    camp = clipster.campaign_from_api(_travis_scott_api_payload(), NOW_ISO)

    actions = requirements.needs_you_actions(camp, platform="tiktok")
    assert any("official sound" in a.lower() for a in actions)
    assert any("Burn This Shit Down - Travis Scott" in a and "like" in a.lower() for a in actions)

    tt_flag = requirements.needs_you_flag(camp, platform="tiktok")
    ig_flag = requirements.needs_you_flag(camp, platform="instagram")
    assert tt_flag.startswith("needs you: ")
    assert ig_flag.startswith("needs you: ")
    assert tt_flag != ig_flag
    assert "tiktok" in tt_flag.lower() and "instagram" not in tt_flag.lower()
    assert "instagram" in ig_flag.lower() and "tiktok" not in ig_flag.lower()
    assert "attach the official sound" in tt_flag
    assert "Burn This Shit Down - Travis Scott" in tt_flag
    assert "like your own comment" in tt_flag

    tt_manual_reason = approval_policy.clip_manual_reason(env.conn, camp, platform="tiktok")
    ig_manual_reason = approval_policy.clip_manual_reason(env.conn, camp, platform="instagram")
    assert tt_manual_reason == tt_flag
    assert ig_manual_reason == ig_flag
    assert tt_manual_reason != ig_manual_reason

    tt_info = requirements.needs_you_instructions(camp, platform="tiktok")
    assert tt_info["flag"] == tt_flag
    assert any("TikTok" in s and "phone app" in s.lower() for s in tt_info["steps"])
    assert any("https://www.tiktok.com/music/Burn-This-Shit-Down-74419988776655" in s for s in tt_info["steps"])
    assert any("Burn This Shit Down - Travis Scott" in s and "Like" in s for s in tt_info["steps"])

    ig_info = requirements.needs_you_instructions(camp, platform="instagram")
    assert ig_info["flag"] == ig_flag
    assert ig_info["flag"] != tt_info["flag"]
    assert any("Instagram Reels" in s and "phone app" in s.lower() for s in ig_info["steps"])
    assert any("https://www.instagram.com/reels/audio/99112233445566/" in s for s in ig_info["steps"])

    # TS6: zero em dashes and no fabricated desktop web sound-attachment claims.
    all_strings = [tt_flag, ig_flag, tt_manual_reason, ig_manual_reason, *actions, *tt_info["steps"], *ig_info["steps"]]
    for text in all_strings:
        assert EM_DASH not in text
        assert "desktop web can attach" not in text.lower()
        assert "auto-attach official sound" not in text.lower()


@pytest.mark.parametrize("platform", ["instagram", "tiktok", "youtube"])
def test_ts5_reason_names_platform(make_env, platform: str):
    env = make_env()
    camp = clipster.campaign_from_api(_travis_scott_api_payload(), NOW_ISO)
    reason = approval_policy.clip_manual_reason(env.conn, camp, platform=platform)
    assert reason
    assert platform in reason.lower()


@pytest.mark.parametrize("source", ["unpaid", "warmup", "UNPAID", "Warmup"])
def test_ts5_unpaid_and_warmup_never_have_phone_step_public_functions(make_env, source: str):
    """Rule TS5 (47c1ac5): clips without a paying campaign (unpaid or warmup) never have a phone step."""
    env = make_env()
    base = clipster.campaign_from_api(_travis_scott_api_payload(), NOW_ISO)
    camp = Campaign.from_dict({**base.to_dict(), "source": source, "id": f"{source.lower()}-music-1"})
    extra = (
        "Must use the official sound on TikTok and Instagram Reels. "
        "Comment the song name + like your own comment: Burn This Shit Down - Travis Scott"
    )

    for plat in ("", "instagram", "tiktok", "youtube"):
        assert requirements.needs_you_actions(camp, extra, platform=plat) == []
        assert requirements.needs_you_flag(camp, extra, platform=plat) == ""
        info = requirements.needs_you_instructions(camp, extra, platform=plat)
        assert info == {"flag": "", "steps": [], "official_sounds": {}, "required_comment": None}
        assert approval_policy.clip_manual_reason(env.conn, camp, extra, platform=plat) == ""
