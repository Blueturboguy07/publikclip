"""Blind behavioral and property tests for Clipster person-step rules (CB2 + TS5).

Written strictly from the quoted CB2/TS5 specification and public interfaces:
"A demand to add the campaign sound, or to comment and like that comment, is
category `person`: it does not stop the campaign, and needs_you_flag(c) != ""
whenever such a row exists, so no such clip is posted automatically (TS5).
A demand to remove or moderate comments stays `cannot`."
"""
from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, seed, settings, strategies as st

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from autoclip import (
    appbridge,
    approval_policy,
    approvals,
    clipsterbrief,
    db,
    loop,
    post as postmod,
    requirements,
    rulelinks,
)
from autoclip.post import browser as post_browser, instagram as ig_mod, tiktok as tt_mod, youtube as yt_mod
from autoclip.post.browser import Outcome
from autoclip.types import Campaign, ClipRecord
from autoclip.scout import clipster


NOW = datetime(2026, 12, 28, 17, 0, 0, tzinfo=timezone.utc)
NOW_ISO = NOW.isoformat()
EM_DASH = "\u2014"
FOLDER_URL = "https://f.io/personStepFolder01"


def _accounts() -> list[dict[str, Any]]:
    created = (NOW - timedelta(days=30)).isoformat()
    return [
        {"id": "tt1", "platform": "tiktok", "handle": "person_step_tt", "niche": "general", "created_at": created},
        {"id": "ig1", "platform": "instagram", "handle": "person_step_ig", "niche": "general", "created_at": created},
        {"id": "yt1", "platform": "youtube", "handle": "person_step_yt", "niche": "general", "created_at": created},
    ]


def _clipster_payload(
    *,
    cid: str = "cmp-person-step-1",
    title: str = "Starlight - Nova Ray [CLIPPING]",
    guidelines: list[dict[str, str]],
    description: str = "Clip the best highlights from the official release.",
) -> dict[str, Any]:
    return {
        "id": cid,
        "title": title,
        "category": "ENTERTAINMENT",
        "reward_per_1k_views": 2.5,
        "budget_total": 10000.0,
        "budget_spent": 1000.0,
        "max_earnings_per_submission": 250.0,
        "minimum_views_for_earnings": 1000,
        "minimum_submission_views": 1000,
        "minimum_submission_duration_seconds": 15,
        "minimum_engagement_percentage": 0,
        "allowed_platforms": ["INSTAGRAM", "TIKTOK", "YOUTUBE"],
        "require_sound_usage": False,
        "sounds": [],
        "description": description,
        "guidelines": guidelines,
        "asset_links": [FOLDER_URL],
        "caption_requirements": {"hashtags": ["#NovaRay"], "mentions": ["@novaray"]},
        "post_examples": [],
        "geo_rules": {},
        "ends_at": "2027-02-01T00:00:00+00:00",
    }


def _seed_complete_rule_readings(conn, camp: Campaign) -> None:
    entries: dict[str, Any] = {
        clipsterbrief.GENERAL_RULES: {
            "status": "ok",
            "strict": True,
            "text": "General campaign rules.",
            "fetched_at": NOW_ISO,
        },
    }
    for url in camp.source_footage_urls:
        entries[url] = {
            "status": "ok",
            "strict": True,
            "text": "",
            "fetched_at": NOW_ISO,
            "folder_media": "video",
        }
    db.kv_set(conn, rulelinks._key(camp.id), json.dumps(entries))


def _make_video(tmp_path: Path, name: str, tag: bytes = b"ps1") -> Path:
    p = tmp_path / name
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + tag + b"\x00" * 4096)
    return p


