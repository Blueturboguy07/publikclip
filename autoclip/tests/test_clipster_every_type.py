"""Offline behavioral tests for Clipster every-type listing and reread (rules CT1 to CT7).

Written strictly from the CT1 to CT7 rules and the public contract, using realistic
Clipster public API JSON shapes, an offline httpx.MockTransport fake server, real
sqlite databases from autoclip.db, and real scout runs.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import httpx
from hypothesis import HealthCheck, example, given, seed, settings, strategies as st
import pytest

from autoclip import clipsterbrief, db, loop, scout
from autoclip.scout import clipster
from autoclip.scout.base import ScoutContext
from autoclip.scout.http import PoliteClient as _REAL_POLITE_CLIENT
from autoclip.scout.scoring import Priors
from conftest import make_campaign

_REAL_HTTPX_CLIENT = httpx.Client

ALL_TYPES = (
    "CAMPAIGN_TYPE_CLIPPING",
    "CAMPAIGN_TYPE_UGC",
    "CAMPAIGN_TYPE_MUSIC",
    "CAMPAIGN_TYPE_LOGO",
)
NON_CLIPPING_TYPES = (
    "CAMPAIGN_TYPE_UGC",
    "CAMPAIGN_TYPE_MUSIC",
    "CAMPAIGN_TYPE_LOGO",
)

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
NOW_ISO = NOW.isoformat()
LATER_ISO = (NOW + timedelta(hours=2)).isoformat()
FAR_END = "2030-06-30T00:00:00+00:00"

ACCOUNTS = [
    {
        "id": "ig_ct",
        "platform": "instagram",
        "handle": "ctclips",
        "niche": "podcasts",
        "created_at": "2026-10-01T00:00:00+00:00",
    },
    {
        "id": "yt_ct",
        "platform": "youtube",
        "handle": "ctclipsyt",
        "niche": "podcasts",
        "created_at": "2026-10-01T00:00:00+00:00",
    },
]

_TYPE_CATEGORY = {
    "CAMPAIGN_TYPE_CLIPPING": "CAMPAIGN_CATEGORY_OTHER",
    "CAMPAIGN_TYPE_UGC": None,
    "CAMPAIGN_TYPE_MUSIC": "CAMPAIGN_CATEGORY_MUSIC",
    "CAMPAIGN_TYPE_LOGO": "CAMPAIGN_CATEGORY_SPORTS",
}


def make_uuid(index: int) -> str:
    return f"10000000-0000-4000-8000-{index:012d}"


def make_api_item(
    index: int,
    *,
    campaign_type: str = "CAMPAIGN_TYPE_CLIPPING",
    name: str | None = None,
    description: str | None = None,
    guidelines: list[dict[str, str]] | None = None,
    asset_links: list[str] | None = None,
    rate: str = "2.0",
    max_earnings: str = "10000",
) -> dict[str, Any]:
    """Build one complete, realistic Clipster public list API entry."""
    uid = make_uuid(index)
    tag = campaign_type.removeprefix("CAMPAIGN_TYPE_")
    title = name if name is not None else f"Campaign {index:03d} [{tag}]"
    desc = (
        description
        if description is not None
        else f"Official {tag.lower()} brief for campaign {index:03d}. Keep edits crisp and legible."
    )
    rules = (
        guidelines
        if guidelines is not None
        else [
            {"kind": "DO", "content": f"Rule {index:03d}: keep pacing tight and readable."},
            {"kind": "DONT", "content": f"Avoid low effort reposts for campaign {index:03d}."},
        ]
    )
    if asset_links is None:
        links = (
            [f"https://www.youtube.com/watch?v=clip{index:07d}"]
            if campaign_type == "CAMPAIGN_TYPE_CLIPPING"
            else []
        )
    else:
        links = list(asset_links)

    platforms = [
        "SOCIAL_MEDIA_PLATFORM_INSTAGRAM",
        "SOCIAL_MEDIA_PLATFORM_YOUTUBE",
        "SOCIAL_MEDIA_PLATFORM_TIKTOK",
    ]
    return {
        "id": uid,
        "name": title,
        "description": desc,
        "thumbnail_url": f"https://static.clipcdn.com/campaigns/{uid}/icon.jpg",
        "status": "CAMPAIGN_STATUS_ACTIVE",
        "type": campaign_type,
        "category": _TYPE_CATEGORY.get(campaign_type, "CAMPAIGN_CATEGORY_OTHER"),
        "content_type": "CAMPAIGN_CONTENT_TYPE_VIDEO",
        "guidelines": rules,
        "is_popular": index % 5 == 0,
        "is_discord_exclusive": False,
        "is_application_only": False,
        "disable_dashboard_submissions": False,
        "require_sound_usage": campaign_type == "CAMPAIGN_TYPE_MUSIC",
        "max_earnings": max_earnings,
        "max_earnings_per_user": "5000",
        "max_earnings_per_submission": "250",
        "rate_per_one_thousand_views": rate,
        "minimum_views_for_earnings": 1000,
        "max_submission_count_per_social_media_account": 50,
        "max_submissions_per_day_per_social_media_account": None,
        "minimum_followers": 0,
        "minimum_submission_duration_seconds": 12,
        "minimum_engagement_percentage": 0.2,
        "post_examples": [
            {
                "public_url": f"https://www.instagram.com/reels/demo{index:05d}",
                "source_url": f"https://cdn.clipster.gg/example-posts/{uid}",
            }
        ],
        "asset_links": links,
        "allowed_platforms": platforms,
        "platforms": [
            {"platform": p, "base_pay_per_post": None, "rate_per_one_thousand_views": rate}
            for p in platforms
        ],
        "pay_summary": {
            "max_base_pay_per_post": None,
            "max_rate_per_one_thousand_views": rate,
            "varies_by_platform": False,
            "mode": "CPM_ONLY",
        },
        "tags": [],
        "niche_data": {"niches": ["OTHER"], "subniches": []},
        "caption_requirements": {"required_tags": []},
        "sounds": [],
        "launched_at": "2026-10-27T17:01:47.058017Z",
        "statistics": {"potential_earnings": "200.00"},
        "discord_invite_url": "https://discord.gg/clipster",
        "geo_restrictions_enabled": False,
        "geo_rules": [],
    }


def make_stored_campaign(item: dict[str, Any], *, url: str | None = None) -> Any:
    """Build a Campaign object representing a stored Clipster campaign from an API item."""
    uid = item["id"]
    return make_campaign(
        id=f"clipster-{uid}",
        source="clipster",
        url=url or f"https://www.clipster.com/discover?type=clipping&openedCampaignId={uid}",
        title=item["name"],
        brief_text=item["description"],
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 2.0, "youtube": 2.0},
        source_footage_urls=list(item.get("asset_links") or []),
        score=80.0,
        ends_at=FAR_END,
        score_factors={"clipster_brief": clipsterbrief.snapshot([], complete=True)},
    )


class FakeClipsterAPI:
    """Offline fake Clipster HTTP API mirroring real paging, type filtering, and 401 detail."""

    def __init__(self, items: list[dict[str, Any]]) -> None:
        self.items: list[dict[str, Any]] = list(items)
        self.requests: list[str] = []
        self.detail_status: int = 401
        self.detail_error: Exception | None = None
        self.page_overrides: dict[tuple[str | None, int], Any] = {}
        self.list_override: Callable[[str | None, int, int], Any] | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        parsed = urlparse(url)

        if parsed.netloc == "api.clipster.com" and parsed.path == "/campaigns/public":
            qs = parse_qs(parsed.query)
            type_param = qs.get("type", [None])[0] or None
            page = int(qs.get("page", ["1"])[0])
            limit = int(qs.get("limit", ["50"])[0])

            if self.list_override is not None:
                over = self.list_override(type_param, page, limit)
                if over is not None:
                    if isinstance(over, Exception):
                        raise over
                    return over

            key = (type_param, page)
            if key in self.page_overrides:
                over = self.page_overrides[key]
                if callable(over):
                    over = over(request)
                if isinstance(over, Exception):
                    raise over
                return over

            if type_param is not None:
                pool = [it for it in self.items if it.get("type") == type_param]
            else:
                pool = list(self.items)

            start = (page - 1) * limit
            end = start + limit
            page_items = pool[start:end]
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "campaigns": page_items,
                        "total_campaigns_count": len(pool),
                    },
                },
            )

        if parsed.netloc == "api.clipster.com" and parsed.path.startswith("/campaigns/public/"):
            if self.detail_error is not None:
                raise self.detail_error
            return httpx.Response(
                self.detail_status,
                json={"success": False, "error": "Unauthorized"},
            )

        return httpx.Response(401, text="<html><main>Please sign in</main></html>")

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def make_get_json(self) -> Callable[[str], Any]:
        client = _REAL_HTTPX_CLIENT(transport=self.transport())

        def get_json(url: str) -> Any:
            resp = client.get(url)
            resp.raise_for_status()
            return resp.json()

        return get_json

    def make_polite_client(self) -> _REAL_POLITE_CLIENT:
        return _REAL_POLITE_CLIENT(min_interval_s=0, retries=0, transport=self.transport())


def install_fake_clipster(
    monkeypatch: pytest.MonkeyPatch,
    api: FakeClipsterAPI,
    *,
    browser_raises: bool = True,
) -> list[str]:
    """Wire all HTTP calls in autoclip to FakeClipsterAPI and block browser fallback."""
    transport = api.transport()
    browser_calls: list[str] = []

    def fake_httpx_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = transport
        return _REAL_HTTPX_CLIENT(*args, **kwargs)

    def fake_httpx_get(url: str, *args: Any, **kwargs: Any) -> httpx.Response:
        with _REAL_HTTPX_CLIENT(transport=transport) as c:
            return c.get(url, *args, **kwargs)

    def fake_polite_client(*args: Any, **kwargs: Any) -> _REAL_POLITE_CLIENT:
        kwargs["min_interval_s"] = 0
        kwargs["retries"] = 0
        kwargs["transport"] = transport
        return _REAL_POLITE_CLIENT(*args, **kwargs)

    def blocked_browser_catalog(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        browser_calls.append("browser_catalog")
        if browser_raises:
            raise RuntimeError("browser_catalog blocked in offline tests")
        return []

    def blocked_browser_render(url: str, *args: Any, **kwargs: Any) -> str:
        browser_calls.append(f"browser_render:{url}")
        if browser_raises:
            raise RuntimeError("browser_render blocked in offline tests")
        return "<html><main>Please sign in</main></html>"

    monkeypatch.setattr(httpx, "Client", fake_httpx_client)
    monkeypatch.setattr(httpx, "get", fake_httpx_get)
    monkeypatch.setattr(scout, "PoliteClient", fake_polite_client)
    monkeypatch.setattr(scout.http, "PoliteClient", fake_polite_client)
    monkeypatch.setattr(clipster, "browser_catalog", blocked_browser_catalog)
    if hasattr(clipster, "browser_render"):
        monkeypatch.setattr(clipster, "browser_render", blocked_browser_render)
    return browser_calls


def make_ctx(
    cfg: Any,
    conn: Any,
    client: Any,
    now: datetime = NOW,
    *,
    known_ids: set[str] | None = None,
) -> ScoutContext:
    if known_ids is None:
        return ScoutContext(conn=conn, cfg=cfg, priors=Priors(), client=client, now=now)
    return ScoutContext(
        conn=conn, cfg=cfg, priors=Priors(), client=client, now=now, known_ids=set(known_ids)
    )


def run_clipster_scout(env: Any, api: FakeClipsterAPI, now: datetime) -> tuple[list[Any], clipster.ClipsterAdapter]:
    adapter = clipster.ClipsterAdapter()
    client = api.make_polite_client()
    cfg = replace(env.cfg, settings={**env.cfg.settings, "sources": ["clipster"]})
    try:
        found = scout.run(env.conn, cfg, adapters=[adapter], client=client, now=now)
    finally:
        client.close()
    return found, adapter


# ===========================================================================
# CT1: reread(c) works for every type on every page when detail returns 401
# ===========================================================================


def test_ct1_reread_every_type_across_pages_when_detail_returns_401(monkeypatch: pytest.MonkeyPatch) -> None:
    """CT1: complete entries of all 4 types across pages 1, 2, 3 reread cleanly with stable revision."""
    catalog: list[dict[str, Any]] = []
    for i in range(1, 116):
        ctype = ALL_TYPES[(i - 1) % len(ALL_TYPES)]
        catalog.append(make_api_item(i, campaign_type=ctype))

    target_indices = [
        0,    # page 1, CAMPAIGN_TYPE_CLIPPING
        1,    # page 1, CAMPAIGN_TYPE_UGC
        50,   # page 2 first item, CAMPAIGN_TYPE_MUSIC
        51,   # page 2 second item, CAMPAIGN_TYPE_LOGO
        99,   # page 2 last item, CAMPAIGN_TYPE_LOGO
        100,  # page 3 first item, CAMPAIGN_TYPE_CLIPPING
        101,  # page 3, CAMPAIGN_TYPE_UGC
        102,  # page 3, CAMPAIGN_TYPE_MUSIC
        114,  # page 3 last item, CAMPAIGN_TYPE_MUSIC
    ]
    assert {catalog[idx]["type"] for idx in target_indices} == set(ALL_TYPES)

    api = FakeClipsterAPI(catalog)
    api.detail_status = 401
    install_fake_clipster(monkeypatch, api, browser_raises=True)

    for idx in target_indices:
        raw = catalog[idx]
        stored = make_stored_campaign(raw)
        first = clipster.reread(stored, NOW_ISO)
        assert first is not None, f"CT1: reread returned None for index={idx} type={raw['type']}"
        assert first.id == f"clipster-{raw['id']}"
        assert first.title == raw["name"]
        assert raw["description"] in first.brief_text
        assert raw["guidelines"][0]["content"] in first.brief_text
        assert clipsterbrief.data(first).get("complete") is True

        second = clipster.reread(stored, LATER_ISO)
        assert second is not None
        assert second.id == first.id
        assert second.title == first.title
        assert second.brief_text == first.brief_text
        rev1 = clipsterbrief.revision(first)
        rev2 = clipsterbrief.revision(second)
        assert rev1 and rev1 == rev2, f"CT1: revision drifted on unchanged reread: {rev1!r} vs {rev2!r}"

    # Verify a brief edit on the server changes both brief_text and revision.
    changed_idx = 50
    before = clipster.reread(make_stored_campaign(catalog[changed_idx]), NOW_ISO)
    assert before is not None
    catalog[changed_idx] = make_api_item(
        changed_idx + 1,
        campaign_type=catalog[changed_idx]["type"],
        guidelines=[
            {"kind": "DO", "content": "Updated rule: add #NewTag to every caption."},
            {"kind": "DONT", "content": "Do not reuse yesterday's intro."},
        ],
    )
    api.items = list(catalog)
    after = clipster.reread(make_stored_campaign(catalog[changed_idx]), LATER_ISO)
    assert after is not None
    assert "Updated rule: add #NewTag to every caption." in after.brief_text
    assert clipsterbrief.revision(after) != clipsterbrief.revision(before)


def test_ct1_reread_fetched_clipping_campaign_preserves_id_title_brief_and_revision(
    make_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CT1: a clipping campaign discovered via fetch() rereads identically when detail returns 401."""
    env = make_env(ACCOUNTS)
    try:
        catalog = [make_api_item(i, campaign_type=ALL_TYPES[i % 4]) for i in range(1, 65)]
        api = FakeClipsterAPI(catalog)
        api.detail_status = 401
        install_fake_clipster(monkeypatch, api, browser_raises=True)

        found, _ = run_clipster_scout(env, api, NOW)
        assert len(found) > 0
        page2_clipping_ids = {
            f"clipster-{it['id']}"
            for it in catalog[50:]
            if it["type"] == "CAMPAIGN_TYPE_CLIPPING"
        }
        picked = next(c for c in found if c.id in page2_clipping_ids)
        stored = db.get_campaign(env.conn, picked.id)
        assert stored is not None

        reread_one = clipster.reread(stored, LATER_ISO)
        assert reread_one is not None
        assert reread_one.id == stored.id
        assert reread_one.title == stored.title
        assert reread_one.brief_text == stored.brief_text
        assert clipsterbrief.revision(reread_one) == clipsterbrief.revision(stored)
    finally:
        env.conn.close()


