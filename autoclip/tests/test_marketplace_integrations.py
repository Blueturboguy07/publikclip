"""Comprehensive verification tests for ContentRewards, Clipster, and Vyro integrations,
Beast Games compliance & geo-rate routing, Frame.io footage staging, and the PublikClip JSON bridge."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from autoclip import cli, compliance, connections, db, fetch, marketplace_api, scout, submit
from autoclip.scout import clipster as scout_clipster
from autoclip.scout import vyro as scout_vyro
from autoclip.scout.base import ScoutContext
from autoclip.scout.scoring import Priors
from autoclip.submit import clipster as submit_clipster_mod
from autoclip.submit import sync_clipster as sync_clipster_mod
from autoclip.submit import sync_vyro as sync_vyro_mod
from autoclip.submit import vyro as submit_vyro_mod
from autoclip.types import Campaign


class SimpleFakePage:
    def __init__(self, url: str, selectors: set[str] | None = None, broken_locator: bool = False) -> None:
        self.url = url
        self._selectors = selectors or set()
        self._broken = broken_locator

    def locator(self, sel: str):
        if self._broken:
            raise AttributeError("broken locator mock")
        matched = sel in self._selectors

        class _Loc:
            def count(self_inner) -> int:
                return 1 if matched else 0

        return _Loc()


class MockJsonScoutClient:
    tripped = None

    def __init__(self, json_map: dict[str, Any] | None = None, text_map: dict[str, str] | None = None) -> None:
        self.json_map = json_map or {}
        self.text_map = text_map or {}
        self.calls: list[tuple[str, str]] = []

    def get_json(self, url: str, **_kw: Any) -> Any:
        self.calls.append(("json", url))
        if url not in self.json_map:
            raise RuntimeError(f"unmocked json url: {url}")
        val = self.json_map[url]
        if isinstance(val, Exception):
            raise val
        return val

    def get_text(self, url: str, **_kw: Any) -> str:
        self.calls.append(("text", url))
        if url not in self.text_map:
            raise RuntimeError(f"unmocked text url: {url}")
        return self.text_map[url]


class RouteMockApiClient:
    """In-memory REST API mock recording `(method, url, json)` calls."""

    def __init__(self, routes: dict[tuple[str, str], Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, Any]] = []

    def _dispatch(self, method: str, url: str, json: Any = None, **_kw: Any) -> Any:
        self.calls.append((method, url, json))
        for (m, pat), val in self.routes.items():
            if m == method and (url == pat or url.endswith(pat)):
                return val(url, json) if callable(val) else val
        raise AssertionError(f"Unexpected API request: {method} {url}")

    def get(self, url: str, **kw: Any) -> Any:
        return self._dispatch("GET", url, **kw)

    def post(self, url: str, **kw: Any) -> Any:
        return self._dispatch("POST", url, **kw)


# ---------------------------------------------------------------------------
# 1. Verified Marketplace Login Probes (connections.py)
# ---------------------------------------------------------------------------

def test_verified_home_urls_and_probes_across_all_three_marketplaces():
    assert connections.HOME_URLS == {
        "contentrewards": "https://contentrewards.com/",
        "vyro": "https://app.vyro.com/",
        "clipster": "https://www.clipster.com/discover",
    }

    # Vyro: app.vyro.com connected markers vs /login redirect vs marketing root vyro.com
    assert connections._probe(SimpleFakePage("https://app.vyro.com/", {'a[href="/campaigns/add-clips"]'}), "vyro") == "connected"
    assert connections._probe(SimpleFakePage("https://app.vyro.com/dashboard", {'a[href="/earnings"]'}), "vyro") == "connected"
    assert connections._probe(SimpleFakePage("https://app.vyro.com/login", set()), "vyro") == "needs_login"
    assert connections._probe(SimpleFakePage("https://app.vyro.com/", {'a[href="/login"]'}), "vyro") == "needs_login"
    # Marketing root vyro.com always renders Log in even when signed in -> must stay nomarker/unverified
    assert connections._probe(SimpleFakePage("https://vyro.com/", {'a[href="/login"]'}), "vyro") == "unverified"

    # Clipster: discover connected markers vs login link
    assert connections._probe(SimpleFakePage("https://www.clipster.com/discover", {"button#profile-menu-button"}), "clipster") == "connected"
    assert connections._probe(SimpleFakePage("https://www.clipster.com/discover", {'a[href="/activity/campaigns"]'}), "clipster") == "connected"
    assert connections._probe(SimpleFakePage("https://www.clipster.com/discover", {'a[href*="client.clipster.com/login"]'}), "clipster") == "needs_login"
    assert connections._probe(SimpleFakePage("https://www.clipster.com/discover", set()), "clipster") == "unverified"

    # ContentRewards + broken mock page resilience
    assert connections._probe(SimpleFakePage("https://contentrewards.com/", set()), "contentrewards") == "connected"
    assert connections._probe(SimpleFakePage("https://contentrewards.com/", {'a[href^="/login"]'}), "contentrewards") == "needs_login"
    assert connections._probe(SimpleFakePage("https://contentrewards.com/", set(), broken_locator=True), "contentrewards") == "unverified"


# ---------------------------------------------------------------------------
# 2. Clipster & Vyro Public API Scouts + Beast Games Geo Rules + Hygiene
# ---------------------------------------------------------------------------

def test_clipster_public_api_scout_extracts_beast_games_geo_rules_and_compliance(make_env):
    env = make_env()
    beast_uuid = "0a1b2c3d-1111-4222-8333-abcdef012345"
    list_item = {
        "id": beast_uuid,
        "title": "Beast Games Season Clips",
        "type": "CAMPAIGN_TYPE_CLIPPING",
        "status": "CAMPAIGN_STATUS_ACTIVE",
        "rate_per_one_thousand_views": 1.0,
        "minimum_views_for_earnings": 1000,
        "max_earnings": 25000.0,
        "statistics": {"potential_earnings": 4200.0},
        "max_earnings_per_submission": 500.0,
        "is_application_only": False,
        "disable_dashboard_submissions": False,
    }
    detail_item = {
        "id": beast_uuid,
        "allowed_platforms": ["INSTAGRAM", "YOUTUBE_SHORTS", "TIKTOK"],
        "asset_links": [
            {"url": "https://f.io/BeastGamesRawEp1"},
            {"url": "https://drive.google.com/drive/folders/1BeastFolderID"},
        ],
        "caption_requirements": "Must include #BeastGames and tag @MrBeast in caption",
        "minimum_submission_duration_seconds": 15,
        "geo_restrictions_enabled": True,
        "geo_rules": [
            {"country": "US", "platform": "instagram", "rate_per_one_thousand_views": 1.0},
            {"country": "US", "platform": "youtube", "rate_per_one_thousand_views": 0.0},
            {"country": "US", "platform": "tiktok", "rate_per_one_thousand_views": 0.0},
        ],
    }

    client = MockJsonScoutClient(
        json_map={
            scout_clipster.PUBLIC_API_LIST_URL: {"campaigns": [list_item]},
            scout_clipster.PUBLIC_API_DETAIL_URL.format(uuid=beast_uuid): {"campaign": detail_item},
        }
    )
    ctx = ScoutContext(
        conn=env.conn,
        cfg=env.cfg,
        priors=Priors(),
        client=client,
        now=datetime(2026, 12, 19, 12, tzinfo=timezone.utc),
    )
    camps = scout_clipster.ClipsterAdapter().fetch(ctx)
    assert len(camps) == 1
    bg = camps[0]
    assert bg.id == f"clipster-{beast_uuid}"
    assert bg.min_views == 1000
    assert bg.budget_total == 25000.0
    assert bg.budget_spent == 4200.0
    assert bg.max_payout_per_clip == 500.0
    assert bg.min_length_s == 15.0
    assert "#BeastGames" in bg.required_tags
    assert "@MrBeast" in bg.required_mentions
    assert "https://f.io/BeastGamesRawEp1" in bg.source_footage_urls
    assert bg.score_factors["geo_rules"] == detail_item["geo_rules"]

    # Verify Beast Games US geo-rate enforcement: YouTube & TikTok are $0.00 in US, Instagram is $1.00/1k!
    assert compliance.platform_earns_in_country(bg, "instagram", "US") is True
    assert compliance.platform_earns_in_country(bg, "youtube", "US") is False
    assert compliance.platform_earns_in_country(bg, "tiktok", "US") is False


def test_vyro_catalog_json_scout_computes_dynamic_payout_delay_and_closes_stale_campaigns(make_env):
    env = make_env()
    env.cfg.deadline = datetime(2027, 1, 14, tzinfo=timezone.utc).date()
    now_dt = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)

    # Seed stale/404 and trailer campaigns that were previously new/joined
    stale_kotor = Campaign(id="vyro-kotor-6be9f594", source="vyro", url="https://vyro.com/campaigns/kotor", title="KOTOR", status="joined")
    locked_trailer = Campaign(id="vyro-beast-games-season-3-trailer-xyz", source="vyro", url="https://vyro.com/campaigns/bg3", title="Beast Games Trailer", status="new")
    db.save_campaign(env.conn, stale_kotor)
    db.set_campaign_status(env.conn, stale_kotor.id, "joined")
    db.save_campaign(env.conn, locked_trailer)
    db.set_campaign_status(env.conn, locked_trailer.id, "new")

    catalog_items = [
        {
            "_id": "6b1d7a6d35c608415ac1b760",
            "slug": "mrbeast-beast-games-ep1",
            "title": "MrBeast Beast Games Episode 1",
            "brandName": "MrBeast",
            "platforms": ["instagram", "tiktok", "youtube"],
            "cpm": 3.0,
            "totalBudget": 50000.0,
            "remainingBudget": 32500.0,
            "endDate": "2026-12-26T00:00:00Z",  # 7 days away -> payout_delay_days = 7 + 9 = 16 (passes 26.5d window, whereas hardcoded 21 fails!)
            "brief": "<p>Clip raw footage from https://f.io/MrBeastEp1Share and use #BeastGames @MrBeast</p>",
            "isLocked": False,
        },
        {
            "_id": "6b1d7a6d35c608415ac1b769",
            "slug": "beast-games-season-3-trailer-xyz",
            "title": "Beast Games Trailer",
            "platforms": ["tiktok"],
            "cpm": 1.5,
            "totalBudget": 10000.0,
            "remainingBudget": 0.0,
            "isLocked": True,
        },
    ]
    # Add 4 more active campaigns so active count >= 5 triggers stale/locked hygiene
    for idx in range(2, 6):
        catalog_items.append(
            {
                "_id": f"6b1d7a6d35c608415ac1b77{idx}",
                "slug": f"active-creator-{idx}",
                "title": f"Active Creator Podcast {idx}",
                "platforms": ["instagram", "youtube"],
                "cpm": 2.0,
                "totalBudget": 10000.0,
                "remainingBudget": 8000.0,
                "endDate": "2026-12-25T00:00:00Z",
                "brief": "Watch https://drive.google.com/drive/folders/1FolderAbc",
                "isLocked": False,
            }
        )

    client = MockJsonScoutClient(json_map={scout_vyro.PUBLIC_CATALOG_URL: {"campaigns": catalog_items}})
    scout.run(env.conn, env.cfg, adapters=[scout_vyro.VyroAdapter()], client=client, now=now_dt)

    mrbeast = db.get_campaign(env.conn, "vyro-mrbeast-beast-games-ep1")
    assert mrbeast is not None
    assert mrbeast.score_factors["vyro_id"] == "6b1d7a6d35c608415ac1b760"
    assert mrbeast.budget_total == 50000.0
    assert mrbeast.budget_spent == 17500.0
    assert mrbeast.payout_delay_days == 16  # 7 days until 2026-12-26 + 9 = 16 <= 21!
    assert not mrbeast.score_factors.get("gated"), mrbeast.score_factors
    assert "https://f.io/MrBeastEp1Share" in mrbeast.source_footage_urls
    assert "#BeastGames" in mrbeast.required_tags
    assert "@MrBeast" in mrbeast.required_mentions

    # Both the unseen 404 campaign AND the newly-locked trailer campaign are closed!
    st_kotor = env.conn.execute("SELECT status FROM campaigns WHERE id=?", (stale_kotor.id,)).fetchone()["status"]
    st_trailer = env.conn.execute("SELECT status FROM campaigns WHERE id=?", (locked_trailer.id,)).fetchone()["status"]
    assert st_kotor == "closed"
    assert st_trailer == "closed"


# ---------------------------------------------------------------------------
# 3. Clipster Submit & Sync (submit/clipster.py + submit/sync_clipster.py)
# ---------------------------------------------------------------------------

def test_clipster_submit_and_sync_full_lifecycle(make_env):
    env = make_env()
    uuid = "a1b2c3d4-5555-4666-8777-999900001111"
    camp = Campaign(
        id=f"clipster-{uuid}",
        source="clipster",
        url=f"https://www.clipster.com/discover?type=clipping&openedCampaignId={uuid}",
        title="Clipster Gaming Creator",
        platforms=["instagram", "tiktok"],
        cpm_by_platform={"instagram": 2.0, "tiktok": 2.0},
        min_views=2000,
        required_tags=["#GamingClip"],
        min_length_s=12.0,
    )
    db.save_campaign(env.conn, camp)

    # 1) OAuth account not linked -> needs_oauth_link without crashing
    unlinked_client = RouteMockApiClient(
        {("GET", f"/campaigns/{uuid}/account-eligibility"): {"eligible": False, "platforms": {"instagram": False}}}
    )
    res_oauth = submit_clipster_mod.submit_clipster_url(
        env.conn,
        env.cfg,
        post_url="https://www.instagram.com/reel/CL_TEST_1/",
        campaign=camp,
        platform="instagram",
        client=unlinked_client,
    )
    assert res_oauth.status == "needs_oauth_link"

    # 2) Compliance check blocks missing hashtag when caption is provided
    res_comp = submit_clipster_mod.submit_clipster_url(
        env.conn,
        env.cfg,
        post_url="https://www.instagram.com/reel/CL_TEST_1/",
        campaign=camp,
        platform="instagram",
        caption="Great moment without required tag",
        duration_s=20.0,
        client=unlinked_client,
    )
    assert res_comp.status == "compliance_failed"
    assert "missing_required_tag:#GamingClip" in (res_comp.marketplace_ref or "")

    # 3) Happy-path submit -> eligibility -> check -> submissions-async -> DB row
    ok_client = RouteMockApiClient(
        {
            ("GET", f"/campaigns/{uuid}/account-eligibility"): {
                "eligible": True,
                "platforms": {"instagram": {"eligible": True, "connected": True}},
            },
            ("POST", f"/campaigns/{uuid}/submissions/check"): {"valid": True, "eligible": True},
            ("POST", f"/campaigns/{uuid}/submissions-async"): {"id": "req-clipster-901", "status": "processing"},
        }
    )
    sub = submit_clipster_mod.submit_clipster_url(
        env.conn,
        env.cfg,
        post_url="https://www.instagram.com/reel/CL_TEST_1/",
        campaign=camp,
        platform="instagram",
        caption="Insane clutch! #GamingClip",
        duration_s=24.0,
        client=ok_client,
    )
    assert sub.status == "submitted"
    assert sub.marketplace_ref == "req-clipster-901"

    # 4) Sync Clipster -> maps eligible -> approved, applies 5% fee (net = gross * 0.95), reads wallet statistics
    sync_client = RouteMockApiClient(
        {
            ("GET", "/submissions/submission-requests?limit=50&page=1&sort=-campaign"): {
                "submission_requests": [
                    {
                        "id": "req-clipster-901",
                        "campaign_id": uuid,
                        "content_url": "https://www.instagram.com/reel/CL_TEST_1/",
                        "status": "eligible",
                        "views": 10000,
                        "minimum_views_for_earnings": 2000,
                        "earnings": 20.0,
                    }
                ]
            },
            ("GET", "/users/statistics"): {"wallet_balance": 47.5},
        }
    )
    summary = sync_clipster_mod.sync_clipster(env.conn, env.cfg, client=sync_client)
    assert summary["ok"] is True
    assert summary["approved"] == 1
    assert summary["accrued_gross_usd"] == 20.0
    assert summary["accrued_net_usd"] == 19.0  # 20.0 * 0.95
    assert summary["wallet_balance_usd"] == 47.5

    row = env.conn.execute("SELECT cr_status, cr_views, views_to_min, accrued_gross_usd, accrued_net_usd FROM submissions WHERE id=?", (sub.id,)).fetchone()
    assert row["cr_status"] == "approved"
    assert row["cr_views"] == 10000
    assert row["views_to_min"] == 0
    assert row["accrued_net_usd"] == 19.0


# ---------------------------------------------------------------------------
# 4. Vyro Submit & Sync (submit/vyro.py + submit/sync_vyro.py)
# ---------------------------------------------------------------------------

def test_vyro_submit_and_sync_handles_join_throttle_locked_and_payouts(make_env):
    env = make_env()
    vyro_id = "6b1d7a6d35c608415ac1b760"
    camp = Campaign(
        id="vyro-mrbeast-beast-games",
        source="vyro",
        url="https://vyro.com/campaigns/mrbeast-beast-games",
        title="MrBeast Beast Games",
        platforms=["instagram", "tiktok"],
        cpm_by_platform={"instagram": 3.0, "tiktok": 3.0},
        min_views=5000,
        budget_total=50000.0,
        budget_spent=10000.0,
        score_factors={"vyro_id": vyro_id, "slug": "mrbeast-beast-games", "inputs": {"status": "active", "budget_remaining_usd": 40000.0}},
    )
    db.save_campaign(env.conn, camp)

    # 1) Throttled cap check -> status="throttled"
    throttled_client = RouteMockApiClient(
        {
            ("POST", "/auth/refresh"): {"accessToken": "jwt-vyro-test"},
            ("GET", "/catalog/campaigns/slug/mrbeast-beast-games"): {"_id": vyro_id, "isLocked": False, "remainingBudget": 40000.0},
            ("GET", "/social-accounts"): {"socialAccounts": [{"_id": "sa-ig-1", "platform": "instagram", "connectionType": "oauth", "status": "active"}]},
            ("GET", "/enrollments"): {"enrollments": []},
            ("POST", f"/campaigns/{vyro_id}/members/join"): {"ok": True},
            ("GET", f"/clips/throttle-status/{vyro_id}"): {"throttled": True, "remainingPending": 0},
        }
    )
    thr_res = submit_vyro_mod.submit_vyro_url(
        env.conn, env.cfg, post_url="https://www.instagram.com/reel/VY_1/", campaign=camp, client=throttled_client
    )
    assert thr_res.status == "throttled"

    # 2) Happy path -> enrolls if needed, pre-check, POST /clips/v2 -> submitted
    ok_client = RouteMockApiClient(
        {
            ("POST", "/auth/refresh"): {"accessToken": "jwt-vyro-test"},
            ("GET", "/catalog/campaigns/slug/mrbeast-beast-games"): {"_id": vyro_id, "isLocked": False, "remainingBudget": 40000.0},
            ("GET", "/social-accounts"): {"socialAccounts": [{"_id": "sa-ig-1", "platform": "instagram", "connectionType": "oauth", "status": "active"}]},
            ("GET", "/enrollments"): {"enrollments": [vyro_id]},
            ("GET", f"/clips/throttle-status/{vyro_id}"): {"throttled": False, "canSubmit": True, "remaining": 3},
            ("POST", "/clips/pre-check"): {"valid": True},
            ("POST", "/clips/v2"): {"clip": {"_id": "vy-clip-777"}},
        }
    )
    sub = submit_vyro_mod.submit_vyro_url(
        env.conn, env.cfg, post_url="https://www.instagram.com/reel/VY_1/", campaign=camp, client=ok_client
    )
    assert sub.status == "submitted"
    assert sub.marketplace_ref == "vy-clip-777"

    # 3) Locked campaign marks DB campaign closed and returns campaign_locked
    locked_client = RouteMockApiClient(
        {
            ("POST", "/auth/refresh"): {"accessToken": "jwt-vyro-test"},
            ("GET", "/catalog/campaigns/slug/mrbeast-beast-games"): {"_id": vyro_id, "isLocked": True, "remainingBudget": 0.0},
        }
    )
    locked_res = submit_vyro_mod.submit_vyro_url(
        env.conn, env.cfg, post_url="https://www.instagram.com/reel/VY_2/", campaign=camp, client=locked_client
    )
    assert locked_res.status == "campaign_locked"
    assert env.conn.execute("SELECT status FROM campaigns WHERE id=?", (camp.id,)).fetchone()["status"] == "closed"

    # 4) Sync Vyro -> maps approved & rejected with reviewer note, 0% clipper fee
    sync_client = RouteMockApiClient(
        {
            ("POST", "/auth/refresh"): {"accessToken": "jwt-vyro-test"},
            ("GET", "/clips"): {
                "clips": [
                    {
                        "_id": "vy-clip-777",
                        "campaignId": vyro_id,
                        "videoUrl": "https://www.instagram.com/reel/VY_1/",
                        "status": "approved",
                        "verifiedViews": 15000,
                        "minViews": 5000,
                        "earnings": 45.0,
                    },
                    {
                        "_id": "vy-clip-778",
                        "campaignId": vyro_id,
                        "videoUrl": "https://www.instagram.com/reel/VY_REJ/",
                        "status": "rejected",
                        "verifiedViews": 900,
                        "minViews": 5000,
                        "earnings": 0.0,
                        "rejectionReason": "Missing @MrBeast mention in caption",
                    },
                ]
            },
            ("GET", "/payouts/balance"): {"availableBalance": 45.0},
        }
    )
    vy_sum = sync_vyro_mod.sync_vyro(env.conn, env.cfg, client=sync_client)
    assert vy_sum["ok"] is True
    assert vy_sum["approved"] == 1
    assert vy_sum["rejected"] == 1
    assert vy_sum["accrued_gross_usd"] == 45.0
    assert vy_sum["accrued_net_usd"] == 45.0
    assert vy_sum["wallet_balance_usd"] == 45.0


# ---------------------------------------------------------------------------
# 5. Dispatch, Geo-Rate Gating, Frame.io Fetch & Marketplace JSON Bridge / CLI
# ---------------------------------------------------------------------------

def test_can_post_to_campaign_enforces_beast_games_us_geo_rate_and_connection_status(make_env):
    env = make_env()
    beast = Campaign(
        id="clipster-0a1b2c3d",
        source="clipster",
        url="https://www.clipster.com/discover?openedCampaignId=0a1b2c3d",
        title="Beast Games Official",
        platforms=["instagram", "youtube", "tiktok"],
        cpm_by_platform={"instagram": 1.0, "youtube": 0.0, "tiktok": 0.0},
        score_factors={
            "geo_rules": [
                {"country": "US", "platform": "instagram", "rate_per_one_thousand_views": 1.0},
                {"country": "US", "platform": "youtube", "rate_per_one_thousand_views": 0.0},
                {"country": "US", "platform": "tiktok", "rate_per_one_thousand_views": 0.0},
            ]
        },
    )
    # US YouTube ($0.00) is always blocked even before checking connection
    ok_yt, why_yt = submit.can_post_to_campaign(env.conn, env.cfg, beast, "youtube")
    assert ok_yt is False and "platform_rate_zero:youtube" in why_yt

    # US Instagram ($1.00) requires Clipster connection to be 'connected'
    ok_ig_unconn, why_ig_unconn = submit.can_post_to_campaign(env.conn, env.cfg, beast, "instagram")
    assert ok_ig_unconn is False and why_ig_unconn == "marketplace_not_connected:clipster"

    env.conn.execute(
        "INSERT OR REPLACE INTO marketplace_connections(marketplace, profile_dir, status, detail, created_at) VALUES (?,?,?,?,?)",
        ("clipster", str(connections.profile_dir_for(env.cfg, "clipster")), "connected", "ok", "2026-12-19T00:00:00Z"),
    )
    env.conn.commit()
    ok_ig, why_ig = submit.can_post_to_campaign(env.conn, env.cfg, beast, "instagram")
    assert ok_ig is True and why_ig == "ok"


def test_frameio_share_downloader_prefers_long_raw_footage_over_short_trailer(tmp_path, monkeypatch):
    share_json = {
        "assets": [
            {"name": "beast_games_trailer_15s.mp4", "duration": 15.0, "original": "https://cdn.frame.io/trailer.mp4"},
            {"name": "beast_games_ep1_raw_master.mp4", "duration": 180.0, "original": "https://cdn.frame.io/raw_ep1.mp4"},
        ]
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if "f.io" in str(req.url):
            return httpx.Response(200, json=share_json)
        return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42" + b"0" * 1024, headers={"content-type": "video/mp4"})

    monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(fetch, "video_seconds", lambda p: 15.0 if "trailer" in p.name else 180.0)

    assert fetch.is_frameio("https://f.io/BeastShare") is True
    assert fetch.classify("https://f.io/BeastShare") == "video_site"
    files = fetch.default_downloader("https://f.io/BeastShare", tmp_path, max_items=2)
    assert [f.name for f in files] == ["beast_games_ep1_raw_master.mp4"]


def test_marketplace_api_and_cli_json_bridge_contract(make_env, capsys):
    env = make_env()
    beast = Campaign(
        id="clipster-0a1b2c3d",
        source="clipster",
        url="https://www.clipster.com/discover?openedCampaignId=0a1b2c3d",
        title="Beast Games Season Clips",
        platforms=["instagram", "youtube", "tiktok"],
        cpm_by_platform={"instagram": 1.0, "youtube": 0.0, "tiktok": 0.0},
        min_views=1000,
        budget_total=20000.0,
        budget_spent=5000.0,
        source_footage_urls=["https://www.youtube.com/watch?v=dQw4w9WgXcQ"],
        required_tags=["#BeastGames"],
        required_mentions=["@MrBeast"],
        score=88.5,
        score_factors={
            "geo_rules": [
                {"country": "US", "platform": "instagram", "rate_per_one_thousand_views": 1.0},
                {"country": "US", "platform": "youtube", "rate_per_one_thousand_views": 0.0},
                {"country": "US", "platform": "tiktok", "rate_per_one_thousand_views": 0.0},
            ]
        },
    )
    db.save_campaign(env.conn, beast)
    sub = db.insert_submission(
        env.conn,
        post_id=None,
        campaign_id=beast.id,
        status="approved",
        marketplace_ref="req-bg-1",
        cr_status="approved",
    )
    db.update_submission_sync(
        env.conn,
        sub.id,
        cr_views=12000,
        views_to_min=0,
        accrued_gross_usd=12.0,
        accrued_net_usd=11.4,
    )
    db.kv_set(env.conn, f"submission_meta:{sub.id}", json.dumps({"post_url": "https://www.instagram.com/reel/BG1/", "platform": "instagram"}))

    # Test CLI `autoclip marketplace campaigns --json`
    rc1 = cli.main(["--home", str(env.home), "marketplace", "campaigns", "--json"])
    out1 = json.loads(capsys.readouterr().out)
    assert rc1 == 0 and out1["ok"] is True
    assert out1["counts"]["beast_games"] == 1
    card = out1["campaigns"][0]
    assert card["is_beast_games"] is True
    assert card["recommended_preset"] == "gaming_punch"
    assert set(card["us_zero_platforms"]) == {"youtube", "tiktok"}
    assert card["us_payable_platforms"] == ["instagram"]

    # Test CLI `autoclip marketplace clip-source <id> --json`
    rc2 = cli.main(["--home", str(env.home), "marketplace", "clip-source", beast.id, "--json"])
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0 and out2["ok"] is True
    assert out2["source_url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert out2["recommended_preset"] == "gaming_punch"

    # Test CLI `autoclip marketplace earnings --json`
    rc3 = cli.main(["--home", str(env.home), "marketplace", "earnings", "--json"])
    out3 = json.loads(capsys.readouterr().out)
    assert rc3 == 0 and out3["ok"] is True
    assert out3["accrued_net_usd"] == 11.4
    assert out3["by_marketplace"]["clipster"]["accrued_net_usd"] == 11.4
    assert out3["submissions"][0]["post_url"] == "https://www.instagram.com/reel/BG1/"


def test_clipster_and_vyro_scouts_fallback_to_html_when_public_api_fails(make_env):
    env = make_env()
    rsc_html = '<html><script>self.__next_f.push([1,"{\\"id\\":\\"99887766-1111-2222-3333-444455556666\\",\\"rate_per_one_thousand_views\\":2.5}"])</script></html>'
    rsc_parsed = scout_clipster.parse_rsc_campaigns(rsc_html)
    assert len(rsc_parsed) == 1 and rsc_parsed[0]["rate_per_one_thousand_views"] == 2.5

    # Vyro fallback when get_json raises
    fix_dir = Path(__file__).resolve().parents[1] / "src" / "autoclip" / "scout" / "fixtures"
    vyro_html = (fix_dir / "vyro_campaigns.html").read_text(encoding="utf-8")
    client = MockJsonScoutClient(
        json_map={scout_vyro.PUBLIC_CATALOG_URL: RuntimeError("network hiccup")},
        text_map={scout_vyro.LIST_URL: vyro_html},
    )
    ctx = ScoutContext(conn=env.conn, cfg=env.cfg, priors=Priors(), client=client, now=datetime(2026, 12, 19, 12, tzinfo=timezone.utc))
    vy_out = scout_vyro.VyroAdapter().fetch(ctx)
    assert len(vy_out) == 5 and all(c.source == "vyro" for c in vy_out)


def test_readonly_sqlite_cookie_extraction_never_locks_profile(make_env):
    from autoclip.submit._profile_auth import extract_marketplace_auth

    env = make_env()
    pdir = Path(connections.profile_dir_for(env.cfg, "vyro"))
    net_dir = pdir / "Default" / "Network"
    net_dir.mkdir(parents=True, exist_ok=True)
    # Create a fake SingletonLock to ensure read-only copy ignores lockfiles cleanly
    (pdir / "SingletonLock").write_text("locked-by-chrome", encoding="utf-8")
    cookie_db = net_dir / "Cookies"
    c = sqlite3.connect(str(cookie_db))
    c.execute("CREATE TABLE cookies(host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, last_access_utc INTEGER)")
    c.execute("INSERT INTO cookies VALUES ('.vyro.com', 'vyro_sid', 's%3Alive-session-xyz', X'', 100)")
    c.commit()
    c.close()

    extracted = extract_marketplace_auth(
        env.cfg,
        "vyro",
        host_suffix="vyro.com",
        cookie_names=("vyro_sid",),
        probe_url="https://app.vyro.com/",
    )
    assert extracted == {"vyro_sid": "s%3Alive-session-xyz"}
    assert (pdir / "SingletonLock").read_text(encoding="utf-8") == "locked-by-chrome"


def test_submit_vyro_post_row_expiry_oauth_missing_and_human_pace(make_env):
    env = make_env()
    camp = Campaign(
        id="vyro-podcast-1",
        source="vyro",
        url="https://vyro.com/campaigns/podcast-1",
        title="Podcast Clips",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 2.0},
        score_factors={"vyro_id": "6b1d7a6d35c608415ac1b799", "slug": "podcast-1", "inputs": {"status": "active", "budget_remaining_usd": 5000.0}},
    )
    db.save_campaign(env.conn, camp)

    # Old post (> 30 min) expires immediately
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(timespec="seconds")
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) VALUES ('', 'ig1', 'instagram', 'k-old', 'published', 'https://www.instagram.com/reel/OLD1/', ?)",
        (old_ts,),
    )
    env.conn.commit()
    old_post = env.conn.execute("SELECT * FROM posts WHERE idempotency_key='k-old'").fetchone()
    exp = submit_vyro_mod.submit_vyro(env.conn, env.cfg, post=old_post, campaign=camp)
    assert exp.status == "expired"

    # Fresh post with non-OAuth social account -> needs_oauth_link + human-pace pauses recorded when sleep_fn given
    fresh_ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) VALUES ('', 'ig1', 'instagram', 'k-fresh', 'published', 'https://www.instagram.com/reel/NEW1/', ?)",
        (fresh_ts,),
    )
    env.conn.commit()
    fresh_post = env.conn.execute("SELECT * FROM posts WHERE idempotency_key='k-fresh'").fetchone()
    sleeps: list[float] = []
    no_oauth_client = RouteMockApiClient(
        {
            ("POST", "/auth/refresh"): {"accessToken": "jwt"},
            ("GET", "/catalog/campaigns/slug/podcast-1"): {"_id": "6b1d7a6d35c608415ac1b799", "isLocked": False, "remainingBudget": 5000.0},
            ("GET", "/social-accounts"): {"socialAccounts": [{"_id": "sa-manual", "platform": "instagram", "connectionType": "bio_code", "status": "active"}]},
        }
    )
    res = submit_vyro_mod.submit_vyro(
        env.conn, env.cfg, post=fresh_post, campaign=camp, client=no_oauth_client, sleep_fn=sleeps.append
    )
    assert res.status == "needs_oauth_link"
    assert all(1.2 <= s <= 2.5 for s in sleeps) and len(sleeps) >= 2