def _seed_campaign_and_clip(
    env,
    tmp_path: Path,
    camp: Campaign,
    clip_id: str,
    *,
    video_name: str,
    caption: str = "Nova Ray - Starlight. @novaray #NovaRay #ad",
) -> tuple[ClipRecord, Path]:
    db.save_campaign(env.conn, camp, status="joined")
    _seed_complete_rule_readings(env.conn, camp)
    vid = _make_video(tmp_path, video_name, tag=clip_id.encode())
    rec = ClipRecord(
        id=clip_id,
        campaign_id=camp.id,
        source_sha256="d" * 64,
        path=str(vid),
        duration_s=24.0,
        caption_text=caption,
        hashtags=["#NovaRay"],
        title="Nova Ray - Starlight",
        score=0.9,
        originality=["context_card"],
    )
    db.save_clip(env.conn, rec, status="ready")
    rules = loop._extra_rules(env.conn, camp)
    ev = {
        "clipster_brief_revision": clipsterbrief.revision(camp, rules),
        "clip_sha256": approvals.file_sha256(vid),
    }
    vid.with_suffix(".evidence.json").write_text(json.dumps(ev), encoding="utf-8")
    return rec, vid


def _install_recording_uploaders(monkeypatch) -> dict[str, list[dict[str, Any]]]:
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
        return Outcome(post_url="https://www.instagram.com/reel/PSIG1/", post_id="PSIG1", notes=[])

    def _fake_tt_upload(ctx, page, **kw):
        calls["tiktok"].append(kw)
        if kw.get("mark_unknown"):
            kw["mark_unknown"]()
        return Outcome(post_url="https://www.tiktok.com/@person_step_tt/video/101", post_id="101", notes=[])

    def _fake_yt_upload(ctx, page, **kw):
        calls["youtube"].append(kw)
        if kw.get("mark_unknown"):
            kw["mark_unknown"]()
        return Outcome(post_url="https://www.youtube.com/shorts/PSYT1", post_id="PSYT1", notes=[])

    monkeypatch.setattr(post_browser, "browser_locks", _fake_locks)
    monkeypatch.setattr(post_browser, "open_profile", _fake_open_profile)
    monkeypatch.setattr(ig_mod, "account_identity", _fake_ig_identity)
    monkeypatch.setattr(ig_mod, "upload_reel", _fake_ig_upload)
    monkeypatch.setattr(tt_mod, "upload_video", _fake_tt_upload)
    monkeypatch.setattr(yt_mod, "upload_short", _fake_yt_upload)
    monkeypatch.setattr(postmod, "public_check_detail", lambda url: (True, "ok"))
    monkeypatch.setattr(yt_mod, "check_short", lambda post_id: True)
    return calls


def _find_guideline_row(rows: list[dict[str, Any]], content: str) -> dict[str, Any]:
    needle = content.strip().lower()
    matches = [r for r in rows if needle in str(r.get("quote") or "").lower()]
    assert matches, f"Expected checklist row containing {content!r}, got rows: {rows!r}"
    return matches[0]


# ---------------------------------------------------------------------------
# 1. Person-step guideline rows: no stop, status check, flag names comment/sound
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "guideline,expected_word",
    [
        ("Comment the song name + like own comment: Starlight - Nova Ray", "comment"),
        ("Comment the song name + like your own comment: Starlight - Nova Ray", "comment"),
        ("Trending sound added in TikTok", "sound"),
        ("Required campaign sound", "sound"),
    ],
)
def test_person_step_guidelines_have_no_stop_status_check_and_named_flag(
    make_env,
    guideline: str,
    expected_word: str,
):
    env = make_env(accounts=_accounts())
    camp = clipster.campaign_from_api(
        _clipster_payload(
            cid=f"cmp-ps-{expected_word}-{abs(hash(guideline)) % 10000}",
            guidelines=[
                {"kind": "DO", "content": "All text on screen in English."},
                {"kind": "DO", "content": guideline},
            ],
        ),
        NOW_ISO,
    )
    db.save_campaign(env.conn, camp, status="joined")
    _seed_complete_rule_readings(env.conn, camp)

    rows = loop.campaign_checklist(env.conn, camp)
    target = _find_guideline_row(rows, guideline)
    assert target["category"] == "person"
    assert target["status"] == "check"
    assert clipsterbrief.blocking_row(rows) is None
    assert loop.campaign_block(env.conn, camp) is None

    brief_view = appbridge.verb_campaign_brief(env.cfg, campaign_id=camp.id)
    assert brief_view["ok"] is True
    assert brief_view["blocker"] is None
    assert brief_view["stops"] == []
    assert any(item["row"] == target["number"] for item in brief_view["will_check"])
    assert not any(item["row"] == target["number"] for item in brief_view["stops"])

    generic_flag = requirements.needs_you_flag(camp)
    assert generic_flag != ""
    assert generic_flag.startswith("needs you: ")
    assert expected_word in generic_flag.lower()
    assert EM_DASH not in generic_flag

    tt_flag = requirements.needs_you_flag(camp, platform="tiktok")
    assert tt_flag != ""
    assert expected_word in tt_flag.lower()
    assert "tiktok" in tt_flag.lower()
    assert EM_DASH not in tt_flag