# ===========================================================================
# CT2: reread(c) is None when absent or unreadable; never raises
# ===========================================================================


@pytest.mark.parametrize("catalog_size", [0, 62])
def test_ct2_reread_returns_none_when_campaign_is_absent_from_all_lists(
    monkeypatch: pytest.MonkeyPatch, catalog_size: int
) -> None:
    """CT2: campaign not on any page (including empty catalog) returns None and does not raise."""
    catalog = [make_api_item(i, campaign_type=ALL_TYPES[i % 4]) for i in range(1, catalog_size + 1)]
    missing = make_api_item(9999, campaign_type="CAMPAIGN_TYPE_UGC")
    api = FakeClipsterAPI(catalog)
    api.detail_status = 401
    install_fake_clipster(monkeypatch, api, browser_raises=True)

    got = clipster.reread(make_stored_campaign(missing), NOW_ISO)
    assert got is None


@pytest.mark.parametrize(
    "failure_mode",
    [
        "http_401",
        "http_500",
        "http_429",
        "http_503",
        "connect_error",
        "read_timeout",
        "bad_json",
        "null_data",
        "later_page_503",
    ],
)
@pytest.mark.parametrize("browser_raises", [True, False])
def test_ct2_reread_returns_none_and_never_raises_when_unreadable(
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
    browser_raises: bool,
) -> None:
    """CT2: unreadable API responses and blocked browser fallback return None and never raise."""
    catalog = [make_api_item(i, campaign_type=ALL_TYPES[i % 4]) for i in range(1, 80)]
    target = catalog[60]  # On page 2
    api = FakeClipsterAPI(catalog)
    api.detail_status = 401

    if failure_mode == "http_401":
        api.list_override = lambda _t, _p, _l: httpx.Response(401, text="unauthorized")
    elif failure_mode == "http_500":
        api.list_override = lambda _t, _p, _l: httpx.Response(500, text="server error")
    elif failure_mode == "http_429":
        api.list_override = lambda _t, _p, _l: httpx.Response(429, text="rate limited")
    elif failure_mode == "http_503":
        api.list_override = lambda _t, _p, _l: httpx.Response(503, text="unavailable")
    elif failure_mode == "connect_error":
        api.list_override = lambda _t, _p, _l: httpx.ConnectError("connection refused")
        api.detail_error = httpx.ConnectError("connection refused")
    elif failure_mode == "read_timeout":
        api.list_override = lambda _t, _p, _l: httpx.ReadTimeout("timed out")
        api.detail_error = httpx.ReadTimeout("timed out")
    elif failure_mode == "bad_json":
        api.list_override = lambda _t, _p, _l: httpx.Response(200, text="<html>not json</html>")
    elif failure_mode == "null_data":
        api.list_override = lambda _t, _p, _l: httpx.Response(200, json={"success": False, "data": None})
    elif failure_mode == "later_page_503":
        api.page_overrides[(None, 2)] = httpx.Response(503, text="page 2 down")
        api.page_overrides[("CAMPAIGN_TYPE_CLIPPING", 2)] = httpx.Response(503, text="page 2 down")

    install_fake_clipster(monkeypatch, api, browser_raises=browser_raises)

    got = clipster.reread(make_stored_campaign(target), NOW_ISO)
    assert got is None


