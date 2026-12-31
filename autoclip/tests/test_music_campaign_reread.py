"""Re-read mutation tests on a temporary SQLite database.

Verifies requirement 4: reading the same campaign again with a changed rule
(new song title, another focus time, sound no longer required, changed or
removed required comment) replaces the stored rules cleanly and leaves zero
stale values behind in the database, extracted rules, engine options, captions,
or posting gates.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

import pytest

from autoclip import approval_policy, clip, compliance, db, disclosure, post as postmod, requirements
from autoclip.post import browser as post_browser, instagram as ig_mod
from autoclip.post.browser import Outcome
from autoclip.scout import clipster
from autoclip.types import ClipRecord, Source


T0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(hours=3)
T2 = T0 + timedelta(hours=6)


def _api_payload(
    *,
    title: str = "Burn This Shit Down - Travis Scott [CLIPPING]",
    category: str = "CAMPAIGN_CATEGORY_MUSIC",
    description: str = "Content seed the music video for Burn This Shit Down by Travis Scott.",
    focus_line: str = "Use the song from 0:30 onwards.",
    focus_subject_line: str = "Focus on TRAVIS SCOTT front and center.",
    comment_line: str | None = "Comment the song name + like your own comment: Burn This Shit Down - Travis Scott",
    require_sound: bool = True,
    sounds: list[dict[str, Any]] | None = None,
    no_foreign_line: str = "No footage that isn't from the music video.",
) -> dict[str, Any]:
    if sounds is None:
        sounds = (
            [
                {
                    "sound_platform": "TIKTOK",
                    "sound_id": "tt-old-001",
                    "sound_name": "Burn This Shit Down - Travis Scott",
                    "sound_url": "https://www.tiktok.com/music/old-001",
                    "audio_url": "https://cdn.example.com/old_001.mp3",
                },
                {
                    "sound_platform": "INSTAGRAM",
                    "sound_id": "ig-old-001",
                    "sound_name": "Burn This Shit Down - Travis Scott",
                    "sound_url": "https://www.instagram.com/reels/audio/old-001/",
                    "audio_url": "https://cdn.example.com/old_ig_001.mp3",
                },
            ]
            if require_sound
            else []
        )
    guidelines: list[dict[str, str]] = []
    if focus_line:
        guidelines.append({"kind": "DO", "content": focus_line})
    if focus_subject_line:
        guidelines.append({"kind": "DO", "content": focus_subject_line})
    if comment_line:
        guidelines.append({"kind": "DO", "content": comment_line})
    guidelines.append({"kind": "DO", "content": "All text on screen in English."})
    if no_foreign_line:
        guidelines.append({"kind": "DONT", "content": no_foreign_line})
    return {
        "id": "cmp-reread-same-id",
        "slug": "same-campaign-slug",
        "title": title,
        "category": category,
        "status": "ACTIVE",
        "rate_per_one_thousand_views": 2.5,
        "max_earnings": 50000.0,
        "budget_spent": 5000.0,
        "max_earnings_per_submission": 500.0,
        "minimum_views_for_earnings": 5000,
        "minimum_submission_views": 5000,
        "minimum_submission_duration_seconds": 15,
        "minimum_engagement_percentage": 4.0,
        "allowed_platforms": ["INSTAGRAM", "TIKTOK"],
        "require_sound_usage": require_sound,
        "sounds": sounds,
        "description": description,
        "guidelines": guidelines,
        "asset_links": ["https://f.io/sameFolder01"],
        "caption_requirements": {"hashtags": ["#music"], "mentions": []},
        "post_examples": [],
        "geo_rules": {},
        "ends_at": "2027-02-01T00:00:00+00:00",
    }


def test_reread_new_song_title_replaces_stored_rules_completely(make_env, tmp_path: Path):
    env = make_env()
    c1 = clipster.campaign_from_api(_api_payload(), T0.isoformat())
    db.save_campaign(env.conn, c1, status="joined")

    loaded1 = db.get_campaign(env.conn, c1.id)
    assert loaded1 is not None
    r1 = compliance.extract_campaign_rules(loaded1)
    assert r1["song_title"] == "Burn This Shit Down"
    assert r1["required_comment"]["text"] == "Burn This Shit Down - Travis Scott"
    assert "Burn This Shit Down" in r1["keep_exact"]

    # Re-read the SAME campaign id with a brand-new song title and sound links.
    c2 = clipster.campaign_from_api(
        _api_payload(
            title="FE!N - Travis Scott [CLIPPING]",
            description="Content seed the music video for FE!N by Travis Scott.",
            comment_line="Comment the song name + like your own comment: FE!N - Travis Scott",
            sounds=[
                {
                    "sound_platform": "TIKTOK",
                    "sound_id": "tt-new-999",
                    "sound_name": "FE!N - Travis Scott",
                    "sound_url": "https://www.tiktok.com/music/fein-999",
                    "audio_url": "https://cdn.example.com/fein_999.mp3",
                },
            ],
        ),
        T1.isoformat(),
    )
    db.save_campaign(env.conn, c2, status="joined")

    loaded2 = db.get_campaign(env.conn, c1.id)
    assert loaded2 is not None
    raw_json = loaded2.to_json()
    assert "Burn This Shit Down" not in raw_json
    assert "tt-old-001" not in raw_json
    assert "ig-old-001" not in raw_json
    assert "instagram" not in (loaded2.score_factors.get("official_sounds") or {})
    assert loaded2.score_factors["official_sounds"]["tiktok"]["sound_id"] == "tt-new-999"

    r2 = compliance.extract_campaign_rules(loaded2)
    assert r2["song_title"] == "FE!N"
    assert r2["full_song_name"] == "FE!N - Travis Scott"
    assert r2["required_comment"] == {"text": "FE!N - Travis Scott", "like_own": True}
    assert "FE!N" in r2["keep_exact"]
    assert all("Burn This Shit Down" not in x for x in r2["keep_exact"])

    # Engine options, caption keep_exact, and needs_you flag carry zero old song title.
    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)
    src = Source(campaign_id=loaded2.id, path=str(src_mp4), sha256="d" * 64)
    opts = clip.build_options(env.conn, env.cfg, loaded2, src)
    assert opts["track_song"] == "FE!N"
    assert "Burn This Shit Down" not in json.dumps(opts)
    assert "FE!N" in disclosure.keep_exact_of(loaded2, "tiktok")
    assert "Burn This Shit Down" not in disclosure.keep_exact_of(loaded2, "tiktok")

    flag2 = requirements.needs_you_flag(loaded2, platform="tiktok")
    assert "FE!N - Travis Scott" in flag2
    assert "Burn This Shit Down" not in flag2


def test_reread_another_focus_time_replaces_old_start_and_end(make_env, tmp_path: Path):
    env = make_env()
    c1 = clipster.campaign_from_api(_api_payload(focus_line="Use the song from 0:30 onwards."), T0.isoformat())
    db.save_campaign(env.conn, c1, status="joined")

    src_mp4 = tmp_path / "src_focus.mp4"
    src_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)
    src = Source(campaign_id=c1.id, path=str(src_mp4), sha256="e" * 64)

    loaded1 = db.get_campaign(env.conn, c1.id)
    assert loaded1 is not None
    r1 = compliance.extract_campaign_rules(loaded1)
    assert r1["focus_segment"]["start_s"] == pytest.approx(30.0)
    assert r1["focus_segment"]["end_s"] is None
    opts1 = clip.build_options(env.conn, env.cfg, loaded1, src)
    assert opts1["focus_start_s"] == pytest.approx(30.0)
    assert "focus_end_s" not in opts1

    # Re-read 1: change focus time to a bounded range 1:20 to 2:10 (80s..130s).
    c2 = clipster.campaign_from_api(_api_payload(focus_line="Use the song from 1:20 to 2:10."), T1.isoformat())
    db.save_campaign(env.conn, c2, status="joined")
    loaded2 = db.get_campaign(env.conn, c1.id)
    assert loaded2 is not None
    assert "0:30" not in loaded2.to_json()
    r2 = compliance.extract_campaign_rules(loaded2)
    assert r2["focus_segment"]["start_s"] == pytest.approx(80.0)
    assert r2["focus_segment"]["end_s"] == pytest.approx(130.0)
    opts2 = clip.build_options(env.conn, env.cfg, loaded2, src)
    assert opts2["focus_start_s"] == pytest.approx(80.0)
    assert opts2["focus_end_s"] == pytest.approx(130.0)

    # Re-read 2: remove focus time completely; neither 30s nor 80s..130s stays.
    c3 = clipster.campaign_from_api(_api_payload(focus_line="Pick the most exciting visual cuts."), T2.isoformat())
    db.save_campaign(env.conn, c3, status="joined")
    loaded3 = db.get_campaign(env.conn, c1.id)
    assert loaded3 is not None
    assert "1:20" not in loaded3.to_json()
    assert "2:10" not in loaded3.to_json()
    r3 = compliance.extract_campaign_rules(loaded3)
    assert r3["focus_segment"] is None
    opts3 = clip.build_options(env.conn, env.cfg, loaded3, src)
    assert "focus_start_s" not in opts3
    assert "focus_end_s" not in opts3


def test_reread_sound_and_comment_no_longer_required_clears_hold_and_old_sounds(
    make_env, tmp_path: Path, monkeypatch,
):
    env = make_env(accounts=[
        {"id": "ig1", "platform": "instagram", "handle": "reread_ig", "niche": "music", "created_at": (T0 - timedelta(days=20)).isoformat()},
    ])
    c1 = clipster.campaign_from_api(_api_payload(), T0.isoformat())
    db.save_campaign(env.conn, c1, status="joined")

    loaded1 = db.get_campaign(env.conn, c1.id)
    assert loaded1 is not None
    assert loaded1.must_use_provided_sound is True
    assert loaded1.score_factors.get("official_sounds")
    assert approval_policy.clip_manual_reason(env.conn, loaded1, platform="instagram").startswith("needs you: ")

    # Re-read with sound no longer required, no sounds, no comment requirement, and non-music clipping brief.
    c2 = clipster.campaign_from_api(
        _api_payload(
            title="Travis Scott Tour Interview Highlights",
            category="CAMPAIGN_CATEGORY_CLIPPING",
            description="Clip the best interview stories from the tour documentary.",
            focus_line="Keep clips punchy and clear.",
            focus_subject_line="Focus on Travis Scott front and center.",
            comment_line=None,
            require_sound=False,
            sounds=[],
            no_foreign_line="No watermarks.",
        ),
        T1.isoformat(),
    )
    db.save_campaign(env.conn, c2, status="joined")

    loaded2 = db.get_campaign(env.conn, c1.id)
    assert loaded2 is not None
    assert loaded2.must_use_provided_sound is False
    assert not loaded2.score_factors.get("official_sounds")
    assert "tt-old-001" not in loaded2.to_json()
    assert "ig-old-001" not in loaded2.to_json()
    assert "Burn This Shit Down" not in loaded2.to_json()

    r2 = compliance.extract_campaign_rules(loaded2)
    assert r2["official_sound_required"] is False
    assert r2["official_sounds"] == {}
    assert r2["required_comment"] is None
    assert requirements.needs_you_actions(loaded2, platform="instagram") == []
    assert requirements.needs_you_flag(loaded2, platform="instagram") == ""
    assert approval_policy.clip_manual_reason(env.conn, loaded2, platform="instagram") == ""

    # Posting path is no longer held for phone steps.
    vid = tmp_path / "reread_unheld.mp4"
    vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"unheld" + b"\x00" * 4096)
    db.save_clip(
        env.conn,
        ClipRecord(
            id="clip-reread-unheld",
            campaign_id=loaded2.id,
            source_sha256="f" * 64,
            path=str(vid),
            duration_s=20.0,
            caption_text="Travis Scott tour story.",
            hashtags=["#music"],
            title="Travis Scott tour story",
            score=0.9,
        ),
        status="ready",
    )

    uploaded = []

    @contextmanager
    def _locks(home, acct_id):
        yield

    @contextmanager
    def _open_prof(profile_dir, proxy=None, cfg=None):
        yield object(), object()

    @contextmanager
    def _id_ctx(stored, save_cb):
        yield

    def _fake_ig_upload(ctx, page, **kw):
        uploaded.append(kw)
        if kw.get("mark_unknown"):
            kw["mark_unknown"]()
        return Outcome(post_url="https://www.instagram.com/reel/UNHELD1/", post_id="UNHELD1", notes=[])

    monkeypatch.setattr(post_browser, "browser_locks", _locks)
    monkeypatch.setattr(post_browser, "open_profile", _open_prof)
    monkeypatch.setattr(ig_mod, "account_identity", _id_ctx)
    monkeypatch.setattr(ig_mod, "upload_reel", _fake_ig_upload)
    monkeypatch.setattr(postmod, "public_check_detail", lambda url: (True, "ok"))

    res = postmod.post(env.cfg, "instagram", "ig1", vid, "Travis Scott tour story.", ["#music"], None, "clip-reread-unheld:ig1")
    assert res.status == "published", f"Should not be held after sound & comment removed: {res}"
    assert len(uploaded) == 1


def test_reread_music_video_campaign_sound_no_longer_required_releases_hold(make_env):
    env = make_env()
    c1 = clipster.campaign_from_api(_api_payload(), T0.isoformat())
    db.save_campaign(env.conn, c1, status="joined")

    # Re-read the SAME music video campaign with sound and comment NO LONGER required.
    c2 = clipster.campaign_from_api(
        _api_payload(
            description="Content seed the music video for Burn This Shit Down by Travis Scott.",
            comment_line=None,
            require_sound=False,
            sounds=[],
        ),
        T1.isoformat(),
    )
    db.save_campaign(env.conn, c2, status="joined")

    loaded = db.get_campaign(env.conn, c1.id)
    assert loaded is not None
    assert loaded.must_use_provided_sound is False
    assert not loaded.score_factors.get("official_sounds")
    rules = compliance.extract_campaign_rules(loaded)
    assert rules["official_sound_required"] is False
    assert rules["required_comment"] is None

    # Since neither official sound nor required comment is required anymore, there must be NO phone step!
    assert requirements.needs_you_actions(loaded, platform="tiktok") == []
    assert requirements.needs_you_flag(loaded, platform="tiktok") == ""
    assert approval_policy.clip_manual_reason(env.conn, loaded, platform="tiktok") == ""