# ---------------------------------------------------------------------------
# 2. Automatic mode: never auto-posted (publish gate + approvals) & review card
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "guideline,expected_word",
    [
        ("Comment the song name + like own comment: Starlight - Nova Ray", "comment"),
        ("Trending sound added in TikTok", "sound"),
        ("Required campaign sound", "sound"),
    ],
)
def test_automatic_mode_never_posts_person_step_clip_and_queues_review_card(
    make_env,
    tmp_path: Path,
    monkeypatch,
    guideline: str,
    expected_word: str,
):
    env = make_env(accounts=_accounts())
    calls = _install_recording_uploaders(monkeypatch)
    assert approval_policy.mode(env.conn, "clipster") == approval_policy.AUTO

    camp = clipster.campaign_from_api(
        _clipster_payload(
            cid=f"cmp-auto-hold-{expected_word}-{abs(hash(guideline)) % 10000}",
            guidelines=[
                {"kind": "DO", "content": "All text on screen in English."},
                {"kind": "DO", "content": guideline},
            ],
        ),
        NOW_ISO,
    )
    clip_id = f"clip-auto-hold-{expected_word}-{abs(hash(guideline)) % 10000}"
    rec, vid = _seed_campaign_and_clip(
        env, tmp_path, camp, clip_id, video_name=f"{clip_id}.mp4",
    )
    acct = env.cfg.account("tt1")
    assert acct is not None

    # Real publish gate must refuse automatic posting with zero browser/uploader calls.
    res = postmod.post(
        env.cfg,
        "tiktok",
        "tt1",
        vid,
        caption=rec.caption_text,
        hashtags=["#NovaRay"],
        cover_path=None,
        idempotency_key=f"{clip_id}:tt1",
    )
    assert res.status == "failed_safe"
    assert res.error is not None
    assert res.error.startswith("needs you: ")
    assert expected_word in res.error.lower()
    assert "tiktok" in res.error.lower()
    assert calls["browser"] == []
    assert calls["tiktok"] == []
    published = env.conn.execute(
        "SELECT COUNT(*) AS n FROM posts WHERE clip_id=? AND status='published'",
        (clip_id,),
    ).fetchone()
    assert published["n"] == 0

    # Real approvals path: automatic posting is disallowed, and prepare() surfaces a review card.
    assert approvals.allowed(env.conn, rec, camp, acct, NOW) is False
    approvals.prepare(env.conn, env.cfg, NOW)
    cards = approvals.listing(env.conn, env.cfg, NOW)["clips"]
    card = next((c for c in cards if c["id"] == clip_id), None)
    assert card is not None
    assert card["manual"] is True
    assert card["needs_you"] is not None
    assert card["needs_you"].startswith("needs you: ")
    assert expected_word in card["needs_you"].lower()
    assert card["manual_steps"]

    # Auto-post approval stays refused, while manual hand-off succeeds.
    with pytest.raises(ValueError, match=r"needs you:"):
        approvals.approve(env.conn, env.cfg, NOW, clip_id, card["revision"])

    bundle = approvals.manual_post(env.conn, env.cfg, NOW, clip_id, card["revision"])
    assert bundle["needs_you"] is not None
    assert expected_word in bundle["needs_you"].lower()
    assert bundle["manual_steps"]


