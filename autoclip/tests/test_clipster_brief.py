"""Clipster brief compliance rules CB1 through CB6 (autoclip/docs/INVARIANTS.md).

Written from CB1-CB6 and the public contract (CLI verbs `campaign-brief` and
`campaign-brief-approve`, plus documented functions in `clipsterbrief`, `briefjudge`,
`rulelinks`, `campaignlogo`, `scout.clipster`, `loop`, and `submit.clipster`).
No live network and no real browser.
"""
from __future__ import annotations

import hashlib
import json
import struct
import tempfile
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

_REAL_HTTPX_CLIENT = httpx.Client
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import (
    appbridge,
    briefjudge,
    campaignlogo,
    clipsterbrief,
    db,
    loop,
    rulelinks,
    submit,
)
from autoclip.config import Account, Config
from autoclip.scout import clipster as scout_clipster
from autoclip.submit import clipster as submit_clipster_mod
from autoclip.submit._profile_auth import JsonApiAdapter
from autoclip.types import Campaign, ClipRecord
from conftest import make_campaign

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
NOW_ISO = NOW.isoformat()
UUID_A = "f237b33b-16f9-462b-9d77-2de397b59265"
UUID_B = "80b2705f-379e-4826-b516-4341578051a7"
CAMP_ID_A = f"clipster-{UUID_A}"
GENERAL_RULES_URL = "https://www.clipster.com/general-campaign-rules"
GENERAL_RULES_HTML = (
    "Clipster General Campaign Rules. "
    "All creators participating in public clipping campaigns should keep their edits "
    "original, authentic, well-paced, and aligned with the campaign brief. Avoid artificial "
    "view inflation, follow platform community standards, and keep captions clear and legible "
    "for every viewer watching on mobile devices."
)

PROP_SETTINGS = dict(
    max_examples=25,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

REQUIRED_API_FIELDS = (
    "description",
    "guidelines",
    "asset_links",
    "caption_requirements",
    "post_examples",
    "allowed_platforms",
    "require_sound_usage",
    "geo_rules",
    "minimum_engagement_percentage",
    "minimum_submission_duration_seconds",
)


def _fresh_env(tmp_path: Path, prefix: str = "env-") -> tuple[Config, Any, Path]:
    root = Path(tempfile.mkdtemp(prefix=prefix, dir=tmp_path))
    cfg = Config(
        home=root / "home",
        data_dir=root / "data",
        accounts=[
            Account(id="ig1", platform="instagram", profile_dir=root / "p_ig1", niche="general", handle="ig1.clips"),
            Account(id="ig2", platform="instagram", profile_dir=root / "p_ig2", niche="general", handle="ig2.clips"),
            Account(id="yt1", platform="youtube", profile_dir=root / "p_yt1", niche="general", handle="yt1.clips"),
        ],
    )
    cfg.home.mkdir(parents=True, exist_ok=True)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(cfg)
    return cfg, conn, root


def _make_transparent_png(width: int = 32, height: int = 16, payload_tag: bytes = b"A") -> bytes:
    """Build a valid minimal RGBA transparent PNG in memory with distinct bytes per payload_tag."""
    def chunk(ctype: bytes, data: bytes) -> bytes:
        body = ctype + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    seed_byte = payload_tag[0] if payload_tag else 1
    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            if 2 <= x < width - 2 and 2 <= y < height - 2:
                row.extend((seed_byte, 200, 90, 255))
            else:
                row.extend((0, 0, 0, 0))
        rows.append(bytes(row))
    idat = zlib.compress(b"".join(rows))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _full_public_api_record(
    uuid: str = UUID_A,
    *,
    title: str = "Freecash Winter Express [CLIPPING]",
    description: str = "Clip high-energy moments from the official footage folder.",
    guidelines: Any = None,
    asset_links: list[dict[str, Any]] | None = None,
    caption_requirements: str = "",
    post_examples: list[Any] | None = None,
    allowed_platforms: list[str] | None = None,
    require_sound_usage: bool = False,
    geo_rules: list[dict[str, Any]] | None = None,
    minimum_engagement_percentage: float | None = 0.0,
    minimum_submission_duration_seconds: int | None = 15,
    minimum_views_for_earnings: int = 0,
    is_application_only: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": uuid,
        "title": title,
        "type": "CAMPAIGN_TYPE_CLIPPING",
        "status": "CAMPAIGN_STATUS_ACTIVE",
        "rate_per_one_thousand_views": 1.5,
        "minimum_views_for_earnings": minimum_views_for_earnings,
        "max_earnings": 10000.0,
        "statistics": {"potential_earnings": 4000.0},
        "max_earnings_per_submission": 500.0,
        "is_application_only": is_application_only,
        "disable_dashboard_submissions": False,
        "description": description,
        "guidelines": ["Keep clips 15 to 45 seconds", "Use clean captions"] if guidelines is None else guidelines,
        "asset_links": [{"url": "https://drive.google.com/drive/folders/1ValidFootageFolderXYZ"}]
        if asset_links is None
        else asset_links,
        "caption_requirements": caption_requirements,
        "post_examples": [] if post_examples is None else post_examples,
        "allowed_platforms": ["INSTAGRAM", "YOUTUBE_SHORTS"] if allowed_platforms is None else allowed_platforms,
        "require_sound_usage": require_sound_usage,
        "geo_rules": [] if geo_rules is None else geo_rules,
        "minimum_engagement_percentage": minimum_engagement_percentage,
        "minimum_submission_duration_seconds": minimum_submission_duration_seconds,
    }
    raw.update(extra)
    return raw


def _gdrive_folder_html(entries: list[tuple[str, str, str]]) -> str:
    """Build a Google Drive public embeddedfolderview HTML listing for (kind, id, name)."""
    items = []
    for kind, item_id, name in entries:
        href = (
            f"https://drive.google.com/drive/folders/{item_id}"
            if kind == "folder"
            else f"https://drive.google.com/file/d/{item_id}/view"
        )
        items.append(
            f'<div class="flip-entry" id="entry-{item_id}">'
            f'<a href="{href}"><div class="flip-entry-title">{name}</div></a></div>'
        )
    return "<html><body>" + "\n".join(items) + "</body></html>"


def _save_clip_with_evidence(
    conn,
    camp: Campaign,
    video_path: Path,
    *,
    clip_id: str = "clip-1",
    platform: str = "instagram",
    caption: str = "",
    title: str = "",
    extra_text: str = "",
    video_bytes: bytes = b"\x00\x00\x00\x18ftypmp42clipster-video-data",
    extra_evidence: dict[str, Any] | None = None,
    write_evidence: bool = True,
) -> tuple[ClipRecord, str]:
    video_path.parent.mkdir(parents=True, exist_ok=True)
    video_path.write_bytes(video_bytes)
    sha = hashlib.sha256(video_bytes).hexdigest()
    rec = ClipRecord(
        id=clip_id,
        campaign_id=camp.id,
        source_sha256="src-sha-1",
        path=str(video_path),
        duration_s=24.0,
        score=82.0,
        best_platform=platform,
        originality=["context_card"],
        caption_text=caption,
        title=title,
    )
    db.save_clip(conn, rec)
    if write_evidence:
        ev: dict[str, Any] = {
            "clipster_brief_revision": clipsterbrief.revision(camp, extra_text),
            "clip_sha256": sha,
            "layers": [{"name": "context_card", "adds_info": True}],
        }
        if extra_evidence:
            ev.update(extra_evidence)
        video_path.with_suffix(".evidence.json").write_text(json.dumps(ev), encoding="utf-8")
    return db.get_clip(conn, clip_id), sha


def _insert_post(
    conn,
    *,
    post_id: int,
    clip_id: str,
    account_id: str = "ig1",
    platform: str = "instagram",
    status: str = "published",
    posted_at: datetime = NOW,
    post_url: str | None = None,
) -> dict[str, Any]:
    url = post_url or f"https://www.instagram.com/reel/P{post_id}/"
    conn.execute(
        "INSERT INTO posts(id, clip_id, account_id, platform, idempotency_key, status, "
        "post_url, post_id, verified_public, short_confirmed, posted_at) "
        "VALUES (?,?,?,?,?,?,?,?,1,1,?)",
        (post_id, clip_id, account_id, platform, f"idem-{post_id}", status, url, f"P{post_id}", posted_at.isoformat()),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone())


class _FakeClipsterSubmitAPI:
    """Minimal offline Clipster authenticated submitter API for CB4/CB5 hand-in tests."""

    def __init__(self, connected_handles: list[str] | None = None) -> None:
        self.handles = list(connected_handles or ["ig1.clips"])
        self.submissions: list[dict[str, Any]] = []
        self.eligibility_calls: int = 0

    def get(self, url: str, **_kw: Any) -> httpx.Response:
        if "account-eligibility" in url:
            self.eligibility_calls += 1
            rows = [
                {"platform": "instagram", "username": h, "oauth_connected": True, "eligible": True}
                for h in self.handles
            ]
            return httpx.Response(200, json={"data": {"eligible": bool(rows), "accounts": rows}})
        return httpx.Response(404, json={"error": "not found"})

    def post(self, url: str, json: dict[str, Any] | None = None, **_kw: Any) -> httpx.Response:
        if "/submissions" in url:
            self.submissions.append(dict(json or {}))
            return httpx.Response(
                200,
                json={"data": {"id": f"sub-{len(self.submissions)}", "submission": {"id": f"sub-{len(self.submissions)}"}}},
            )
        return httpx.Response(404, json={"error": "not found"})

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            submit_clipster_mod,
            "build_clipster_client",
            lambda *_a, **_k: (JsonApiAdapter(self, submit_clipster_mod.CLIPSTER_API_BASE), None),
        )


