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

from autoclip import appdata, cli, compliance, connections, db, fetch, marketplace_api, scout, submit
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
        "clipping": "https://clipping.net/c/discover",
        "tryshoot": "https://tryshoot.com/",
    }
    assert list(connections.HOME_URLS.keys()) == [
        "contentrewards",
        "vyro",
        "clipster",
        "clipping",
        "tryshoot",
    ]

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

    # Try Shoot: no verified signed-in marker yet (SITE-3), login/Google OAuth -> needs_login
    assert connections.CONNECTED_SELECTORS["tryshoot"] == ()
    assert connections._probe(SimpleFakePage("https://tryshoot.com/", set()), "tryshoot") == "unverified"
    assert connections._probe(SimpleFakePage("https://tryshoot.com/login", set()), "tryshoot") == "needs_login"
    assert connections._probe(SimpleFakePage("https://accounts.google.com/o/oauth2/auth", set()), "tryshoot") == "needs_login"

    # CLIPPING: bot never opens clipping.net (SITE-8) and has no connected selector (SITE-3)
    assert "clipping" not in connections.CONNECTED_SELECTORS
    assert connections._probe(SimpleFakePage("https://clipping.net/c/discover", set()), "clipping") != "connected"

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
        "description": "Clip the best Beast Games season moments.",
        "guidelines": ["Keep edits crisp and engaging."],
        "post_examples": [],
        "require_sound_usage": False,
        "minimum_engagement_percentage": 0.0,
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