# ---------------------------------------------------------------------------
# 3. "Remove or moderate comments" stays `cannot` and stops the campaign
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "guideline",
    [
        "Remove or moderate comments",
        "Remove or moderate comments under your posts.",
    ],
)
def test_remove_or_moderate_comments_stays_cannot_and_stops_campaign(make_env, guideline: str):
    env = make_env(accounts=_accounts())
    camp = clipster.campaign_from_api(
        _clipster_payload(
            cid=f"cmp-mod-stop-{abs(hash(guideline)) % 10000}",
            guidelines=[
                {"kind": "DO", "content": "All text on screen in English."},
                {"kind": "DO", "content": guideline},
            ],
        ),
        NOW_ISO,
    )
    db.save_campaign(env.conn, camp, status="joined")
    _seed_complete_rule_readings(env.conn, camp)

    rows = loop.campaign_checklist(env.conn, camp)
    target = _find_guideline_row(rows, guideline)
    assert target["category"] == "cannot"
    assert target["status"] == "blocks"
    blocker_row = clipsterbrief.blocking_row(rows)
    assert blocker_row is not None
    assert blocker_row["number"] == target["number"]
    assert loop.campaign_block(env.conn, camp) is not None

    brief_view = appbridge.verb_campaign_brief(env.cfg, campaign_id=camp.id)
    assert brief_view["ok"] is True
    assert brief_view["blocker"] is not None
    assert any(item["row"] == target["number"] for item in brief_view["stops"])
    assert not any(item["row"] == target["number"] for item in brief_view["will_check"])


# ---------------------------------------------------------------------------
# 4. Close non-person cases and unrelated campaign auto-posting
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "kind,guideline",
    [
        ("DONT", "Don't comment on other creators' posts"),
        ("DO", "Comments are welcome"),
    ],
)
def test_close_comment_phrases_do_not_become_person_step(make_env, kind: str, guideline: str):
    env = make_env(accounts=_accounts())
    camp = clipster.campaign_from_api(
        _clipster_payload(
            cid=f"cmp-close-{kind.lower()}-{abs(hash(guideline)) % 10000}",
            guidelines=[
                {"kind": "DO", "content": "All text on screen in English."},
                {"kind": kind, "content": guideline},
            ],
        ),
        NOW_ISO,
    )
    db.save_campaign(env.conn, camp, status="joined")
    _seed_complete_rule_readings(env.conn, camp)

    rows = loop.campaign_checklist(env.conn, camp)
    target = _find_guideline_row(rows, guideline)
    assert target["category"] != "person"
    assert clipsterbrief.blocking_row(rows) is None
    assert loop.campaign_block(env.conn, camp) is None
    assert requirements.needs_you_actions(camp) == []
    assert requirements.needs_you_flag(camp) == ""
    assert requirements.needs_you_flag(camp, platform="tiktok") == ""
    assert approval_policy.clip_manual_reason(env.conn, camp, platform="tiktok") == ""


def test_unrelated_campaign_has_empty_flag_and_posts_automatically(make_env, tmp_path: Path, monkeypatch):
    env = make_env(accounts=_accounts())
    calls = _install_recording_uploaders(monkeypatch)
    assert approval_policy.mode(env.conn, "clipster") == approval_policy.AUTO

    camp = clipster.campaign_from_api(
        _clipster_payload(
            cid="cmp-unrelated-auto",
            title="Podcast Highlight Clips [CLIPPING]",
            description="Clip funny highlights from the podcast interview.",
            guidelines=[
                {"kind": "DO", "content": "All text on screen in English."},
                {"kind": "DONT", "content": "Don't comment on other creators' posts"},
            ],
        ),
        NOW_ISO,
    )
    clip_id = "clip-unrelated-auto"
    rec, vid = _seed_campaign_and_clip(
        env, tmp_path, camp, clip_id, video_name="unrelated_auto.mp4",
    )
    acct = env.cfg.account("tt1")
    assert acct is not None

    assert requirements.needs_you_actions(camp) == []
    assert requirements.needs_you_flag(camp) == ""
    assert requirements.needs_you_flag(camp, platform="tiktok") == ""
    assert approval_policy.clip_manual_reason(env.conn, camp, platform="tiktok") == ""
    assert approvals.allowed(env.conn, rec, camp, acct, NOW) is True

    res = postmod.post(
        env.cfg,
        "tiktok",
        "tt1",
        vid,
        caption=rec.caption_text,
        hashtags=["#NovaRay"],
        cover_path=None,
        idempotency_key=f"{clip_id}:tt1",
    )
    assert res.status == "published"
    assert res.post_url
    assert len(calls["tiktok"]) == 1