def _install_mock_llm_for_briefjudge(
    monkeypatch: pytest.MonkeyPatch,
    cfg: Config,
    responder,
) -> list[dict[str, Any]]:
    """Route briefjudge Gemini HTTP calls through a deterministic offline MockTransport."""
    from autoclip import fetch

    calls: list[dict[str, Any]] = []
    cfg.llm_mode = "gemini"
    cfg.settings = {**cfg.settings, "llm_mode": "gemini"}
    monkeypatch.setenv("AUTOCLIP_LLM", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-offline")

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls.append(body)
        payload = responder(body, len(calls))
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
        )

    def _client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(_handler)
        return _REAL_HTTPX_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _client_factory)
    monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", _client_factory)
    monkeypatch.setattr(rulelinks, "public_client", lambda timeout=15.0: _client_factory(timeout=timeout))
    return calls


def _install_png_transport(monkeypatch: pytest.MonkeyPatch, png_bytes: bytes) -> None:
    from autoclip import fetch

    def _cf(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(
            lambda _req: httpx.Response(200, content=png_bytes, headers={"Content-Type": "image/png"})
        )
        return _REAL_HTTPX_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _cf)
    monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", _cf)
    monkeypatch.setattr(rulelinks, "public_client", lambda timeout=15.0: _cf(timeout=timeout))


# ===========================================================================
# CB1: Complete public record, transitive linked docs, Drive READ FIRST, media
# ===========================================================================


def test_cb1_partial_public_api_or_dialog_only_never_eligible(tmp_path: Path):
    cfg, conn, _ = _fresh_env(tmp_path, "cb1-partial-")
    try:
        # 1. Dialog-only HTML parse (`campaign_from_live`) is always partial and never eligible.
        card = {
            "uuid": UUID_A,
            "category": "Clipping",
            "title": "Dialog Only Campaign",
            "age": "2d",
            "rate_per_1m_usd": 1500.0,
            "left_usd": 3000.0,
            "href": f"https://www.clipster.com/discover?type=clipping&openedCampaignId={UUID_A}",
        }
        detail = {
            "title": "Dialog Only Campaign",
            "platforms": ["instagram"],
            "description": "Clip highlights cleanly.",
            "requirements": ["Keep clips 15 to 45 seconds"],
            "footage_links": ["https://drive.google.com/drive/folders/1ValidFootageFolderXYZ"],
        }
        dialog_camp = scout_clipster.campaign_from_live(card, detail, NOW_ISO)
        assert clipsterbrief.data(dialog_camp).get("complete") is not True
        db.save_campaign(conn, dialog_camp, status="joined")
        block = loop.campaign_block(conn, db.get_campaign(conn, dialog_camp.id), NOW)
        assert block is not None and "brief" in block.lower()

        # 2. Public API record missing a single required field is partial and never eligible.
        incomplete_raw = _full_public_api_record()
        del incomplete_raw["post_examples"]
        assert clipsterbrief.api_complete(incomplete_raw) is False
        part_camp = scout_clipster.campaign_from_api(incomplete_raw, NOW_ISO)
        db.save_campaign(conn, part_camp, status="joined")
        block2 = loop.campaign_block(conn, db.get_campaign(conn, part_camp.id), NOW)
        assert block2 is not None and "full clipster brief" in block2.lower()
    finally:
        conn.close()


def test_cb1_linked_doc_signin_password_404_and_drive_read_first_discovery(tmp_path: Path):
    cfg, conn, _ = _fresh_env(tmp_path, "cb1-links-")
    try:
        # 1. Sign-in gate HTML on linked Google Doc makes the campaign ineligible.
        raw_gated = _full_public_api_record(
            description="Read full rules at https://docs.google.com/document/d/1GatedDocId/edit before clipping.",
            guidelines=["Keep clips crisp"],
            asset_links=[],
        )
        camp_gated = scout_clipster.campaign_from_api(raw_gated, NOW_ISO)
        db.save_campaign(conn, camp_gated, status="joined")

        def _get_gated(url: str) -> tuple[int, str]:
            if url == GENERAL_RULES_URL:
                return (200, GENERAL_RULES_HTML)
            return (200, "<html><body>Sign in to continue to Google Docs - accounts.google.com</body></html>")

        rulelinks.refresh(conn, camp_gated, NOW, get=_get_gated, force=True)
        assert rulelinks.unread(conn, camp_gated) != []
        block = loop.campaign_block(conn, db.get_campaign(conn, camp_gated.id), NOW)
        assert block is not None

        # 2. Password-form and 404 linked pages fail readability.
        assert rulelinks.fetch_text(
            "https://rules.example.com/pw",
            get=lambda _u: (200, '<html><body><form><input type="password" name="pw"></form>' + ("x" * 200) + "</body></html>"),
        ) is None
        assert rulelinks.fetch_text(
            "https://rules.example.com/404",
            get=lambda _u: (404, "Not found"),
        ) is None

        # 3. Public Google Drive footage folder containing `00 READ FIRST - Clipping rules.txt` and an MP4 video:
        #    hidden rules inside `00 READ FIRST` MUST be discovered transitively and enforced!
        folder_id = "1DriveFolderWithReadFirst"
        doc_id = "1ReadFirstDocId"
        vid_id = "1ClipVideoId"
        raw_drive = _full_public_api_record(
            uuid=UUID_B,
            description="Official campaign footage folder is linked below.",
            guidelines=["Keep clips 15 to 45 seconds"],
            asset_links=[{"url": f"https://drive.google.com/drive/folders/{folder_id}"}],
        )
        camp_drive = scout_clipster.campaign_from_api(raw_drive, NOW_ISO)
        db.save_campaign(conn, camp_drive, status="joined")

        def _get_drive(url: str) -> tuple[int, str]:
            if url == GENERAL_RULES_URL:
                return (200, GENERAL_RULES_HTML)
            if folder_id in url:
                return (
                    200,
                    _gdrive_folder_html([
                        ("file", doc_id, "00 READ FIRST - Clipping rules.txt"),
                        ("file", vid_id, "episode_01_raw.mp4"),
                    ]),
                )
            if doc_id in url:
                return (
                    200,
                    "OFFICIAL CAMPAIGN RULES\n"
                    "- MUST PUT OUR LINK IN BIO ON EVERY ACCOUNT!\n"
                    "- Always include #HiddenDriveTag in caption.\n"
                    "- NEVER IN A CLIP: show competitor payout screens.\n",
                )
            return (404, "")

        rulelinks.refresh(conn, camp_drive, NOW, get=_get_drive, force=True)
        extra = rulelinks.text(conn, camp_drive)
        assert "LINK IN BIO" in extra
        assert "#HiddenDriveTag" in extra
        brief_out = appbridge.verb_campaign_brief(cfg, campaign_id=camp_drive.id)
        assert brief_out["ok"] is True
        assert brief_out["blocker"], "Hidden link-in-bio rule in Drive 00 READ FIRST must block"
        assert loop.campaign_block(conn, db.get_campaign(conn, camp_drive.id), NOW) is not None
    finally:
        conn.close()


