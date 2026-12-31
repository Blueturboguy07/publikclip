"""Flow tests on a temporary SQLite database for rules TS4, TS5, TS6, and AQ/CB integration.

Verifies:
1. A music campaign with a phone step (official sound and/or required comment)
   never gets posted by itself on any platform (instagram, tiktok, youtube).
2. The refusal reason names every missing step (and tests platform naming).
3. The hold persists across a simulated restart (closing and reopening the DB)
   and across re-reading and re-saving the campaign.
4. A paying campaign without phone steps is NOT held for that reason.
5. Clips without a paying campaign (source 'unpaid' or 'warmup') are NEVER held
   as phone-step clips through the posting path, even with music/sound/comment text.
6. approvals marks phone-step cards manual=True, refuses auto-approval, and
   clip.run records needs_you and machine_rules in .evidence.json.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from autoclip import appbridge, approval_policy, approvals, clip, clipsterbrief, compliance, config, db, loop, post as postmod, requirements, rulelinks
from autoclip.post import browser as post_browser, instagram as ig_mod, tiktok as tt_mod, youtube as yt_mod
from autoclip.post.browser import Outcome
from autoclip.scout import clipster
from autoclip.types import Campaign, ClipRecord, Source


NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
NOW_ISO = NOW.isoformat()
EM_DASH = "\u2014"


def _accounts() -> list[dict[str, Any]]:
    created = (NOW - timedelta(days=30)).isoformat()
    return [
        {
            "id": "ig1",
            "platform": "instagram",
            "handle": "music_ig_acct",
            "niche": "music",
            "created_at": created,
        },
        {
            "id": "tt1",
            "platform": "tiktok",
            "handle": "music_tt_acct",
            "niche": "music",
            "created_at": created,
        },
        {
            "id": "yt1",
            "platform": "youtube",
            "handle": "music_yt_acct",
            "channel_id": "UCmusicFlowTest0001",
            "niche": "music",
            "created_at": created,
        },
    ]


def _travis_api_payload(**over: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": "cmp-flow-travis-1",
        "slug": "travis-scott-burn-this-shit-down",
        "title": "Burn This Shit Down - Travis Scott [CLIPPING]",
        "category": "CAMPAIGN_CATEGORY_MUSIC",
        "status": "ACTIVE",
        "rate_per_one_thousand_views": 2.5,
        "max_earnings": 50000.0,
        "budget_spent": 5000.0,
        "max_earnings_per_submission": 500.0,
        "minimum_views_for_earnings": 5000,
        "minimum_submission_views": 5000,
        "minimum_submission_duration_seconds": 15,
        "minimum_engagement_percentage": 4.0,
        "allowed_platforms": ["INSTAGRAM", "TIKTOK", "YOUTUBE"],
        "require_sound_usage": True,
        "sounds": [
            {
                "sound_platform": "TIKTOK",
                "sound_id": "tt-74419988",
                "sound_name": "Burn This Shit Down - Travis Scott",
                "sound_url": "https://www.tiktok.com/music/Burn-This-Shit-Down-74419988",
                "audio_url": "https://cdn.example.com/audio/travis_btsd.mp3",
            },
            {
                "sound_platform": "INSTAGRAM",
                "sound_id": "ig-99112233",
                "sound_name": "Burn This Shit Down - Travis Scott",
                "sound_url": "https://www.instagram.com/reels/audio/99112233/",
                "audio_url": "https://cdn.example.com/audio/travis_btsd_ig.mp3",
            },
        ],
        "description": "Content seed the music video for Burn This Shit Down by Travis Scott.",
        "guidelines": [
            {"kind": "DO", "content": "Use the song from 0:30 onwards."},
            {"kind": "DO", "content": "Focus on TRAVIS SCOTT front and center."},
            {"kind": "DO", "content": "Comment the song name + like your own comment: Burn This Shit Down - Travis Scott"},
            {"kind": "DO", "content": "All text on screen in English."},
            {"kind": "DONT", "content": "No footage that isn't from the music video."},
            {"kind": "DONT", "content": "No negative text about Travis Scott or the music video."},
        ],
        "asset_links": ["https://f.io/travisFlow01"],
        "caption_requirements": {"hashtags": ["#TravisScott"], "mentions": ["@travisscott"]},
        "post_examples": [],
        "geo_rules": {},
        "ends_at": "2027-01-30T00:00:00+00:00",
    }
    raw.update(over)
    return raw


def _make_video(tmp_path: Path, name: str, tag: bytes = b"v1") -> Path:
    p = tmp_path / name
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + tag + b"\x00" * 4096)
    return p


def _seed_clip(conn, camp: Campaign, video_path: Path, clip_id: str, caption: str = "Travis Scott - Burn This Shit Down.") -> ClipRecord:
    db.save_campaign(conn, camp, status="joined")
    rec = ClipRecord(
        id=clip_id,
        campaign_id=camp.id,
        source_sha256="c" * 64,
        path=str(video_path),
        duration_s=24.0,
        caption_text=caption,
        hashtags=["#TravisScott"],
        title="Travis Scott - Burn This Shit Down",
        score=0.9,
    )
    db.save_clip(conn, rec, status="ready")
    return rec


def _install_recording_uploaders(monkeypatch) -> dict[str, list[dict[str, Any]]]:
    """Replace browser open and all three platform uploaders with offline spies."""
    calls: dict[str, list[dict[str, Any]]] = {"browser": [], "instagram": [], "tiktok": [], "youtube": []}

    @contextmanager
    def _fake_locks(home, acct_id):
        yield

    @contextmanager
    def _fake_open_profile(profile_dir, proxy=None, cfg=None):
        calls["browser"].append({"profile_dir": str(profile_dir)})
        yield object(), object()

    @contextmanager
    def _fake_ig_identity(stored, save_cb):
        yield

    def _fake_ig_upload(ctx, page, **kw):
        calls["instagram"].append(kw)
        if kw.get("mark_unknown"):
            kw["mark_unknown"]()
        return Outcome(post_url="https://www.instagram.com/reel/FAKE123/", post_id="FAKE123", notes=[])

    def _fake_tt_upload(ctx, page, **kw):
        calls["tiktok"].append(kw)
        if kw.get("mark_unknown"):
            kw["mark_unknown"]()
        return Outcome(post_url="https://www.tiktok.com/@music_tt_acct/video/999", post_id="999", notes=[])

    def _fake_yt_upload(ctx, page, **kw):
        calls["youtube"].append(kw)
        if kw.get("mark_unknown"):
            kw["mark_unknown"]()
        return Outcome(post_url="https://www.youtube.com/shorts/FAKEYT1", post_id="FAKEYT1", notes=[])

    monkeypatch.setattr(post_browser, "browser_locks", _fake_locks)
    monkeypatch.setattr(post_browser, "open_profile", _fake_open_profile)
    monkeypatch.setattr(ig_mod, "account_identity", _fake_ig_identity)
    monkeypatch.setattr(ig_mod, "upload_reel", _fake_ig_upload)
    monkeypatch.setattr(tt_mod, "upload_video", _fake_tt_upload)
    monkeypatch.setattr(yt_mod, "upload_short", _fake_yt_upload)
    monkeypatch.setattr(postmod, "public_check_detail", lambda url: (True, "ok"))
    monkeypatch.setattr(yt_mod, "check_short", lambda post_id: True)
    return calls


# ---------------------------------------------------------------------------
# Flow 1: Phone-step music campaign NEVER auto-posts on ANY platform,
# names every missing step, and stays held after restart & re-read.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("platform,acct_id", [("instagram", "ig1"), ("tiktok", "tt1"), ("youtube", "yt1")])
def test_flow_phone_step_campaign_never_auto_posts_survives_restart_and_reread(
    make_env, tmp_path: Path, monkeypatch, platform: str, acct_id: str,
):
    env = make_env(accounts=_accounts())
    calls = _install_recording_uploaders(monkeypatch)

    camp = clipster.campaign_from_api(_travis_api_payload(), NOW_ISO)
    vid = _make_video(tmp_path, f"travis_{platform}.mp4", tag=platform.encode())
    clip_id = f"clip-travis-{platform}"
    _seed_clip(env.conn, camp, vid, clip_id)

    key = f"{clip_id}:{acct_id}"
    res1 = postmod.post(
        env.cfg,
        platform,
        acct_id,
        vid,
        caption="Travis Scott - Burn This Shit Down.",
        hashtags=["#TravisScott"],
        cover_path=None,
        idempotency_key=key,
    )
    assert res1.status == "failed_safe"
    assert res1.error is not None
    assert res1.error.startswith("needs you: ")
    # Reason names EVERY missing step: official sound + required comment + like own comment.
    assert "attach the official sound" in res1.error
    assert "Burn This Shit Down - Travis Scott" in res1.error
    assert "like your own comment" in res1.error
    assert EM_DASH not in res1.error
    assert calls["browser"] == []
    assert calls[platform] == []
    assert env.conn.execute("SELECT COUNT(*) FROM posts WHERE status='published'").fetchone()[0] == 0

    # Simulate a full restart: close connection, reload Config from disk, reconnect to the same DB.
    env.conn.close()
    fresh_cfg = config.load(home=env.home)
    fresh_conn = db.connect(fresh_cfg)
    try:
        res_restart = postmod.post(
            fresh_cfg,
            platform,
            acct_id,
            vid,
            caption="Travis Scott - Burn This Shit Down.",
            hashtags=["#TravisScott"],
            cover_path=None,
            idempotency_key=key,
        )
        assert res_restart.status == "failed_safe"
        assert "attach the official sound" in (res_restart.error or "")
        assert "Burn This Shit Down - Travis Scott" in (res_restart.error or "")
        assert calls["browser"] == []
        assert calls[platform] == []

        # Re-read the campaign from the marketplace API and save it again into the DB.
        reread_camp = clipster.campaign_from_api(
            _travis_api_payload(budget_spent=15000.0),
            (NOW + timedelta(hours=2)).isoformat(),
        )
        db.save_campaign(fresh_conn, reread_camp, status="joined")

        res_reread = postmod.post(
            fresh_cfg,
            platform,
            acct_id,
            vid,
            caption="Travis Scott - Burn This Shit Down.",
            hashtags=["#TravisScott"],
            cover_path=None,
            idempotency_key=key,
        )
        assert res_reread.status == "failed_safe"
        assert "attach the official sound" in (res_reread.error or "")
        assert "Burn This Shit Down - Travis Scott" in (res_reread.error or "")
        assert calls["browser"] == []
        assert calls[platform] == []
        assert fresh_conn.execute("SELECT COUNT(*) FROM posts WHERE status='published'").fetchone()[0] == 0
    finally:
        fresh_conn.close()


@pytest.mark.parametrize("platform,acct_id", [("instagram", "ig1"), ("tiktok", "tt1"), ("youtube", "yt1")])
def test_flow_phone_step_post_refusal_reason_names_platform(
    make_env, tmp_path: Path, monkeypatch, platform: str, acct_id: str,
):
    env = make_env(accounts=_accounts())
    _install_recording_uploaders(monkeypatch)
    camp = clipster.campaign_from_api(_travis_api_payload(), NOW_ISO)
    vid = _make_video(tmp_path, f"travis_plat_{platform}.mp4", tag=platform.encode())
    clip_id = f"clip-plat-{platform}"
    _seed_clip(env.conn, camp, vid, clip_id)

    res = postmod.post(
        env.cfg,
        platform,
        acct_id,
        vid,
        caption="Travis Scott - Burn This Shit Down.",
        hashtags=["#TravisScott"],
        cover_path=None,
        idempotency_key=f"{clip_id}:{acct_id}",
    )
    assert res.status == "failed_safe"
    assert res.error is not None
    assert platform in res.error.lower()


def test_flow_comment_only_and_sound_only_refusal_reasons_match_exact_missing_steps(
    make_env, tmp_path: Path, monkeypatch,
):
    """Reason names only the steps actually missing (no spurious sound step when only comment is required, etc.)."""
    env = make_env(accounts=_accounts())
    calls = _install_recording_uploaders(monkeypatch)

    # 1. Required comment ONLY (non-music campaign, no official sound required).
    comment_only = Campaign(
        id="cmp-comment-only",
        source="contentrewards",
        url="https://contentrewards.example/c/cmp-comment-only",
        title="Not Like Us - Kendrick Lamar",
        kind="clipping",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 2.0},
        min_views=1000,
        max_payout_per_clip=200.0,
        budget_total=5000.0,
        budget_spent=500.0,
        ends_at="2027-02-01T00:00:00+00:00",
        requires_application=False,
        brief_text="Comment the song name + like your own comment: Not Like Us - Kendrick Lamar",
        source_footage_urls=["https://example.com/v.mp4"],
        must_use_provided_sound=False,
    )
    v1 = _make_video(tmp_path, "comment_only.mp4", tag=b"c1")
    _seed_clip(env.conn, comment_only, v1, "clip-comment-only")
    res1 = postmod.post(env.cfg, "instagram", "ig1", v1, "Caption", ["#music"], None, "clip-comment-only:ig1")
    assert res1.status == "failed_safe"
    assert "Not Like Us - Kendrick Lamar" in (res1.error or "")
    assert "like your own comment" in (res1.error or "")
    assert "official sound" not in (res1.error or "")

    # 2. Official sound ONLY (no required comment).
    sound_only = Campaign(
        id="cmp-sound-only",
        source="contentrewards",
        url="https://contentrewards.example/c/cmp-sound-only",
        title="FE!N - Travis Scott",
        kind="music",
        platforms=["tiktok"],
        cpm_by_platform={"tiktok": 2.0},
        min_views=1000,
        max_payout_per_clip=200.0,
        budget_total=5000.0,
        budget_spent=500.0,
        ends_at="2027-02-01T00:00:00+00:00",
        requires_application=False,
        brief_text="Content seed the music video using the official sound on TikTok.",
        source_footage_urls=["https://example.com/v2.mp4"],
        must_use_provided_sound=True,
        score_factors={"official_sounds": {"tiktok": {"sound_url": "https://www.tiktok.com/music/fein-1"}}},
    )
    v2 = _make_video(tmp_path, "sound_only.mp4", tag=b"s2")
    _seed_clip(env.conn, sound_only, v2, "clip-sound-only")
    res2 = postmod.post(env.cfg, "tiktok", "tt1", v2, "Caption", ["#music"], None, "clip-sound-only:tt1")
    assert res2.status == "failed_safe"
    assert "attach the official sound" in (res2.error or "")
    assert "comment" not in (res2.error or "")
    assert calls["browser"] == []


# ---------------------------------------------------------------------------
# Flow 2: Campaign WITHOUT phone steps is NOT held for that reason.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("platform,acct_id", [("instagram", "ig1"), ("tiktok", "tt1"), ("youtube", "yt1")])
def test_flow_campaign_without_phone_steps_is_not_held_and_posts(
    make_env, tmp_path: Path, monkeypatch, platform: str, acct_id: str,
):
    env = make_env(accounts=_accounts())
    calls = _install_recording_uploaders(monkeypatch)

    clean_camp = Campaign(
        id=f"cmp-clean-{platform}",
        source="contentrewards",
        url=f"https://contentrewards.example/c/cmp-clean-{platform}",
        title="Studio Podcast Highlights",
        kind="clipping",
        platforms=[platform],
        cpm_by_platform={platform: 3.0},
        min_views=1000,
        max_payout_per_clip=200.0,
        budget_total=10000.0,
        budget_spent=1000.0,
        ends_at="2027-02-01T00:00:00+00:00",
        requires_application=False,
        brief_text="Clip the funniest studio stories and add clear captions.",
        source_footage_urls=["https://example.com/podcast.mp4"],
        must_use_provided_sound=False,
    )
    vid = _make_video(tmp_path, f"clean_{platform}.mp4", tag=f"clean-{platform}".encode())
    clip_id = f"clip-clean-{platform}"
    _seed_clip(env.conn, clean_camp, vid, clip_id, caption="Funny studio story from the podcast.")

    assert requirements.needs_you_flag(clean_camp, platform=platform) == ""
    assert approval_policy.clip_manual_reason(env.conn, clean_camp, platform=platform) == ""

    res = postmod.post(
        env.cfg,
        platform,
        acct_id,
        vid,
        caption="Funny studio story from the podcast.",
        hashtags=["#podcast"],
        cover_path=None,
        idempotency_key=f"{clip_id}:{acct_id}",
    )
    assert res.status == "published", f"Unexpected hold/failure: {res}"
    assert len(calls[platform]) == 1


# ---------------------------------------------------------------------------
# Flow 3: Unpaid and warmup clips NEVER get held for phone steps in posting path
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("source", ["unpaid", "warmup"])
@pytest.mark.parametrize("platform,acct_id", [("instagram", "ig1"), ("tiktok", "tt1"), ("youtube", "yt1")])
def test_flow_unpaid_and_warmup_never_held_in_posting_path(
    make_env, tmp_path: Path, monkeypatch, source: str, platform: str, acct_id: str,
):
    """Rule TS5 (47c1ac5): unpaid and warmup clips bypass phone-step holds through post.post()."""
    env = make_env(accounts=_accounts())
    calls = _install_recording_uploaders(monkeypatch)

    # Even when the synthetic campaign carries music kind + sound + comment text,
    # source='unpaid' or source='warmup' must never produce a phone step or block posting.
    base = clipster.campaign_from_api(_travis_api_payload(), NOW_ISO)
    camp = Campaign.from_dict({**base.to_dict(), "id": f"{source}-camp-{platform}", "source": source})
    vid = _make_video(tmp_path, f"{source}_{platform}.mp4", tag=f"{source}-{platform}".encode())
    clip_id = f"clip-{source}-{platform}"
    _seed_clip(env.conn, camp, vid, clip_id, caption="Burn This Shit Down clip.")

    assert requirements.needs_you_actions(camp, platform=platform) == []
    assert requirements.needs_you_flag(camp, platform=platform) == ""
    assert approval_policy.clip_manual_reason(env.conn, camp, platform=platform) == ""

    res = postmod.post(
        env.cfg,
        platform,
        acct_id,
        vid,
        caption="Burn This Shit Down clip.",
        hashtags=["#music"],
        cover_path=None,
        idempotency_key=f"{clip_id}:{acct_id}",
    )
    assert res.status == "published", f"{source} clip on {platform} should not be held: {res}"
    assert len(calls[platform]) == 1


# ---------------------------------------------------------------------------
# Flow 4: approvals card manual=True, refuse auto-approval, manual_post hand-off,
# unfair-rules engagement refusal, broken-rule refusal, loop account check,
# and brief checklist sound-row status.
# ---------------------------------------------------------------------------

def _seed_rule_readings(conn, camp: Campaign, *, include_folder: bool = True) -> None:
    entries: dict[str, Any] = {
        clipsterbrief.GENERAL_RULES: {
            "status": "ok",
            "strict": True,
            "text": "General campaign rules.",
            "fetched_at": NOW_ISO,
        },
    }
    if include_folder:
        for url in camp.source_footage_urls:
            entries[url] = {
                "status": "ok",
                "strict": True,
                "text": "",
                "fetched_at": NOW_ISO,
                "folder_media": "video",
            }
    db.kv_set(conn, rulelinks._key(camp.id), json.dumps(entries))


def _seed_clipster_review_clip(
    env,
    tmp_path: Path,
    camp: Campaign,
    clip_id: str,
    *,
    video_name: str,
    acct_id: str = "tt1",
    caption: str = "Travis Scott - Burn This Shit Down. @travisscott #TravisScott #ad",
    write_evidence: bool = True,
    include_folder: bool = True,
) -> tuple[ClipRecord, Path, dict[str, Any]]:
    vid = _make_video(tmp_path, video_name, tag=clip_id.encode())
    rec = _seed_clip(env.conn, camp, vid, clip_id, caption=caption)
    _seed_rule_readings(env.conn, camp, include_folder=include_folder)
    if write_evidence:
        rules = loop._extra_rules(env.conn, camp)
        ev = {
            "clipster_brief_revision": clipsterbrief.revision(camp, rules),
            "clip_sha256": approvals.file_sha256(vid),
        }
        vid.with_suffix(".evidence.json").write_text(json.dumps(ev), encoding="utf-8")
    env.conn.execute(
        "INSERT INTO clip_reviews(clip_id, account_id, expires_at) VALUES(?, ?, ?)",
        (clip_id, acct_id, (NOW + timedelta(hours=48)).isoformat()),
    )
    env.conn.commit()
    cards = approvals.listing(env.conn, env.cfg, NOW)["clips"]
    card = next(c for c in cards if c["id"] == clip_id)
    return rec, vid, card


def test_flow_approvals_marks_phone_step_manual_and_refuses_auto_approve(make_env, tmp_path: Path):
    env = make_env(accounts=_accounts())
    camp = clipster.campaign_from_api(_travis_api_payload(minimum_engagement_percentage=0), NOW_ISO)
    clip_id = "clip-review-travis"
    _, _, card = _seed_clipster_review_clip(env, tmp_path, camp, clip_id, video_name="travis_review.mp4")

    assert card["manual"] is True
    assert card["needs_you"] is not None
    assert card["needs_you"].startswith("needs you: ")
    assert "tiktok" in card["needs_you"].lower()
    assert "attach the official sound" in card["needs_you"]
    assert "Burn This Shit Down - Travis Scott" in card["needs_you"]
    assert card["manual_steps"]

    # Desktop auto-post approval must refuse phone-step clips with the platform-specific needs-you flag.
    with pytest.raises(ValueError, match=r"needs you:.*TikTok"):
        approvals.approve(env.conn, env.cfg, NOW, clip_id, card["revision"])

    row_after = env.conn.execute("SELECT state FROM clip_reviews WHERE clip_id=?", (clip_id,)).fetchone()
    assert row_after["state"] == "waiting"


def test_flow_approvals_manual_post_returns_checklist_for_clipster_music_campaign(make_env, tmp_path: Path):
    """TS5: manual_post returns phone steps under 'manual_steps' for a clean music campaign without engagement minimum."""
    env = make_env(accounts=_accounts())
    camp = clipster.campaign_from_api(_travis_api_payload(minimum_engagement_percentage=0), NOW_ISO)
    clip_id = "clip-manual-post-travis"
    _, _, card = _seed_clipster_review_clip(env, tmp_path, camp, clip_id, video_name="travis_manual_post.mp4")

    bundle = approvals.manual_post(env.conn, env.cfg, NOW, clip_id, card["revision"])
    assert bundle["needs_you"].startswith("needs you: ")
    assert "tiktok" in bundle["needs_you"].lower()
    assert bundle["manual_steps"]
    assert any("TikTok" in s and "phone app" in s.lower() for s in bundle["manual_steps"])
    assert any("Burn This Shit Down - Travis Scott" in s for s in bundle["manual_steps"])
    assert EM_DASH not in json.dumps(bundle)


def test_flow_manual_post_refused_with_unfair_rules_for_four_percent_engagement_minimum(make_env, tmp_path: Path):
    """A campaign carrying the 4 percent engagement minimum is still refused with the unfair-rules reason."""
    env = make_env(accounts=_accounts())
    camp = clipster.campaign_from_api(_travis_api_payload(minimum_engagement_percentage=4.0), NOW_ISO)
    clip_id = "clip-unfair-eng-4pct"
    _, _, card = _seed_clipster_review_clip(env, tmp_path, camp, clip_id, video_name="travis_unfair_eng.mp4")

    with pytest.raises(ValueError, match=r"unfair rules:.*engagement_minimum"):
        approvals.manual_post(env.conn, env.cfg, NOW, clip_id, card["revision"])


def test_flow_required_sound_alone_allows_handoff_while_other_broken_rule_refuses(make_env, tmp_path: Path):
    """Required sound alone never refuses manual_post hand-off, while another broken rule does refuse it."""
    env = make_env(accounts=_accounts())

    # 1. Sound-only Clipster music campaign (no engagement minimum, no other broken rule): hand-off succeeds.
    clean_sound_camp = clipster.campaign_from_api(
        _travis_api_payload(
            id="cmp-sound-only-handoff",
            minimum_engagement_percentage=0,
            guidelines=[
                {"kind": "DO", "content": "Use the song from 0:30 onwards."},
                {"kind": "DO", "content": "Focus on TRAVIS SCOTT front and center."},
                {"kind": "DO", "content": "All text on screen in English."},
            ],
        ),
        NOW_ISO,
    )
    _, _, clean_card = _seed_clipster_review_clip(
        env, tmp_path, clean_sound_camp, "clip-sound-only-ok", video_name="sound_only_ok.mp4",
    )
    bundle = approvals.manual_post(env.conn, env.cfg, NOW, "clip-sound-only-ok", clean_card["revision"])
    assert bundle["needs_you"].startswith("needs you: attach the official sound")
    assert bundle["manual_steps"]
    assert any("TikTok" in s for s in bundle["manual_steps"])

    # 2. Same sound-required campaign PLUS another broken rule (cannot submit): hand-off is refused.
    broken_camp = Campaign.from_dict({**clean_sound_camp.to_dict(), "id": "cmp-sound-plus-broken", "can_submit": False})
    _, _, broken_card = _seed_clipster_review_clip(
        env, tmp_path, broken_camp, "clip-sound-plus-broken", video_name="sound_plus_broken.mp4",
    )
    with pytest.raises(ValueError, match="cannot_submit"):
        approvals.manual_post(env.conn, env.cfg, NOW, "clip-sound-plus-broken", broken_card["revision"])


def test_flow_loop_account_check_still_reports_must_use_provided_sound(make_env, tmp_path: Path):
    """Even though manual_post allows sound hand-off, the loop's account check still reports must_use_provided_sound."""
    env = make_env(accounts=_accounts())
    camp = clipster.campaign_from_api(_travis_api_payload(minimum_engagement_percentage=0), NOW_ISO)
    rec, vid, _ = _seed_clipster_review_clip(env, tmp_path, camp, "clip-loop-check-sound", video_name="loop_check.mp4")
    acct = env.cfg.account("tt1")
    assert acct is not None

    brief = loop.with_rules(env.conn, camp, acct.platform)
    rules = loop._extra_rules(env.conn, brief)
    text, tags, title = loop._post_text(env.conn, rec, brief, acct.platform, acct.niche)

    camp_problems, clip_problems = loop.last_check(env.conn, acct, rec, brief, text, tags, title)
    assert "must_use_provided_sound" in camp_problems
    assert clip_problems == []

    direct = compliance.check_campaign_for_account(
        brief, acct, compliance.get_account_followers(env.conn, acct),
        rules_text=rules, conn=env.conn, clip_evidence=loop._stored_evidence(rec), clip_path=rec.path,
    )
    assert "must_use_provided_sound" in direct