def test_ct2_reread_non_uuid_campaign_returns_none_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CT2: campaign without a matching Clipster uuid returns None and never raises."""
    catalog = [make_api_item(i, campaign_type=ALL_TYPES[i % 4]) for i in range(1, 10)]
    api = FakeClipsterAPI(catalog)
    api.detail_status = 401
    install_fake_clipster(monkeypatch, api, browser_raises=True)

    weird = make_campaign(
        id="clipster-not-a-real-uuid",
        source="clipster",
        url="https://www.clipster.com/discover",
        title="Weird Entry",
        brief_text="No uuid here",
    )
    assert clipster.reread(weird, NOW_ISO) is None


# ===========================================================================
# CT3: public_items paging and whole flag semantics
# ===========================================================================


@pytest.mark.parametrize("total", [0, 1, 49, 50, 51, 100, 101, 127])
def test_ct3_public_items_reads_every_page_and_sets_whole_true_when_complete(total: int) -> None:
    """CT3: every entry across all pages and all types is returned with whole=True."""
    catalog = [make_api_item(i, campaign_type=ALL_TYPES[(i - 1) % 4]) for i in range(1, total + 1)]
    api = FakeClipsterAPI(catalog)
    items, whole = clipster.public_items(api.make_get_json())

    assert whole is True, f"CT3: expected whole=True for complete catalog of size {total}"
    assert [it["id"] for it in items] == [it["id"] for it in catalog]
    if total >= 4:
        assert {it["type"] for it in items} == set(ALL_TYPES)


def test_ct3_public_items_whole_is_false_when_total_campaigns_count_not_reached() -> None:
    """CT3: if fewer than total_campaigns_count entries are read, whole must be False."""
    catalog = [make_api_item(i, campaign_type=ALL_TYPES[i % 4]) for i in range(1, 86)]
    api = FakeClipsterAPI(catalog)
    api.page_overrides[(None, 2)] = httpx.Response(
        200,
        json={"success": True, "data": {"campaigns": catalog[50:60], "total_campaigns_count": 85}},
    )
    api.page_overrides[(None, 3)] = httpx.Response(
        200,
        json={"success": True, "data": {"campaigns": [], "total_campaigns_count": 85}},
    )

    items, whole = clipster.public_items(api.make_get_json())
    assert len(items) == 60
    assert whole is False


def test_ct3_public_items_whole_is_false_when_total_count_is_missing() -> None:
    """CT3: without total_campaigns_count confirmation, whole must not be True."""
    catalog = [make_api_item(i, campaign_type=ALL_TYPES[i % 4]) for i in range(1, 12)]
    api = FakeClipsterAPI(catalog)
    api.page_overrides[(None, 1)] = httpx.Response(
        200,
        json={"success": True, "data": {"campaigns": catalog}},
    )

    items, whole = clipster.public_items(api.make_get_json())
    assert [it["id"] for it in items] == [it["id"] for it in catalog]
    assert whole is False


@pytest.mark.parametrize("failing_page", [1, 2, 3])
@pytest.mark.parametrize("error_kind", ["http_500", "http_503", "http_429", "connect_error", "bad_json"])
def test_ct3_public_items_failing_page_never_yields_whole_true(
    failing_page: int, error_kind: str
) -> None:
    """CT3: a failing page may raise or return whole=False, never whole=True."""
    catalog = [make_api_item(i, campaign_type=ALL_TYPES[i % 4]) for i in range(1, 125)]
    api = FakeClipsterAPI(catalog)
    if error_kind == "http_500":
        api.page_overrides[(None, failing_page)] = httpx.Response(500, text="boom")
    elif error_kind == "http_503":
        api.page_overrides[(None, failing_page)] = httpx.Response(503, text="down")
    elif error_kind == "http_429":
        api.page_overrides[(None, failing_page)] = httpx.Response(429, text="slow down")
    elif error_kind == "connect_error":
        api.page_overrides[(None, failing_page)] = httpx.ConnectError("reset by peer")
    elif error_kind == "bad_json":
        api.page_overrides[(None, failing_page)] = httpx.Response(200, text="not-json")

    try:
        items, whole = clipster.public_items(api.make_get_json())
    except Exception:
        return

    assert whole is False, f"CT3: failing page {failing_page} ({error_kind}) must never return whole=True"
    assert len(items) < len(catalog)


# ===========================================================================
# CT1 + CT3 Hypothesis property test (fixed seed)
# ===========================================================================


@seed(20261229)
@settings(
    max_examples=20,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@example(types=["CAMPAIGN_TYPE_CLIPPING"] * 50, target_pos=49)
@example(types=["CAMPAIGN_TYPE_UGC"] * 51, target_pos=50)
@example(types=[ALL_TYPES[i % 4] for i in range(101)], target_pos=100)
@given(
    types=st.lists(st.sampled_from(ALL_TYPES), min_size=1, max_size=130),
    target_pos=st.integers(min_value=0, max_value=129),
)
def test_ct1_ct3_property_public_items_and_reread_over_random_catalogs(
    monkeypatch: pytest.MonkeyPatch,
    types: list[str],
    target_pos: int,
) -> None:
    """CT1+CT3 property: random campaign counts, types, and page positions."""
    idx = target_pos % len(types)
    catalog = [make_api_item(i + 1, campaign_type=ctype) for i, ctype in enumerate(types)]

    api = FakeClipsterAPI(catalog)
    api.detail_status = 401

    with monkeypatch.context() as patch:
        install_fake_clipster(patch, api, browser_raises=True)

        # CT3: public_items reads every entry across every page with whole=True.
        items, whole = clipster.public_items(api.make_get_json())
        assert whole is True
        assert [it["id"] for it in items] == [it["id"] for it in catalog]

        # CT1: reread works for any type on any page even when detail returns 401.
        target = catalog[idx]
        stored = make_stored_campaign(target)
        r1 = clipster.reread(stored, NOW_ISO)
        assert r1 is not None, f"CT1 property: reread None for idx={idx}/{len(catalog)} type={target['type']}"
        assert r1.id == f"clipster-{target['id']}"
        assert r1.title == target["name"]
        assert target["description"] in r1.brief_text
        assert target["guidelines"][0]["content"] in r1.brief_text

        r2 = clipster.reread(stored, LATER_ISO)
        assert r2 is not None
        assert r2.id == r1.id
        assert r2.title == r1.title
        assert r2.brief_text == r1.brief_text
        assert clipsterbrief.revision(r1) == clipsterbrief.revision(r2)

        # CT3 failing later page invariant whenever there are >= 2 pages.
        if len(catalog) > 50:
            failing_api = FakeClipsterAPI(catalog)
            failing_api.page_overrides[(None, 2)] = httpx.Response(503, text="page 2 failed")
            try:
                _, partial_whole = clipster.public_items(failing_api.make_get_json())
            except Exception:
                pass
            else:
                assert partial_whole is False


# ===========================================================================
# CT4: stored campaign on list under ANY type is never counted unseen / over
# ===========================================================================


@pytest.mark.parametrize("db_status", ["open", "joined"])
def test_ct4_stored_campaigns_of_every_type_stay_live_across_many_scout_runs(
    make_env, monkeypatch: pytest.MonkeyPatch, db_status: str
) -> None:
    """CT4: stored campaigns listed under any type on any page are never unseen or over."""
    env = make_env(ACCOUNTS)
    try:
        catalog = [make_api_item(i, campaign_type=ALL_TYPES[(i - 1) % 4]) for i in range(1, 112)]
        tracked_items = [
            catalog[0],    # page 1, CAMPAIGN_TYPE_CLIPPING
            catalog[53],   # page 2, CAMPAIGN_TYPE_UGC
            catalog[54],   # page 2, CAMPAIGN_TYPE_MUSIC
            catalog[103],  # page 3, CAMPAIGN_TYPE_LOGO
        ]
        assert {it["type"] for it in tracked_items} == set(ALL_TYPES)

        tracked_ids: list[str] = []
        for it in tracked_items:
            camp = make_stored_campaign(it)
            db.save_campaign(env.conn, camp, status=db_status)
            tracked_ids.append(camp.id)

        # Give one non-clipping campaign a prior unseen count of 2 to verify seeing it resets it.
        db.kv_set(env.conn, f"unseen:{tracked_ids[1]}", "2")

        api = FakeClipsterAPI(catalog)
        api.detail_status = 401
        install_fake_clipster(monkeypatch, api, browser_raises=True)

        for step in range(1, 7):
            now = NOW + timedelta(days=step)
            _, adapter = run_clipster_scout(env, api, now)
            assert adapter.last_listing_complete is True
            for cid in tracked_ids:
                assert cid in adapter.last_listed_ids, f"CT4: {cid} missing from last_listed_ids on run {step}"
                assert int(db.kv_get(env.conn, f"unseen:{cid}") or 0) == 0, f"CT4: {cid} counted unseen on run {step}"
                live_camp = db.get_campaign(env.conn, cid)
                assert live_camp is not None
                assert loop.campaign_over(live_camp, now, env.conn) is False, (
                    f"CT4: {cid} became campaign_over on run {step}"
                )
    finally:
        env.conn.close()


def test_ct4_campaign_reclassified_from_clipping_to_music_never_becomes_over(
    make_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CT4: a campaign found as clipping then relabeled MUSIC on page 2 is never counted unseen."""
    env = make_env(ACCOUNTS)
    try:
        catalog = [make_api_item(i, campaign_type=ALL_TYPES[(i - 1) % 4]) for i in range(1, 70)]
        target_id = f"clipster-{catalog[60]['id']}"
        assert catalog[60]["type"] == "CAMPAIGN_TYPE_CLIPPING"

        api = FakeClipsterAPI(catalog)
        api.detail_status = 401
        install_fake_clipster(monkeypatch, api, browser_raises=True)

        found, _ = run_clipster_scout(env, api, NOW)
        assert target_id in {c.id for c in found}
        env.conn.execute("UPDATE campaigns SET status='joined' WHERE id=?", (target_id,))
        env.conn.commit()

        catalog[60] = make_api_item(61, campaign_type="CAMPAIGN_TYPE_MUSIC")
        api.items = list(catalog)

        from autoclip import campaignreads

        for step in range(1, 6):
            now = NOW + timedelta(days=step)
            found, adapter = run_clipster_scout(env, api, now)
            assert target_id in {c.id for c in found}
            assert adapter.last_listing_complete is True
            assert target_id in adapter.last_listed_ids
            assert int(db.kv_get(env.conn, f"unseen:{target_id}") or 0) == 0
            stored = db.get_campaign(env.conn, target_id)
            assert stored is not None
            assert (stored.score_factors or {}).get("inputs", {}).get("campaign_type") == "MUSIC"
            assert "unsupported:library_sound" in campaignreads.cannot(stored)
            assert loop.campaign_over(stored, now, env.conn) is False
            assert loop.campaign_block(env.conn, stored, now) is not None
            assert target_id not in [c.id for _lane, _rank, c in loop.work_order(env.conn, env.cfg, now)]
            join_res = loop.join_stage(env.conn, env.cfg, target_id)
            assert join_res.get("action") == "skip"
    finally:
        env.conn.close()