@pytest.mark.parametrize(
    "case_name,ctype,payload",
    [
        ("pdf_magic", "application/octet-stream", b"%PDF-1.7\n" + b"pdf-body-bytes-" * 40),
        ("zip_magic", "application/octet-stream", b"PK\x03\x04" + b"docx-zip-bytes-" * 40),
        ("html_gate", "text/html; charset=utf-8", b"<html><body>Google Drive cannot scan this file for viruses</body></html>"),
        ("over_limit", "text/plain; charset=utf-8", b"Rule line.\n" * 250000),
    ],
)
def test_cb1_strict_get_rejects_pdf_zip_html_and_overlimit_drive_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    ctype: str,
    payload: bytes,
):
    """CB1: PDF/ZIP binary gates, HTML download gates, and over-limit rules files yield not eligible."""
    cfg, conn, _ = _fresh_env(tmp_path, f"cb1-strict-{case_name}-")
    try:
        folder_id = f"1StrictFolder{case_name}"
        file_id = f"1StrictFile{case_name}"
        raw = _full_public_api_record(
            description="Official Drive folder below.",
            guidelines=["Keep clips crisp"],
            asset_links=[{"url": f"https://drive.google.com/drive/folders/{folder_id}"}],
        )
        camp = scout_clipster.campaign_from_api(raw, NOW_ISO)
        db.save_campaign(conn, camp, status="joined")

        folder_html = _gdrive_folder_html([
            ("file", file_id, "00 READ FIRST.txt"),
            ("file", "1Vid", "raw_episode.mp4"),
        ]).encode("utf-8")

        def _handler(req: httpx.Request) -> httpx.Response:
            u = str(req.url)
            if u == GENERAL_RULES_URL:
                return httpx.Response(200, content=GENERAL_RULES_HTML.encode("utf-8"), headers={"Content-Type": "text/plain"})
            if folder_id in u:
                return httpx.Response(200, content=folder_html, headers={"Content-Type": "text/html; charset=utf-8"})
            if file_id in u:
                return httpx.Response(200, content=payload, headers={"Content-Type": ctype})
            return httpx.Response(404, content=b"not found")

        monkeypatch.setattr(
            rulelinks,
            "public_client",
            lambda timeout=15.0: _REAL_HTTPX_CLIENT(timeout=timeout, transport=httpx.MockTransport(_handler)),
        )
        rulelinks.refresh(conn, camp, NOW, force=True)
        assert rulelinks.unread(conn, camp) != [], f"CB1: {case_name} rules download must be marked unreadable"
        assert loop.campaign_block(conn, db.get_campaign(conn, camp.id), NOW) is not None
    finally:
        conn.close()


def test_cb1_nul_byte_binary_drive_rules_file_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """CB1: a NUL-byte binary file (e.g. MP4 ftyp box) served as application/octet-stream must not count as readable rules."""
    cfg, conn, _ = _fresh_env(tmp_path, "cb1-nulbin-")
    try:
        folder_id = "1NulBinFolder"
        file_id = "1NulBinFile"
        raw = _full_public_api_record(
            description="Official Drive folder below.",
            guidelines=["Keep clips crisp"],
            asset_links=[{"url": f"https://drive.google.com/drive/folders/{folder_id}"}],
        )
        camp = scout_clipster.campaign_from_api(raw, NOW_ISO)
        db.save_campaign(conn, camp, status="joined")

        folder_html = _gdrive_folder_html([
            ("file", file_id, "00 READ FIRST.mp4"),
            ("file", "1Vid", "raw_episode.mp4"),
        ]).encode("utf-8")
        nul_binary = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00isommp42" + (b"\x00binary-frame-data" * 30)

        def _handler(req: httpx.Request) -> httpx.Response:
            u = str(req.url)
            if u == GENERAL_RULES_URL:
                return httpx.Response(200, content=GENERAL_RULES_HTML.encode("utf-8"), headers={"Content-Type": "text/plain"})
            if folder_id in u:
                return httpx.Response(200, content=folder_html, headers={"Content-Type": "text/html; charset=utf-8"})
            if file_id in u:
                return httpx.Response(200, content=nul_binary, headers={"Content-Type": "application/octet-stream"})
            return httpx.Response(404, content=b"not found")

        monkeypatch.setattr(
            rulelinks,
            "public_client",
            lambda timeout=15.0: _REAL_HTTPX_CLIENT(timeout=timeout, transport=httpx.MockTransport(_handler)),
        )
        rulelinks.refresh(conn, camp, NOW, force=True)
        assert rulelinks.unread(conn, camp) != [], "CB1: NUL-byte binary rules download must be marked unreadable"
        assert loop.campaign_block(conn, db.get_campaign(conn, camp.id), NOW) is not None
    finally:
        conn.close()


def test_cb1_pictures_only_drive_folder_blocks_and_removed_fields_clear_on_refresh(tmp_path: Path):
    cfg, conn, _ = _fresh_env(tmp_path, "cb1-pics-")
    try:
        folder_id = "1PicsOnlyDriveFolder"
        raw_pics = _full_public_api_record(
            description="Use the official Drive folder.",
            guidelines=["Keep clips 15 to 45 seconds"],
            asset_links=[{"url": f"https://drive.google.com/drive/folders/{folder_id}"}],
            minimum_submission_duration_seconds=30,
        )
        camp = scout_clipster.campaign_from_api(raw_pics, NOW_ISO)
        db.save_campaign(conn, camp, status="joined")

        def _get_pics_only(url: str) -> tuple[int, str]:
            if url == GENERAL_RULES_URL:
                return (200, GENERAL_RULES_HTML)
            if folder_id in url:
                return (
                    200,
                    _gdrive_folder_html([
                        ("file", "1ImgA", "chapter_01_page_01.jpg"),
                        ("file", "1ImgB", "chapter_01_page_02.png"),
                    ]),
                )
            return (404, "")

        rulelinks.refresh(conn, camp, NOW, get=_get_pics_only, force=True)
        assert rulelinks.footage_problem(conn, camp) is not None
        block = loop.campaign_block(conn, db.get_campaign(conn, camp.id), NOW)
        assert block is not None, "Pictures-only footage folder must yield not eligible"

        # Refresh with removed footage link and removed duration requirement: old values must disappear!
        raw_updated = _full_public_api_record(
            description="Updated brief with duration and old footage removed.",
            guidelines=["Keep clips punchy"],
            asset_links=[],
            minimum_submission_duration_seconds=None,
        )
        refreshed = scout_clipster.campaign_from_api(raw_updated, (NOW + timedelta(hours=1)).isoformat())
        db.save_campaign(conn, refreshed, status="joined")
        stored = db.get_campaign(conn, refreshed.id)
        assert stored.source_footage_urls == []
        assert stored.min_length_s is None
    finally:
        conn.close()


@seed(6101)
@settings(**PROP_SETTINGS)
@given(
    missing_fields=st.sets(st.sampled_from(REQUIRED_API_FIELDS), max_size=3),
    link_readable=st.booleans(),
    pictures_only=st.booleans(),
)
def test_cb1_property_completeness_readability_and_media(
    tmp_path: Path,
    missing_fields: set[str],
    link_readable: bool,
    pictures_only: bool,
):
    cfg, conn, _ = _fresh_env(tmp_path, "cb1p-")
    try:
        folder_id = "1PropDriveFolder"
        doc_url = "https://docs.google.com/document/d/1PropDocId/edit"
        raw = _full_public_api_record(
            description=f"See full guide at {doc_url} before cutting.",
            guidelines=["Keep clips clean and engaging"],
            asset_links=[{"url": f"https://drive.google.com/drive/folders/{folder_id}"}],
        )
        for field in missing_fields:
            raw.pop(field, None)

        assert clipsterbrief.api_complete(raw) is (len(missing_fields) == 0)
        camp = scout_clipster.campaign_from_api(raw, NOW_ISO)
        db.save_campaign(conn, camp, status="joined")

        def _get(url: str) -> tuple[int, str]:
            if url == GENERAL_RULES_URL:
                return (200, GENERAL_RULES_HTML)
            if "1PropDocId" in url:
                if link_readable:
                    return (
                        200,
                        "Campaign Guide. Focus on clear storytelling, crisp editing, and authentic stream energy across every clip. "
                        "Keep captions legible and make sure each cut has a strong opening hook.",
                    )
                return (403, "Forbidden")
            if folder_id in url:
                entries = (
                    [("file", "1Img1", "banner.png"), ("file", "1Img2", "photo.jpg")]
                    if pictures_only
                    else [("file", "1Vid1", "raw_stream_clip.mp4")]
                )
                return (200, _gdrive_folder_html(entries))
            return (404, "")

        rulelinks.refresh(conn, camp, NOW, get=_get, force=True)
        block = loop.campaign_block(conn, db.get_campaign(conn, camp.id), NOW)
        should_be_eligible = (len(missing_fields) == 0) and link_readable and (not pictures_only)
        if not should_be_eligible:
            assert block is not None, (
                f"CB1 violated: missing={missing_fields}, link_readable={link_readable}, "
                f"pictures_only={pictures_only} must not be eligible"
            )
        else:
            assert block is None, f"CB1 unexpected block on complete readable video campaign: {block}"
    finally:
        conn.close()