def test_flow_brief_checklist_shows_sound_row_as_check_never_stop(make_env):
    """Brief checklist marks the required sound row as something to check (person/will_check), never as a stop."""
    env = make_env(accounts=_accounts())
    camp = clipster.campaign_from_api(_travis_api_payload(minimum_engagement_percentage=0), NOW_ISO)
    db.save_campaign(env.conn, camp, status="joined")
    _seed_rule_readings(env.conn, camp, include_folder=True)

    rows = loop.campaign_checklist(env.conn, camp)
    sound_rows = [r for r in rows if r.get("kind") == "sound"]
    assert len(sound_rows) == 1
    assert sound_rows[0]["category"] == "person"
    assert sound_rows[0]["status"] == "check"
    assert sound_rows[0]["category"] != "cannot"
    assert clipsterbrief.blocking_row(rows) is None

    brief_view = appbridge.verb_campaign_brief(env.cfg, campaign_id=camp.id)
    assert brief_view["ok"] is True
    assert brief_view["stops"] == []
    assert any(item["row"] == sound_rows[0]["number"] for item in brief_view["will_check"])
    assert not any(item["row"] == sound_rows[0]["number"] for item in brief_view["stops"])


def test_flow_unread_footage_folder_stops_campaign_and_names_link(make_env, tmp_path: Path):
    """CB7: the same campaign with an unread Frame.io footage folder is stopped and names the unread link."""
    env = make_env(accounts=_accounts())
    camp = clipster.campaign_from_api(_travis_api_payload(minimum_engagement_percentage=0), NOW_ISO)
    clip_id = "clip-unread-folder"
    _, _, card = _seed_clipster_review_clip(
        env,
        tmp_path,
        camp,
        clip_id,
        video_name="travis_unread_folder.mp4",
        include_folder=False,
    )

    expected = "Could not read rules at https://f.io/travisFlow01."
    blocker = loop.campaign_block(env.conn, camp)
    assert blocker is not None
    assert expected in blocker

    brief_view = appbridge.verb_campaign_brief(env.cfg, campaign_id=camp.id)
    assert brief_view["ok"] is True
    assert brief_view["blocker"] is not None
    assert expected in brief_view["blocker"]
    assert any(expected in item["text"] for item in brief_view["stops"])

    with pytest.raises(ValueError, match=r"Could not read rules at https://f\.io/travisFlow01"):
        approvals.manual_post(env.conn, env.cfg, NOW, clip_id, card["revision"])


