"""Independent behavioral and property tests for Clipster hand-in rule CR15.

Written strictly from CR15 (and nearby CR1-CR14, CB4, CB5, CB8, AD rules) in
autoclip/docs/INVARIANTS.md and public module signatures, without reading
src/autoclip/submit/clipster.py.

Rule CR15:
  A published post of a Clipster campaign is handed in as soon as it is
  published, regardless of its view count (unread, 0, below minimum, at
  minimum, or above minimum). A campaign's view minimum decides pay only.
  Every other check (caption tags, account limits, published status, one
  hand-in per post including across loop restarts) still stands, and what is
  shown to the owner stays honest when a handed-in post is below the minimum.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, example, given, seed, settings
from hypothesis import strategies as st

from autoclip import (
    clipsterbrief,
    connections,
    db,
    exactcaption,
    loop,
    payout,
    post as postmod,
    remote,
    report_earnings,
)
from autoclip.config import Account, Config
from autoclip.scout import clipster as scout_clipster
from autoclip.submit import clipster as submit_clipster_mod
from autoclip.submit._profile_auth import JsonApiAdapter
from autoclip.types import Campaign, ClipRecord

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
NOW_ISO = NOW.isoformat()
FAR_END = "2030-06-30T00:00:00+00:00"

UUID_MAIN = "44444444-1111-4222-8333-000000000001"
UUID_HIGH_MIN = "44444444-1111-4222-8333-000000000002"
UUID_LIMIT = "44444444-1111-4222-8333-000000000003"
UUID_DAILY_LIMIT = "44444444-1111-4222-8333-000000000004"

PLATFORM_API_NAME = {
    "instagram": "SOCIAL_MEDIA_PLATFORM_INSTAGRAM",
    "youtube": "SOCIAL_MEDIA_PLATFORM_YOUTUBE",
    "tiktok": "SOCIAL_MEDIA_PLATFORM_TIKTOK",
}

ELIGIBILITY_PLATFORM_NAME = {
    "instagram": "INSTAGRAM",
    "youtube": "YOUTUBE",
    "tiktok": "TIKTOK",
}


def _make_public_api_item(
    uid: str,
    *,
    name: str = "Clipster CR15 Campaign",
    min_views: int = 1500,
    rate: str = "3.0",
    required_tags: list[str] | None = None,
    max_per_account: int | None = 50,
    max_per_day_per_account: int | None = None,
    platforms: tuple[str, ...] = ("instagram", "youtube"),
) -> dict[str, Any]:
    """Build a realistic Clipster public catalog JSON item."""
    api_platforms = [PLATFORM_API_NAME[p] for p in platforms]
    tags = [t.lstrip("#") for t in (required_tags or [])]
    return {
        "id": uid,
        "name": name,
        "description": "",
        "thumbnail_url": f"https://static.clipcdn.com/campaigns/{uid}/icon.jpg",
        "status": "CAMPAIGN_STATUS_ACTIVE",
        "type": "CAMPAIGN_TYPE_CLIPPING",
        "category": "CAMPAIGN_CATEGORY_OTHER",
        "content_type": "CAMPAIGN_CONTENT_TYPE_VIDEO",
        "guidelines": [],
        "is_popular": False,
        "is_discord_exclusive": False,
        "is_application_only": False,
        "disable_dashboard_submissions": False,
        "require_sound_usage": False,
        "max_earnings": "10000",
        "max_earnings_per_user": "5000",
        "max_earnings_per_submission": "500",
        "rate_per_one_thousand_views": rate,
        "minimum_views_for_earnings": int(min_views),
        "max_submission_count_per_social_media_account": max_per_account,
        "max_submissions_per_day_per_social_media_account": max_per_day_per_account,
        "minimum_followers": 0,
        "minimum_submission_duration_seconds": 10,
        "minimum_engagement_percentage": 0.2,
        "post_examples": [
            {
                "public_url": f"https://www.instagram.com/reels/demo{uid[-4:]}",
                "source_url": f"https://cdn.clipster.gg/example-posts/{uid}",
            }
        ],
        "asset_links": [f"https://www.youtube.com/watch?v=cr15src{uid[-4:]}"],
        "allowed_platforms": api_platforms,
        "platforms": [
            {
                "platform": p,
                "base_pay_per_post": None,
                "rate_per_one_thousand_views": rate,
            }
            for p in api_platforms
        ],
        "pay_summary": {
            "max_base_pay_per_post": None,
            "max_rate_per_one_thousand_views": rate,
            "varies_by_platform": False,
            "mode": "CPM_ONLY",
        },
        "tags": [],
        "niche_data": {"niches": ["OTHER"], "subniches": []},
        "caption_requirements": {"required_tags": tags},
        "sounds": [],
        "launched_at": "2026-10-27T17:01:47.058017Z",
        "statistics": {"potential_earnings": "200.00"},
        "discord_invite_url": "https://discord.gg/clipster",
        "geo_restrictions_enabled": False,
        "geo_rules": [],
    }


def _campaign_from_api_item(
    item: dict[str, Any],
    *,
    required_tags: list[str] | None = None,
) -> Campaign:
    """Build a joined Clipster Campaign with its complete public brief rows."""
    uid = item["id"]
    rate = float(item["rate_per_one_thousand_views"])
    platforms = [
        k for k, v in PLATFORM_API_NAME.items() if v in item["allowed_platforms"]
    ]
    rows = [r for r in clipsterbrief.api_rows(item) if r.get("kind") != "rules"]
    brief = clipsterbrief.snapshot(
        rows,
        examples=item.get("post_examples"),
        assets=item.get("asset_links"),
        community=item.get("discord_invite_url"),
        complete=True,
    )
    norm_tags = [f"#{t.lstrip('#')}" for t in (required_tags or [])]
    return Campaign(
        id=f"clipster-{uid}",
        source="clipster",
        url=f"https://www.clipster.com/discover?type=clipping&openedCampaignId={uid}",
        title=item["name"],
        platforms=platforms,
        cpm_by_platform={p: rate for p in platforms},
        min_views=int(item["minimum_views_for_earnings"]),
        required_tags=norm_tags,
        required_mentions=[],
        ends_at=FAR_END,
        source_footage_urls=list(item.get("asset_links") or []),
        score=80.0,
        score_factors={"clipster_brief": brief, "inputs": {"fee": 0.05}},
    )


class FakeClipsterNetwork:
    """Fake Clipster API network edge wired under the real submitter."""

    def __init__(
        self,
        *,
        campaigns: dict[str, Campaign],
        accounts: dict[str, dict[str, Any]],
    ) -> None:
        self.campaigns = dict(campaigns)
        # accounts maps handle -> {"account_id", "platform", "connected"}
        self.accounts = {h: dict(meta) for h, meta in accounts.items()}
        # url_owner maps post_url -> handle
        self.url_owner: dict[str, str] = {}
        self.rereads: list[str] = []
        self.eligibility_reads: list[str] = []
        self.checks: list[dict[str, Any]] = []
        self.submissions: list[dict[str, Any]] = []

    def register_post_url(self, post_url: str, handle: str) -> None:
        self.url_owner[post_url] = handle

    def reread(self, campaign: Campaign, _now_iso: str) -> Campaign | None:
        self.rereads.append(campaign.id)
        return self.campaigns.get(campaign.id)

    def get(self, url: str, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        assert "account-eligibility" in url, f"unexpected GET {url}"
        self.eligibility_reads.append(url)
        rows = [
            {
                "id": f"sma-{meta['account_id']}",
                "platform": ELIGIBILITY_PLATFORM_NAME[meta["platform"]],
                "username": handle,
                "oauth_connected": bool(meta["connected"]),
                "eligible": bool(meta["connected"]),
            }
            for handle, meta in self.accounts.items()
        ]
        return 200, {
            "data": {
                "eligible": any(bool(m["connected"]) for m in self.accounts.values()),
                "accounts": rows,
            }
        }

    def post(self, url: str, json: dict[str, Any] | None = None, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        payload = dict(json or {})
        if url.endswith("/submissions/check"):
            content_url = str(payload.get("content_url") or "")
            handle = self.url_owner.get(content_url, "")
            acct = self.accounts.get(handle)
            self.checks.append({
                "url": url,
                "content_url": content_url,
                "handle": handle,
                "account_id": acct["account_id"] if acct else None,
                "payload": payload,
            })
            if not acct or not acct["connected"]:
                return 400, {
                    "valid": False,
                    "message": "Please reconnect your social account to submit this clip",
                }
            return 200, {"valid": True}

        assert url.endswith("/submissions-async"), f"unexpected POST {url}"
        content_list = payload.get("content_list") or []
        assert len(content_list) == 1, f"expected 1 item in content_list, got {content_list!r}"
        content_url = str(content_list[0].get("content_url") or "")
        handle = self.url_owner.get(content_url, "")
        acct = self.accounts.get(handle)
        if not acct or not acct["connected"]:
            return 400, {"message": "Please reconnect your social account to submit this clip"}
        sub_ref = f"clipster-sub-{len(self.submissions) + 1}"
        self.submissions.append({
            "endpoint": url,
            "campaign_id": payload.get("campaign_id"),
            "content_url": content_url,
            "handle": handle,
            "account_id": acct["account_id"],
            "platform": acct["platform"],
            "payload": payload,
            "ref": sub_ref,
        })
        return 200, {"data": {"id": sub_ref}, "id": sub_ref}

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "FakeClipsterNetwork":
        monkeypatch.setattr(
            submit_clipster_mod,
            "build_clipster_client",
            lambda *_a, **_k: (JsonApiAdapter(self, submit_clipster_mod.CLIPSTER_API_BASE), None),
        )
        monkeypatch.setattr(scout_clipster, "reread", self.reread)
        monkeypatch.setattr(postmod, "public_check", lambda *_a, **_k: True)
        monkeypatch.setattr(postmod, "public_check_detail", lambda *_a, **_k: (True, "ok"))
        return self


def _build_world(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    uid: str = UUID_MAIN,
    min_views: int = 1500,
    rate: str = "3.0",
    required_tags: list[str] | None = None,
    max_per_account: int | None = 50,
    max_per_day_per_account: int | None = None,
    accounts_spec: list[dict[str, Any]] | None = None,
) -> tuple[Config, Any, Campaign, FakeClipsterNetwork]:
    """Create a fresh isolated home, sqlite DB, connected Clipster account(s), and joined campaign."""
    spec = accounts_spec or [
        {"id": "ig1", "platform": "instagram", "handle": "ig1.clips", "connected": True},
        {"id": "yt1", "platform": "youtube", "handle": "yt1.clips", "connected": True},
    ]
    accounts = [
        Account(
            id=a["id"],
            platform=a["platform"],
            profile_dir=root / "profiles" / a["id"],
            niche="general",
            handle=a["handle"],
        )
        for a in spec
    ]
    cfg = Config(home=root / "home", data_dir=root / "data", accounts=accounts)
    cfg.home.mkdir(parents=True, exist_ok=True)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(cfg)
    conn.execute(
        "INSERT OR REPLACE INTO marketplace_connections("
        "marketplace, profile_dir, status, detail, last_checked_at, last_connected_at, created_at"
        ") VALUES('clipster', ?, 'connected', '', ?, ?, ?)",
        (str(connections.profile_dir_for(cfg, "clipster")), NOW_ISO, NOW_ISO, NOW_ISO),
    )
    conn.commit()

    item = _make_public_api_item(
        uid,
        min_views=min_views,
        rate=rate,
        required_tags=required_tags,
        max_per_account=max_per_account,
        max_per_day_per_account=max_per_day_per_account,
    )
    camp_obj = _campaign_from_api_item(item, required_tags=required_tags)
    db.save_campaign(conn, camp_obj, status="joined")
    camp = db.get_campaign(conn, camp_obj.id)
    assert camp is not None

    api_accounts = {
        a["handle"]: {
            "account_id": a["id"],
            "platform": a["platform"],
            "connected": bool(a.get("connected", True)),
        }
        for a in spec
    }
    net = FakeClipsterNetwork(campaigns={camp.id: camp}, accounts=api_accounts).install(monkeypatch)
    return cfg, conn, camp, net


def _seed_post(
    conn: Any,
    cfg: Config,
    camp: Campaign,
    net: FakeClipsterNetwork,
    *,
    post_id: int,
    clip_id: str,
    account_id: str,
    platform: str,
    handle: str,
    post_url: str,
    caption: str = "Crisp highlight moment #brand #ad",
    title: str = "Crisp highlight",
    status: str = "published",
    views: int | None = None,
    posted_at: datetime = NOW,
    record_exact_caption: bool = True,
) -> int:
    """Save a finished clip with valid brief proof, a post row, and an optional metric reading."""
    video_path = cfg.data_dir / f"{clip_id}.mp4"
    video_bytes = b"\x00\x00\x00\x18ftypmp42" + f"video-{clip_id}-{post_id}".encode("utf-8") * 32
    video_path.write_bytes(video_bytes)
    clip_sha = hashlib.sha256(video_bytes).hexdigest()

    rec = ClipRecord(
        id=clip_id,
        campaign_id=camp.id,
        source_sha256=f"src-{clip_id}",
        path=str(video_path),
        duration_s=22.0,
        score=82.0,
        best_platform=platform,
        originality=["context_card"],
        caption_text=caption,
        title=title,
    )
    db.save_clip(conn, rec)
    if record_exact_caption:
        exactcaption.set(conn, clip_id, caption, title, platform=platform)

    src_origin = (camp.source_footage_urls or ["https://www.youtube.com/watch?v=cr15src"])[0]
    ev = {
        "clipster_brief_revision": clipsterbrief.revision(camp),
        "clip_sha256": clip_sha,
        "source_origin_url": src_origin,
        "layers": [{"name": "context_card", "adds_info": True}],
    }
    video_path.with_suffix(".evidence.json").write_text(json.dumps(ev), encoding="utf-8")

    code = post_url.rstrip("/").rsplit("/", 1)[-1]
    conn.execute(
        "INSERT INTO posts("
        "id, clip_id, account_id, platform, idempotency_key, status, "
        "post_url, post_id, verified_public, short_confirmed, posted_at"
        ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?)",
        (
            post_id,
            clip_id,
            account_id,
            platform,
            f"idem-{camp.id}-{post_id}",
            status,
            post_url,
            code,
            posted_at.isoformat(),
        ),
    )
    if views is not None:
        conn.execute(
            "INSERT INTO metrics(post_id, ts, views, likes, comments) VALUES(?, ?, ?, 0, 0)",
            (post_id, posted_at.isoformat(), int(views)),
        )
    conn.commit()
    net.register_post_url(post_url, handle)
    return post_id


def _stored_submissions(conn: Any, post_id: int | None = None) -> list[dict[str, Any]]:
    if post_id is None:
        rows = conn.execute(
            "SELECT s.*, p.account_id AS post_account_id, p.post_url AS post_url "
            "FROM submissions s JOIN posts p ON p.id = s.post_id ORDER BY s.post_id"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT s.*, p.account_id AS post_account_id, p.post_url AS post_url "
            "FROM submissions s JOIN posts p ON p.id = s.post_id WHERE s.post_id = ?",
            (post_id,),
        ).fetchall()
    return [dict(r) for r in rows]


# =============================================================================
# 1. Immediate hand-in across all view states (CR15)
# =============================================================================


@pytest.mark.parametrize(
    ("label", "views"),
    [
        ("no_reading", None),
        ("zero_views", 0),
        ("ruling_12_views", 12),
        ("just_under_min", 1499),
        ("at_min", 1500),
        ("just_over_min", 1501),
        ("well_over_min", 25000),
    ],
)
def test_cr15_published_post_handed_in_regardless_of_view_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guards,
    browser,
    label: str,
    views: int | None,
) -> None:
    cfg, conn, camp, net = _build_world(
        tmp_path,
        monkeypatch,
        uid=UUID_MAIN,
        min_views=1500,
        required_tags=["#brand"],
    )
    post_url = f"https://www.instagram.com/reel/CR15_{label}/"
    try:
        _seed_post(
            conn,
            cfg,
            camp,
            net,
            post_id=1,
            clip_id=f"clip-{label}",
            account_id="ig1",
            platform="instagram",
            handle="ig1.clips",
            post_url=post_url,
            caption="Good clip #brand #ad",
            views=views,
        )
        loop.submit_stage(conn, cfg, now=NOW)

        assert len(net.submissions) == 1, f"{label}: expected 1 submission request, got {net.submissions}"
        req = net.submissions[0]
        assert req["campaign_id"] == UUID_MAIN
        assert req["content_url"] == post_url
        assert req["account_id"] == "ig1"
        assert req["handle"] == "ig1.clips"

        subs = _stored_submissions(conn, post_id=1)
        assert len(subs) == 1
        assert subs[0]["status"] == "submitted"
        assert subs[0]["campaign_id"] == camp.id
        assert subs[0]["marketplace_ref"] == req["ref"]
        assert subs[0]["post_account_id"] == "ig1"
        assert subs[0]["post_url"] == post_url
        assert not guards.net and not browser.touched
    finally:
        conn.close()


@pytest.mark.parametrize("views", [None, 0, 49999, 50000, 75000])
def test_cr15_high_min_views_youtube_post_handed_in_with_right_account(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guards,
    browser,
    views: int | None,
) -> None:
    cfg, conn, camp, net = _build_world(
        tmp_path,
        monkeypatch,
        uid=UUID_HIGH_MIN,
        min_views=50000,
        required_tags=["#brand"],
        accounts_spec=[
            {"id": "ig1", "platform": "instagram", "handle": "ig1.clips", "connected": False},
            {"id": "yt1", "platform": "youtube", "handle": "yt1.clips", "connected": True},
        ],
    )
    post_url = f"https://www.youtube.com/shorts/CR15YT{views if views is not None else 'NONE'}"
    try:
        _seed_post(
            conn,
            cfg,
            camp,
            net,
            post_id=1,
            clip_id="clip-yt",
            account_id="yt1",
            platform="youtube",
            handle="yt1.clips",
            post_url=post_url,
            caption="Short edit #brand",
            views=views,
        )
        loop.submit_stage(conn, cfg, now=NOW)

        assert len(net.submissions) == 1
        req = net.submissions[0]
        assert req["campaign_id"] == UUID_HIGH_MIN
        assert req["content_url"] == post_url
        assert req["account_id"] == "yt1"
        assert req["handle"] == "yt1.clips"

        subs = _stored_submissions(conn, post_id=1)
        assert len(subs) == 1
        assert subs[0]["status"] == "submitted"
        assert subs[0]["post_account_id"] == "yt1"
        assert subs[0]["post_url"] == post_url
        assert not guards.net and not browser.touched
    finally:
        conn.close()


# =============================================================================
# 2. Hypothesis property named with CR15 (fixed seed)
# =============================================================================


@seed(20261229)
@settings(
    max_examples=24,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@example(min_views=1500, v1=None, v2=5000, has_required_tag=True)
@example(min_views=1500, v1=0, v2=1500, has_required_tag=True)
@example(min_views=1500, v1=1499, v2=1500, has_required_tag=True)
@example(min_views=50000, v1=12, v2=100000, has_required_tag=True)
@example(min_views=1500, v1=0, v2=50000, has_required_tag=False)
@given(
    min_views=st.one_of(st.just(0), st.integers(min_value=1, max_value=200000)),
    v1=st.one_of(st.none(), st.integers(min_value=0, max_value=200000)),
    v2=st.one_of(st.none(), st.integers(min_value=0, max_value=200000)),
    has_required_tag=st.booleans(),
)
def test_CR15_property_hand_in_decision_invariant_across_view_states(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    min_views: int,
    v1: int | None,
    v2: int | None,
    has_required_tag: bool,
) -> None:
    """CR15 property: any two view states yield the exact same hand-in decision."""
    run_id = f"mv{min_views}_{v1}_{v2}_{int(has_required_tag)}"
    caption = "Sharp clip #brand #ad" if has_required_tag else "Sharp clip without tag #ad"
    post_url = "https://www.instagram.com/reel/CR15PROP1/"

    def _run_once(slot: str, view_state: int | None) -> tuple[int, list[str], list[str], list[str]]:
        root = tmp_path / f"{run_id}_{slot}"
        cfg, conn, camp, net = _build_world(
            root,
            monkeypatch,
            uid=UUID_MAIN,
            min_views=min_views,
            required_tags=["#brand"],
        )
        try:
            _seed_post(
                conn,
                cfg,
                camp,
                net,
                post_id=1,
                clip_id="clip-prop",
                account_id="ig1",
                platform="instagram",
                handle="ig1.clips",
                post_url=post_url,
                caption=caption,
                views=view_state,
                record_exact_caption=has_required_tag,
            )
            loop.submit_stage(conn, cfg, now=NOW)
            urls = [s["content_url"] for s in net.submissions]
            accounts = [s["account_id"] for s in net.submissions]
            statuses = [r["status"] for r in _stored_submissions(conn, post_id=1)]
            return len(net.submissions), urls, accounts, statuses
        finally:
            conn.close()

    outcome_1 = _run_once("a", v1)
    outcome_2 = _run_once("b", v2)

    assert outcome_1 == outcome_2, (
        f"CR15 violated for min_views={min_views}, v1={v1}, v2={v2}, "
        f"has_required_tag={has_required_tag}: {outcome_1} != {outcome_2}"
    )
    expected_count = 1 if has_required_tag else 0
    assert outcome_1[0] == expected_count


# =============================================================================
# 3. Other checks still refuse, whatever the views
# =============================================================================


@pytest.mark.parametrize("views", [None, 0, 1499, 1500, 50000])
def test_cr15_missing_required_tag_still_refused_at_any_view_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guards,
    views: int | None,
) -> None:
    cfg, conn, camp, net = _build_world(
        tmp_path,
        monkeypatch,
        uid=UUID_MAIN,
        min_views=1500,
        required_tags=["#MustHaveTag"],
    )
    try:
        _seed_post(
            conn,
            cfg,
            camp,
            net,
            post_id=1,
            clip_id="clip-notag",
            account_id="ig1",
            platform="instagram",
            handle="ig1.clips",
            post_url="https://www.instagram.com/reel/CR15NOTAG/",
            caption="Good clip with wrong tag #other #ad",
            views=views,
            record_exact_caption=False,
        )
        actions = loop.submit_stage(conn, cfg, now=NOW)

        assert net.submissions == []
        subs = _stored_submissions(conn, post_id=1)
        assert not any(r["status"] == "submitted" for r in subs)
        assert not any(a.get("status") == "submitted" for a in actions)
        assert not guards.net
    finally:
        conn.close()


@pytest.mark.parametrize("second_views", [None, 0, 50000])
def test_cr15_account_total_limit_still_refused_at_any_view_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guards,
    second_views: int | None,
) -> None:
    cfg, conn, camp, net = _build_world(
        tmp_path,
        monkeypatch,
        uid=UUID_LIMIT,
        min_views=1500,
        required_tags=["#brand"],
        max_per_account=1,
        accounts_spec=[
            {"id": "ig1", "platform": "instagram", "handle": "ig1.clips", "connected": True},
            {"id": "ig2", "platform": "instagram", "handle": "ig2.clips", "connected": True},
        ],
    )
    try:
        # First post on ig1 (0 views) is handed in and uses ig1's single slot.
        _seed_post(
            conn,
            cfg,
            camp,
            net,
            post_id=1,
            clip_id="clip-ig1-first",
            account_id="ig1",
            platform="instagram",
            handle="ig1.clips",
            post_url="https://www.instagram.com/reel/CR15LIM1/",
            caption="First clip #brand #ad",
            views=0,
        )
        loop.submit_stage(conn, cfg, now=NOW)
        assert len(net.submissions) == 1
        assert net.submissions[0]["content_url"] == "https://www.instagram.com/reel/CR15LIM1/"

        # Second post on the same account ig1 must be refused even at 50,000 views.
        _seed_post(
            conn,
            cfg,
            camp,
            net,
            post_id=2,
            clip_id="clip-ig1-second",
            account_id="ig1",
            platform="instagram",
            handle="ig1.clips",
            post_url="https://www.instagram.com/reel/CR15LIM2/",
            caption="Second clip #brand #ad",
            views=second_views,
        )
        actions_2 = loop.submit_stage(conn, cfg, now=NOW + timedelta(hours=2))

        assert any(a.get("post") == 2 and a.get("status") != "submitted" for a in actions_2), actions_2
        assert len(net.submissions) == 1
        subs_2 = _stored_submissions(conn, post_id=2)
        assert not any(r["status"] == "submitted" for r in subs_2)

        # Control: a different linked account ig2 is still under its limit and submits at 0 views.
        _seed_post(
            conn,
            cfg,
            camp,
            net,
            post_id=3,
            clip_id="clip-ig2-first",
            account_id="ig2",
            platform="instagram",
            handle="ig2.clips",
            post_url="https://www.instagram.com/reel/CR15LIM3/",
            caption="Other account clip #brand #ad",
            views=0,
            posted_at=NOW + timedelta(hours=3),
        )
        loop.submit_stage(conn, cfg, now=NOW + timedelta(hours=4))
        assert len(net.submissions) == 2
        assert net.submissions[1]["content_url"] == "https://www.instagram.com/reel/CR15LIM3/"
        assert net.submissions[1]["account_id"] == "ig2"
        assert not guards.net
    finally:
        conn.close()


def test_cr15_account_daily_limit_still_refused_above_min_views(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guards,
) -> None:
    cfg, conn, camp, net = _build_world(
        tmp_path,
        monkeypatch,
        uid=UUID_DAILY_LIMIT,
        min_views=1500,
        required_tags=["#brand"],
        max_per_account=10,
        max_per_day_per_account=1,
    )
    try:
        _seed_post(
            conn,
            cfg,
            camp,
            net,
            post_id=1,
            clip_id="clip-day-1",
            account_id="ig1",
            platform="instagram",
            handle="ig1.clips",
            post_url="https://www.instagram.com/reel/CR15DAY1/",
            caption="Daily one #brand #ad",
            views=0,
            posted_at=NOW,
        )
        loop.submit_stage(conn, cfg, now=NOW)
        assert len(net.submissions) == 1

        _seed_post(
            conn,
            cfg,
            camp,
            net,
            post_id=2,
            clip_id="clip-day-2",
            account_id="ig1",
            platform="instagram",
            handle="ig1.clips",
            post_url="https://www.instagram.com/reel/CR15DAY2/",
            caption="Daily two #brand #ad",
            views=50000,
            posted_at=NOW + timedelta(minutes=10),
        )
        actions_2 = loop.submit_stage(conn, cfg, now=NOW + timedelta(hours=2))

        assert any(a.get("post") == 2 and a.get("status") != "submitted" for a in actions_2), actions_2
        assert len(net.submissions) == 1
        assert not any(r["status"] == "submitted" for r in _stored_submissions(conn, post_id=2))
        assert not guards.net
    finally:
        conn.close()


@pytest.mark.parametrize("post_status", ["pending", "unknown", "failed", "failed_safe", "lost"])
def test_cr15_unpublished_post_never_handed_in_even_above_min_views(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guards,
    post_status: str,
) -> None:
    cfg, conn, camp, net = _build_world(
        tmp_path,
        monkeypatch,
        uid=UUID_MAIN,
        min_views=1500,
        required_tags=["#brand"],
    )
    try:
        _seed_post(
            conn,
            cfg,
            camp,
            net,
            post_id=1,
            clip_id=f"clip-{post_status}",
            account_id="ig1",
            platform="instagram",
            handle="ig1.clips",
            post_url=f"https://www.instagram.com/reel/CR15_{post_status}/",
            caption="Unpublished #brand #ad",
            status=post_status,
            views=50000,
        )
        loop.submit_stage(conn, cfg, now=NOW)

        assert net.submissions == []
        assert _stored_submissions(conn, post_id=1) == []
        assert not guards.net
    finally:
        conn.close()


def test_cr15_already_handed_in_never_sent_twice_including_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guards,
    browser,
) -> None:
    cfg, conn, camp, net = _build_world(
        tmp_path,
        monkeypatch,
        uid=UUID_MAIN,
        min_views=1500,
        required_tags=["#brand"],
    )
    post_url = "https://www.instagram.com/reel/CR15ONCE/"
    _seed_post(
        conn,
        cfg,
        camp,
        net,
        post_id=1,
        clip_id="clip-once",
        account_id="ig1",
        platform="instagram",
        handle="ig1.clips",
        post_url=post_url,
        caption="Handed in once #brand #ad",
        views=0,
    )

    # First pass hands the post in.
    loop.submit_stage(conn, cfg, now=NOW)
    assert len(net.submissions) == 1
    first_ref = net.submissions[0]["ref"]
    subs_after_first = _stored_submissions(conn, post_id=1)
    assert len(subs_after_first) == 1
    assert subs_after_first[0]["status"] == "submitted"
    assert subs_after_first[0]["marketplace_ref"] == first_ref

    # Second pass in the same loop process (past pacing cooldown, still below min_views) must not resend.
    conn.execute(
        "INSERT INTO metrics(post_id, ts, views, likes, comments) VALUES(1, ?, 1499, 0, 0)",
        ((NOW + timedelta(hours=2)).isoformat(),),
    )
    conn.commit()
    loop.submit_stage(conn, cfg, now=NOW + timedelta(hours=2))
    assert len(net.submissions) == 1
    conn.close()

    # Simulated full loop restart: fresh Config and fresh SQLite connection, now above min_views.
    cfg_restarted = Config(
        home=cfg.home,
        data_dir=cfg.data_dir,
        accounts=list(cfg.accounts),
    )
    conn_restarted = db.connect(cfg_restarted)
    try:
        conn_restarted.execute(
            "INSERT INTO metrics(post_id, ts, views, likes, comments) VALUES(1, ?, 10000, 0, 0)",
            ((NOW + timedelta(hours=4)).isoformat(),),
        )
        conn_restarted.commit()

        loop.submit_stage(conn_restarted, cfg_restarted, now=NOW + timedelta(hours=4))
        loop.submit_stage(conn_restarted, cfg_restarted, now=NOW + timedelta(hours=6))

        assert len(net.submissions) == 1, f"post was sent more than once across restart: {net.submissions}"
        subs_after_restart = _stored_submissions(conn_restarted, post_id=1)
        assert len(subs_after_restart) == 1
        assert subs_after_restart[0]["status"] == "submitted"
        assert subs_after_restart[0]["marketplace_ref"] == first_ref
        assert not guards.net and not browser.touched
    finally:
        conn_restarted.close()


# =============================================================================
# 4. Owner-facing display stays honest below the view minimum
# =============================================================================


@pytest.mark.parametrize("views", [None, 0, 12, 1499])
def test_cr15_owner_display_not_earning_or_paid_below_min_views(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guards,
    views: int | None,
) -> None:
    cfg, conn, camp, net = _build_world(
        tmp_path,
        monkeypatch,
        uid=UUID_MAIN,
        min_views=1500,
        rate="3.0",
        required_tags=["#brand"],
    )
    try:
        _seed_post(
            conn,
            cfg,
            camp,
            net,
            post_id=1,
            clip_id="clip-honest",
            account_id="ig1",
            platform="instagram",
            handle="ig1.clips",
            post_url="https://www.instagram.com/reel/CR15HONEST/",
            caption="Honest reporting #brand #ad",
            views=views,
        )
        loop.submit_stage(conn, cfg, now=NOW)
        assert len(net.submissions) == 1

        st_below = remote.tick(
            conn,
            cfg,
            now=NOW,
            git=lambda *_a, **_k: (0, "", ""),
            publish=lambda *_a, **_k: None,
            loop_alive=lambda: True,
        )
        posts_below = st_below["posts"]
        recent_below = st_below["recent_posts"]
        earnings_below = st_below["earnings"]
        money_below = st_below["money"]
        summary_below = report_earnings.summarize_earnings(conn)

        assert len(posts_below) == 1
        p0 = posts_below[0]
        assert p0["submission"] == "submitted"
        assert p0["est_payable_usd"] in (None, 0.0)
        assert p0["est_usd"] in (None, 0.0)
        assert p0["paid_usd"] in (None, 0.0)
        assert p0["net_usd"] in (None, 0.0)
        if views is not None:
            assert p0["est_payable_usd"] == 0.0
            assert p0["pay_reason"]["code"] == "below_min_views"
            assert p0["pay_reason"]["have"] == views
            assert p0["pay_reason"]["need"] == 1500
            assert payout.payable_usd(camp, "instagram", views) == 0.0
            assert summary_below["pending_below_min_views_count"] == 1
        else:
            assert p0["est_payable_usd"] is None
            assert p0["pay_reason"]["code"] != "paid"

        rp0 = recent_below[0]
        assert rp0["submission"] == "submitted"
        assert rp0["est_payable_usd"] in (None, 0.0)
        assert rp0["est_usd"] == 0.0
        assert rp0["paid_usd"] == 0.0

        assert earnings_below["paid_usd"] == 0.0
        assert earnings_below["est_usd"] == 0.0
        assert earnings_below["est_payable_usd"] in (None, 0.0)

        assert money_below["approved_posts"] == 0
        assert money_below["approved_net_usd"] in (None, 0.0)
        assert money_below["pending_net_usd"] in (None, 0.0)

        assert summary_below["paid_out_usd"] == 0.0
        assert summary_below["approved_accrued_gross_usd"] == 0.0
        assert summary_below["approved_accrued_net_usd"] == 0.0
        assert summary_below["est_usd"] == 0.0
        assert summary_below["pending_met_min_views_count"] == 0

        # Control: once the same handed-in post reaches the 1,500 view minimum,
        # estimated payable earnings become positive (while paid stays 0 until paid).
        conn.execute(
            "INSERT INTO metrics(post_id, ts, views, likes, comments) VALUES(1, ?, 1500, 0, 0)",
            ((NOW + timedelta(hours=2)).isoformat(),),
        )
        conn.commit()
        st_at = remote.tick(
            conn,
            cfg,
            now=NOW + timedelta(hours=2),
            git=lambda *_a, **_k: (0, "", ""),
            publish=lambda *_a, **_k: None,
            loop_alive=lambda: True,
        )
        summary_at = report_earnings.summarize_earnings(conn)
        assert payout.payable_usd(camp, "instagram", 1500) > 0.0
        assert st_at["posts"][0]["est_payable_usd"] > 0.0
        assert st_at["posts"][0]["pay_reason"]["code"] != "below_min_views"
        assert st_at["earnings"]["est_payable_usd"] > 0.0
        assert st_at["earnings"]["paid_usd"] == 0.0
        assert summary_at["est_usd"] > 0.0
        assert summary_at["pending_met_min_views_count"] == 1
        assert summary_at["paid_out_usd"] == 0.0
        assert not guards.net
    finally:
        conn.close()


def test_cr15_owner_display_honest_when_approved_in_review_below_min_views(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guards,
) -> None:
    cfg, conn, camp, net = _build_world(
        tmp_path,
        monkeypatch,
        uid=UUID_MAIN,
        min_views=1500,
        rate="3.0",
        required_tags=["#brand"],
    )
    try:
        _seed_post(
            conn,
            cfg,
            camp,
            net,
            post_id=1,
            clip_id="clip-approved-low",
            account_id="ig1",
            platform="instagram",
            handle="ig1.clips",
            post_url="https://www.instagram.com/reel/CR15APPLOW/",
            caption="Approved below min #brand #ad",
            views=12,
        )
        loop.submit_stage(conn, cfg, now=NOW)
        assert len(net.submissions) == 1

        # Marketplace approves the handed-in clip while views are still 12 of 1,500.
        conn.execute(
            "UPDATE submissions SET status='approved', cr_views=12, views_to_min=1500, "
            "paid_usd=0.0, payout_status='pending' WHERE post_id=1"
        )
        conn.commit()

        st = remote.tick(
            conn,
            cfg,
            now=NOW + timedelta(minutes=30),
            git=lambda *_a, **_k: (0, "", ""),
            publish=lambda *_a, **_k: None,
            loop_alive=lambda: True,
        )
        summary = report_earnings.summarize_earnings(conn)

        p0 = st["posts"][0]
        assert p0["est_payable_usd"] == 0.0
        assert p0["est_usd"] == 0.0
        assert p0["paid_usd"] == 0.0
        assert p0["net_usd"] in (None, 0.0)
        assert p0["pay_reason"]["code"] == "below_min_views"

        assert st["earnings"]["est_payable_usd"] == 0.0
        assert st["earnings"]["est_usd"] == 0.0
        assert st["earnings"]["paid_usd"] == 0.0
        assert st["money"]["approved_net_usd"] in (None, 0.0)
        assert summary["paid_out_usd"] == 0.0
        assert summary["approved_accrued_net_usd"] == 0.0
        assert summary["est_usd"] == 0.0
        assert not guards.net
    finally:
        conn.close()