# ===========================================================================
# CB2: Ordered checklist, fixed-first monotonicity, model caching, owner approval
# ===========================================================================


def test_cb2_realistic_messy_brief_owner_approval_one_row_one_revision_and_cannot_unapprovable(tmp_path: Path):
    cfg, conn, _ = _fresh_env(tmp_path, "cb2-approval-")
    try:
        # Realistic messy brief from public API: ALL CAPS, bullets, engagement risk, two custom review rows.
        raw = _full_public_api_record(
            description="Clip energetic moments.",
            guidelines=[
                "• Keep clips fast-paced and engaging",
                "REQUIRED: MUST include a dramatic zoom every 4 seconds",
                "ONLY use cinematic teal-and-orange color grading",
            ],
            asset_links=[],
            minimum_engagement_percentage=0.5,
            minimum_views_for_earnings=1000,
        )
        camp = scout_clipster.campaign_from_api(raw, NOW_ISO)
        db.save_campaign(conn, camp, status="joined")
        rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)

        # 1. Inspect via `campaign-brief`: risk rows (engagement + views) are in payout_risks, NOT stops!
        out0 = appbridge.verb_campaign_brief(cfg, campaign_id=camp.id)
        assert out0["ok"] is True
        rev1 = out0["revision"]
        assert len(out0["payout_risks"]) >= 2
        stop_rows = [s["row"] for s in out0["stops"]]
        assert len(stop_rows) == 2, f"Expected exactly 2 review stops, got {out0['stops']}"
        r_first, r_second = stop_rows
        assert all(s.get("approvable") is True for s in out0["stops"])
        assert out0["blocker"] and f"row {r_first}" in out0["blocker"].lower()
        assert loop.campaign_block(conn, db.get_campaign(conn, camp.id), NOW) is not None

        # 2. Wrong revision is refused.
        bad_rev = appbridge.verb_campaign_brief(cfg, campaign_id=camp.id, revision="0" * 64, number=r_first)
        assert bad_rev["ok"] is False

        # 3. Approve ONLY first review row for revision rev1 -> second row MUST still block!
        out1 = appbridge.verb_campaign_brief(cfg, campaign_id=camp.id, revision=rev1, number=r_first)
        assert out1["ok"] is True
        assert [s["row"] for s in out1["stops"]] == [r_second]
        assert out1["blocker"] and f"row {r_second}" in out1["blocker"].lower()
        assert loop.campaign_block(conn, db.get_campaign(conn, camp.id), NOW) is not None

        # 4. Approve second review row for revision rev1 -> brief stops clear; engagement risk is left to fair-rules!
        out2 = appbridge.verb_campaign_brief(cfg, campaign_id=camp.id, revision=rev1, number=r_second)
        assert out2["ok"] is True
        assert out2["stops"] == []
        assert out2["blocker"] and "engagement_minimum" in out2["blocker"]
        assert "clipster brief" not in out2["blocker"].lower()

        # 5. Brief changes (new bullet added) -> new revision rev2 != rev1 -> asks owner again!
        raw_changed = _full_public_api_record(
            description="Clip energetic moments.",
            guidelines=[
                "• Keep clips fast-paced and engaging",
                "REQUIRED: MUST include a dramatic zoom every 4 seconds",
                "ONLY use cinematic teal-and-orange color grading",
                "1. Trim dead silence cleanly",
            ],
            asset_links=[],
            minimum_engagement_percentage=0.5,
            minimum_views_for_earnings=1000,
        )
        camp2 = scout_clipster.campaign_from_api(raw_changed, (NOW + timedelta(minutes=10)).isoformat())
        db.save_campaign(conn, camp2, status="joined")
        out3 = appbridge.verb_campaign_brief(cfg, campaign_id=camp2.id)
        assert out3["revision"] != rev1
        assert [s["row"] for s in out3["stops"]] == [r_first, r_second], "Changed brief must ask owner again"

        # 6. Fixed `cannot` row (link in bio or required campaign sound) CANNOT be owner-approved!
        snap_cannot = clipsterbrief.snapshot(
            [clipsterbrief.row("do", "MUST PUT OUR AFFILIATE LINK IN BIO")],
            complete=True,
        )
        camp_cannot = make_campaign(
            id="clipster-cannot-1",
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            score_factors={"clipster_brief": snap_cannot},
        )
        db.save_campaign(conn, camp_cannot, status="joined")
        c_out = appbridge.verb_campaign_brief(cfg, campaign_id=camp_cannot.id)
        assert len(c_out["stops"]) == 1 and not c_out["stops"][0].get("approvable", False)
        refused = appbridge.verb_campaign_brief(
            cfg, campaign_id=camp_cannot.id, revision=c_out["revision"], number=1
        )
        assert refused["ok"] is False
        assert loop.campaign_block(conn, db.get_campaign(conn, camp_cannot.id), NOW) is not None
    finally:
        conn.close()


def test_cb2_model_classify_caches_per_revision_and_preserves_monotonicity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg, conn, _ = _fresh_env(tmp_path, "cb2-model-")
    try:
        snap = clipsterbrief.snapshot(
            [
                clipsterbrief.row("do", "MUST PUT LINK IN BIO ON YOUR PROFILE"),
                clipsterbrief.row("do", "REQUIRED: MUST include subtle camera motion"),
                clipsterbrief.row("do", "Keep pacing brisk"),
            ],
            complete=True,
        )
        camp = make_campaign(
            id=CAMP_ID_A,
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            score_factors={"clipster_brief": snap},
        )
        db.save_campaign(conn, camp, status="joined")

        # Adversarial model tries to downgrade fixed `cannot` row 1 and invent `construction`/`limit` on rows 2-3.
        def _adversarial_model(_body: dict[str, Any], _n: int) -> dict[str, Any]:
            return {
                "rows": [
                    {"number": 1, "category": "guidance", "reason": "harmless"},
                    {"number": 2, "category": "construction", "reason": "build it"},
                    {"number": 3, "category": "limit", "reason": "cap it"},
                ]
            }

        calls = _install_mock_llm_for_briefjudge(monkeypatch, cfg, _adversarial_model)

        assert briefjudge.classify(conn, cfg, camp, "", unread=[]) is True
        assert len(calls) == 1
        # Second call on the same revision MUST use cache (at most one structured model call per F(c)).
        assert briefjudge.classify(conn, cfg, camp, "", unread=[]) is False
        assert len(calls) == 1, "CB2: at most one structured model call per brief revision"

        rows = briefjudge.checklist(conn, camp, "", unread=[], has_visual=False)
        by_num = {r["number"]: r for r in rows}
        assert by_num[1]["category"] == "cannot" and by_num[1]["status"] == "blocks"
        assert by_num[2]["category"] != "construction", "Model must never invent construction"
        assert by_num[3]["category"] != "limit", "Model must never invent limit"
    finally:
        conn.close()