def test_flow_approvals_allowed_blocks_phone_step_clip_in_automatic_mode(make_env, tmp_path: Path):
    env = make_env(accounts=_accounts())
    camp = clipster.campaign_from_api(_travis_api_payload(minimum_engagement_percentage=0), NOW_ISO)
    vid = _make_video(tmp_path, "travis_auto.mp4", tag=b"auto1")
    rec = _seed_clip(env.conn, camp, vid, "clip-auto-travis")
    acct = env.cfg.account("tt1")
    assert acct is not None
    assert approvals.allowed(env.conn, rec, camp, acct, NOW) is False


# ---------------------------------------------------------------------------
# Flow 5: clip.run writes needs_you, machine_rules, and autoclip_options.json
# ---------------------------------------------------------------------------

def test_flow_clip_run_records_needs_you_and_machine_rules_in_evidence(
    make_env, tmp_path: Path, monkeypatch,
):
    env = make_env(accounts=_accounts())
    camp = clipster.campaign_from_api(_travis_api_payload(), NOW_ISO)
    db.save_campaign(env.conn, camp, status="joined")

    src_mp4 = _make_video(tmp_path, "travis_raw_source.mp4", tag=b"rawsrc")
    sha = hashlib.sha256(src_mp4.read_bytes()).hexdigest()
    source = Source(
        campaign_id=camp.id,
        path=str(src_mp4),
        sha256=sha,
    )

    captured_opts: dict[str, Any] = {}

    def _fake_run_pipeline(cfg, src, options_file: Path):
        captured_opts.update(json.loads(options_file.read_text(encoding="utf-8")))
        job_dir = tmp_path / "fake_job"
        job_dir.mkdir(exist_ok=True)
        out_clip = job_dir / "out_0.mp4"
        out_clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"rendered" + b"\x00" * 4096)
        (job_dir / "render.json").write_text(
            json.dumps({
                "outputs": [
                    {
                        "clip": 0,
                        "path": str(out_clip),
                        "duration": 25.0,
                        "mode": "music",
                        "overlay_text": "Travis Scott - Burn This Shit Down",
                        "segments": [{"start": 30.0, "end": 55.0}],
                        "captions_burned": True,
                        "evidence": {"added_value_ratio": 0.4},
                    }
                ]
            }),
            encoding="utf-8",
        )
        (job_dir / "score.json").write_text(
            json.dumps({
                "clips": [
                    {
                        "mode": "music",
                        "score": 0.92,
                        "hook": "Burn This Shit Down official visual",
                        "tags": ["#TravisScott", "#music"],
                    }
                ]
            }),
            encoding="utf-8",
        )
        return job_dir, {"job_id": "fake-job-ts5"}

    monkeypatch.setattr(clip, "_run_pipeline", _fake_run_pipeline)
    monkeypatch.setattr(clip, "missing_hook_options", lambda cfg, c, rules_text="": [])
    monkeypatch.setattr("autoclip.loop.campaign_block", lambda conn, c, now=None, cfg=None: None)
    monkeypatch.setattr("autoclip.loop.campaign_checklist", lambda conn, c: [])

    records = clip.run(env.conn, env.cfg, source, camp)
    assert len(records) == 1

    # Engine options received TS4 fields.
    assert captured_opts["music_video"] is True
    assert captured_opts["track_artist"] == "Travis Scott"
    assert captured_opts["track_song"] == "Burn This Shit Down"
    assert captured_opts["focus_start_s"] == pytest.approx(30.0)
    assert captured_opts["beat_cut"] is True
    assert captured_opts["preserve_source_fps"] is True
    assert captured_opts["hook_must_contain"] == "Travis Scott"
    assert "Burn This Shit Down" in captured_opts["keep_exact"]

    # Evidence JSON next to the rendered clip contains needs_you and machine_rules.
    ev_path = Path(records[0].path).with_suffix(".evidence.json")
    assert ev_path.is_file()
    ev = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev["needs_you"].startswith("needs you: ")
    assert "attach the official sound" in ev["needs_you"]
    assert "Burn This Shit Down - Travis Scott" in ev["needs_you"]
    assert ev["machine_rules"]["artist"] == "Travis Scott"
    assert ev["machine_rules"]["song_title"] == "Burn This Shit Down"
    assert ev["machine_rules"]["focus_segment"]["start_s"] == pytest.approx(30.0)
    assert ev["needs_you_details"]["steps"]
    assert EM_DASH not in json.dumps(ev)