class _SignedVyroCatalogClient:
    """In-memory signed-in Vyro API client for VY2 / FR7 scout tests."""

    def __init__(self, routes: dict[tuple[str, str], Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str]] = []

    def _resolve(self, method: str, path_or_url: str) -> tuple[int, Any]:
        m = method.upper()
        self.calls.append((m, path_or_url))
        for (rm, pat), val in self.routes.items():
            if rm == m and (path_or_url == pat or path_or_url.endswith(pat)):
                if isinstance(val, BaseException):
                    raise val
                if isinstance(val, tuple) and len(val) == 2 and isinstance(val[0], int):
                    return val
                return 200, val
        raise AssertionError(f"Unexpected signed Vyro request: {m} {path_or_url}")

    def request_json(
        self,
        method: str,
        path_or_url: str,
        *,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        return self._resolve(method, path_or_url)

    def get(self, url: str, **_kw: Any) -> httpx.Response:
        status, body = self._resolve("GET", url)
        req = httpx.Request("GET", url if url.startswith("http") else f"https://api.vyro.com{url}")
        if isinstance(body, (dict, list)):
            return httpx.Response(status, json=body, request=req)
        return httpx.Response(status, text="" if body is None else str(body), request=req)

    def close(self) -> None:
        return None


def _connect_vyro_profile(env: Any) -> None:
    pdir = env.home / "profiles" / "vyro"
    pdir.mkdir(parents=True, exist_ok=True)
    connections._save(
        env.conn,
        connections.Connection(marketplace="vyro", profile_dir=str(pdir), status="connected", detail="ok"),
    )


def test_vyro_catalog_json_scout_computes_dynamic_payout_delay_and_closes_stale_campaigns(make_env, monkeypatch):
    env = make_env()
    _connect_vyro_profile(env)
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
            "id": "6b1d7a6d35c608415ac1b760",
            "slug": "mrbeast-beast-games-ep1",
            "name": "MrBeast Beast Games Episode 1",
            "workspace": {"name": "MrBeast"},
            "targeting": {"platforms": ["instagram", "tiktok", "youtube"]},
            "payoutConfig": {"rules": [{"type": "CPM", "rate": 3.0, "platformRates": {}}]},
            "budget": {"value": 50000.0, "spent": 17500.0, "remaining": 32500.0, "platformReserves": {}},
            "endDate": "2026-12-26T12:00:00Z",  # 7 days away -> payout_delay_days = 7 + 9 = 16 (passes deadline window!)
            "media": {"links": [{"url": "https://f.io/MrBeastEp1Share"}]},
            "requirements": {
                "brief": "<p>Clip raw footage from https://f.io/MrBeastEp1Share</p>",
                "text": {"hashtags": ["#BeastGames"], "ftcDisclosureHashtags": []},
                "platformRules": {
                    "requiredTaggedAccounts": {
                        "instagram": ["MrBeast"],
                        "tiktok": ["MrBeast"],
                        "youtube": ["MrBeast"],
                    }
                },
            },
            "isLocked": False,
        },
        {
            "id": "6b1d7a6d35c608415ac1b769",
            "slug": "beast-games-season-3-trailer-xyz",
            "name": "Beast Games Trailer",
            "targeting": {"platforms": ["tiktok"]},
            "payoutConfig": {"rules": [{"type": "CPM", "rate": 1.5, "platformRates": {}}]},
            "budget": {"value": 10000.0, "spent": 10000.0, "remaining": 0.0, "platformReserves": {}},
            "isLocked": True,
        },
    ]
    # Add 4 more active campaigns so active count >= 5 triggers stale/locked hygiene
    for idx in range(2, 6):
        catalog_items.append(
            {
                "id": f"6b1d7a6d35c608415ac1b77{idx}",
                "slug": f"active-creator-{idx}",
                "name": f"Active Creator Podcast {idx}",
                "targeting": {"platforms": ["instagram", "youtube"]},
                "payoutConfig": {"rules": [{"type": "CPM", "rate": 2.0, "platformRates": {}}]},
                "budget": {"value": 10000.0, "spent": 2000.0, "remaining": 8000.0, "platformReserves": {}},
                "endDate": "2026-12-25T12:00:00Z",
                "requirements": {"brief": "Watch https://drive.google.com/drive/folders/1FolderAbc"},
                "isLocked": False,
            }
        )

    signed_client = _SignedVyroCatalogClient(
        {
            ("GET", "/social-accounts/me"): (200, {"data": []}),
            ("GET", "/catalog/campaigns"): (200, {"data": catalog_items}),
        }
    )
    orig_read = scout_vyro.read_signed_catalog
    monkeypatch.setattr(
        scout_vyro,
        "read_signed_catalog",
        lambda conn, cfg, **kw: orig_read(
            conn,
            cfg,
            client=signed_client,
            now=kw.get("now", now_dt),
            sleep_fn=lambda _: None,
            listing_coverage=kw.get("listing_coverage"),
        ),
    )

    fallback_client = MockJsonScoutClient()
    scout.run(env.conn, env.cfg, adapters=[scout_vyro.VyroAdapter()], client=fallback_client, now=now_dt)

    # FR7 / VY2: at most 2 signed-in calls and 0 logged-out fallback calls on success
    assert len(signed_client.calls) <= 2
    assert signed_client.calls[0][1].endswith("/social-accounts/me")
    assert signed_client.calls[1][1].endswith("/catalog/campaigns")
    assert fallback_client.calls == []

    mrbeast = db.get_campaign(env.conn, "vyro-mrbeast-beast-games-ep1")
    assert mrbeast is not None
    assert mrbeast.score_factors["vyro_id"] == "6b1d7a6d35c608415ac1b760"
    assert mrbeast.budget_total == 50000.0
    assert mrbeast.budget_spent == 17500.0
    assert mrbeast.payout_delay_days == 16  # 7 days until 2026-12-26 + 9 = 16 <= 21!
    assert not mrbeast.score_factors.get("gated"), mrbeast.score_factors
    assert "https://f.io/MrBeastEp1Share" in mrbeast.source_footage_urls
    assert "#BeastGames" in mrbeast.required_tags
    assert any(m.lower() == "@mrbeast" for m in mrbeast.required_mentions)

    def _preview(at_dt: datetime) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        snap = appdata.preview(env.cfg.db_path, env.home, now=at_dt)
        return snap, {c["id"]: c for c in snap["campaigns"]}

    # Locked campaign with zero money left is closed to new work after the first listing.
    st_trailer = env.conn.execute("SELECT status FROM campaigns WHERE id=?", (locked_trailer.id,)).fetchone()["status"]
    assert st_trailer == "gated"
    p1, camps1 = _preview(now_dt)
    assert locked_trailer.id not in camps1
    assert locked_trailer.id not in {c.id for c in scout.top(env.conn, 20)}

    # SF4a: missing from 1 full listing leaves the joined campaign open and joined.
    assert env.conn.execute("SELECT status FROM campaigns WHERE id=?", (stale_kotor.id,)).fetchone()["status"] == "joined"
    assert camps1[stale_kotor.id]["status"] == "joined"
    assert p1["sources"]["vyro"]["joined"] == 1
    assert p1["sources"]["vyro"]["live"] == 6

    # After 2 confirmed full listings (advancing past the 6h Vyro schedule gap), still open and joined.
    t2 = now_dt + timedelta(hours=7)
    scout.run(env.conn, env.cfg, adapters=[scout_vyro.VyroAdapter()], client=fallback_client, now=t2)
    p2, camps2 = _preview(t2)
    assert camps2[stale_kotor.id]["status"] == "joined"
    assert p2["sources"]["vyro"]["joined"] == 1
    assert p2["sources"]["vyro"]["live"] == 6

    # After 3 confirmed full listings, closed to new work in app data while joined history is kept.
    t3 = now_dt + timedelta(hours=14)
    scout.run(env.conn, env.cfg, adapters=[scout_vyro.VyroAdapter()], client=fallback_client, now=t3)
    p3, camps3 = _preview(t3)
    assert camps3[stale_kotor.id]["status"] == "done"
    assert p3["sources"]["vyro"]["joined"] == 0
    assert p3["sources"]["vyro"]["live"] == 5
    assert env.conn.execute("SELECT status FROM campaigns WHERE id=?", (stale_kotor.id,)).fetchone()["status"] == "joined"

    # When listed again on a later full scan, the campaign is open and joined again.
    catalog_items.append(
        {
            "id": "6b1d7a6d35c608415ac1b799",
            "slug": "kotor-6be9f594",
            "name": "KOTOR",
            "targeting": {"platforms": ["instagram", "youtube"]},
            "payoutConfig": {"rules": [{"type": "CPM", "rate": 2.0, "platformRates": {}}]},
            "budget": {"value": 10000.0, "spent": 2000.0, "remaining": 8000.0, "platformReserves": {}},
            "endDate": "2026-12-26T12:00:00Z",
            "requirements": {"brief": "Watch https://drive.google.com/drive/folders/1FolderKotor"},
            "isLocked": False,
        }
    )
    t4 = now_dt + timedelta(hours=21)
    scout.run(env.conn, env.cfg, adapters=[scout_vyro.VyroAdapter()], client=fallback_client, now=t4)
    p4, camps4 = _preview(t4)
    assert camps4[stale_kotor.id]["status"] == "joined"
    assert p4["sources"]["vyro"]["joined"] == 1
    assert p4["sources"]["vyro"]["live"] == 6