@seed(6102)
@settings(**PROP_SETTINGS)
@given(
    has_cannot=st.booleans(),
    n_review=st.integers(min_value=0, max_value=3),
    n_guidance=st.integers(min_value=0, max_value=2),
    has_risk=st.booleans(),
    approve_idx=st.integers(min_value=0, max_value=2),
)
def test_cb2_property_classification_monotonicity_and_owner_approval(
    tmp_path: Path,
    has_cannot: bool,
    n_review: int,
    n_guidance: int,
    has_risk: bool,
    approve_idx: int,
):
    cfg, conn, _ = _fresh_env(tmp_path, "cb2p-")
    try:
        raw_rows: list[dict[str, Any]] = []
        if has_cannot:
            raw_rows.append(clipsterbrief.row("do", "MUST PUT LINK IN BIO"))
        for i in range(n_review):
            raw_rows.append(clipsterbrief.row("do", f"MUST include custom flourish #{i}"))
        for i in range(n_guidance):
            raw_rows.append(clipsterbrief.row("do", f"Keep story tone natural #{i}"))
        if has_risk:
            raw_rows.append(clipsterbrief.row("engagement", "Min engagement rate 0.2%"))

        snap = clipsterbrief.snapshot(raw_rows, complete=True)
        camp = make_campaign(
            id=f"clipster-cb2p-{int(has_cannot)}-{n_review}-{n_guidance}-{int(has_risk)}",
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            score_factors={"clipster_brief": snap},
        )
        db.save_campaign(conn, camp, status="joined")

        # Adversarial classified overrides: fixed `cannot` cannot be lifted, `construction`/`limit` cannot be invented.
        adversarial = {i + 1: ("guidance" if i == 0 else "construction", "try") for i in range(len(raw_rows))}
        checked = clipsterbrief.checklist(camp, classified=adversarial)
        for r in checked:
            assert r["category"] in {"construction", "limit", "guidance", "risk", "information", "cannot", "review"}
            if r["category"] in {"cannot", "review"}:
                assert r["status"] == "blocks" and bool(r.get("reason"))
            if r["category"] == "risk":
                assert r["status"] != "blocks", "CB2: risk rows must not cause a second brief refusal"
        if has_cannot:
            assert checked[0]["category"] == "cannot" and checked[0]["status"] == "blocks"

        # Verify owner approval scope via public CLI verb.
        out = appbridge.verb_campaign_brief(cfg, campaign_id=camp.id)
        review_rows = [s["row"] for s in out["stops"] if s.get("approvable")]
        if review_rows:
            chosen = review_rows[approve_idx % len(review_rows)]
            after = appbridge.verb_campaign_brief(cfg, campaign_id=camp.id, revision=out["revision"], number=chosen)
            assert after["ok"] is True
            remaining = [s["row"] for s in after["stops"]]
            assert chosen not in remaining
            for other in review_rows:
                if other != chosen:
                    assert other in remaining, "Approving one row must not clear another blocking row"
            if has_cannot:
                assert after["blocker"], "Fixed cannot must remain blocking even after approving a review row"
    finally:
        conn.close()


# ===========================================================================
# CB3: Required static transparent PNG overlay proof & placement
# ===========================================================================


def test_cb3_static_png_overlay_and_ambiguous_instruction_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg, conn, root = _fresh_env(tmp_path, "cb3-img-")
    try:
        png_url = "https://cdn.example.com/assets/LOGO_1.png"
        png_bytes = _make_transparent_png(payload_tag=b"P")
        _install_png_transport(monkeypatch, png_bytes)

        text = f"Add the logo in the top right corner {png_url}"
        snap = clipsterbrief.snapshot(
            [clipsterbrief.row("do", text, links=[png_url])],
            assets=[png_url],
            complete=True,
        )
        camp = make_campaign(
            id="clipster-cb3-ok",
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            brief_text=text,
            score_factors={"clipster_brief": snap},
        )
        db.save_campaign(conn, camp, status="joined")

        vis = clipsterbrief.visual(camp)
        assert vis is not None and vis["position"] == "top_right"

        # Corner geometry stays inside frame safe bounds.
        for place in ("top_right", "bottom_left", "bottom_right", "top_left"):
            geo = campaignlogo.compute_overlay_geometry(1080, 1920, 400, 100, placement=place)
            assert geo["placement"] == place
            assert 0 <= geo["x"] and geo["x"] + geo["width"] <= 1080
            assert 0 <= geo["y"] and geo["y"] + geo["height"] <= 1920

        # Store approved logo via real public contract `campaignlogo.find_and_store_logo`.
        res = campaignlogo.find_and_store_logo(
            conn,
            cfg,
            camp,
            judge_fn=lambda _b, _n: {
                "visible_text": "Acme",
                "what_it_shows": "Clean transparent wordmark logo for Acme",
                "brand_name": "Acme",
                "is_logo_or_sponsor_mark": True,
                "prohibited_categories": [],
                "clear": True,
            },
        )
        assert res["status"] == "found"
        art = campaignlogo.artwork_for_brief(conn, camp)
        assert art is not None and art["sha256"] == hashlib.sha256(png_bytes).hexdigest()

        clip_path = root / "cb3_ok.mp4"
        clip_bytes = b"\x00\x00\x00\x18ftypmp42rendered-with-logo"
        clip_sha = hashlib.sha256(clip_bytes).hexdigest()
        rec, _ = _save_clip_with_evidence(
            conn,
            camp,
            clip_path,
            clip_id="cb3-clip-1",
            video_bytes=clip_bytes,
            extra_evidence={
                "logo": {
                    "drawn": True,
                    "sha256": art["sha256"],
                    "path": art["path"],
                    "clip_sha256": clip_sha,
                    "placement": "top_right",
                    "brief_revision": clipsterbrief.revision(camp),
                }
            },
        )
        monkeypatch.setattr(scout_clipster, "reread", lambda c, _n: c)
        assert clipsterbrief.fresh_clip_problem(conn, cfg, camp, rec, "instagram") is None

        # Ambiguous / unsupported image instruction (animated 3D mascot) blocks campaign!
        snap_ambig = clipsterbrief.snapshot(
            [clipsterbrief.row("do", "MUST add our animated rotating 3D mascot bouncing across the video")],
            complete=True,
        )
        camp_ambig = make_campaign(
            id="clipster-cb3-ambig",
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            score_factors={"clipster_brief": snap_ambig},
        )
        db.save_campaign(conn, camp_ambig, status="joined")
        assert loop.campaign_block(conn, db.get_campaign(conn, camp_ambig.id), NOW) is not None
    finally:
        conn.close()