def test_ct4_stored_non_clipping_campaign_stays_live_when_zero_clipping_campaigns_active(
    make_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CT4: when 0 clipping campaigns exist, stored non-clipping campaigns still on the list stay live."""
    env = make_env(ACCOUNTS)
    try:
        catalog = [
            make_api_item(i + 300, campaign_type=NON_CLIPPING_TYPES[i % len(NON_CLIPPING_TYPES)])
            for i in range(15)
        ]
        stored_camp = make_stored_campaign(catalog[0])
        db.save_campaign(env.conn, stored_camp, status="joined")

        api = FakeClipsterAPI(catalog)
        api.detail_status = 401
        install_fake_clipster(monkeypatch, api, browser_raises=True)

        for step in range(1, 5):
            now = NOW + timedelta(days=step)
            _, adapter = run_clipster_scout(env, api, now)
            assert adapter.last_listing_complete is True
            assert stored_camp.id in adapter.last_listed_ids, (
                f"CT4: {stored_camp.id} missing from last_listed_ids on run {step} when clipping list is empty"
            )
            assert int(db.kv_get(env.conn, f"unseen:{stored_camp.id}") or 0) == 0, (
                f"CT4: {stored_camp.id} counted unseen on run {step} despite being on the every-type list"
            )
            assert loop.campaign_over(db.get_campaign(env.conn, stored_camp.id), now, env.conn) is False
    finally:
        env.conn.close()


# ===========================================================================
# CT5: stored campaign on NO list for several complete runs becomes over
# ===========================================================================


@pytest.mark.parametrize("stored_type", ["CAMPAIGN_TYPE_CLIPPING", "CAMPAIGN_TYPE_MUSIC"])
def test_ct5_stored_campaign_absent_from_all_lists_becomes_over(
    make_env, monkeypatch: pytest.MonkeyPatch, stored_type: str
) -> None:
    """CT5: a stored campaign missing from all lists across complete runs becomes unseen and over."""
    env = make_env(ACCOUNTS)
    try:
        catalog = [make_api_item(i, campaign_type=ALL_TYPES[(i - 1) % 4]) for i in range(1, 65)]
        absent_item = make_api_item(9001, campaign_type=stored_type)
        absent_camp = make_stored_campaign(absent_item)
        db.save_campaign(env.conn, absent_camp, status="joined")

        api = FakeClipsterAPI(catalog)
        api.detail_status = 401
        install_fake_clipster(monkeypatch, api, browser_raises=True)

        for miss in (1, 2):
            now = NOW + timedelta(days=miss)
            _, adapter = run_clipster_scout(env, api, now)
            assert adapter.last_listing_complete is True
            assert absent_camp.id not in adapter.last_listed_ids
            assert int(db.kv_get(env.conn, f"unseen:{absent_camp.id}") or 0) == miss
            assert loop.campaign_over(db.get_campaign(env.conn, absent_camp.id), now, env.conn) is False

        t3 = NOW + timedelta(days=3)
        _, adapter = run_clipster_scout(env, api, t3)
        assert adapter.last_listing_complete is True
        assert int(db.kv_get(env.conn, f"unseen:{absent_camp.id}") or 0) == 3
        assert loop.campaign_over(db.get_campaign(env.conn, absent_camp.id), t3, env.conn) is True

        # Reappearing later on the every-type list restores it.
        api.items = list(catalog) + [absent_item]
        t4 = NOW + timedelta(days=4)
        _, adapter = run_clipster_scout(env, api, t4)
        assert adapter.last_listing_complete is True
        assert absent_camp.id in adapter.last_listed_ids
        assert int(db.kv_get(env.conn, f"unseen:{absent_camp.id}") or 0) == 0
        assert loop.campaign_over(db.get_campaign(env.conn, absent_camp.id), t4, env.conn) is False
    finally:
        env.conn.close()


# ===========================================================================
# CT6: incomplete every-type list => listing not complete, nothing counted unseen
# ===========================================================================


@pytest.mark.parametrize(
    "failure_case",
    [
        "all_page1_503",
        "all_page2_503",
        "all_page2_connect_error",
        "all_page2_short_count",
        "all_page1_missing_total",
    ],
)
@pytest.mark.parametrize("browser_raises", [True, False])
def test_ct6_incomplete_every_type_list_counts_nothing_unseen(
    make_env, monkeypatch: pytest.MonkeyPatch, failure_case: str, browser_raises: bool
) -> None:
    """CT6: even if the clipping-only list succeeds, an incomplete every-type list counts nothing unseen."""
    env = make_env(ACCOUNTS)
    try:
        catalog = [make_api_item(i, campaign_type=ALL_TYPES[(i - 1) % 4]) for i in range(1, 86)]
        gone_item = make_api_item(9100, campaign_type="CAMPAIGN_TYPE_CLIPPING")
        gone_camp = make_stored_campaign(gone_item)
        db.save_campaign(env.conn, gone_camp, status="joined")

        api = FakeClipsterAPI(catalog)
        api.detail_status = 401
        if failure_case == "all_page1_503":
            api.page_overrides[(None, 1)] = httpx.Response(503, text="all list down")
        elif failure_case == "all_page2_503":
            api.page_overrides[(None, 2)] = httpx.Response(503, text="all list page 2 down")
        elif failure_case == "all_page2_connect_error":
            api.page_overrides[(None, 2)] = httpx.ConnectError("page 2 dropped")
        elif failure_case == "all_page2_short_count":
            api.page_overrides[(None, 2)] = httpx.Response(
                200,
                json={"success": True, "data": {"campaigns": catalog[50:60], "total_campaigns_count": 85}},
            )
            api.page_overrides[(None, 3)] = httpx.Response(
                200,
                json={"success": True, "data": {"campaigns": [], "total_campaigns_count": 85}},
            )
        elif failure_case == "all_page1_missing_total":
            api.page_overrides[(None, 1)] = httpx.Response(
                200,
                json={"success": True, "data": {"campaigns": catalog[:50]}},
            )

        install_fake_clipster(monkeypatch, api, browser_raises=browser_raises)

        for step in range(1, 5):
            now = NOW + timedelta(days=step)
            _, adapter = run_clipster_scout(env, api, now)
            assert adapter.last_listing_complete is False, (
                f"CT6: expected last_listing_complete=False for {failure_case} on run {step}"
            )
            assert int(db.kv_get(env.conn, f"unseen:{gone_camp.id}") or 0) == 0, (
                f"CT6: unseen incremented despite incomplete every-type list ({failure_case})"
            )
            assert loop.campaign_over(db.get_campaign(env.conn, gone_camp.id), now, env.conn) is False
    finally:
        env.conn.close()


def test_ct6_incomplete_every_type_list_preserves_existing_unseen_without_tipping_over(
    make_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CT6: a campaign at 2 misses stays at 2 misses and not over when the next every-type list fails."""
    env = make_env(ACCOUNTS)
    try:
        catalog = [make_api_item(i, campaign_type=ALL_TYPES[(i - 1) % 4]) for i in range(1, 75)]
        gone_camp = make_stored_campaign(make_api_item(9200, campaign_type="CAMPAIGN_TYPE_CLIPPING"))
        db.save_campaign(env.conn, gone_camp, status="joined")

        api = FakeClipsterAPI(catalog)
        api.detail_status = 401
        install_fake_clipster(monkeypatch, api, browser_raises=True)

        for miss in (1, 2):
            _, adapter = run_clipster_scout(env, api, NOW + timedelta(days=miss))
            assert adapter.last_listing_complete is True
            assert int(db.kv_get(env.conn, f"unseen:{gone_camp.id}") or 0) == miss

        api.page_overrides[(None, 2)] = httpx.Response(503, text="page 2 failed")
        t3 = NOW + timedelta(days=3)
        _, adapter = run_clipster_scout(env, api, t3)
        assert adapter.last_listing_complete is False
        assert int(db.kv_get(env.conn, f"unseen:{gone_camp.id}") or 0) == 2
        assert loop.campaign_over(db.get_campaign(env.conn, gone_camp.id), t3, env.conn) is False
    finally:
        env.conn.close()


# ===========================================================================
# CT7 (CR1 + CR2): every listed type is read and stored with its type; unworkable
# types carry their reason and are never worked, joined, fetched or clipped
# ===========================================================================


def test_ct7_fetch_and_scout_return_only_clipping_even_when_every_type_list_is_read(
    make_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR1+CR2: fetch and scout return and store every listed type; non-clipping types carry reasons and are never worked."""
    from autoclip import campaignreads

    env = make_env(ACCOUNTS)
    try:
        catalog = [make_api_item(i, campaign_type=ALL_TYPES[(i - 1) % 4]) for i in range(1, 73)]
        expected_clipping_ids = {
            f"clipster-{it['id']}" for it in catalog if it["type"] == "CAMPAIGN_TYPE_CLIPPING"
        }
        non_clipping_ids = {
            f"clipster-{it['id']}" for it in catalog if it["type"] != "CAMPAIGN_TYPE_CLIPPING"
        }
        expected_type_by_id = {
            f"clipster-{it['id']}": it["type"].removeprefix("CAMPAIGN_TYPE_") for it in catalog
        }
        all_ids = expected_clipping_ids | non_clipping_ids
        assert expected_clipping_ids and non_clipping_ids

        pre_stored_item = next(it for it in catalog if it["type"] == "CAMPAIGN_TYPE_MUSIC")
        pre_stored_camp = make_stored_campaign(pre_stored_item)
        db.save_campaign(env.conn, pre_stored_camp, status="joined")

        api = FakeClipsterAPI(catalog)
        api.detail_status = 401
        install_fake_clipster(monkeypatch, api, browser_raises=True)

        # Direct ClipsterAdapter().fetch(ctx) returns every listed type without a type= filter.
        adapter = clipster.ClipsterAdapter()
        client = api.make_polite_client()
        try:
            fetched = adapter.fetch(
                make_ctx(env.cfg, env.conn, client, NOW, known_ids={pre_stored_camp.id})
            )
        finally:
            client.close()

        assert all("type=" not in u for u in api.requests), "CR1: public list must carry no type= filter"
        fetched_by_id = {c.id: c for c in fetched}
        assert set(fetched_by_id) == all_ids
        for cid, camp in fetched_by_id.items():
            assert (camp.score_factors or {}).get("inputs", {}).get("campaign_type") == expected_type_by_id[cid]
        assert adapter.last_listing_complete is True
        assert set(adapter.last_listed_ids) == all_ids

        # Full scout.run stores every listed type with its type and gates every type the bot cannot do.
        api.requests.clear()
        run_now = NOW + timedelta(hours=1)
        found, run_adapter = run_clipster_scout(env, api, run_now)
        assert all("type=" not in u for u in api.requests)
        assert {c.id for c in found} == all_ids
        assert run_adapter.last_listing_complete is True
        assert set(run_adapter.last_listed_ids) == all_ids

        stored_ids = {row[0] for row in env.conn.execute("SELECT id FROM campaigns").fetchall()}
        assert stored_ids == all_ids

        order_ids = {c.id for _lane, _rank, c in loop.work_order(env.conn, env.cfg, run_now)}
        assert order_ids.isdisjoint(non_clipping_ids), (
            f"CR2: unworkable non-clipping campaigns entered work_order: {order_ids & non_clipping_ids}"
        )

        # Verify each unworkable non-clipping campaign carries its CR2 reason, is gated at score 0,
        # is blocked by campaign_block, and is skipped by join_stage (never worked, joined, fetched, or clipped).
        checked_types: set[str] = set()
        for cid in sorted(non_clipping_ids):
            stored = db.get_campaign(env.conn, cid)
            assert stored is not None
            ctype = (stored.score_factors or {}).get("inputs", {}).get("campaign_type")
            assert ctype == expected_type_by_id[cid]
            reasons = campaignreads.cannot(stored)
            assert reasons, f"CR2: expected non-empty cannot() for {cid} ({ctype})"
            assert stored.score == 0.0
            gates = (stored.score_factors or {}).get("gate_reasons", [])
            assert set(reasons).issubset(set(gates)), (cid, reasons, gates)
            assert (stored.score_factors or {}).get("gated") is True
            assert loop.campaign_block(env.conn, stored, run_now) is not None
            if ctype not in checked_types:
                checked_types.add(ctype)
                join_res = loop.join_stage(env.conn, env.cfg, cid)
                assert join_res.get("action") == "skip", (cid, ctype, join_res)
                assert db.get_campaign(env.conn, cid).status != "joined" or cid == pre_stored_camp.id
        assert checked_types == {"UGC", "MUSIC", "LOGO"}
    finally:
        env.conn.close()


def test_ct7_fresh_scout_and_non_clipping_only_catalog_never_return_other_types(
    make_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR1+CR2: fresh DB stores every listed type; non-clipping types carry reasons and are never worked."""
    from autoclip import campaignreads

    env = make_env(ACCOUNTS)
    try:
        mixed = [make_api_item(i, campaign_type=ALL_TYPES[(i - 1) % 4]) for i in range(1, 33)]
        expected_clipping_ids = {
            f"clipster-{it['id']}" for it in mixed if it["type"] == "CAMPAIGN_TYPE_CLIPPING"
        }
        non_clipping_ids = {
            f"clipster-{it['id']}" for it in mixed if it["type"] != "CAMPAIGN_TYPE_CLIPPING"
        }
        all_mixed_ids = expected_clipping_ids | non_clipping_ids

        api = FakeClipsterAPI(mixed)
        api.detail_status = 401
        install_fake_clipster(monkeypatch, api, browser_raises=True)

        found, _ = run_clipster_scout(env, api, NOW)
        assert {c.id for c in found} == all_mixed_ids
        stored_ids = {row[0] for row in env.conn.execute("SELECT id FROM campaigns").fetchall()}
        assert stored_ids == all_mixed_ids
        order_ids = {c.id for _lane, _rank, c in loop.work_order(env.conn, env.cfg, NOW)}
        assert order_ids.isdisjoint(non_clipping_ids)
        for cid in sorted(non_clipping_ids):
            stored = db.get_campaign(env.conn, cid)
            assert stored is not None
            assert campaignreads.cannot(stored)
            assert stored.score == 0.0
            assert stored.status == "gated"
            assert loop.campaign_block(env.conn, stored, NOW) is not None

        # Catalog with only UGC/MUSIC/LOGO entries returns and stores all of them as gated, never worked.
        only_other = [
            make_api_item(i + 200, campaign_type=NON_CLIPPING_TYPES[i % len(NON_CLIPPING_TYPES)])
            for i in range(15)
        ]
        other_ids = {f"clipster-{it['id']}" for it in only_other}
        other_api = FakeClipsterAPI(only_other)
        other_api.detail_status = 401
        install_fake_clipster(monkeypatch, other_api, browser_raises=True)

        adapter = clipster.ClipsterAdapter()
        client = other_api.make_polite_client()
        try:
            fetched = adapter.fetch(
                make_ctx(env.cfg, env.conn, client, NOW, known_ids={f"clipster-{only_other[0]['id']}"})
            )
        finally:
            client.close()

        assert {c.id for c in fetched} == other_ids
        assert adapter.last_listing_complete is True
        assert set(adapter.last_listed_ids) == other_ids
        for c in fetched:
            assert campaignreads.cannot(c), f"CR2: expected cannot() reason for {c.id}"

        env2 = make_env(ACCOUNTS)
        try:
            found2, _ = run_clipster_scout(env2, other_api, NOW)
            assert {c.id for c in found2} == other_ids
            assert loop.work_order(env2.conn, env2.cfg, NOW) == []
            assert loop.pick_heavy_job(env2.conn, env2.cfg, NOW) is None
            for cid in sorted(other_ids):
                stored = db.get_campaign(env2.conn, cid)
                assert stored is not None and stored.status == "gated" and stored.score == 0.0
                assert loop.join_stage(env2.conn, env2.cfg, cid).get("action") == "skip"
        finally:
            env2.conn.close()
    finally:
        env.conn.close()