# ---------------------------------------------------------------------------
# 3. Clipster Submit & Sync (submit/clipster.py + submit/sync_clipster.py)
# ---------------------------------------------------------------------------

def test_clipster_submit_and_sync_full_lifecycle(make_env, monkeypatch):
    import hashlib
    import json
    from autoclip import clipsterbrief
    from autoclip.types import ClipRecord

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
        score_factors={"clipster_brief": clipsterbrief.snapshot([], complete=True)},
    )
    db.save_campaign(env.conn, camp)
    monkeypatch.setattr(scout_clipster, "reread", lambda c, _now_iso: c)

    def _seed_clip_and_post(clip_id: str, post_url: str, caption_text: str, hashtags: list[str], duration_s: float) -> None:
        mp4 = env.cfg.data_dir / f"{clip_id}.mp4"
        mp4.parent.mkdir(parents=True, exist_ok=True)
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + clip_id.encode("utf-8"))
        ev = {
            "clipster_brief_revision": clipsterbrief.revision(camp),
            "clip_sha256": hashlib.sha256(mp4.read_bytes()).hexdigest(),
        }
        mp4.with_suffix(".evidence.json").write_text(json.dumps(ev), encoding="utf-8")
        db.save_clip(
            env.conn,
            ClipRecord(
                id=clip_id,
                campaign_id=camp.id,
                source_sha256="src-sha-1",
                path=str(mp4),
                duration_s=duration_s,
                score=85.0,
                best_platform="instagram",
                caption_text=caption_text,
                hashtags=hashtags,
            ),
            status="posted",
        )
        cur = env.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (clip_id, "ig_main", "instagram", f"idem-{clip_id}", "posted", post_url, "2026-12-19T12:00:00+00:00"),
        )
        env.conn.execute(
            "INSERT INTO metrics(post_id, ts, views) VALUES(?,?,?)",
            (int(cur.lastrowid), "2026-12-19T13:00:00+00:00", 2500),
        )
        env.conn.commit()

    _seed_clip_and_post(
        "clip-cl-ok",
        "https://www.instagram.com/reel/CL_TEST_1/",
        "Insane clutch!",
        ["#GamingClip"],
        24.0,
    )
    _seed_clip_and_post(
        "clip-cl-notag",
        "https://www.instagram.com/reel/CL_TEST_NO_TAG/",
        "Great moment without required tag",
        [],
        20.0,
    )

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
        post_url="https://www.instagram.com/reel/CL_TEST_NO_TAG/",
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
    assert row["views_to_min"] == 2000
    assert row["accrued_net_usd"] == 19.0