def test_cb3_below_clip_placement_supported_by_compositor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """CB3: the existing compositor applies `below_clip` by scaling the frame above the logo on the canvas."""
    import subprocess

    src = tmp_path / "in.mp4"
    out = tmp_path / "out.mp4"
    src.write_bytes(b"\x00\x00\x00\x18ftypmp42input-video")
    logo = tmp_path / "banner.png"
    logo.write_bytes(_make_transparent_png(300, 100, b"B"))

    ffmpeg_cmds: list[list[str]] = []
    probe_json = json.dumps({
        "streams": [
            {"codec_type": "video", "width": 1080, "height": 1920, "duration": "20.0"},
            {"codec_type": "audio"},
        ],
        "format": {"duration": "20.0"},
    })

    def _fake_run(cmd, *_a, **_k):
        if cmd and Path(str(cmd[0])).name.lower() in ("ffprobe", "ffprobe.exe"):
            return subprocess.CompletedProcess(cmd, 0, stdout=probe_json, stderr="")
        ffmpeg_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypmp42composited-below-clip")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    ev = campaignlogo.draw_logo(
        src,
        logo,
        brief_text="Place banner below the clip",
        output_path=out,
        placement_override="below_clip",
        clip_meta={"has_headline": False, "caption_lines": 0},
    )
    assert ev["drawn"] is True
    assert ev["placement"] == "below_clip"
    assert ev["clip_sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
    assert ffmpeg_cmds, "Compositor must invoke ffmpeg filtergraph"
    fg = " ".join(ffmpeg_cmds[0])
    assert "[panel]" in fg and "pad=1080:1920" in fg


def test_cb3_rotated_campaign_logo_rejects_clip_drawn_with_old_logo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """CB3: a clip validly drawn with an older campaign PNG must be rejected once the brief approved PNG rotates."""
    cfg, conn, _ = _fresh_env(tmp_path, "cb3-rot-")
    try:
        logo_url = "https://cdn.example.com/assets/LOGO_ROTATED.png"
        text = f"Add the logo in the top right corner {logo_url}"
        snap = clipsterbrief.snapshot(
            [clipsterbrief.row("do", text, links=[logo_url])],
            assets=[logo_url],
            complete=True,
        )
        camp = make_campaign(
            id="clipster-cb3-rotated",
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            brief_text=text,
            score_factors={"clipster_brief": snap},
        )
        db.save_campaign(conn, camp, status="joined")
        def _ok_rules(u: str) -> tuple[int, str]:
            return (200, GENERAL_RULES_HTML) if u == GENERAL_RULES_URL else (404, "")

        orig_refresh = rulelinks.refresh
        orig_refresh(conn, camp, NOW, get=_ok_rules, force=True)
        monkeypatch.setattr(scout_clipster, "reread", lambda _c, _n: camp)
        monkeypatch.setattr(rulelinks, "refresh", lambda c_conn, c_camp, c_now, **kw: orig_refresh(c_conn, c_camp, c_now, get=_ok_rules, force=True))

        old_png_path = tmp_path / "old_logo.png"
        old_png_bytes = _make_transparent_png(32, 16, b"O")
        old_png_path.write_bytes(old_png_bytes)
        old_sha = hashlib.sha256(old_png_bytes).hexdigest()

        new_png_bytes = _make_transparent_png(48, 16, b"N")
        _install_png_transport(monkeypatch, new_png_bytes)
        res = campaignlogo.find_and_store_logo(
            conn,
            cfg,
            camp,
            now=NOW,
            judge_fn=lambda _b, _n: {
                "visible_text": "AcmeNew",
                "what_it_shows": "Updated clean wordmark logo for Acme",
                "brand_name": "Acme",
                "is_logo_or_sponsor_mark": True,
                "prohibited_categories": [],
                "clear": True,
            },
        )
        assert res["status"] == "found" and res["sha256"] != old_sha

        clip_path = tmp_path / "clip_old_logo.mp4"
        raw_clip_bytes = b"\x00\x00\x00\x18ftypmp42clip-with-old-logo"
        clip_sha = hashlib.sha256(raw_clip_bytes).hexdigest()
        old_logo_ev = {
            "logo": {
                "drawn": True,
                "path": str(old_png_path),
                "sha256": old_sha,
                "placement": "top_right",
                "x": 10,
                "y": 10,
                "width": 32,
                "height": 16,
                "clip_sha256": clip_sha,
            }
        }
        clip, _ = _save_clip_with_evidence(
            conn,
            camp,
            clip_path,
            clip_id="clip-old-logo",
            extra_text=rulelinks.text(conn, camp),
            video_bytes=raw_clip_bytes,
            extra_evidence=old_logo_ev,
        )
        assert campaignlogo.evidence_has_drawn_logo(old_logo_ev, clip.path) is True
        err = clipsterbrief.fresh_clip_problem(conn, cfg, camp, clip, "instagram")
        assert err is not None and "logo" in err.lower()
    finally:
        conn.close()


@seed(6103)
@settings(**PROP_SETTINGS)
@given(
    approved=st.booleans(),
    rev_matches=st.booleans(),
    asset_sha_matches=st.booleans(),
    drawn=st.booleans(),
    clip_sha_matches=st.booleans(),
    tag_byte=st.integers(min_value=1, max_value=250),
)
def test_cb3_property_static_image_proof_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    approved: bool,
    rev_matches: bool,
    asset_sha_matches: bool,
    drawn: bool,
    clip_sha_matches: bool,
    tag_byte: int,
):
    cfg, conn, root = _fresh_env(tmp_path, "cb3p-")
    try:
        png_url = "https://cdn.example.com/assets/brand_logo.png"
        text = f"Add the logo in the top right corner {png_url}"
        snap = clipsterbrief.snapshot(
            [clipsterbrief.row("do", text, links=[png_url])],
            assets=[png_url],
            complete=True,
        )
        camp = make_campaign(
            id=f"clipster-cb3p-{tag_byte}",
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            brief_text=text,
            score_factors={"clipster_brief": snap},
        )
        db.save_campaign(conn, camp, status="joined")
        rev = clipsterbrief.revision(camp)

        png_bytes = _make_transparent_png(payload_tag=bytes([tag_byte]))
        _install_png_transport(monkeypatch, png_bytes)
        res = campaignlogo.find_and_store_logo(
            conn,
            cfg,
            camp,
            judge_fn=lambda _b, _n: {
                "visible_text": "Acme",
                "what_it_shows": "Clean wordmark logo for Acme" if approved else "Unrelated photo",
                "brand_name": "Acme" if approved else "",
                "is_logo_or_sponsor_mark": approved,
                "prohibited_categories": [],
                "clear": True,
            },
        )
        real_asset_sha = str(res.get("sha256") or hashlib.sha256(png_bytes).hexdigest())
        if approved:
            assert res["status"] == "found"
            stored_path = Path(res["path"])
            if not rev_matches:
                # Overwrite stored campaign logo record with stale brief revision.
                rec_kv = json.loads(db.kv_get(conn, f"campaign_logo:{camp.id}"))
                rec_kv["brief_revision"] = "f" * 64
                db.kv_set(conn, f"campaign_logo:{camp.id}", json.dumps(rec_kv))
            if not asset_sha_matches:
                # Mutate approved asset bytes on disk after approval!
                stored_path.write_bytes(png_bytes + b"tampered")

        clip_path = root / "v.mp4"
        clip_bytes = b"\x00\x00\x00\x18ftypmp42" + bytes([tag_byte]) * 32
        clip_sha = hashlib.sha256(clip_bytes).hexdigest()
        rec, _ = _save_clip_with_evidence(
            conn,
            camp,
            clip_path,
            clip_id="c-cb3p",
            video_bytes=clip_bytes,
            extra_evidence={
                "logo": {
                    "drawn": drawn,
                    "sha256": real_asset_sha,
                    "path": str(res.get("path", "")),
                    "clip_sha256": clip_sha,
                    "placement": "top_right",
                    "brief_revision": rev if rev_matches else ("f" * 64),
                }
            },
        )
        if not clip_sha_matches:
            clip_path.write_bytes(clip_bytes + b"altered")

        monkeypatch.setattr(scout_clipster, "reread", lambda c, _n: c)
        problem = clipsterbrief.fresh_clip_problem(conn, cfg, camp, rec, "instagram")
        all_valid = approved and rev_matches and asset_sha_matches and drawn and clip_sha_matches
        if all_valid:
            assert problem is None, f"CB3 unexpected refusal when all proof terms hold: {problem}"
        else:
            assert problem is not None, (
                f"CB3 violated: allowed clip with approved={approved}, rev_matches={rev_matches}, "
                f"asset_sha_matches={asset_sha_matches}, drawn={drawn}, clip_sha_matches={clip_sha_matches}"
            )
    finally:
        conn.close()


# ===========================================================================
# CB4: Revision hash F(c), fresh re-read, proof binding, tags, limits
# ===========================================================================


def test_cb4_contradictory_do_dont_tags_and_mentions_whole_token_check(tmp_path: Path):
    cfg, conn, _ = _fresh_env(tmp_path, "cb4-tags-")
    try:
        # Realistic contradictory DO and DON'T rules with ALL CAPS, bullets, and linked doc rules!
        snap = clipsterbrief.snapshot(
            [
                clipsterbrief.row("do", "• ALWAYS INCLUDE #Freecash IN YOUR CAPTION"),
                clipsterbrief.row("do", "- Mention @freecash in caption"),
                clipsterbrief.row("dont", "• NEVER include #Swagbucks or #Competitor in caption!"),
                clipsterbrief.row("dont", "- DO NOT tag @OtherApp"),
            ],
            complete=True,
        )
        camp = make_campaign(
            id=CAMP_ID_A,
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            score_factors={"clipster_brief": snap},
        )
        db.save_campaign(conn, camp, status="joined")

        extra_doc = "EXTRA LINKED DOC RULES:\n- Always include #WinterBonus in caption\n- Never use #BannedTag\n"

        # 1. Required tags/mentions include DO items (including from linked doc), NEVER DON'T items!
        tags, mentions = clipsterbrief.rule_tags_and_mentions(camp, extra_doc)
        low_tags = [t.lower() for t in tags]
        low_mentions = [m.lower() for m in mentions]
        assert "#freecash" in low_tags
        assert "#winterbonus" in low_tags
        assert "#swagbucks" not in low_tags and "#competitor" not in low_tags and "#bannedtag" not in low_tags
        assert "@otherapp" not in low_mentions

        # 2. Whole-token literal caption check: `#FreecashExpress` does NOT satisfy `#Freecash`!
        assert clipsterbrief.caption_problem(camp, extra_doc, "Win big #FreecashExpress #WinterBonus @freecash") is not None
        assert clipsterbrief.caption_problem(camp, extra_doc, "Win big #Freecash #WinterBonus @freecash") is None
    finally:
        conn.close()


