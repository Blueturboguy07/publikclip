"""Behavioral and property tests for Campaign Reads CR1 through CR14 (docs/INVARIANTS.md).

Written strictly from the written rules and public contracts only.
Uses real entry points, real temporary SQLite databases, realistic site payloads,
and fixed-seed Hypothesis property tests. Never touches ~/.autoclip or the real network.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import struct
import zlib
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import (
    appdata,
    campaignlogo,
    campaignreads,
    clip,
    clipsterbrief,
    compliance,
    db,
    joinpolicy,
    loop,
    requirements,
    scout,
    track,
)
from autoclip.config import Account, Config
from autoclip.scout import clipster as scout_clipster
from autoclip.scout import scoring
from autoclip.scout import vyro as scout_vyro
from autoclip.scout.base import ScoutContext
from autoclip.scout.http import PoliteClient
from autoclip.submit import clipster as submit_clipster
from autoclip.submit import sync_clipster
from autoclip.submit import vyro as submit_vyro
from autoclip.types import Source
from conftest import make_campaign

_REAL_SUBPROCESS_RUN = subprocess.run
_REAL_SUBPROCESS_POPEN = subprocess.Popen

NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
NOW_ISO = NOW.isoformat()
FAR_END = (NOW + timedelta(days=30)).isoformat()

SEED = 20261229
HYP_KW = dict(
    derandomize=True,
    deadline=None,
    database=None,
    suppress_health_check=[
        HealthCheck.function_scoped_fixture,
        HealthCheck.too_slow,
        HealthCheck.data_too_large,
    ],
)

DEFAULT_ACCOUNTS = [
    {"id": "ig1", "platform": "instagram", "niche": "podcasts", "handle": "ig1_handle"},
    {"id": "yt1", "platform": "youtube", "niche": "podcasts", "handle": "yt1_handle"},
    {"id": "tt1", "platform": "tiktok", "niche": "podcasts", "handle": "tt1_handle"},
]


@contextmanager
def _fresh_env(tmp_path: Path, accounts: list[dict[str, str]] | None = None):
    """Create a completely isolated temporary home/data_dir/SQLite DB and close it on exit."""
    root = Path(tempfile.mkdtemp(prefix="cr-", dir=tmp_path))
    accts_spec = DEFAULT_ACCOUNTS if accounts is None else accounts
    accts = [
        Account(
            id=a["id"],
            platform=a["platform"],
            niche=a.get("niche", "podcasts"),
            handle=a.get("handle", f"{a['id']}_handle"),
            profile_dir=root / f"p_{a['id']}",
        )
        for a in accts_spec
    ]
    cfg = Config(home=root / "home", data_dir=root / "data", accounts=accts)
    cfg.home.mkdir(parents=True, exist_ok=True)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(cfg)
    try:
        yield cfg, conn, root
    finally:
        conn.close()


def _make_clipster_item(
    idx: int,
    *,
    raw_type: str = "CAMPAIGN_TYPE_CLIPPING",
    content_type: str = "CAMPAIGN_CONTENT_TYPE_VIDEO",
    min_followers: int = 0,
    platforms: list[str] | None = None,
    title: str | None = None,
    description: str = "Cut 25 to 45 second podcast clips with clean captions.",
    requires_application: bool = False,
    must_use_sound: bool = False,
) -> dict[str, Any]:
    uid = f"11111111-2222-4333-8444-{idx:012x}"
    return {
        "id": uid,
        "name": title or f"Creator Podcast Wave {idx}",
        "description": description,
        "type": raw_type,
        "content_type": content_type,
        "minimum_followers": min_followers,
        "platforms": platforms or ["INSTAGRAM", "YOUTUBE"],
        "cpm": 2.5,
        "budget": 10000,
        "spent_budget": 1000,
        "status": "CAMPAIGN_STATUS_ACTIVE",
        "requires_application": requires_application,
        "must_use_provided_sound": must_use_sound,
        "end_date": FAR_END,
    }


def _make_polite_for_clipster(
    items: list[dict[str, Any]],
    *,
    total_override: int | None = None,
    fail_page: int | None = None,
    fail_status: int = 500,
    recorded_urls: list[str] | None = None,
) -> PoliteClient:
    total = len(items) if total_override is None else total_override

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if recorded_urls is not None:
            recorded_urls.append(url)
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        page = int(qs.get("page", ["1"])[0])
        limit = int(qs.get("limit", ["50"])[0])
        if fail_page is not None and page == fail_page:
            return httpx.Response(fail_status, json={"error": "upstream failure"})
        if parsed.path.rstrip("/").endswith("/campaigns/public"):
            start = (page - 1) * limit
            chunk = items[start : start + limit]
            return httpx.Response(
                200,
                json={"data": {"campaigns": chunk, "total_campaigns_count": total}},
            )
        return httpx.Response(401, json={"error": "unauthorized"})

    client = PoliteClient()
    if getattr(client, "_client", None) is not None:
        client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def _test_account(acct_id: str = "ig1", platform: str = "instagram") -> Account:
    return Account(
        id=acct_id,
        platform=platform,
        niche="podcasts",
        handle=f"{acct_id}_handle",
        profile_dir=Path(f"/tmp/{acct_id}"),
    )


def _approved_judgement(brand: str = "Acme") -> dict[str, Any]:
    return {
        "visible_text": brand,
        "what_it_shows": f"Clean wordmark logo for {brand}",
        "brand_name": brand,
        "is_logo_or_sponsor_mark": True,
        "prohibited_categories": [],
        "clear": True,
    }


def _minimal_png(width: int = 64, height: int = 32) -> bytes:
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        body = ctype + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            if 4 <= x < width - 4 and 4 <= y < height - 4:
                row.extend((220, 60, 40, 255))
            else:
                row.extend((0, 0, 0, 0))
        rows.append(bytes(row))
    idat = zlib.compress(b"".join(rows))
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _store_approved_logo(conn, cfg, campaign_id: str) -> str:
    """Store an approved logo file + kv record for campaign_id."""
    png = _minimal_png()
    sha = hashlib.sha256(png).hexdigest()
    logo_dir = cfg.home / "logos"
    logo_dir.mkdir(parents=True, exist_ok=True)
    logo_file = logo_dir / f"{campaign_id}.png"
    logo_file.write_bytes(png)
    campaignlogo.judge_logo_image(
        conn,
        cfg,
        png,
        sha,
        name="brand.png",
        judge_fn=lambda _b, _n: _approved_judgement("Acme"),
        now=NOW,
    )
    db.kv_set(
        conn,
        f"campaign_logo:{campaign_id}",
        json.dumps(
            {
                "status": "found",
                "path": str(logo_file),
                "sha256": sha,
                "source_url": "https://assets.example/brand.png",
                "checked_at": NOW_ISO,
                "asset_kind": "logo",
            }
        ),
    )
    return sha


def _store_refused_logo(conn, cfg, camp, monkeypatch) -> None:
    png = _minimal_png()
    real_client = httpx.Client

    def _mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda req: httpx.Response(200, content=png, headers={"content-type": "image/png"})
        )
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _mock_client)
    res = campaignlogo.find_and_store_logo(
        conn,
        cfg,
        camp,
        judge_fn=lambda _b, _n: {
            "visible_text": "STAKE CASINO 200% BONUS",
            "what_it_shows": "Online betting sponsor logo",
            "brand_name": "Stake",
            "is_logo_or_sponsor_mark": True,
            "prohibited_categories": ["gambling_or_betting"],
            "clear": True,
        },
        now=NOW,
    )
    assert res["status"] == "refused", res


def _make_real_mp4(path: Path, *, width: int, height: int, duration_s: float, fps: int = 10) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg must be available on test host"
    cmd = [
        ffmpeg,
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=blue:s={width}x{height}:r={fps}:d={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"anullsrc=r=44100:cl=mono:d={duration_s}",
        "-shortest",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(path),
    ]
    proc = _REAL_SUBPROCESS_RUN(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    return path


def _make_sync_client(routes: dict[str, Any], calls: list[str] | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        full = str(request.url)
        if calls is not None:
            calls.append(full)
        for key, spec in routes.items():
            if path.endswith(key) or key in full:
                if isinstance(spec, Exception):
                    raise spec
                status, body = spec
                if isinstance(body, (dict, list)):
                    return httpx.Response(status, json=body)
                return httpx.Response(status, text=str(body))
        return httpx.Response(404, json={"error": "not found"})

    return httpx.Client(transport=httpx.MockTransport(handler))


# =============================================================================
# CR1: Every campaign type is read and stored; failed read changes nothing
# =============================================================================


def test_cr1_clipster_reads_every_type_across_pages_and_failed_read_changes_nothing(tmp_path):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        types = [
            ("CAMPAIGN_TYPE_CLIPPING", "CAMPAIGN_CONTENT_TYPE_VIDEO", 0),
            ("CAMPAIGN_TYPE_MUSIC", "CAMPAIGN_CONTENT_TYPE_VIDEO", 500),
            ("CAMPAIGN_TYPE_UGC", "CAMPAIGN_CONTENT_TYPE_VIDEO", 1000),
            ("CAMPAIGN_TYPE_LOGO", "CAMPAIGN_CONTENT_TYPE_VIDEO", 0),
            ("CAMPAIGN_TYPE_SPONSORED", "CAMPAIGN_CONTENT_TYPE_IMAGE", 250),
        ]
        items = [
            _make_clipster_item(
                i + 1,
                raw_type=types[i % len(types)][0],
                content_type=types[i % len(types)][1],
                min_followers=types[i % len(types)][2],
            )
            for i in range(62)
        ]
        urls: list[str] = []
        adapter = scout_clipster.ClipsterAdapter(sleep=lambda _: None, pause_s=0.0, max_details=0)
        polite = _make_polite_for_clipster(items, recorded_urls=urls)
        try:
            found = scout.run(conn, cfg, adapters=[adapter], client=polite, now=NOW)
        finally:
            polite.close()

        assert urls, "expected Clipster public list requests"
        assert all("type=" not in u for u in urls), f"CR1: public list must carry no type= filter: {urls}"
        assert adapter.last_listing_complete is True
        assert len(found) == 62

        by_id = {c.id: c for c in found}
        for item in items:
            cid = f"clipster-{item['id']}"
            assert cid in by_id
            stored = db.get_campaign(conn, cid)
            assert stored is not None
            inp = (stored.score_factors or {}).get("inputs", {})
            assert inp.get("campaign_type") == item["type"].removeprefix("CAMPAIGN_TYPE_").upper()
            assert inp.get("content_type") == item["content_type"].removeprefix("CAMPAIGN_CONTENT_TYPE_").upper()
            assert inp.get("minimum_followers") == item["minimum_followers"]

        snapshot_before = {
            row[0]: (row[1], row[2], row[3])
            for row in conn.execute("SELECT id, status, score, json FROM campaigns").fetchall()
        }

        # Failed read (page 2 returns 500) must not mark listing complete and must not alter stored rows.
        fail_adapter = scout_clipster.ClipsterAdapter(sleep=lambda _: None, pause_s=0.0, max_details=0)
        fail_polite = _make_polite_for_clipster(items, fail_page=2, fail_status=500)
        try:
            ctx = ScoutContext(cfg=cfg, conn=conn, client=fail_polite, priors=scoring.Priors(), now=NOW + timedelta(hours=1))
            fail_adapter.fetch(ctx)
        finally:
            fail_polite.close()

        assert fail_adapter.last_listing_complete is False
        snapshot_after = {
            row[0]: (row[1], row[2], row[3])
            for row in conn.execute("SELECT id, status, score, json FROM campaigns").fetchall()
        }
        assert snapshot_after == snapshot_before


@seed(SEED)
@settings(max_examples=20, **HYP_KW)
@given(
    rows=st.lists(
        st.tuples(
            st.sampled_from([
                "CAMPAIGN_TYPE_CLIPPING",
                "CAMPAIGN_TYPE_MUSIC",
                "CAMPAIGN_TYPE_UGC",
                "CAMPAIGN_TYPE_LOGO",
                "CAMPAIGN_TYPE_BRAND",
                "",
            ]),
            st.sampled_from(["CAMPAIGN_CONTENT_TYPE_VIDEO", "CAMPAIGN_CONTENT_TYPE_IMAGE", ""]),
            st.integers(min_value=0, max_value=50000),
        ),
        min_size=1,
        max_size=12,
    ),
    reported_total_extra=st.integers(min_value=0, max_value=5),
)
def test_cr1_property_every_type_read_and_listing_completeness(rows, reported_total_extra, tmp_path):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        items = [
            _make_clipster_item(i + 1, raw_type=rt, content_type=ct, min_followers=mf)
            for i, (rt, ct, mf) in enumerate(rows)
        ]
        urls: list[str] = []
        adapter = scout_clipster.ClipsterAdapter(sleep=lambda _: None, pause_s=0.0, max_details=0)
        polite = _make_polite_for_clipster(
            items, total_override=len(items) + reported_total_extra, recorded_urls=urls
        )
        try:
            ctx = ScoutContext(cfg=cfg, conn=conn, client=polite, priors=scoring.Priors(), now=NOW)
            got = adapter.fetch(ctx)
        finally:
            polite.close()

        assert all("type=" not in u for u in urls)
        assert len(got) == len(items)
        assert adapter.last_listing_complete is (reported_total_extra == 0)
        by_id = {c.id: c for c in got}
        for item in items:
            c = by_id[f"clipster-{item['id']}"]
            inp = (c.score_factors or {}).get("inputs", {})
            assert inp.get("campaign_type") == item["type"].removeprefix("CAMPAIGN_TYPE_").upper()
            assert inp.get("content_type") == item["content_type"].removeprefix("CAMPAIGN_CONTENT_TYPE_").upper()
            assert inp.get("minimum_followers") == item["minimum_followers"]


# =============================================================================
# CR2: Every unsupported type carries a reason and is never worked
# =============================================================================


def test_cr2_cannot_reasons_gating_block_and_join_skip(tmp_path):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        c_unk = make_campaign(
            id="clipster-cr2-unk",
            source="clipster",
            brief_text="Standard brief.",
            score_factors={"inputs": {"campaign_type": "LIVE_STREAM", "content_type": "VIDEO"}},
        )
        assert "unsupported:campaign_type" in campaignreads.cannot(c_unk)

        c_img = make_campaign(
            id="clipster-cr2-img",
            source="clipster",
            brief_text="Post promo image.",
            score_factors={"inputs": {"campaign_type": "CLIPPING", "content_type": "IMAGE"}},
        )
        assert "unsupported:image_post" in campaignreads.cannot(c_img)

        c_mus = make_campaign(
            id="clipster-cr2-mus",
            source="clipster",
            brief_text="Use official track.",
            score_factors={"inputs": {"campaign_type": "MUSIC", "content_type": "VIDEO"}},
        )
        assert "unsupported:library_sound" in campaignreads.cannot(c_mus)

        c_clip_snd = make_campaign(
            id="clipster-cr2-clipsnd",
            source="clipster",
            brief_text="Cut podcast clips.",
            must_use_provided_sound=True,
            score_factors={"inputs": {"campaign_type": "CLIPPING", "content_type": "VIDEO"}},
        )
        assert "unsupported:library_sound" not in campaignreads.cannot(c_clip_snd)

        c_ugc = make_campaign(
            id="clipster-cr2-ugc",
            source="clipster",
            brief_text="Film yourself holding the bottle.",
            score_factors={"inputs": {"campaign_type": "UGC", "content_type": "VIDEO"}},
        )
        assert "not_clipping:ugc" in campaignreads.cannot(c_ugc)

        c_ugc_unchanged = make_campaign(
            id="clipster-cr2-ugc-ok",
            source="clipster",
            brief_text="Download our video and post the video as it is.",
            score_factors={"inputs": {"campaign_type": "UGC", "content_type": "VIDEO"}},
        )
        assert "not_clipping:ugc" not in campaignreads.cannot(c_ugc_unchanged)

        c_logo = make_campaign(
            id="clipster-cr2-logo",
            source="clipster",
            brief_text="Put brand logo on clips.",
            score_factors={"inputs": {"campaign_type": "LOGO", "content_type": "VIDEO"}},
        )
        assert "unsupported:brand_overlay" in campaignreads.cannot(c_logo)

        c_other = make_campaign(
            id="cr-other-1",
            source="contentrewards",
            brief_text="Standard podcast brief.",
            score_factors={"inputs": {"campaign_type": "MUSIC", "content_type": "IMAGE"}},
        )
        assert campaignreads.cannot(c_other) == []

        for camp in (c_unk, c_img, c_mus, c_ugc, c_logo):
            reasons = campaignreads.cannot(camp)
            assert reasons
            sc = scoring.score(camp, cfg, now=NOW)
            assert sc.score == 0.0
            assert (sc.score_factors or {}).get("gated") is True
            gates = set((sc.score_factors or {}).get("gate_reasons", []))
            assert set(reasons).issubset(gates), (camp.id, reasons, gates)
            db.save_campaign(conn, sc, status="gated")
            assert loop.campaign_block(conn, sc, NOW, cfg) is not None
            assert loop.join_stage(conn, cfg, camp.id).get("action") == "skip"


@seed(SEED)
@settings(max_examples=40, **HYP_KW)
@given(
    source=st.sampled_from(["clipster", "contentrewards", "vyro"]),
    ctype=st.sampled_from(["", "CLIPPING", "UGC", "MUSIC", "LOGO", "PODCAST_AD", "SPONSORED"]),
    content_type=st.sampled_from(["", "VIDEO", "IMAGE"]),
    must_sound=st.booleans(),
    unchanged=st.booleans(),
)
def test_cr2_property_cannot_reasons_and_gating(source, ctype, content_type, must_sound, unchanged, tmp_path):
    with _fresh_env(tmp_path) as (cfg, _conn, _root):
        brief = "Post the video as it is." if unchanged else "Clip the best highlights."
        c = make_campaign(
            id=f"{source}-prop-cr2",
            source=source,
            brief_text=brief,
            must_use_provided_sound=must_sound,
            score_factors={"inputs": {"campaign_type": ctype, "content_type": content_type}},
        )
        got = campaignreads.cannot(c)
        if source != "clipster":
            assert got == []
            return

        expected: list[str] = []
        if ctype not in ("", "CLIPPING", "UGC", "MUSIC", "LOGO"):
            expected.append("unsupported:campaign_type")
        if content_type == "IMAGE":
            expected.append("unsupported:image_post")
        if ctype == "MUSIC" or (ctype not in ("", "CLIPPING") and must_sound):
            expected.append("unsupported:library_sound")
        if ctype == "UGC" and not unchanged:
            expected.append("not_clipping:ugc")
        if ctype == "LOGO" and clipsterbrief.visual(c) is None:
            expected.append("unsupported:brand_overlay")

        assert set(got) == set(expected)
        sc = scoring.score(c, cfg, now=NOW)
        gates = set((sc.score_factors or {}).get("gate_reasons", []))
        assert set(got).issubset(gates)
        if got:
            assert sc.score == 0.0
            assert (sc.score_factors or {}).get("gated") is True


# =============================================================================
# CR3: A platform we have no linked account on
# =============================================================================


def test_cr3_linked_platforms_stamp_and_scoring_gate(tmp_path):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        c_tt = make_campaign(
            id="clipster-cr3-tt",
            source="clipster",
            platforms=["tiktok"],
            cpm_by_platform={"tiktok": 3.0},
            score_factors={"linked_platforms": ["stale_value"]},
        )
        campaignreads.stamp(conn, c_tt)
        assert "linked_platforms" not in (c_tt.score_factors or {})
        sc_unknown = scoring.score(c_tt, cfg, now=NOW)
        assert "no_linked_account_on_campaign_platforms" not in (sc_unknown.score_factors or {}).get("gate_reasons", [])

        # Realistic Clipster API payload: instagram is oauth_connected (linked); youtube is expired (reconnect).
        payload = {
            "data": {
                "accounts": [
                    {"platform": "INSTAGRAM", "username": "ig1_handle", "oauth_connected": True},
                    {"platform": "YOUTUBE", "username": "yt1_handle", "status": "expired"},
                ]
            }
        }
        assert submit_clipster._note_linked(conn, payload, now_iso=NOW_ISO) is True

        campaignreads.stamp(conn, c_tt)
        assert c_tt.score_factors.get("linked_platforms") == ["instagram"]
        sc_miss = scoring.score(c_tt, cfg, now=NOW)
        assert sc_miss.score == 0.0
        assert "no_linked_account_on_campaign_platforms" in (sc_miss.score_factors or {}).get("gate_reasons", [])

        c_ig = make_campaign(
            id="clipster-cr3-ig",
            source="clipster",
            platforms=["tiktok", "instagram"],
            cpm_by_platform={"tiktok": 3.0, "instagram": 3.0},
        )
        campaignreads.stamp(conn, c_ig)
        assert c_ig.score_factors.get("linked_platforms") == ["instagram"]
        sc_hit = scoring.score(c_ig, cfg, now=NOW)
        assert "no_linked_account_on_campaign_platforms" not in (sc_hit.score_factors or {}).get("gate_reasons", [])


@seed(SEED)
@settings(max_examples=30, **HYP_KW)
@given(
    linked_plats=st.sets(st.sampled_from(["instagram", "youtube", "tiktok"]), max_size=3),
    camp_plats=st.lists(st.sampled_from(["instagram", "youtube", "tiktok"]), min_size=1, max_size=3, unique=True),
)
def test_cr3_property_linked_platforms_stamp_and_gate(linked_plats, camp_plats, tmp_path):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        records = [
            {"platform": p, "handle": f"{p}_h", "state": "linked"}
            for p in sorted(linked_plats)
        ]
        if records:
            db.kv_set(conn, "clipster:linked_accounts", json.dumps(records))
        c = make_campaign(
            id="clipster-cr3-prop",
            source="clipster",
            platforms=camp_plats,
            cpm_by_platform={p: 2.5 for p in camp_plats},
        )
        campaignreads.stamp(conn, c)
        sc = scoring.score(c, cfg, now=NOW)
        gates = (sc.score_factors or {}).get("gate_reasons", [])
        if not linked_plats:
            assert "linked_platforms" not in (c.score_factors or {})
            assert "no_linked_account_on_campaign_platforms" not in gates
        else:
            assert c.score_factors.get("linked_platforms") == sorted(linked_plats)
            overlap = bool(set(camp_plats) & linked_plats)
            assert ("no_linked_account_on_campaign_platforms" in gates) is (not overlap)


# =============================================================================
# CR4: Gambling brands and never_join always win over everything else
# =============================================================================


@pytest.mark.parametrize(
    "brand",
    ["skin.club", "CSGOWIN", "Casehug", "JAMSkins", "Betim", "Gambana", "thrill.com", "Stake.com", "Rollbit"],
)
def test_cr4_gambling_brands_always_win_over_eligibility_logo_and_joined(tmp_path, brand):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        cid = f"clipster-gamble-{abs(hash(brand)) % 100000}"
        camp = make_campaign(
            id=cid,
            source="clipster",
            title=f"{brand} Viral Clipping Campaign",
            brief_text=f"Clip {brand} highlights. Put our brand logo on every clip. Minimum 1,000 followers.",
            platforms=["instagram", "youtube"],
            cpm_by_platform={"instagram": 10.0, "youtube": 10.0},
            score_factors={
                "account_eligible": True,
                "site_joined": True,
                "inputs": {"campaign_type": "CLIPPING", "content_type": "VIDEO", "minimum_followers": 0},
            },
        )
        campaignreads.note_eligibility(conn, cid, {"data": {"eligible": True}}, now_iso=NOW_ISO)
        _store_approved_logo(conn, cfg, cid)
        db.save_campaign(conn, camp, status="joined")

        assert joinpolicy.topic(camp, conn=conn) == "gambling or betting"
        campaignreads.stamp(conn, camp)
        # Because camp demands a logo for a gambling brand, CR4(c) joinpolicy.refuse wins over (d) topic.
        expected_refusal = camp.score_factors.get("policy_refusal")
        assert expected_refusal in (
            "not_allowed:the logo advertises betting",
            "not_allowed:gambling or betting",
        ), expected_refusal

        sc = scoring.score(camp, cfg, now=NOW, has_logo=True)
        gates = (sc.score_factors or {}).get("gate_reasons", [])
        assert sc.score == 0.0
        assert (sc.score_factors or {}).get("gated") is True
        assert gates and gates[0] == expected_refusal
        assert "requirements_unmet:required_logo" not in gates
        assert "requirements_unmet:required_overlay" not in gates

        # rescore_all preserves CR4 refusal at index 0.
        db.save_campaign(conn, camp, status="open")
        scout.rescore_all(conn, cfg, now=NOW)
        rescored = db.get_campaign(conn, cid)
        assert rescored is not None and rescored.score == 0.0
        r_gates = (rescored.score_factors or {}).get("gate_reasons", [])
        assert r_gates and r_gates[0] == expected_refusal
        assert "requirements_unmet:required_logo" not in r_gates
        assert "requirements_unmet:required_overlay" not in r_gates
        assert loop.campaign_block(conn, rescored, NOW, cfg) is not None

        # Without a logo demand, CR4(d) joinpolicy.topic stamps exact "not_allowed:gambling or betting".
        camp_plain = make_campaign(
            id=f"{cid}-plain",
            source="clipster",
            title=f"{brand} Clipping Wave",
            brief_text=f"Clip {brand} highlights.",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 10.0},
            ends_at=FAR_END,
            score_factors={"account_eligible": True, "site_joined": True},
        )
        campaignreads.stamp(conn, camp_plain)
        assert camp_plain.score_factors.get("policy_refusal") == "not_allowed:gambling or betting"


def test_cr4_never_join_and_logo_refusal_precedence_over_everything(tmp_path, monkeypatch):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        cid = "clipster-never-1"
        camp = make_campaign(
            id=cid,
            source="clipster",
            title="Clean Podcast Clipping",
            brief_text="Place our brand logo overlay on every clip.",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 12.0},
            score_factors={
                "account_eligible": True,
                "site_joined": True,
                "inputs": {"campaign_type": "CLIPPING", "content_type": "VIDEO", "minimum_followers": 0},
            },
        )
        db.kv_set(conn, f"never_join:{cid}", "owner refused brand")
        db.save_campaign(conn, camp, status="joined")

        campaignreads.stamp(conn, camp)
        assert camp.score_factors.get("policy_refusal") == "not_allowed:owner refused brand"
        sc = scoring.score(camp, cfg, now=NOW, has_logo=False)
        gates = (sc.score_factors or {}).get("gate_reasons", [])
        assert sc.score == 0.0
        assert (sc.score_factors or {}).get("gated") is True
        assert gates[0] == "not_allowed:owner refused brand"
        assert "requirements_unmet:required_logo" not in gates
        assert "requirements_unmet:required_overlay" not in gates

        # Precedence (a) over (d): never_join wins over gambling brand when both apply.
        cid2 = "clipster-never-gamble"
        c2 = make_campaign(
            id=cid2,
            source="clipster",
            title="CSGOWIN Clipping",
            brief_text="Put CSGOWIN logo on every clip.",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 15.0},
        )
        db.kv_set(conn, f"never_join:{cid2}", "explicit owner ban")
        campaignreads.stamp(conn, c2)
        assert c2.score_factors.get("policy_refusal") == "not_allowed:explicit owner ban"
        sc2 = scoring.score(c2, cfg, now=NOW)
        assert (sc2.score_factors or {}).get("gate_reasons", [])[0] == "not_allowed:explicit owner ban"

        # Precedence (b): logo refusal from campaignlogo.campaign_refusal wins and drops required_logo.
        cid3 = "clipster-logo-refused"
        c3 = make_campaign(
            id=cid3,
            source="clipster",
            title="Clean Brand Clipping",
            brief_text="Put brand logo on every clip. Logo: https://assets.example/bad.png",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 8.0},
            ends_at=FAR_END,
        )
        _store_refused_logo(conn, cfg, c3, monkeypatch)
        refusal_text = campaignlogo.campaign_refusal(conn, cid3)
        assert refusal_text is not None and refusal_text.startswith("not allowed: ")
        campaignreads.stamp(conn, c3)
        expected_b = "not_allowed:" + refusal_text.removeprefix("not allowed: ")
        assert c3.score_factors.get("policy_refusal") == expected_b
        sc3 = scoring.score(c3, cfg, now=NOW)
        g3 = (sc3.score_factors or {}).get("gate_reasons", [])
        assert sc3.score == 0.0 and g3[0] == expected_b
        assert "requirements_unmet:required_logo" not in g3


@seed(SEED)
@settings(max_examples=30, **HYP_KW)
@given(
    never_val=st.sampled_from(["", "blocked by owner", "brand conflict"]),
    gamble_brand=st.sampled_from(["", "skin.club", "CSGOWIN", "Casehug", "JAMSkins", "Betim", "Gambana", "thrill.com"]),
    ctype=st.sampled_from(["CLIPPING", "MUSIC", "UGC", "LOGO"]),
    eligible=st.sampled_from([None, True, False]),
    site_joined=st.sampled_from([None, True, False]),
    demands_logo=st.booleans(),
)
def test_cr4_property_gambling_and_never_join_always_win(
    never_val, gamble_brand, ctype, eligible, site_joined, demands_logo, tmp_path
):
    if not never_val and not gamble_brand:
        return
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        cid = "clipster-cr4-prop"
        title = f"{gamble_brand} Clips" if gamble_brand else "Podcast Clips"
        brief = "Put our brand logo on every clip." if demands_logo else "Clip great podcast moments."
        sf: dict[str, Any] = {"inputs": {"campaign_type": ctype, "content_type": "VIDEO", "minimum_followers": 0}}
        if site_joined is not None:
            sf["site_joined"] = site_joined
        camp = make_campaign(
            id=cid,
            source="clipster",
            title=title,
            brief_text=brief,
            platforms=["instagram", "youtube"],
            cpm_by_platform={"instagram": 10.0, "youtube": 10.0},
            score_factors=sf,
        )
        if never_val:
            db.kv_set(conn, f"never_join:{cid}", never_val)
        if eligible is not None:
            campaignreads.note_eligibility(conn, cid, {"data": {"eligible": eligible}}, now_iso=NOW_ISO)

        campaignreads.stamp(conn, camp)
        got_ref = camp.score_factors.get("policy_refusal")
        if never_val:
            assert got_ref == f"not_allowed:{never_val}"
        elif demands_logo:
            assert got_ref in ("not_allowed:gambling or betting", "not_allowed:the logo advertises betting"), got_ref
        else:
            assert got_ref == "not_allowed:gambling or betting"
        sc = scoring.score(camp, cfg, now=NOW)
        gates = (sc.score_factors or {}).get("gate_reasons", [])
        assert sc.score == 0.0
        assert (sc.score_factors or {}).get("gated") is True
        assert gates and gates[0] == got_ref
        assert "requirements_unmet:required_logo" not in gates
        assert "requirements_unmet:required_overlay" not in gates


# =============================================================================
# CR5: A logo blocks only when it cannot be had
# =============================================================================


def test_cr5_logo_blocks_only_without_approved_logo_and_without_policy_refusal(tmp_path):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        cid = "cr-cr5-logo"
        camp = make_campaign(
            id=cid,
            source="contentrewards",
            title="Clean Brand Podcast",
            brief_text="Include our brand logo overlay on every clip.",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 5.0},
            ends_at=FAR_END,
        )
        assert requirements.demands_logo(camp) is True
        assert campaignlogo.has_logo(conn, cid) is False

        sc_no = scoring.score(camp, cfg, now=NOW, has_logo=False)
        assert sc_no.score == 0.0
        assert "requirements_unmet:required_logo" in (sc_no.score_factors or {}).get("gate_reasons", [])

        _store_approved_logo(conn, cfg, cid)
        assert campaignlogo.has_logo(conn, cid) is True
        db.save_campaign(conn, sc_no, status="gated")
        scout.rescore_all(conn, cfg, now=NOW)
        rescored = db.get_campaign(conn, cid)
        assert rescored is not None
        assert "requirements_unmet:required_logo" not in (rescored.score_factors or {}).get("gate_reasons", [])
        assert rescored.score > 0.0


@seed(SEED)
@settings(max_examples=20, **HYP_KW)
@given(
    wants_logo=st.booleans(),
    approved_logo=st.booleans(),
    policy_banned=st.booleans(),
)
def test_cr5_property_logo_blocks_iff_demanded_unapproved_and_allowed(
    wants_logo, approved_logo, policy_banned, tmp_path
):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        cid = "clipster-cr5-prop"
        brief = "Include our brand logo overlay on every clip." if wants_logo else "Cut 30 second highlights."
        camp = make_campaign(
            id=cid,
            source="clipster",
            title="Clean Brand Show",
            brief_text=brief,
            platforms=["instagram"],
            cpm_by_platform={"instagram": 5.0},
        )
        if policy_banned:
            db.kv_set(conn, f"never_join:{cid}", "policy ban")
        if approved_logo:
            _store_approved_logo(conn, cfg, cid)

        campaignreads.stamp(conn, camp)
        sc = scoring.score(camp, cfg, now=NOW, has_logo=campaignlogo.has_logo(conn, cid))
        gates = (sc.score_factors or {}).get("gate_reasons", [])
        want_logo_gate = wants_logo and (not approved_logo) and (not policy_banned)
        assert ("requirements_unmet:required_logo" in gates) is want_logo_gate


# =============================================================================
# CR6: Account minimum follows the site's eligibility answer
# =============================================================================


def test_cr6_eligibility_lifts_account_minimum_and_sync_reads_at_most_5(tmp_path):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        cid = "clipster-11111111-2222-4333-8444-000000000001"
        camp = make_campaign(
            id=cid,
            source="clipster",
            brief_text="Account must be at least 30 days old. Minimum 2,000 followers.",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 4.0},
            score_factors={"inputs": {"minimum_followers": 0, "campaign_type": "CLIPPING", "content_type": "VIDEO"}},
        )
        assert "account_minimum" in requirements.unmet(camp)

        assert campaignreads.note_eligibility(conn, cid, {"data": {"eligible": True}}, now_iso=NOW_ISO) is True
        campaignreads.stamp(conn, camp)
        assert camp.score_factors.get("account_eligible") is True
        assert "account_minimum" not in requirements.unmet(camp)
        assert "account_minimum" not in requirements.blocking(camp)

        camp_nonzero = make_campaign(
            id=cid,
            source="clipster",
            brief_text="Account must be at least 30 days old.",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 4.0},
            score_factors={"inputs": {"minimum_followers": 1000, "campaign_type": "CLIPPING"}},
        )
        campaignreads.stamp(conn, camp_nonzero)
        assert "account_minimum" in requirements.unmet(camp_nonzero)

        # Failed / unshaped eligibility answers never overwrite stored kv.
        before_raw = db.kv_get(conn, f"clipster:eligibility:{cid}")
        for bad in (None, {}, {"data": {}}, {"eligible": "true"}, {"eligible": 1}, {"is_eligible": 0}, "oops"):
            assert campaignreads.eligibility_answer(bad) is None
            assert campaignreads.note_eligibility(conn, cid, bad, now_iso=NOW_ISO) is False
        assert db.kv_get(conn, f"clipster:eligibility:{cid}") == before_raw

    # sync_clipster reads account-eligibility for at most 5 eligible gated campaigns and rescore_all picks them up.
    with _fresh_env(tmp_path) as (cfg2, conn2, _root2):
        # One open non-gated campaign with 3 platforms so refresh_linked queries it separately from the 7 gated ones.
        uid_link = "22222222-3333-4444-8555-999999999999"
        db.save_campaign(
            conn2,
            make_campaign(
                id=f"clipster-{uid_link}",
                source="clipster",
                url=f"https://www.clipster.com/discover/campaigns/{uid_link}",
                platforms=["instagram", "youtube", "tiktok"],
                cpm_by_platform={"instagram": 4.0, "youtube": 4.0, "tiktok": 4.0},
            ),
            status="open",
        )
        uuids = [f"22222222-3333-4444-8555-{i:012x}" for i in range(1, 8)]
        for uid in uuids:
            c = make_campaign(
                id=f"clipster-{uid}",
                source="clipster",
                url=f"https://www.clipster.com/discover/campaigns/{uid}",
                brief_text="Account must be at least 30 days old.",
                platforms=["instagram"],
                cpm_by_platform={"instagram": 4.0},
                ends_at=FAR_END,
                score_factors={
                    "inputs": {"minimum_followers": 0, "campaign_type": "CLIPPING", "content_type": "VIDEO"},
                    "clipster_brief": clipsterbrief.snapshot([], complete=True),
                    "gate_reasons": ["requirements_unmet:account_minimum"],
                    "gated": True,
                },
            )
            db.save_campaign(conn2, c, status="gated")

        calls: list[str] = []
        routes: dict[str, Any] = {
            "/submissions": (200, {"data": {"submissions": []}}),
            f"/campaigns/{uid_link}/account-eligibility": (
                200,
                {"data": {"accounts": [{"platform": "INSTAGRAM", "username": "ig1_handle", "oauth_connected": True}]}},
            ),
        }
        for uid in uuids:
            routes[f"/campaigns/{uid}/account-eligibility"] = (200, {"data": {"is_eligible": True}})
        client = _make_sync_client(routes, calls=calls)
        try:
            sync_clipster.sync_clipster(conn2, cfg2, client=client, force=True, now=NOW)
        finally:
            client.close()

        gated_elig_calls = [u for u in calls if "/account-eligibility" in u and uid_link not in u]
        assert len(gated_elig_calls) == 5, f"CR6: expected at most 5 eligibility reads, got {len(gated_elig_calls)}: {gated_elig_calls}"

        written_kvs = [
            uid for uid in uuids if db.kv_get(conn2, f"clipster:eligibility:clipster-{uid}") is not None
        ]
        assert len(written_kvs) == 5

        scout.rescore_all(conn2, cfg2, now=NOW)
        rescored_ok = [
            uid for uid in uuids if (db.get_campaign(conn2, f"clipster-{uid}").score or 0.0) > 0.0
        ]
        assert len(rescored_ok) == 5


@seed(SEED)
@settings(max_examples=40, **HYP_KW)
@given(
    nested=st.booleans(),
    key_name=st.sampled_from(["eligible", "is_eligible"]),
    val=st.one_of(st.booleans(), st.integers(min_value=-5, max_value=5), st.text(max_size=8), st.none()),
)
def test_cr6_property_eligibility_answer_and_note_fail_closed(nested, key_name, val, tmp_path):
    with _fresh_env(tmp_path) as (_cfg, conn, _root):
        cid = "clipster-prop-elig"
        assert campaignreads.note_eligibility(conn, cid, {"eligible": True}, now_iso=NOW_ISO) is True
        prior = db.kv_get(conn, f"clipster:eligibility:{cid}")

        body: dict[str, Any] = {key_name: val}
        payload: dict[str, Any] = {"data": body} if nested else body
        ans = campaignreads.eligibility_answer(payload)
        if type(val) is bool:
            assert ans is val
            assert campaignreads.note_eligibility(conn, cid, payload, now_iso=NOW_ISO) is True
            stored = json.loads(db.kv_get(conn, f"clipster:eligibility:{cid}") or "{}")
            assert stored["eligible"] is val
        else:
            assert ans is None
            assert campaignreads.note_eligibility(conn, cid, payload, now_iso=NOW_ISO) is False
            assert db.kv_get(conn, f"clipster:eligibility:{cid}") == prior


# =============================================================================
# CR7: Linked accounts follow the site; empty/failed reads never destroy handles
# =============================================================================


def test_cr7_note_linked_handles_and_refresh_picks_most_platforms(tmp_path):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        payload = {
            "data": {
                "accounts": [
                    {"platform": "YOUTUBE", "username": "zeta_yt", "oauth_connected": True},
                    {"platform": "INSTAGRAM", "username": "alpha_ig", "oauth_connected": True},
                    {"platform": "TIKTOK", "username": "", "oauth_connected": True},
                ]
            }
        }
        assert submit_clipster._note_linked(conn, payload, now_iso=NOW_ISO) is True
        assert json.loads(db.kv_get(conn, "clipster:linked_handles") or "[]") == ["alpha_ig", "zeta_yt"]
        assert db.kv_get(conn, "clipster:linked_at") == NOW_ISO

        # Empty accounts list returns True, updates linked_accounts/linked_at, NEVER changes linked_handles.
        later = (NOW + timedelta(hours=1)).isoformat()
        assert submit_clipster._note_linked(conn, {"data": {"accounts": []}}, now_iso=later) is True
        assert json.loads(db.kv_get(conn, "clipster:linked_handles") or "[]") == ["alpha_ig", "zeta_yt"]
        assert db.kv_get(conn, "clipster:linked_at") == later

        # Missing or malformed list returns False and changes NONE of the three keys.
        snap = {
            k: db.kv_get(conn, k)
            for k in ("clipster:linked_accounts", "clipster:linked_at", "clipster:linked_handles")
        }
        for bad in (None, {}, {"data": {}}, {"accounts": "not-a-list"}, {"data": {"accounts": 42}}, []):
            assert submit_clipster._note_linked(conn, bad, now_iso=(NOW + timedelta(hours=2)).isoformat()) is False
        for k, v in snap.items():
            assert db.kv_get(conn, k) == v

        # refresh_linked asks about the stored Clipster campaign with the most platforms.
        uid_1 = "33333333-1111-4111-8111-000000000001"
        uid_3 = "33333333-3333-4333-8333-000000000003"
        db.save_campaign(
            conn,
            make_campaign(
                id=f"clipster-{uid_1}",
                source="clipster",
                url=f"https://www.clipster.com/discover/campaigns/{uid_1}",
                platforms=["instagram"],
                cpm_by_platform={"instagram": 3.0},
            ),
            status="open",
        )
        db.save_campaign(
            conn,
            make_campaign(
                id=f"clipster-{uid_3}",
                source="clipster",
                url=f"https://www.clipster.com/discover/campaigns/{uid_3}",
                platforms=["instagram", "youtube", "tiktok"],
                cpm_by_platform={"instagram": 3.0, "youtube": 3.0, "tiktok": 3.0},
            ),
            status="open",
        )
        calls: list[str] = []
        client = _make_sync_client(
            {
                f"/campaigns/{uid_3}": (
                    200,
                    {"data": {"accounts": [{"platform": "INSTAGRAM", "username": "ig1_handle", "oauth_connected": True}]}},
                ),
            },
            calls=calls,
        )
        try:
            submit_clipster.refresh_linked(conn, cfg, client=client, now_iso=NOW_ISO)
        finally:
            client.close()
        assert any(uid_3 in u for u in calls), f"CR7: expected refresh_linked to query {uid_3}, got {calls}"
        assert not any(uid_1 in u for u in calls), f"CR7: should not query fewer-platforms campaign {uid_1}: {calls}"


@seed(SEED)
@settings(max_examples=30, **HYP_KW)
@given(
    handles=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=1, max_size=10),
        min_size=1,
        max_size=6,
    ),
    bad_payload=st.one_of(
        st.none(),
        st.just({}),
        st.just({"data": {"accounts": "bad"}}),
        st.just({"accounts": 123}),
    ),
)
def test_cr7_property_note_linked_handles_and_fail_closed(handles, bad_payload, tmp_path):
    with _fresh_env(tmp_path) as (_cfg, conn, _root):
        accounts = [{"platform": "INSTAGRAM", "username": h, "oauth_connected": True} for h in handles]
        assert submit_clipster._note_linked(conn, {"data": {"accounts": accounts}}, now_iso=NOW_ISO) is True
        expected = sorted({h.lower().lstrip("@") for h in handles})
        stored_handles = json.loads(db.kv_get(conn, "clipster:linked_handles") or "[]")
        assert stored_handles == expected

        assert submit_clipster._note_linked(conn, {"data": {"accounts": []}}, now_iso=NOW_ISO) is True
        assert json.loads(db.kv_get(conn, "clipster:linked_handles") or "[]") == expected

        snap = {
            k: db.kv_get(conn, k)
            for k in ("clipster:linked_accounts", "clipster:linked_at", "clipster:linked_handles")
        }
        assert submit_clipster._note_linked(conn, bad_payload, now_iso=(NOW + timedelta(minutes=5)).isoformat()) is False
        for k, v in snap.items():
            assert db.kv_get(conn, k) == v


# =============================================================================
# CR8: Joined means the site says so
# =============================================================================


def test_cr8_vyro_and_clipster_joined_semantics_and_status_sync(tmp_path):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        submit_vyro.note_linked(
            conn,
            {"data": [{"platform": "youtube", "handle": "yt1_handle", "status": {"id": "active"}}]},
        )

        # 1. Vyro join_stage without site_joined=True returns at_hand_in and keeps status=picked.
        v_camp = make_campaign(
            id="vyro-cr8-1",
            source="vyro",
            url="https://vyro.com/campaigns/cr8-1",
            title="Podcast Highlights Vyro",
            platforms=["youtube"],
            cpm_by_platform={"youtube": 4.0},
            score=85.0,
            ends_at=FAR_END,
            score_factors={"vyro_signed": True, "site_joined": False},
        )
        db.save_campaign(conn, v_camp, status="picked")
        res_unjoined = loop.join_stage(conn, cfg, "vyro-cr8-1", owner_joined=False)
        assert res_unjoined.get("status") == "at_hand_in"
        assert db.get_campaign(conn, "vyro-cr8-1").status == "picked"

        # 3. Vyro in picked is worked (in work_order) just like joined.
        order_ids = [c.id for _lane, _rank, c in loop.work_order(conn, cfg, NOW)]
        assert "vyro-cr8-1" in order_ids

        # Once site_joined=True, join_stage promotes to joined.
        v_camp.score_factors["site_joined"] = True
        db.save_campaign(conn, v_camp, status="picked")
        res_joined = loop.join_stage(conn, cfg, "vyro-cr8-1", owner_joined=False)
        assert res_joined.get("status") in ("joined", "not_needed")
        assert db.get_campaign(conn, "vyro-cr8-1").status == "joined"

        # 2. Clipster with requires_application and id not in accepted_campaign_ids -> skip even with owner_joined=True.
        c_app = make_campaign(
            id="clipster-cr8-app",
            source="clipster",
            url="https://www.clipster.com/discover/campaigns/44444444-1111-4111-8111-000000000001",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 5.0},
            requires_application=True,
        )
        db.save_campaign(conn, c_app, status="picked")
        for owner_flag in (False, True):
            r_skip = loop.join_stage(conn, cfg, "clipster-cr8-app", owner_joined=owner_flag)
            assert r_skip.get("action") == "skip"
            assert db.get_campaign(conn, "clipster-cr8-app").status != "joined"

        # 4. Vyro catalog parsing sets site_joined from enrolled / isEnrolled, absent when neither key is present.
        base_item = {
            "id": "cat-1",
            "slug": "vyro-cat-1",
            "title": "Podcast Show",
            "description": "Cut 30 second highlights.",
            "status": "active",
            "cpm": 3.0,
            "budget": 5000,
            "platforms": ["youtube"],
        }
        c_enr_true = scout_vyro.campaign_from_catalog_item({**base_item, "enrolled": True}, NOW_ISO, now_dt=NOW)
        assert c_enr_true.score_factors.get("site_joined") is True
        c_enr_false = scout_vyro.campaign_from_catalog_item({**base_item, "isEnrolled": False}, NOW_ISO, now_dt=NOW)
        assert c_enr_false.score_factors.get("site_joined") is False
        c_enr_absent = scout_vyro.campaign_from_catalog_item(dict(base_item), NOW_ISO, now_dt=NOW)
        assert "site_joined" not in (c_enr_absent.score_factors or {})


@seed(SEED)
@settings(max_examples=30, **HYP_KW)
@given(
    start_status=st.sampled_from(["open", "picked", "joined"]),
    site_joined=st.sampled_from([None, True, False]),
    is_gated=st.booleans(),
)
def test_cr8_property_site_joined_status_transitions_and_failed_read_preservation(
    start_status, site_joined, is_gated, tmp_path
):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        cid = "vyro-prop-cr8"
        brief = "Account must be at least 30 days old." if is_gated else "Cut great 30 second podcast clips."
        initial = make_campaign(
            id=cid,
            source="vyro",
            url="https://vyro.com/campaigns/prop-cr8",
            brief_text=brief,
            platforms=["youtube"],
            cpm_by_platform={"youtube": 4.0},
            ends_at=FAR_END,
        )
        db.save_campaign(conn, initial, status=start_status)

        class _OneItemAdapter:
            name = "vyro"

            def fetch(self, ctx):
                sf: dict[str, Any] = {"vyro_signed": True}
                if site_joined is not None:
                    sf["site_joined"] = site_joined
                return [
                    make_campaign(
                        id=cid,
                        source="vyro",
                        url="https://vyro.com/campaigns/prop-cr8",
                        brief_text=brief,
                        platforms=["youtube"],
                        cpm_by_platform={"youtube": 4.0},
                        ends_at=FAR_END,
                        score_factors=sf,
                    )
                ]

        pc1 = PoliteClient()
        try:
            scout.run(conn, cfg, adapters=[_OneItemAdapter()], client=pc1, now=NOW)
        finally:
            pc1.close()

        after = db.get_campaign(conn, cid)
        assert after is not None

        if start_status == "joined" and site_joined is False:
            assert after.status == ("gated" if is_gated else "open")
        elif start_status in ("open", "picked") and site_joined is True and not is_gated:
            assert after.status == "joined"
        elif site_joined is None and start_status == "joined":
            assert after.status == "joined"

        # After local state is settled, a failed adapter read must never change stored status.
        scout.rescore_all(conn, cfg, now=NOW)
        saved_status = db.get_campaign(conn, cid).status

        class _FailingAdapter:
            name = "vyro"

            def fetch(self, ctx):
                raise RuntimeError("network down")

        pc2 = PoliteClient()
        try:
            scout.run(conn, cfg, adapters=[_FailingAdapter()], client=pc2, now=NOW + timedelta(hours=1))
        finally:
            pc2.close()
        assert db.get_campaign(conn, cid).status == saved_status


# =============================================================================
# CR9: A caller's swapped arguments are refused before any write
# =============================================================================


def test_cr9_quarantine_swapped_arguments_raises_typeerror_before_write(tmp_path):
    with _fresh_env(tmp_path) as (_cfg, conn, _root):
        before_kv = conn.execute("SELECT key, value FROM kv").fetchall()

        for bad_args in (
            ("clipster-1", conn, "requires sound"),
            (conn, 12345, "requires sound"),
            (conn, "", "requires sound"),
            (conn, None, "requires sound"),
            (conn, "clipster-1", None),
            (conn, "clipster-1", 99),
            (object(), "clipster-1", "requires sound"),
        ):
            with pytest.raises(TypeError):
                loop.quarantine_sound_blocked_campaign(*bad_args)

        assert conn.execute("SELECT key, value FROM kv").fetchall() == before_kv

        loop.quarantine_sound_blocked_campaign(conn, "clipster-ok", "required_sound")
        keys = [r[0] for r in conn.execute("SELECT key FROM kv WHERE key LIKE 'campaign_sound_blocked:%'").fetchall()]
        assert keys == ["campaign_sound_blocked:clipster-ok"]


@seed(SEED)
@settings(max_examples=30, **HYP_KW)
@given(
    bad_cid=st.one_of(st.just(""), st.integers(), st.none(), st.lists(st.text(max_size=4), max_size=2)),
    bad_reason=st.one_of(st.integers(), st.none(), st.booleans()),
)
def test_cr9_property_quarantine_swapped_and_bad_args_refused_without_write(bad_cid, bad_reason, tmp_path):
    with _fresh_env(tmp_path) as (_cfg, conn, _root):
        with pytest.raises(TypeError):
            loop.quarantine_sound_blocked_campaign(conn, bad_cid, "reason")
        with pytest.raises(TypeError):
            loop.quarantine_sound_blocked_campaign(conn, "clipster-1", bad_reason)
        with pytest.raises(TypeError):
            loop.quarantine_sound_blocked_campaign("clipster-1", conn, "reason")
        assert conn.execute("SELECT key FROM kv WHERE key LIKE 'campaign_sound_blocked:%'").fetchall() == []


# =============================================================================
# CR10: A post the site says is gone is shown offline (and only on positive gone)
# =============================================================================


def _seed_posted_clip(
    conn,
    *,
    post_id: int = 101,
    status: str = "posted",
    url: str = "https://www.youtube.com/shorts/abc123XYZ01",
):
    camp = make_campaign(id="clipster-cr10", source="clipster", platforms=["youtube"], cpm_by_platform={"youtube": 3.0})
    db.save_campaign(conn, camp, status="joined")
    conn.execute(
        "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (f"clip-{post_id}", "clipster-cr10", "sha1", "/tmp/c.mp4", json.dumps({"duration_s": 30.0}), 80.0, "posted", NOW_ISO),
    )
    conn.execute(
        "INSERT INTO posts(id, clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (post_id, f"clip-{post_id}", "yt1", "youtube", f"idem-{post_id}", status, url, NOW_ISO),
    )
    conn.execute(
        "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES(?, ?, ?, ?, ?, ?)",
        (post_id, NOW_ISO, 500, 20, 3, "test"),
    )
    conn.execute(
        "INSERT INTO submissions(post_id, campaign_id, status, submitted_at) VALUES(?, ?, ?, ?)",
        (post_id, "clipster-cr10", "submitted", NOW_ISO),
    )
    conn.commit()
    return post_id


def test_cr10_offline_only_on_positive_gone_preserves_gone_since_and_appdata(tmp_path):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        pid = _seed_posted_clip(conn, post_id=101, status="posted")
        t1 = NOW + timedelta(minutes=10)
        t2 = NOW + timedelta(minutes=20)
        t3 = NOW + timedelta(minutes=30)
        t4 = NOW + timedelta(minutes=40)
        t5 = NOW + timedelta(minutes=50)

        # Blocked / unavailable / None readings MUST NOT mark the post offline.
        for reading, ts in (
            ({"status": "blocked", "reason": "rate limit"}, t1),
            ({"status": "unavailable", "reason": "network timeout"}, t2),
            (None, t3),
        ):
            track.refresh_views(
                conn, cfg, now=lambda _t=ts: _t, fetcher=lambda _p, _u, _r=reading: _r, sleep_fn=lambda _: None, cooldown_s=0
            )
            meta = track.post_refresh_meta(conn).get(pid, {})
            assert not meta.get("offline"), f"CR10: non-gone reading {reading!r} marked post offline: {meta}"

        # Positive "offline" reading sets offline=True, gone_reason, gone_since=t4.
        long_reason = "This video has been removed by the uploader " + ("x" * 220)
        track.refresh_views(
            conn,
            cfg,
            now=lambda: t4,
            fetcher=lambda _p, _u: {"status": "offline", "reason": long_reason},
            sleep_fn=lambda _: None,
            cooldown_s=0,
        )
        meta4 = track.post_refresh_meta(conn)[pid]
        assert meta4["offline"] is True
        assert meta4["gone_reason"] == long_reason
        assert meta4["gone_since"] == t4.isoformat()

        # Metrics, submissions, and posts.status are untouched.
        assert [r[0] for r in conn.execute("SELECT views FROM metrics WHERE post_id=?", (pid,)).fetchall()] == [500]
        assert [r[0] for r in conn.execute("SELECT status FROM submissions WHERE post_id=?", (pid,)).fetchall()] == ["submitted"]
        assert conn.execute("SELECT status FROM posts WHERE id=?", (pid,)).fetchone()[0] == "posted"

        # Later offline, blocked, and unavailable readings preserve the original gone_since=t4.
        for reading, ts in (
            ({"status": "offline", "reason": "Video unavailable"}, t5),
            ({"status": "blocked", "reason": "captcha"}, t5 + timedelta(minutes=5)),
            ({"status": "unavailable", "reason": "503"}, t5 + timedelta(minutes=10)),
        ):
            track.refresh_views(
                conn, cfg, now=lambda _t=ts: _t, fetcher=lambda _p, _u, _r=reading: _r, sleep_fn=lambda _: None, cooldown_s=0
            )
            m = track.post_refresh_meta(conn)[pid]
            assert m["offline"] is True
            assert m["gone_since"] == t4.isoformat()

        # Dashboard (appdata) shows offline=True and read_error capped at 200 chars with first seen gone.
        snap = appdata.snapshot(conn)
        try:
            d = appdata._Data(snap)
            posts_rows = appdata.posts(d)
        finally:
            snap.close()
        assert posts_rows is not None
        row = next(r for r in posts_rows if r["id"] == pid)
        assert row["offline"] is True
        assert len(row["read_error"]) <= 200
        assert "first seen gone" in row["read_error"] or len(row["read_error"]) == 200

        # A subsequent "ok" reading clears offline, gone_since, and gone_reason.
        t_ok = t5 + timedelta(minutes=20)
        track.refresh_views(
            conn,
            cfg,
            now=lambda: t_ok,
            fetcher=lambda _p, _u: {"status": "ok", "views": 600, "likes": 25, "comments": 4},
            sleep_fn=lambda _: None,
            cooldown_s=0,
        )
        meta_ok = track.post_refresh_meta(conn)[pid]
        assert meta_ok["offline"] is False
        assert not meta_ok.get("gone_since")
        assert not meta_ok.get("gone_reason")


def test_cr10_youtube_playability_ok_never_offline_and_error_carries_reason():
    ok_html = (
        '<html><script>var ytInitialPlayerResponse = '
        '{"playabilityStatus":{"status":"OK"},'
        '"videoDetails":{"shortDescription":"If a clip says Video unavailable or removed by uploader, check link"}};'
        "</script><body>This video is unavailable in some comments</body></html>"
    )
    kind_ok, reason_ok = track.detect_offline_or_block("youtube", 200, ok_html, "https://www.youtube.com/shorts/abc123")
    assert kind_ok is None, f"CR10: playabilityStatus OK must never be offline: {(kind_ok, reason_ok)}"

    err_html = (
        '<html><script>var ytInitialPlayerResponse = '
        '{"playabilityStatus":{"status":"ERROR","reason":"Video unavailable",'
        '"errorScreen":{"playerErrorMessageRenderer":{"subreason":{"simpleText":"This video has been removed by the uploader"}}}}};'
        "</script></html>"
    )
    kind_err, reason_err = track.detect_offline_or_block("youtube", 200, err_html, "https://www.youtube.com/shorts/abc123")
    assert kind_err == "offline"
    assert reason_err is not None and "Video unavailable" in reason_err
    assert "removed by the uploader" in reason_err


@seed(SEED)
@settings(max_examples=30, **HYP_KW)
@given(
    events=st.lists(
        st.sampled_from(["ok", "offline", "blocked", "unavailable", "none"]),
        min_size=1,
        max_size=8,
    )
)
def test_cr10_property_offline_state_machine_and_failed_reads_never_flip_offline(events, tmp_path):
    with _fresh_env(tmp_path) as (cfg, conn, _root):
        pid = _seed_posted_clip(conn, post_id=202, status="posted")
        expected_offline = False
        expected_gone_since: str | None = None

        for step, ev in enumerate(events):
            ts = NOW + timedelta(minutes=10 * (step + 1))
            if ev == "ok":
                payload: dict[str, Any] | None = {"status": "ok", "views": 100 + step, "likes": 1, "comments": 0}
                expected_offline = False
                expected_gone_since = None
            elif ev == "offline":
                payload = {"status": "offline", "reason": f"gone at step {step}"}
                if not expected_offline:
                    expected_gone_since = ts.isoformat()
                expected_offline = True
            elif ev == "blocked":
                payload = {"status": "blocked", "reason": "429"}
            elif ev == "unavailable":
                payload = {"status": "unavailable", "reason": "timeout"}
            else:
                payload = None

            track.refresh_views(
                conn,
                cfg,
                now=lambda _t=ts: _t,
                fetcher=lambda _p, _u, _r=payload: _r,
                sleep_fn=lambda _: None,
                cooldown_s=0,
            )
            meta = track.post_refresh_meta(conn).get(pid, {})
            assert bool(meta.get("offline", False)) is expected_offline, (events, step, meta)
            assert meta.get("gone_since") == expected_gone_since, (events, step, meta)
            assert conn.execute("SELECT status FROM posts WHERE id=?", (pid,)).fetchone()[0] == "posted"


# =============================================================================
# CR11: A platform limit is a sentence that limits
# =============================================================================


def test_cr11_post_platforms_real_limits_vs_possessives_examples_and_conditionals():
    assert requirements.post_platforms("Post on TikTok or Instagram.") == {"tiktok", "instagram"}
    assert requirements.post_platforms("Post only on YouTube Shorts.") == {"youtube"}
    assert requirements.post_platforms("Post to TikTok, Instagram Reels, or YouTube.") == {"tiktok", "instagram", "youtube"}

    non_limiting = [
        "Quote your own post on X (Twitter) to enter.",
        "Share a post on Instagram in the discord.",
        "Link the original post on TikTok.",
        "For example, post on TikTok with our hashtag.",
        "Platforms like post on Instagram work great.",
        "If you post on YouTube, include the link in description.",
        "When creators post on TikTok they should tag us.",
        "You can optionally post on Instagram too.",
        "Do not post on TikTok.",
    ]
    for line in non_limiting:
        assert requirements.post_platforms(line) == set(), f"CR11 false positive for {line!r}"


@seed(SEED)
@settings(max_examples=40, **HYP_KW)
@given(
    prefix=st.sampled_from([
        "a", "an", "the", "your", "their", "our", "my", "this", "that",
        "each", "every", "any", "one", "own", "original", "existing", "previous", "quote",
        "like", "such as", "for example", "for instance", "e.g.",
        "if you", "when you", "whenever creators", "if clippers",
    ]),
    plat=st.sampled_from(["TikTok", "Instagram", "YouTube"]),
)
def test_cr11_property_post_platforms_limits_vs_non_limiting_contexts(prefix, plat):
    non_limit = f"Reference {prefix} post on {plat} in your bio."
    assert requirements.post_platforms(non_limit) == set(), non_limit
    real_limit = f"Requirements: Post only on {plat}."
    assert requirements.post_platforms(real_limit) == {plat.lower()}, real_limit


# =============================================================================
# CR12: A follower minimum refuses accounts, not campaigns
# =============================================================================


def test_cr12_follower_minimum_unknown_vs_known_zero_and_cr6_exemption(tmp_path):
    with _fresh_env(tmp_path) as (_cfg, conn, _root):
        acct = _test_account("ig1", "instagram")

        assert compliance.follower_count_known(conn, acct) is False
        c_floor1 = make_campaign(id="cr12-f1", source="contentrewards", min_followers=1, brief_text="Clip podcast.")
        c_floor2 = make_campaign(id="cr12-f2", source="contentrewards", min_followers=2, brief_text="Clip podcast.")
        assert not any(
            r.startswith("min_followers_unmet:")
            for r in compliance.check_campaign_for_account(c_floor1, acct, follower_count=0, conn=conn)
        )
        assert "min_followers_unmet:0<2" in compliance.check_campaign_for_account(
            c_floor2, acct, follower_count=0, conn=conn
        )

        # Explicitly stored 0 counts as KNOWN and fails floor of 1.
        db.kv_set(conn, f"account_followers:{acct.id}", "0")
        assert compliance.follower_count_known(conn, acct) is True
        assert "min_followers_unmet:0<1" in compliance.check_campaign_for_account(
            c_floor1, acct, follower_count=0, conn=conn
        )

        # CR6 exemption on Clipster uses c.min_followers only (ignores prose floor).
        c_exempt = make_campaign(
            id="clipster-cr12-ex",
            source="clipster",
            min_followers=0,
            brief_text="Minimum 5,000 followers required.",
            score_factors={"account_eligible": True, "inputs": {"minimum_followers": 0}},
        )
        assert not any(
            r.startswith("min_followers_unmet:")
            for r in compliance.check_campaign_for_account(c_exempt, acct, follower_count=100)
        )
        c_not_exempt = make_campaign(
            id="clipster-cr12-noex",
            source="clipster",
            min_followers=0,
            brief_text="Minimum 5,000 followers required.",
            score_factors={"inputs": {"minimum_followers": 0}},
        )
        assert "min_followers_unmet:100<5000" in compliance.check_campaign_for_account(
            c_not_exempt, acct, follower_count=100
        )


@seed(SEED)
@settings(max_examples=40, **HYP_KW)
@given(
    floor=st.integers(min_value=1, max_value=20000),
    count=st.integers(min_value=0, max_value=20000),
    stored_known=st.booleans(),
)
def test_cr12_property_follower_floor_and_unknown_count_boundary(floor, count, stored_known, tmp_path):
    with _fresh_env(tmp_path) as (_cfg, conn, _root):
        acct = _test_account("ig_prop", "instagram")
        if stored_known:
            db.kv_set(conn, f"account_followers:{acct.id}", str(count))
        c = make_campaign(
            id="cr12-prop",
            source="contentrewards",
            brief_text=f"Minimum {floor:,} followers.",
        )
        assert "account_minimum" not in requirements.unmet(c)
        assert requirements.follower_floor(c.brief_text) == floor
        known = (count > 0) or stored_known
        want_fail = (count < floor) and (known or floor > 1)
        reasons = compliance.check_campaign_for_account(c, acct, follower_count=count, conn=conn)
        tag = f"min_followers_unmet:{count}<{floor}"
        assert (tag in reasons) is want_fail, (floor, count, stored_known, reasons)


# =============================================================================
# CR13: Finished videos are posted as they are
# =============================================================================


def test_cr13_post_unchanged_copies_byte_for_byte_and_rejects_bad_inputs(tmp_path, monkeypatch):
    # Allow only ffprobe/ffmpeg subprocesses inside this test so clip.run can probe real MP4 dimensions/duration.
    allowed_bins = ("ffprobe", "ffmpeg", "ffprobe.exe", "ffmpeg.exe")

    def _allow_run(cmd, *args, **kwargs):
        exe = Path(str(cmd[0])).name.lower() if isinstance(cmd, (list, tuple)) and cmd else ""
        if exe in allowed_bins:
            return _REAL_SUBPROCESS_RUN(cmd, *args, **kwargs)
        raise OSError(f"unexpected subprocess.run in CR13 test: {cmd!r}")

    def _allow_popen(cmd, *args, **kwargs):
        exe = Path(str(cmd[0])).name.lower() if isinstance(cmd, (list, tuple)) and cmd else ""
        if exe in allowed_bins:
            return _REAL_SUBPROCESS_POPEN(cmd, *args, **kwargs)
        raise OSError(f"unexpected subprocess.Popen in CR13 test: {cmd!r}")

    monkeypatch.setattr(subprocess, "run", _allow_run)
    monkeypatch.setattr(subprocess, "Popen", _allow_popen)
    monkeypatch.setattr(
        clip,
        "_run_pipeline",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("CR13: engine must not run for post_unchanged")),
    )

    with _fresh_env(tmp_path) as (cfg, conn, root):
        camp = make_campaign(
            id="cr-cr13",
            source="contentrewards",
            brief_text="Download our finished clips and post the videos as they are. Skip files with draft in the name.",
            platforms=["instagram", "youtube"],
            cpm_by_platform={"instagram": 4.0, "youtube": 4.0},
            ends_at=FAR_END,
        )
        assert requirements.post_unchanged(camp) is True
        assert "draft" in requirements.skipped_names(camp)
        db.save_campaign(conn, camp, status="joined")

        # 1. Valid upright short video -> 1 clip, byte-for-byte identical, posted_unchanged=True, originality_layers=1.
        good_vid = _make_real_mp4(root / "promo_final.mp4", width=180, height=320, duration_s=3.0)
        good_bytes = good_vid.read_bytes()
        good_sha = hashlib.sha256(good_bytes).hexdigest()
        src_good = Source(campaign_id=camp.id, path=str(good_vid), sha256=good_sha)
        db.save_source(conn, src_good)

        clips = clip.run(conn, cfg, src_good, camp)
        assert len(clips) == 1
        out_path = Path(clips[0].path)
        assert out_path.read_bytes() == good_bytes
        assert hashlib.sha256(out_path.read_bytes()).hexdigest() == good_sha
        ev_path = out_path.with_suffix(".evidence.json")
        assert ev_path.is_file(), f"CR13: expected evidence file at {ev_path}"
        ev = json.loads(ev_path.read_text(encoding="utf-8"))
        assert ev.get("posted_unchanged") is True, ev
        assert loop.originality_layers(clips[0]) == 1, (clips[0], ev)

        # 2. Filename matching skipped_names ("draft") -> returns [].
        skip_vid = _make_real_mp4(root / "promo_draft_v1.mp4", width=180, height=320, duration_s=3.0)
        src_skip = Source(campaign_id=camp.id, path=str(skip_vid), sha256="sha_skip")
        assert clip.run(conn, cfg, src_skip, camp) == []

        # 3. Non-upright (landscape) video -> returns [].
        wide_vid = _make_real_mp4(root / "promo_wide.mp4", width=320, height=180, duration_s=3.0)
        src_wide = Source(campaign_id=camp.id, path=str(wide_vid), sha256="sha_wide")
        assert clip.run(conn, cfg, src_wide, camp) == []

        # 4. Longer than 180s -> returns [].
        long_vid = _make_real_mp4(root / "promo_long.mp4", width=64, height=128, duration_s=185.0, fps=1)
        long_src = Source(campaign_id=camp.id, path=str(long_vid), sha256="sha_long")
        assert clip.run(conn, cfg, long_src, camp) == []

        # 5. Campaign that demands a logo -> returns [].
        camp_logo = make_campaign(
            id="cr-cr13-logo",
            source="contentrewards",
            brief_text="Post the video as it is and include our brand logo overlay on every clip.",
            platforms=["instagram"],
            ends_at=FAR_END,
        )
        assert requirements.demands_logo(camp_logo) is True
        db.save_campaign(conn, camp_logo, status="joined")
        src_logo = Source(campaign_id=camp_logo.id, path=str(good_vid), sha256="sha_logo_src")
        assert clip.run(conn, cfg, src_logo, camp_logo) == []


@seed(SEED)
@settings(max_examples=30, **HYP_KW)
@given(
    pronoun=st.sampled_from(["it", "them", "the video", "the videos", "the file", "the files"]),
    exact=st.sampled_from(["", "exactly "]),
    ending=st.sampled_from(["it is", "is", "they are"]),
    negated=st.booleans(),
    skip_word=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8),
)
def test_cr13_property_post_unchanged_and_skipped_names(pronoun, exact, ending, negated, skip_word):
    sentence = (
        f"Do not post {pronoun} {exact}as {ending}."
        if negated
        else f"Post {pronoun} {exact}as {ending}. Skip files with {skip_word} in the name."
    )
    c = make_campaign(id="cr13-prop", brief_text=sentence)
    assert requirements.post_unchanged(c) is (not negated), sentence
    if not negated:
        assert skip_word in requirements.skipped_names(c), sentence


# =============================================================================
# CR14: Labels the posting step sets are not work the bot cannot do
# =============================================================================


def test_cr14_paid_label_and_post_unchanged_checklist_rows_forced_to_construction():
    assert requirements.paid_label_is_set_for("Turn on the Paid Partnership label on YouTube and TikTok.") is True
    assert requirements.paid_label_is_set_for("Enable paid promotion disclosure on TikTok.") is True
    assert requirements.paid_label_is_set_for("Enable paid partnership label on Instagram only.") is False

    rows_input = [
        clipsterbrief.row("do", "Turn on the paid partnership label on YouTube and TikTok."),
        clipsterbrief.row("do", "Post the video as it is without adding subtitles."),
        clipsterbrief.row("dont", "Do not turn off the paid promotion label."),
        clipsterbrief.row("do", "Turn on the paid partnership label on Instagram."),
    ]
    camp = make_campaign(
        id="clipster-cr14",
        source="clipster",
        brief_text="Turn on the paid partnership label on YouTube and TikTok. Post the video as it is.",
        platforms=["youtube", "tiktok"],
        score_factors={"clipster_brief": clipsterbrief.snapshot(rows_input, complete=True)},
    )
    classified = {
        0: ("cannot", "model thought manual"),
        1: ("cannot", "model thought manual"),
        2: ("cannot", "model flagged dont"),
        3: ("owner", "instagram only"),
    }
    out = clipsterbrief.checklist(camp, classified=classified)
    by_quote = {r["quote"]: r for r in out}
    assert by_quote[rows_input[0]["quote"]]["category"] == "construction"
    assert by_quote[rows_input[1]["quote"]]["category"] == "construction"
    assert by_quote[rows_input[2]["quote"]]["category"] != "construction"
    assert by_quote[rows_input[3]["quote"]]["category"] != "construction"


@seed(SEED)
@settings(max_examples=25, **HYP_KW)
@given(
    label_phrase=st.sampled_from(["paid partnership label", "paid promotion label"]),
    target=st.sampled_from(["on YouTube", "on TikTok", "on YouTube and Instagram", "on every video", "on Instagram"]),
    model_cat=st.sampled_from(["cannot", "owner", "construction"]),
    row_kind=st.sampled_from(["do", "dont"]),
)
def test_cr14_property_paid_label_and_post_unchanged_checklist_monotonicity(
    label_phrase, target, model_cat, row_kind
):
    text = f"Enable the {label_phrase} {target}."
    ig_only = target == "on Instagram"
    assert requirements.paid_label_is_set_for(text) is (not ig_only), text

    camp = make_campaign(
        id="clipster-cr14-prop",
        source="clipster",
        brief_text=text,
        platforms=["youtube", "tiktok", "instagram"],
        score_factors={"clipster_brief": clipsterbrief.snapshot([clipsterbrief.row(row_kind, text)], complete=True)},
    )
    out = clipsterbrief.checklist(camp, classified={0: (model_cat, "model reason")})
    assert len(out) == 1
    if row_kind != "dont" and not ig_only:
        assert out[0]["category"] == "construction", (text, model_cat, out)
    elif row_kind == "dont" and model_cat != "construction":
        assert out[0]["category"] != "construction", (text, model_cat, out)