# ---------------------------------------------------------------------------
# 5. Generated-input property test (fixed seed): person row => non-empty flag
# ---------------------------------------------------------------------------

_WORD_ST = st.text(
    alphabet=st.sampled_from("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'"),
    min_size=2,
    max_size=12,
).filter(lambda w: any(ch.isalpha() for ch in w))

_SONG_ST = st.lists(_WORD_ST, min_size=1, max_size=3).map(" ".join)
_ARTIST_ST = st.sampled_from([
    "Travis Scott",
    "J. Cole",
    "Dr. Dre",
    "SZA",
    "Playboi Carti",
    "Nova Ray",
    "A$AP Rocky",
])
_PREFIX_ST = st.sampled_from(["", "- ", "• ", "1. ", "2) ", "10. "])
_CASE_ST = st.sampled_from(["as_is", "lower", "upper", "title"])
_VARIANT_ST = st.sampled_from([
    "comment_like_own",
    "comment_like_your_own",
    "trending_sound",
    "required_campaign_sound",
])
_PLATFORM_ST = st.sampled_from(["", "tiktok", "instagram", "youtube"])


def _apply_case(text: str, mode: str) -> str:
    if mode == "lower":
        return text.lower()
    if mode == "upper":
        return text.upper()
    if mode == "title":
        return text.title()
    return text


@seed(2026122811)
@settings(derandomize=True, database=None, deadline=None, max_examples=60)
@given(
    variant=_VARIANT_ST,
    song=_SONG_ST,
    artist=_ARTIST_ST,
    prefix=_PREFIX_ST,
    case_mode=_CASE_ST,
    platform=_PLATFORM_ST,
)
def test_property_person_row_implies_non_empty_needs_you_flag(
    variant: str,
    song: str,
    artist: str,
    prefix: str,
    case_mode: str,
    platform: str,
):
    if variant == "comment_like_own":
        core = _apply_case("Comment the song name + like own comment", case_mode) + f": {song} - {artist}"
    elif variant == "comment_like_your_own":
        core = _apply_case("Comment the song name + like your own comment", case_mode) + f": {song} - {artist}"
    elif variant == "trending_sound":
        core = _apply_case("Trending sound added in TikTok", case_mode)
    else:
        core = _apply_case("Required campaign sound", case_mode)

    guideline = f"{prefix}{core}"
    camp = clipster.campaign_from_api(
        _clipster_payload(
            cid="cmp-prop-person",
            title=f"{song} - {artist} [CLIPPING]",
            guidelines=[{"kind": "DO", "content": guideline}],
        ),
        NOW_ISO,
    )
    rows = clipsterbrief.checklist(camp, unread=set())
    person_rows = [r for r in rows if r["category"] == "person"]

    # Every canonical variant here must classify as a person row (not vacuously skipped).
    assert person_rows, f"Expected a person row for guideline={guideline!r}, got rows={rows!r}"
    assert clipsterbrief.blocking_row(rows) is None
    assert all(r["status"] == "check" for r in person_rows)

    # Core CB2/TS5 implication: whenever a person row exists, needs_you_flag(c) != "".
    generic_flag = requirements.needs_you_flag(camp)
    plat_flag = requirements.needs_you_flag(camp, platform=platform)
    assert generic_flag != "", f"Empty needs_you_flag for person row guideline={guideline!r}"
    assert plat_flag != "", f"Empty platform needs_you_flag({platform!r}) for guideline={guideline!r}"
    assert EM_DASH not in generic_flag
    assert EM_DASH not in plat_flag