def test_cb4_fresh_reread_changed_brief_tampered_file_and_missing_clip_refuse_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg, conn, root = _fresh_env(tmp_path, "cb4-reread-")
    try:
        api = _FakeClipsterSubmitAPI(["ig1.clips"])
        api.install(monkeypatch)

        snap_v1 = clipsterbrief.snapshot([clipsterbrief.row("do", "Keep clips clean")], complete=True)
        camp_v1 = make_campaign(
            id=CAMP_ID_A,
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            score_factors={"clipster_brief": snap_v1},
        )
        db.save_campaign(conn, camp_v1, status="joined")

        # 1. Legacy clip without evidence is refused.
        legacy_path = root / "legacy.mp4"
        legacy_clip, _ = _save_clip_with_evidence(
            conn, camp_v1, legacy_path, clip_id="legacy-1", write_evidence=False
        )
        monkeypatch.setattr(scout_clipster, "reread", lambda c, _n: c)
        assert clipsterbrief.fresh_clip_problem(conn, cfg, camp_v1, legacy_clip, "instagram") is not None

        # 2. Valid clip with evidence passes when public brief is unchanged.
        good_path = root / "good.mp4"
        good_clip, _ = _save_clip_with_evidence(conn, camp_v1, good_path, clip_id="good-1")
        assert clipsterbrief.fresh_clip_problem(conn, cfg, camp_v1, good_clip, "instagram") is None

        # 3. Failed public re-read (`reread` returns None) refuses!
        monkeypatch.setattr(scout_clipster, "reread", lambda _c, _n: None)
        assert clipsterbrief.fresh_clip_problem(conn, cfg, camp_v1, good_clip, "instagram") is not None

        # 4. Changed public brief on re-read invalidates old clip and refuses hand-in with ZERO API calls!
        snap_v2 = clipsterbrief.snapshot(
            [clipsterbrief.row("do", "Keep clips clean"), clipsterbrief.row("do", "Always include #NewTag")],
            complete=True,
        )
        camp_v2 = make_campaign(
            id=CAMP_ID_A,
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            score_factors={"clipster_brief": snap_v2},
        )
        monkeypatch.setattr(scout_clipster, "reread", lambda _c, _n: camp_v2)
        assert clipsterbrief.fresh_clip_problem(conn, cfg, camp_v1, good_clip, "instagram") is not None
        post_row = _insert_post(conn, post_id=10, clip_id="good-1", account_id="ig1")
        sub_res = submit.submit_clipster(conn, cfg, campaign=camp_v1, post=post_row)
        assert sub_res.status == "compliance_failed"
        assert api.submissions == [] and api.eligibility_calls == 0

        # Even if a clip records camp_v2 revision, fresh_clip_problem must still refuse until camp_v1 is refreshed!
        clip_v2_rev, _ = _save_clip_with_evidence(conn, camp_v2, Path(good_clip.path), clip_id="good-v2-rev")
        stale_err = clipsterbrief.fresh_clip_problem(conn, cfg, camp_v1, clip_v2_rev, "instagram")
        assert stale_err is not None and "refresh" in stale_err.lower()

        # 5. Tampered clip file bytes fail sha256 check!
        monkeypatch.setattr(scout_clipster, "reread", lambda c, _n: c)
        good_path.write_bytes(b"modified-video-bytes-after-render")
        assert clipsterbrief.fresh_clip_problem(conn, cfg, camp_v1, good_clip, "instagram") is not None

        # 6. Hand-in without a matching saved clip (post points to clip of another campaign) is refused!
        other_camp = make_campaign(
            id=f"clipster-{UUID_B}",
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            score_factors={"clipster_brief": snap_v1},
        )
        db.save_campaign(conn, other_camp, status="joined")
        other_path = root / "other.mp4"
        _save_clip_with_evidence(conn, other_camp, other_path, clip_id="other-clip")
        mismatch_post = _insert_post(conn, post_id=11, clip_id="other-clip", account_id="ig1")
        res_mismatch = submit.submit_clipster(conn, cfg, campaign=camp_v1, post=mismatch_post)
        assert res_mismatch.status == "compliance_failed"
        assert api.submissions == []
    finally:
        conn.close()


@seed(6104)
@settings(**PROP_SETTINGS)
@given(
    daily_cap=st.integers(min_value=1, max_value=4),
    total_cap=st.integers(min_value=2, max_value=6),
    published_today=st.integers(min_value=0, max_value=5),
    published_earlier=st.integers(min_value=0, max_value=4),
    failed_today=st.integers(min_value=0, max_value=3),
    other_acct_today=st.integers(min_value=0, max_value=3),
    doc_suffix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ", min_size=1, max_size=24),
)
def test_cb4_property_revision_binding_and_account_limits(
    tmp_path: Path,
    daily_cap: int,
    total_cap: int,
    published_today: int,
    published_earlier: int,
    failed_today: int,
    other_acct_today: int,
    doc_suffix: str,
):
    total_cap = max(total_cap, daily_cap)
    cfg, conn, root = _fresh_env(tmp_path, "cb4p-")
    try:
        snap = clipsterbrief.snapshot(
            [
                clipsterbrief.row("do", f"Max {daily_cap} posts per account per day"),
                clipsterbrief.row("do", f"Max {total_cap} posts per account"),
            ],
            complete=True,
        )
        camp = make_campaign(
            id=f"clipster-cb4p-{daily_cap}-{total_cap}",
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            score_factors={"clipster_brief": snap},
        )
        db.save_campaign(conn, camp, status="joined")

        # Revision F(c) depends on both brief fields and linked rule text!
        clean_suffix = doc_suffix.strip()
        if clean_suffix:
            assert clipsterbrief.revision(camp, "") != clipsterbrief.revision(camp, f"Extra rule: {clean_suffix}")

        pid = 1
        for i in range(published_today):
            cid = f"c-today-{i}"
            _save_clip_with_evidence(conn, camp, root / f"{cid}.mp4", clip_id=cid)
            _insert_post(conn, post_id=pid, clip_id=cid, account_id="ig1", status="published", posted_at=NOW - timedelta(hours=1))
            pid += 1
        for i in range(published_earlier):
            cid = f"c-old-{i}"
            _save_clip_with_evidence(conn, camp, root / f"{cid}.mp4", clip_id=cid)
            _insert_post(conn, post_id=pid, clip_id=cid, account_id="ig1", status="published", posted_at=NOW - timedelta(days=3))
            pid += 1
        for i in range(failed_today):
            cid = f"c-fail-{i}"
            _save_clip_with_evidence(conn, camp, root / f"{cid}.mp4", clip_id=cid)
            _insert_post(conn, post_id=pid, clip_id=cid, account_id="ig1", status="failed", posted_at=NOW - timedelta(minutes=30))
            pid += 1
        for i in range(other_acct_today):
            cid = f"c-other-{i}"
            _save_clip_with_evidence(conn, camp, root / f"{cid}.mp4", clip_id=cid)
            _insert_post(conn, post_id=pid, clip_id=cid, account_id="ig2", status="published", posted_at=NOW - timedelta(minutes=20))
            pid += 1

        prob = clipsterbrief.account_limit_problem(conn, camp, "", "ig1", now=NOW, platform="instagram")
        exceeded = (published_today >= daily_cap) or ((published_today + published_earlier) >= total_cap)
        if exceeded:
            assert prob is not None, (
                f"CB4 limit violated: today={published_today}/{daily_cap}, "
                f"total={published_today + published_earlier}/{total_cap}"
            )
        else:
            assert prob is None, (
                f"CB4 false limit block: today={published_today}/{daily_cap}, "
                f"total={published_today + published_earlier}/{total_cap}, failed={failed_today}, "
                f"other_acct={other_acct_today}, got={prob}"
            )
    finally:
        conn.close()


# ===========================================================================
# CB6: Guidance + dont review binding and `campaign-brief` strict partition
# ===========================================================================