# ---------------------------------------------------------------------------
# 4. Vyro Submit & Sync (submit/vyro.py + submit/sync_vyro.py)
# ---------------------------------------------------------------------------

def _set_vyro_automatic(cfg, monkeypatch) -> None:
    from autoclip import appbridge, approvals

    monkeypatch.setattr(approvals, "desktop_mark", lambda: True)
    res = appbridge.dispatch(cfg, ["review-mode-set", "--name", "vyro", "--mode", "automatic"])
    assert res["ok"] is True


def test_vyro_submit_and_sync_handles_join_throttle_locked_and_payouts(make_env, monkeypatch):
    from contextlib import closing
    from test_vyro_page_handin import StatefulVyroPage
    from test_vyro_signed import FakeVyroClient, PageResult

    env = make_env()
    _set_vyro_automatic(env.cfg, monkeypatch)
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
    db_path = Path(env.conn.execute("PRAGMA database_list").fetchone()[2])

    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url) "
        "VALUES ('', 'ig1', 'instagram', 'k-vy-1', 'published', 'https://www.instagram.com/reel/VY_1/')"
    )
    pid1 = int(env.conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url) "
        "VALUES ('', 'ig1', 'instagram', 'k-vy-2', 'published', 'https://www.instagram.com/reel/VY_2/')"
    )
    pid2 = int(env.conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    env.conn.commit()

    def _committed_statuses(post_id: int) -> list[str]:
        with closing(sqlite3.connect(db_path)) as reader:
            return [r[0] for r in reader.execute("SELECT status FROM submissions WHERE post_id=?", (post_id,))]

    accounts_payload = {
        "socialAccounts": [
            {"_id": "sa-ig-1", "platform": "instagram", "username": "ig1_handle", "connectionType": "oauth", "status": "active"}
        ]
    }
    observations: list[tuple[str, list[str]]] = []
    page = StatefulVyroPage(camp, lambda step: observations.append((step, _committed_statuses(pid1))))
    page.available_accounts = {("instagram", "ig1_handle"): "sa-ig-1"}
    routes: dict[tuple[str, str], Any] = {
        ("GET", "/social-accounts/me"): (200, accounts_payload),
        ("GET", "/enrollments"): page.enrollments,
        ("GET", f"/clips/throttle-status/{vyro_id}"): (200, {"throttled": True, "remainingPending": 0}),
    }
    client = FakeVyroClient(routes)

    # 1) Throttled cap check -> joins on the page, stops before form with status="throttled"
    thr_res = submit_vyro_mod.submit_vyro_url(
        env.conn,
        env.cfg,
        post_url="https://www.instagram.com/reel/VY_1/",
        campaign=camp,
        post_id=str(pid1),
        handle="ig1_handle",
        client=client,
        page_driver=page,
        sleep_fn=lambda _: None,
    )
    assert thr_res.status == "throttled"
    assert page.steps == ["join"]
    assert vyro_id in page.joined
    assert _committed_statuses(pid1) == []
    assert all(method == "GET" for method, _, _ in client.calls)

    # Page-reported limit also returns status="throttled" without pressing final submit
    client.routes[("GET", f"/clips/throttle-status/{vyro_id}")] = (200, {"throttled": False, "canSubmit": True, "remaining": 3})
    page.prepare = PageResult("throttled", message="Too many attempts. Try again later")
    page_thr_res = submit_vyro_mod.submit_vyro_url(
        env.conn,
        env.cfg,
        post_url="https://www.instagram.com/reel/VY_1/",
        campaign=camp,
        post_id=str(pid1),
        handle="ig1_handle",
        client=client,
        page_driver=page,
        sleep_fn=lambda _: None,
    )
    assert page_thr_res.status == "throttled"
    assert page.steps == ["join", "prepare"]
    assert _committed_statuses(pid1) == []
    assert all(method == "GET" for method, _, _ in client.calls)

    # 2) Happy path -> reuses join, prepares and confirms on the page -> submitted with Vyro ref
    page.prepare = PageResult("ok")
    page.confirm = PageResult("ok", clip_ref="vy-clip-777")
    sub = submit_vyro_mod.submit_vyro_url(
        env.conn,
        env.cfg,
        post_url="https://www.instagram.com/reel/VY_1/",
        campaign=camp,
        post_id=str(pid1),
        handle="ig1_handle",
        client=client,
        page_driver=page,
        sleep_fn=lambda _: None,
    )
    assert sub.status == "submitted"
    assert sub.marketplace_ref == "vyro:vy-clip-777"
    assert page.steps == ["join", "prepare", "prepare", "confirm"]
    assert observations[-1] == ("confirm", ["unknown"])
    assert _committed_statuses(pid1) == ["submitted"]
    assert page.handins == {"https://www.instagram.com/reel/VY_1/": "vy-clip-777"}
    assert all(method == "GET" for method, _, _ in client.calls)

    # 3) Locked campaign on the page marks DB campaign closed and returns campaign_locked
    locked_page = StatefulVyroPage(camp, lambda _step: None)
    locked_page.available_accounts = {("instagram", "ig1_handle"): "sa-ig-1"}
    locked_page.join = PageResult("campaign_locked", message="Campaign is locked")
    locked_client = FakeVyroClient(
        {
            ("GET", "/social-accounts/me"): (200, accounts_payload),
            ("GET", "/enrollments"): locked_page.enrollments,
        }
    )
    locked_res = submit_vyro_mod.submit_vyro_url(
        env.conn,
        env.cfg,
        post_url="https://www.instagram.com/reel/VY_2/",
        campaign=camp,
        post_id=str(pid2),
        handle="ig1_handle",
        client=locked_client,
        page_driver=locked_page,
        sleep_fn=lambda _: None,
    )
    assert locked_res.status == "campaign_locked"
    assert locked_page.steps == ["join"]
    assert _committed_statuses(pid2) == []
    assert all(method == "GET" for method, _, _ in locked_client.calls)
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
    synced_row = env.conn.execute(
        "SELECT cr_status, cr_views, accrued_gross_usd, accrued_net_usd FROM submissions WHERE post_id=?",
        (pid1,),
    ).fetchone()
    assert synced_row["cr_status"] == "approved"
    assert synced_row["cr_views"] == 15000
    assert synced_row["accrued_gross_usd"] == 45.0
    assert synced_row["accrued_net_usd"] == 45.0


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


def test_clipster_and_vyro_scouts_fallback_to_html_when_public_api_fails(make_env, monkeypatch):
    env = make_env()
    _connect_vyro_profile(env)
    rsc_html = '<html><script>self.__next_f.push([1,"{\\"id\\":\\"99887766-1111-2222-3333-444455556666\\",\\"rate_per_one_thousand_views\\":2.5}"])</script></html>'
    rsc_parsed = scout_clipster.parse_rsc_campaigns(rsc_html)
    assert len(rsc_parsed) == 1 and rsc_parsed[0]["rate_per_one_thousand_views"] == 2.5

    # Vyro fallback to at most 1 logged-out HTML read when signed-in catalog source fails (FR7, VY2)
    now_dt = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
    failing_signed = _SignedVyroCatalogClient(
        {
            ("GET", "/social-accounts/me"): (200, {"data": []}),
            ("GET", "/catalog/campaigns"): RuntimeError("network hiccup"),
        }
    )
    orig_read = scout_vyro.read_signed_catalog
    monkeypatch.setattr(
        scout_vyro,
        "read_signed_catalog",
        lambda conn, cfg, **kw: orig_read(
            conn, cfg, client=failing_signed, now=kw.get("now", now_dt), sleep_fn=lambda _: None
        ),
    )

    fix_dir = Path(__file__).resolve().parents[1] / "src" / "autoclip" / "scout" / "fixtures"
    vyro_html = (fix_dir / "vyro_campaigns.html").read_text(encoding="utf-8")
    client = MockJsonScoutClient(text_map={scout_vyro.LIST_URL: vyro_html})
    ctx = ScoutContext(conn=env.conn, cfg=env.cfg, priors=Priors(), client=client, now=now_dt)
    vy_out = scout_vyro.VyroAdapter().fetch(ctx)
    assert 1 <= len(failing_signed.calls) <= 2
    assert client.calls == [("text", scout_vyro.LIST_URL)]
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


def test_submit_vyro_post_row_expiry_oauth_missing_and_human_pace(make_env, monkeypatch):
    env = make_env()
    _set_vyro_automatic(env.cfg, monkeypatch)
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

    # Old post (> 24 h, HW1) expires immediately
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat(timespec="seconds")
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) VALUES ('', 'ig1', 'instagram', 'k-old', 'published', 'https://www.instagram.com/reel/OLD1/', ?)",
        (old_ts,),
    )
    env.conn.commit()
    old_post = env.conn.execute("SELECT * FROM posts WHERE idempotency_key='k-old'").fetchone()
    exp = submit_vyro_mod.submit_vyro(env.conn, env.cfg, post=old_post, campaign=camp)
    assert exp.status == "expired"

    # Fresh post with unlinked social account -> needs_oauth_link + human-pace pause recorded, 0 enrol/submit calls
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
            ("GET", "/social-accounts/me"): {
                "data": [{"id": "sa-unlinked", "platform": "instagram", "connectionType": "oauth", "status": {"id": "unlinked"}}]
            },
        }
    )
    res = submit_vyro_mod.submit_vyro(
        env.conn, env.cfg, post=fresh_post, campaign=camp, client=no_oauth_client, sleep_fn=sleeps.append
    )
    assert res.status == "needs_oauth_link"
    assert all(1.2 <= s <= 2.5 for s in sleeps) and len(sleeps) >= 1