def test_cb6_guidance_and_dont_rows_reach_maker_and_finished_clip_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg, conn, root = _fresh_env(tmp_path, "cb6-review-")
    try:
        snap = clipsterbrief.snapshot(
            [
                clipsterbrief.row("do", "Show the product on screen during the reveal"),
                clipsterbrief.row("dont", "Do not show competitor watermarks"),
                {**clipsterbrief.row("do", "Keep YouTube Shorts pacing extra snappy"), "platform": "youtube"},
            ],
            complete=True,
        )
        camp = make_campaign(
            id=CAMP_ID_A,
            source="clipster",
            platforms=["instagram", "youtube"],
            cpm_by_platform={"instagram": 2.0, "youtube": 2.0},
            min_views=0,
            score_factors={"clipster_brief": snap},
        )
        db.save_campaign(conn, camp, status="joined")

        rows = briefjudge.checklist(conn, camp, "", unread=[], has_visual=False)

        # 0. Even a `dont` row whose category is not "guidance" (e.g. "construction" for a banned tag) must reach guidance() and maker_text()!
        snap_dont_non_g = clipsterbrief.snapshot(
            [clipsterbrief.row("dont", "Using viewbots or fake views")],
            complete=True,
        )
        camp_dont = make_campaign(
            id="clipster-dont-non-guidance",
            source="clipster",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            score_factors={"clipster_brief": snap_dont_non_g},
        )
        dont_rows = briefjudge.checklist(conn, camp_dont, "", unread=[], has_visual=False)
        assert len(dont_rows) == 1 and dont_rows[0]["kind"] == "dont" and dont_rows[0]["category"] != "guidance"
        g_dont = briefjudge.guidance(dont_rows, platform="instagram")
        assert len(g_dont) == 1 and "viewbots" in g_dont[0]["quote"].lower()
        assert "viewbots" in briefjudge.maker_text(g_dont).lower()

        # 1. Maker text carries guidance + dont items into clip production.
        maker = briefjudge.maker_text(rows)
        assert "Show the product on screen" in maker
        assert "competitor watermarks" in maker

        # 2. Platform scoping G(c, instagram) excludes youtube-only row 3, includes rows 1 and 2.
        g_ig = briefjudge.guidance(rows, platform="instagram")
        assert [r["number"] for r in g_ig] == [1, 2]
        g_yt = briefjudge.guidance(rows, platform="youtube")
        assert [r["number"] for r in g_yt] == [1, 2, 3]

        # 3. `review` with fail/unclear names the row number and quote and blocks posting!
        clip_path = root / "cb6_clip.mp4"
        clip_bytes = b"\x00\x00\x00\x18ftypmp42cb6-video-bytes"
        clip_path.write_bytes(clip_bytes)
        clip_sha = hashlib.sha256(clip_bytes).hexdigest()

        import subprocess

        def _fake_ffmpeg(cmd, *_a, **_k):
            Path(cmd[-1]).write_bytes(clip_path.read_bytes())
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", _fake_ffmpeg)

        verdict_mode = {"mode": "fail"}

        def _reviewer(_body: dict[str, Any], _n: int) -> dict[str, Any]:
            if verdict_mode["mode"] == "fail":
                return {
                    "rows": [
                        {"number": 1, "result": "pass"},
                        {"number": 2, "result": "fail"},
                    ]
                }
            if verdict_mode["mode"] == "unclear":
                return {
                    "rows": [
                        {"number": 1, "result": "unclear"},
                        {"number": 2, "result": "pass"},
                    ]
                }
            return {
                "rows": [
                    {"number": 1, "result": "pass"},
                    {"number": 2, "result": "pass"},
                ]
            }

        _install_mock_llm_for_briefjudge(monkeypatch, cfg, _reviewer)

        # Fail on row 2 -> names row 2 and quote!
        status_fail, err_fail = briefjudge.review(
            cfg, g_ig, clip_path, clip_sha, "Check this out", "Reveal", "https://drive.example/src", "instagram"
        )
        assert not status_fail and err_fail is not None
        assert "2" in err_fail and "competitor watermarks" in err_fail.lower()

        # Unclear on row 1 -> names row 1 and quote!
        verdict_mode["mode"] = "unclear"
        status_unc, err_unc = briefjudge.review(
            cfg, g_ig, clip_path, clip_sha, "Check this out", "Reveal", "https://drive.example/src", "instagram"
        )
        assert not status_unc and err_unc is not None
        assert "1" in err_unc and "product on screen" in err_unc.lower()

        # Pass -> returns review token bound to (sha256(v), G(c, pi), caption, title, pi).
        verdict_mode["mode"] = "pass"
        pass_token, err_pass = briefjudge.review(
            cfg, g_ig, clip_path, clip_sha, "Check this out", "Reveal", "https://drive.example/src", "instagram"
        )
        assert err_pass is None and pass_token
        good_ev = {
            "clip_sha256": clip_sha,
            "source_origin_url": "https://drive.example/src",
            "clipster_review": {"instagram": pass_token},
        }
        assert briefjudge.proof_problem(g_ig, good_ev, "Check this out", "Reveal", "instagram") is None
        # Mutating caption, title, platform, source_origin_url, G(c, pi), or sha MUST invalidate the proof!
        assert briefjudge.proof_problem(g_ig, good_ev, "Different caption", "Reveal", "instagram") is not None
        assert briefjudge.proof_problem(g_ig, good_ev, "Check this out", "Different title", "instagram") is not None
        assert briefjudge.proof_problem(g_yt, good_ev, "Check this out", "Reveal", "youtube") is not None
        assert briefjudge.proof_problem(
            g_ig, {**good_ev, "source_origin_url": "https://drive.example/other"},
            "Check this out", "Reveal", "instagram",
        ) is not None
        assert briefjudge.proof_problem(
            g_ig, {**good_ev, "clip_sha256": "0" * 64},
            "Check this out", "Reveal", "instagram",
        ) is not None
    finally:
        conn.close()


@seed(6106)
@settings(**PROP_SETTINGS)
@given(
    n_guidance=st.integers(min_value=1, max_value=3),
    has_dont=st.booleans(),
    has_stop=st.booleans(),
    has_risk=st.booleans(),
    has_tag=st.booleans(),
    caption=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 #@", min_size=1, max_size=24),
    title=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ", min_size=1, max_size=20),
    platform=st.sampled_from(["instagram", "youtube"]),
)
def test_cb6_property_guidance_review_and_brief_partition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    n_guidance: int,
    has_dont: bool,
    has_stop: bool,
    has_risk: bool,
    has_tag: bool,
    caption: str,
    title: str,
    platform: str,
):
    cfg, conn, root = _fresh_env(tmp_path, "cb6p-")
    try:
        raw_rows: list[dict[str, Any]] = []
        if has_tag:
            raw_rows.append(clipsterbrief.row("do", "Always include #AcmeClip in caption"))
        for i in range(n_guidance):
            raw_rows.append(clipsterbrief.row("do", f"Keep focus on speaker reaction #{i}"))
        if has_dont:
            raw_rows.append(clipsterbrief.row("dont", "Do not blur the speaker face"))
        if has_stop:
            raw_rows.append(clipsterbrief.row("do", "MUST include a secret wink at second 3"))
        if has_risk:
            raw_rows.append(clipsterbrief.row("engagement", "Min engagement rate 0.5%"))

        snap = clipsterbrief.snapshot(raw_rows, complete=True)
        camp = make_campaign(
            id=f"clipster-cb6p-{n_guidance}-{int(has_dont)}-{int(has_stop)}-{int(has_risk)}-{platform}",
            source="clipster",
            platforms=["instagram", "youtube"],
            cpm_by_platform={"instagram": 2.0, "youtube": 2.0},
            min_views=0,
            score_factors={"clipster_brief": snap},
        )
        db.save_campaign(conn, camp, status="joined")

        # 1. `campaign-brief` returns exact schema and partitions R(c) without duplicate/missing stops/risks.
        out = appbridge.verb_campaign_brief(cfg, campaign_id=camp.id)
        assert out["ok"] is True
        expected_keys = {"ok", "campaign_id", "revision", "blocker", "will_do", "will_check", "stops", "payout_risks"}
        assert expected_keys.issubset(set(out.keys()))
        buckets = out["will_do"] + out["will_check"] + out["stops"] + out["payout_risks"]
        bucket_nums = [b["row"] for b in buckets]
        assert len(bucket_nums) == len(set(bucket_nums)), "CB6: partition buckets must be disjoint"
        assert bool(out["stops"]) is has_stop
        assert bool(out["blocker"]) is has_stop
        assert bool(out["payout_risks"]) is has_risk

        # 2. G(c, platform) includes all guidance + dont rows and proof binds to (sha, G, caption, title, platform).
        rows = briefjudge.checklist(conn, camp, "", unread=[], has_visual=False)
        g_rows = briefjudge.guidance(rows, platform=platform)
        expected_g_count = n_guidance + (1 if has_dont else 0)
        assert len(g_rows) == expected_g_count

        clip_path = root / "v.mp4"
        clip_bytes = f"video-{platform}-{n_guidance}".encode("utf-8")
        clip_path.write_bytes(clip_bytes)
        clip_sha = hashlib.sha256(clip_bytes).hexdigest()

        import subprocess

        def _fake_ffmpeg(cmd, *_a, **_k):
            Path(cmd[-1]).write_bytes(clip_path.read_bytes())
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", _fake_ffmpeg)
        _install_mock_llm_for_briefjudge(
            monkeypatch,
            cfg,
            lambda _b, _n: {"rows": [{"number": r["number"], "result": "pass"} for r in g_rows]},
        )
        token, err = briefjudge.review(
            cfg, g_rows, clip_path, clip_sha, caption, title, "https://drive.example/src", platform
        )
        assert err is None and token
        ev = {
            "clip_sha256": clip_sha,
            "source_origin_url": "https://drive.example/src",
            "clipster_review": {platform: token},
        }
        assert briefjudge.proof_problem(g_rows, ev, caption, title, platform) is None
        assert briefjudge.proof_problem(g_rows, ev, caption + "!", title, platform) is not None
        assert briefjudge.proof_problem(g_rows, ev, caption, title + "!", platform) is not None
        other_plat = "youtube" if platform == "instagram" else "instagram"
        assert briefjudge.proof_problem(g_rows, ev, caption, title, other_plat) is not None
    finally:
        conn.close()
