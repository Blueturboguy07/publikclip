"""Specification tests for rules CB7 (strict reading of Notion, Google Docs, and Frame.io rule pages)
and CB8 (follower, subscriber, and account-age floors in Clipster prose).

Written from autoclip/docs/INVARIANTS.md (CB7, CB8) and public signatures of
autoclip.rulelinks, autoclip.fetch, autoclip.clipsterbrief, autoclip.requirements,
autoclip.loop, and autoclip.scout (clipster, scoring) only. All HTTP traffic is
faked at the lowest public seam (get/post callbacks or httpx.MockTransport).
"""
from __future__ import annotations

import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import db, fetch, loop, requirements, rulelinks
from autoclip.config import Config
from autoclip.scout import clipster as scout_clipster
from autoclip.scout import scoring

_REAL_HTTPX_CLIENT = httpx.Client

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
NOW_ISO = NOW.isoformat()

GDOC_ID = "1Cb7DocTestId_0001"
GDOC_URL = f"https://docs.google.com/document/d/{GDOC_ID}/edit?usp=sharing"
PLAIN_WEB_URL = "https://reachclipping.com/CreatorCampaignRules"

SHARE_UUID = "cb700000-1111-4222-8333-444444444444"
FRAMEIO_SHARE_URL = f"https://next.frame.io/share/{SHARE_UUID}/"

GENERAL_RULES_HTML = (
    "<!DOCTYPE html><html><head><title>General Clipster Rules</title></head>"
    "<body><main><p>General Clipster clipping standards: keep clips authentic, "
    "use clear captions, follow platform guidelines, and respect creator brand rules "
    "across every submission you upload.</p></main></body></html>"
)

PROP_SETTINGS = dict(
    max_examples=35,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


def _uuid_for(index: int) -> str:
    return f"cb700000-0000-4000-8000-{index:012x}"


def _notion_url(page_id: str, slug: str = "Campaign-Rules") -> str:
    return f"https://www.notion.so/{slug}-{page_id.replace('-', '')}"


def _fresh_env(tmp_path: Path, tag: str):
    root = Path(tempfile.mkdtemp(prefix=f"cb7-{tag}-", dir=tmp_path))
    cfg = Config(home=root / "home", data_dir=root / "data")
    cfg.home.mkdir(parents=True, exist_ok=True)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    return cfg, db.connect(cfg)


def _fresh_conn(tmp_path: Path, tag: str):
    _cfg, conn = _fresh_env(tmp_path, tag)
    return conn


def _clipster_campaign(
    *,
    uuid: str = "cb700000-aaaa-4bbb-8ccc-000000000001",
    title: str = "Creator Podcast Clipping",
    description: str = "Clip high-energy moments from the official footage folder.",
    guidelines: list[str] | None = None,
    asset_links: list[dict[str, Any]] | None = None,
):
    raw: dict[str, Any] = {
        "id": uuid,
        "title": title,
        "type": "CAMPAIGN_TYPE_CLIPPING",
        "status": "CAMPAIGN_STATUS_ACTIVE",
        "rate_per_one_thousand_views": 3.0,
        "minimum_views_for_earnings": 0,
        "max_earnings": 10000.0,
        "statistics": {"potential_earnings": 4000.0},
        "max_earnings_per_submission": 500.0,
        "is_application_only": False,
        "disable_dashboard_submissions": False,
        "description": description,
        "guidelines": ["Keep clips 15 to 45 seconds"] if guidelines is None else guidelines,
        "asset_links": [] if asset_links is None else asset_links,
        "caption_requirements": "",
        "post_examples": [],
        "allowed_platforms": ["INSTAGRAM", "YOUTUBE_SHORTS"],
        "require_sound_usage": False,
        "geo_rules": [],
        "minimum_engagement_percentage": 0.0,
        "minimum_submission_duration_seconds": 15,
    }
    return scout_clipster.campaign_from_api(raw, NOW_ISO)


def _make_body_of_exact_length(n: int) -> str:
    """Return a sentence of exact length n ending with a period (when n >= 1)."""
    if n <= 0:
        return ""
    if n == 1:
        return "."
    seed_text = "Use clear captions and clean jump cuts for every clip you post on social media today "
    raw = (seed_text * ((n // len(seed_text)) + 2))[: n - 1]
    if raw.endswith(" "):
        raw = raw[:-1] + "x"
    out = raw + "."
    assert len(out) == n
    return out


def _gdoc_html(
    *,
    title: str = "Creator Brief Title",
    body_text: str = "",
    links: list[tuple[str, str]] | None = None,
    with_img: bool = False,
    with_video: bool = False,
    with_iframe: bool = False,
) -> str:
    parts = [f"<h1>{title}</h1>"]
    if with_img:
        parts.append('<p><img src="https://lh3.googleusercontent.com/banner.png" alt="banner"></p>')
    if with_video:
        parts.append('<video src="https://example.com/demo.mp4" controls></video>')
    if with_iframe:
        parts.append('<iframe src="https://www.youtube.com/embed/dQw4w9WgXcQ"></iframe>')
    if body_text:
        parts.append(f"<p>{body_text}</p>")
    for label, href in (links or []):
        wrapped = f"https://www.google.com/url?q={quote(href, safe='')}&sa=D&source=editors"
        parts.append(f'<p><a href="{wrapped}">{label}</a></p>')
    return (
        "<!DOCTYPE html><html><head>"
        f"<title>{title} - Google Docs</title>"
        "</head><body><div class=\"doc-content\">"
        + "".join(parts)
        + "</div></body></html>"
    )


def _strict_gdoc_get(html: str):
    seen: list[str] = []

    def _get(url: str) -> tuple[int, str]:
        seen.append(url)
        if "clipster.com" in url:
            return 200, GENERAL_RULES_HTML
        if "docs.google.com/document/d/" in url:
            if "export?format=html" in url or "mobilebasic" in url or "/pub" in url:
                return 200, html
            return 403, "Forbidden"
        return 404, ""

    return _get, seen


def _notion_block(
    bid: str,
    btype: str,
    *,
    title: list | None = None,
    content: list[str] | None = None,
    properties: dict[str, Any] | None = None,
    format_dict: dict[str, Any] | None = None,
) -> dict[str, Any]:
    val: dict[str, Any] = {"id": bid, "type": btype}
    props = dict(properties or {})
    if title is not None:
        props["title"] = title
    if props:
        val["properties"] = props
    if content is not None:
        val["content"] = list(content)
    if format_dict:
        val["format"] = dict(format_dict)
    return {"role": "reader", "value": {"value": val}}


def _notion_page_response(
    page_id: str,
    title: str,
    blocks: dict[str, dict[str, Any]],
    content_ids: list[str],
) -> dict[str, Any]:
    all_blocks = {
        page_id: _notion_block(page_id, "page", title=[[title]], content=content_ids),
        **blocks,
    }
    return {"cursor": {"stack": []}, "recordMap": {"block": all_blocks}}


def _frameio_gql_transport(
    *,
    share_id: str = SHARE_UUID,
    share_name: str = "Campaign Share",
    downloading_enabled: bool = True,
    folders: dict[str | None, list[dict[str, Any]]] | None = None,
    downloads: dict[str, tuple[int, str, bytes]] | None = None,
):
    folders = folders or {None: []}
    downloads = downloads or {}
    requests_seen: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        requests_seen.append(url)
        if "clipster.com" in url:
            return httpx.Response(200, text=GENERAL_RULES_HTML, headers={"Content-Type": "text/html"})
        if url == "https://api.frame.io/graphql":
            payload = json.loads(req.content.decode("utf-8"))
            variables = payload.get("variables") or {}
            folder_id = variables.get("folderId")
            nodes = folders.get(folder_id, [])
            return httpx.Response(
                200,
                json={
                    "data": {
                        "share": {
                            "__typename": "AssetAggregate",
                            "id": share_id,
                            "name": share_name,
                            "access": "PUBLIC",
                            "downloadingEnabled": downloading_enabled,
                            "assets": {
                                "pageInfo": {"endCursor": None, "hasNextPage": False},
                                "nodes": nodes,
                            },
                        }
                    }
                },
            )
        if url in downloads:
            status, ctype, content = downloads[url]
            return httpx.Response(status, content=content, headers={"Content-Type": ctype})
        if url.startswith("https://next.frame.io/share/"):
            return httpx.Response(200, text="<html><body>Frame.io Share</body></html>")
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(_handler)
    return transport, requests_seen


def _frameio_file_node(
    asset_id: str,
    name: str,
    *,
    typename: str = "DocumentAsset",
    mime: str = "text/plain",
    download_url: str | None = None,
    inline_url: str | None = None,
    filesize: int = 512,
) -> dict[str, Any]:
    original = None
    if download_url is not None or inline_url is not None:
        original = {
            "downloadUrl": download_url,
            "inlineUrl": inline_url,
            "filesizeInBytes": filesize,
            "key": "original",
        }
    return {
        "__typename": typename,
        "id": asset_id,
        "name": name,
        "media": {
            "filesize": filesize,
            "mimeType": mime,
            "original": original,
        },
    }


def _frameio_video_node(asset_id: str, name: str, download_url: str | None = None) -> dict[str, Any]:
    original = (
        {"downloadUrl": download_url, "inlineUrl": None, "filesizeInBytes": 4096, "key": "original"}
        if download_url is not None
        else None
    )
    return {
        "__typename": "VideoAsset",
        "id": asset_id,
        "name": name,
        "media": {
            "duration": 18.0,
            "filesize": 4096,
            "mimeType": "video/mp4",
            "original": original,
            "videoTranscodes": [],
        },
    }


def _frameio_image_node(asset_id: str, name: str, download_url: str | None = None) -> dict[str, Any]:
    original = (
        {"downloadUrl": download_url, "inlineUrl": None, "filesizeInBytes": 2048, "key": "original"}
        if download_url is not None
        else None
    )
    return {
        "__typename": "ImageAsset",
        "id": asset_id,
        "name": name,
        "media": {
            "filesize": 2048,
            "mimeType": "image/png",
            "original": original,
            "imageTranscodes": [],
        },
    }


# ---------------------------------------------------------------------------
# 1. Google Docs (CB7 strict reading via Clipster rulelinks.refresh)
# ---------------------------------------------------------------------------


def test_cb7_google_doc_with_written_rules_and_decorative_picture_reads_full_and_keeps_links(tmp_path):
    conn = _fresh_conn(tmp_path, "gdoc-ok")
    try:
        rules_body = (
            "Clip the best moments from the weekly founder interview, add clean captions, "
            "tag the official creator handle, and follow all safe-area guidelines for Reels and Shorts."
        )
        footage_link = "https://drive.google.com/drive/folders/1FootageFolderExample99"
        logo_link = "https://drive.google.com/file/d/1LogoFileExample88/view"
        html = _gdoc_html(
            title="Weekly Founder Brief",
            body_text=rules_body,
            links=[("Footage Folder", footage_link), ("Brand Logo", logo_link)],
            with_img=True,
        )
        camp = _clipster_campaign(description=f"Read full rules: {GDOC_URL}")
        db.save_campaign(conn, camp, status="open")

        getter, _ = _strict_gdoc_get(html)
        stored = rulelinks.refresh(conn, camp, NOW, get=getter, force=True)
        entry = stored[GDOC_URL]
        assert entry["status"] == "ok", f"Expected Google Doc to be read: {entry!r}"
        assert "weekly founder interview" in entry["text"]
        assert "safe-area guidelines" in entry["text"]
        assert footage_link in entry["text"]
        assert logo_link in entry["text"]
        assert GDOC_URL not in rulelinks.unread(conn, camp, entries=stored)
    finally:
        conn.close()


def test_cb7_google_doc_screenshots_only_gives_nothing(tmp_path):
    conn = _fresh_conn(tmp_path, "gdoc-shots")
    try:
        html = _gdoc_html(title="Visual Only Rules", body_text="", with_img=True)
        camp = _clipster_campaign(description=f"Read full rules: {GDOC_URL}")
        db.save_campaign(conn, camp, status="open")

        getter, _ = _strict_gdoc_get(html)
        stored = rulelinks.refresh(conn, camp, NOW, get=getter, force=True)
        assert stored[GDOC_URL]["status"] == "unreadable"
        assert GDOC_URL in rulelinks.unread(conn, camp, entries=stored)
    finally:
        conn.close()


@pytest.mark.parametrize(
    "body_len,should_read",
    [
        (79, False),
        (80, True),
        (81, True),
    ],
)
def test_cb7_google_doc_exact_threshold_79_80_81_chars_below_title(tmp_path, body_len, should_read):
    assert fetch.NOTION_STRICT_MEDIA_MIN_TEXT == 80
    conn = _fresh_conn(tmp_path, f"gdoc-{body_len}")
    try:
        body = _make_body_of_exact_length(body_len)
        html = _gdoc_html(title="Campaign Guidelines Document", body_text=body, with_img=True)
        camp = _clipster_campaign(description=f"Read full rules: {GDOC_URL}")
        db.save_campaign(conn, camp, status="open")

        getter, _ = _strict_gdoc_get(html)
        stored = rulelinks.refresh(conn, camp, NOW, get=getter, force=True)
        entry = stored[GDOC_URL]
        if should_read:
            assert entry["status"] == "ok", f"Expected {body_len} body chars to be read; got {entry!r}"
            assert body in entry["text"]
        else:
            assert entry["status"] == "unreadable", f"Expected {body_len} body chars to be unreadable; got {entry!r}"
    finally:
        conn.close()


@pytest.mark.parametrize("media_kw", [{"with_video": True}, {"with_iframe": True}])
def test_cb7_google_doc_with_embedded_video_or_iframe_gives_nothing(tmp_path, media_kw):
    conn = _fresh_conn(tmp_path, "gdoc-media")
    try:
        long_body = (
            "Clip the best moments from the podcast, keep captions crisp and legible, "
            "do not use misleading clickbait, include the required hashtags on every upload, "
            "and keep total duration between twenty and forty five seconds for vertical feeds."
        )
        html = _gdoc_html(title="Video Embedded Brief", body_text=long_body, **media_kw)
        camp = _clipster_campaign(description=f"Read full rules: {GDOC_URL}")
        db.save_campaign(conn, camp, status="open")

        getter, _ = _strict_gdoc_get(html)
        stored = rulelinks.refresh(conn, camp, NOW, get=getter, force=True)
        assert stored[GDOC_URL]["status"] == "unreadable"
        assert GDOC_URL in rulelinks.unread(conn, camp, entries=stored)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. Other web pages with a picture keep the old strict behaviour
# ---------------------------------------------------------------------------


def test_cb7_other_web_page_with_picture_keeps_strict_rejection_while_text_only_passes(tmp_path):
    body = (
        "Creator clipping rules for this campaign: keep clips between 15 and 45 seconds, "
        "add clear mobile captions, include the required campaign hashtag on every post, "
        "and avoid reuploading raw unedited footage without commentary or visual pacing."
    )
    plain_html = f"<!DOCTYPE html><html><body><h1>Rules</h1><p>{body}</p></body></html>"
    img_html = (
        f"<!DOCTYPE html><html><body><h1>Rules</h1>"
        f'<img src="https://reachclipping.com/banner.png" alt="banner">'
        f"<p>{body}</p></body></html>"
    )

    conn1 = _fresh_conn(tmp_path, "web-plain")
    conn2 = _fresh_conn(tmp_path, "web-img")
    try:
        camp = _clipster_campaign(description=f"Read full rules: {PLAIN_WEB_URL}")
        db.save_campaign(conn1, camp, status="open")
        db.save_campaign(conn2, camp, status="open")

        def _get_plain(url: str) -> tuple[int, str]:
            return (200, GENERAL_RULES_HTML) if "clipster.com" in url else (200, plain_html)

        def _get_img(url: str) -> tuple[int, str]:
            return (200, GENERAL_RULES_HTML) if "clipster.com" in url else (200, img_html)

        s_plain = rulelinks.refresh(conn1, camp, NOW, get=_get_plain, force=True)
        assert s_plain[PLAIN_WEB_URL]["status"] == "ok"
        assert body in s_plain[PLAIN_WEB_URL]["text"]

        s_img = rulelinks.refresh(conn2, camp, NOW, get=_get_img, force=True)
        assert s_img[PLAIN_WEB_URL]["status"] == "unreadable"
    finally:
        conn1.close()
        conn2.close()


# ---------------------------------------------------------------------------
# 3. Notion pages: child pages, tables, >5 children, cycles, failed child,
#    illustrative media threshold, and opaque blocks (embed/pdf/file/audio/drive)
# ---------------------------------------------------------------------------


def test_cb7_notion_reads_child_pages_and_tables(tmp_path, monkeypatch):
    root_id = _uuid_for(1)
    child_id = _uuid_for(2)
    table_id = _uuid_for(3)
    row1_id = _uuid_for(4)
    row2_id = _uuid_for(5)
    intro_id = _uuid_for(6)
    child_text_id = _uuid_for(7)

    pages = {
        root_id: _notion_page_response(
            root_id,
            "Root Campaign Rules",
            {
                intro_id: _notion_block(
                    intro_id,
                    "text",
                    title=[["Follow all caption and pacing rules below carefully for every clip."]],
                ),
                table_id: _notion_block(
                    table_id,
                    "table",
                    content=[row1_id, row2_id],
                    format_dict={"table_block_column_order": ["colA", "colB"]},
                ),
                row1_id: _notion_block(
                    row1_id,
                    "table_row",
                    properties={"colA": [["Platform"]], "colB": [["Minimum Length"]]},
                ),
                row2_id: _notion_block(
                    row2_id,
                    "table_row",
                    properties={"colA": [["Instagram Reels"]], "colB": [["20 seconds"]]},
                ),
                child_id: _notion_block(child_id, "page", title=[["Subpage Extra Rules"]]),
            },
            [intro_id, table_id, child_id],
        ),
        child_id: _notion_page_response(
            child_id,
            "Subpage Extra Rules",
            {
                child_text_id: _notion_block(
                    child_text_id,
                    "text",
                    title=[["Always mention @creatorpodcast in the final uploaded caption."]],
                ),
            },
            [child_text_id],
        ),
    }

    def _post(_endpoint: str, body: dict[str, Any]) -> dict[str, Any]:
        return pages[body["pageId"]]

    url = _notion_url(root_id)
    text = fetch.notion_text(url, post=_post, strict=True)
    assert "Root Campaign Rules" in text
    assert "Instagram Reels" in text
    assert "20 seconds" in text
    assert "Always mention @creatorpodcast" in text

    monkeypatch.setattr(fetch, "_notion_post", _post)
    conn = _fresh_conn(tmp_path, "notion-ok")
    try:
        camp = _clipster_campaign(description=f"Notion rules: {url}")
        db.save_campaign(conn, camp, status="open")
        stored = rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        assert stored[url]["status"] == "ok"
        assert "Instagram Reels" in stored[url]["text"]
        assert "@creatorpodcast" in stored[url]["text"]
    finally:
        conn.close()


def test_cb7_notion_five_children_succeed_and_six_children_fail_strict(tmp_path, monkeypatch):
    assert fetch.NOTION_MAX_CHILD_PAGES == 5

    def _build_tree(n_children: int):
        root_id = _uuid_for(100)
        blocks: dict[str, dict[str, Any]] = {}
        content_ids: list[str] = []
        pages: dict[str, dict[str, Any]] = {}
        intro_id = _uuid_for(199)
        blocks[intro_id] = _notion_block(
            intro_id,
            "text",
            title=[["Main campaign instructions covering editing quality, captions, hashtags, and delivery requirements."]],
        )
        content_ids.append(intro_id)
        for i in range(1, n_children + 1):
            cid = _uuid_for(100 + i)
            tid = _uuid_for(200 + i)
            blocks[cid] = _notion_block(cid, "page", title=[[f"Child Rule {i}"]])
            content_ids.append(cid)
            pages[cid] = _notion_page_response(
                cid,
                f"Child Rule {i}",
                {tid: _notion_block(tid, "text", title=[[f"Child section {i} rule details for clippers."]])},
                [tid],
            )
        pages[root_id] = _notion_page_response(root_id, "Root Rules", blocks, content_ids)
        return root_id, pages

    root5, pages5 = _build_tree(5)
    calls5: list[str] = []

    def _post5(_ep: str, body: dict[str, Any]) -> dict[str, Any]:
        calls5.append(body["pageId"])
        return pages5[body["pageId"]]

    txt5 = fetch.notion_text(_notion_url(root5), post=_post5, strict=True)
    assert "Child section 5 rule details" in txt5
    assert len(calls5) == 6

    root6, pages6 = _build_tree(6)
    calls6: list[str] = []

    def _post6(_ep: str, body: dict[str, Any]) -> dict[str, Any]:
        calls6.append(body["pageId"])
        return pages6[body["pageId"]]

    url6 = _notion_url(root6)
    assert fetch.notion_text(url6, post=_post6, strict=True) == ""
    assert len(calls6) <= 6

    monkeypatch.setattr(fetch, "_notion_post", _post6)
    conn = _fresh_conn(tmp_path, "notion-6")
    try:
        camp = _clipster_campaign(description=f"Notion rules: {url6}")
        db.save_campaign(conn, camp, status="open")
        stored = rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        assert stored[url6]["status"] == "unreadable"
    finally:
        conn.close()


def test_cb7_notion_cycle_returns_empty_and_unreadable(tmp_path, monkeypatch):
    root_id = _uuid_for(300)
    child_a = _uuid_for(301)
    child_b = _uuid_for(302)
    t_root = _uuid_for(310)
    t_a = _uuid_for(311)
    t_b = _uuid_for(312)

    pages = {
        root_id: _notion_page_response(
            root_id,
            "Root Cycle",
            {
                t_root: _notion_block(t_root, "text", title=[["Root text that is long enough to look like a real brief document."]]),
                child_a: _notion_block(child_a, "page", title=[["Child A"]]),
            },
            [t_root, child_a],
        ),
        child_a: _notion_page_response(
            child_a,
            "Child A",
            {
                t_a: _notion_block(t_a, "text", title=[["Child A links onward to Child B."]]),
                child_b: _notion_block(child_b, "page", title=[["Child B"]]),
            },
            [t_a, child_b],
        ),
        child_b: _notion_page_response(
            child_b,
            "Child B",
            {
                t_b: _notion_block(t_b, "text", title=[["Child B loops back to Child A."]]),
                child_a: _notion_block(child_a, "page", title=[["Back to Child A"]]),
            },
            [t_b, child_a],
        ),
    }

    calls: list[str] = []

    def _post(_ep: str, body: dict[str, Any]) -> dict[str, Any]:
        calls.append(body["pageId"])
        assert len(calls) <= 20, "Cycle detection failed to terminate"
        return pages[body["pageId"]]

    url = _notion_url(root_id)
    assert fetch.notion_text(url, post=_post, strict=True) == ""

    monkeypatch.setattr(fetch, "_notion_post", _post)
    conn = _fresh_conn(tmp_path, "notion-cycle")
    try:
        camp = _clipster_campaign(description=f"Notion rules: {url}")
        db.save_campaign(conn, camp, status="open")
        stored = rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        assert stored[url]["status"] == "unreadable"
    finally:
        conn.close()


def test_cb7_notion_failed_child_load_returns_empty_and_unreadable(tmp_path, monkeypatch):
    root_id = _uuid_for(400)
    child_ok = _uuid_for(401)
    child_bad = _uuid_for(402)
    t_root = _uuid_for(410)
    t_ok = _uuid_for(411)

    pages = {
        root_id: _notion_page_response(
            root_id,
            "Root With Broken Child",
            {
                t_root: _notion_block(t_root, "text", title=[["Full instructions for clippers participating in this campaign."]]),
                child_ok: _notion_block(child_ok, "page", title=[["Good Child"]]),
                child_bad: _notion_block(child_bad, "page", title=[["Broken Child"]]),
            },
            [t_root, child_ok, child_bad],
        ),
        child_ok: _notion_page_response(
            child_ok,
            "Good Child",
            {t_ok: _notion_block(t_ok, "text", title=[["Good child page loaded fine."]])},
            [t_ok],
        ),
    }

    def _post(_ep: str, body: dict[str, Any]) -> dict[str, Any]:
        pid = body["pageId"]
        if pid == child_bad:
            raise httpx.HTTPError("simulated 500 on child page")
        return pages[pid]

    url = _notion_url(root_id)
    assert fetch.notion_text(url, post=_post, strict=True) == ""

    monkeypatch.setattr(fetch, "_notion_post", _post)
    conn = _fresh_conn(tmp_path, "notion-fail-child")
    try:
        camp = _clipster_campaign(description=f"Notion rules: {url}")
        db.save_campaign(conn, camp, status="open")
        stored = rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        assert stored[url]["status"] == "unreadable"
    finally:
        conn.close()


@pytest.mark.parametrize("media_type", ["image", "video"])
@pytest.mark.parametrize("body_len,should_read", [(79, False), (80, True), (81, True)])
def test_cb7_notion_image_and_video_block_threshold_79_80_81(media_type, body_len, should_read):
    root_id = _uuid_for(500 + body_len)
    media_id = _uuid_for(600 + body_len)
    text_id = _uuid_for(700 + body_len)
    body = _make_body_of_exact_length(body_len)

    resp = _notion_page_response(
        root_id,
        "Notion Media Threshold Brief",
        {
            media_id: _notion_block(media_id, media_type),
            text_id: _notion_block(text_id, "text", title=[[body]]),
        },
        [media_id, text_id],
    )

    txt = fetch.notion_text(_notion_url(root_id), post=lambda _ep, _b: resp, strict=True)
    if should_read:
        assert body in txt
    else:
        assert txt == ""


@pytest.mark.parametrize("opaque_type", ["embed", "pdf", "file", "audio", "collection_view", "drive"])
def test_cb7_notion_opaque_blocks_stay_unreadable_even_with_long_text(tmp_path, monkeypatch, opaque_type):
    """CB7 ruling: opaque blocks (embed, pdf, file, audio, collection_view, drive) stay unreadable even at >= 80 chars."""
    root_id = _uuid_for(599)
    opaque_id = _uuid_for(699)
    text_id = _uuid_for(799)
    body = _make_body_of_exact_length(160)

    resp = _notion_page_response(
        root_id,
        "Notion Opaque Block Brief",
        {
            opaque_id: _notion_block(opaque_id, opaque_type),
            text_id: _notion_block(text_id, "text", title=[[body]]),
        },
        [opaque_id, text_id],
    )
    url = _notion_url(root_id)
    assert fetch.notion_text(url, post=lambda _ep, _b: resp, strict=True) == ""

    if opaque_type == "embed":
        monkeypatch.setattr(fetch, "_notion_post", lambda _ep, _b: resp)
        conn = _fresh_conn(tmp_path, "notion-embed")
        try:
            camp = _clipster_campaign(description=f"Notion rules: {url}")
            db.save_campaign(conn, camp, status="open")
            stored = rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
            assert stored[url]["status"] == "unreadable"
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 4. Frame.io folders: downloads off, embedded rule files, pictures only
# ---------------------------------------------------------------------------


def test_cb7_frameio_downloads_off_lists_when_allowed_and_blocks_when_required(tmp_path, monkeypatch):
    transport, _ = _frameio_gql_transport(
        downloading_enabled=False,
        folders={
            None: [
                _frameio_video_node("vid-1", "Episode_01.mp4", download_url=None),
                _frameio_file_node("doc-1", "Rules.txt", download_url=None),
            ]
        },
    )
    with _REAL_HTTPX_CLIENT(transport=transport) as client:
        listed = fetch.list_frameio_share(FRAMEIO_SHARE_URL, require_downloads=False, client=client)
        assert listed["downloading_enabled"] is False
        assert [e.name for e in listed["entries"]] == ["Episode_01.mp4", "Rules.txt"]

        with pytest.raises(RuntimeError):
            fetch.list_frameio_share(FRAMEIO_SHARE_URL, require_downloads=True, client=client)

    monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: _REAL_HTTPX_CLIENT(transport=transport))
    monkeypatch.setattr(rulelinks, "public_client", lambda timeout=15.0: _REAL_HTTPX_CLIENT(transport=transport))
    conn = _fresh_conn(tmp_path, "fio-nodl")
    try:
        camp = _clipster_campaign(
            description=f"Footage and rules: {FRAMEIO_SHARE_URL}",
            asset_links=[{"url": FRAMEIO_SHARE_URL}],
        )
        db.save_campaign(conn, camp, status="open")
        stored = rulelinks.refresh(conn, camp, NOW, force=True)
        assert stored[FRAMEIO_SHARE_URL]["status"] == "unreadable"
    finally:
        conn.close()


def test_cb7_frameio_embedded_rule_file_is_read(tmp_path, monkeypatch):
    rule_dl = "https://cdn.frame.io/files/campaign-rules.txt"
    rule_bytes = (
        b"Campaign Rules for Clipping:\n"
        b"1. Keep clips between 20 and 45 seconds with clean captions and hooks.\n"
        b"2. Mention @officialcreator in the description and include #ad on every upload.\n"
        b"3. Never upload raw unedited clips; add dynamic pacing and visual variety.\n"
    )
    transport, _ = _frameio_gql_transport(
        downloading_enabled=True,
        folders={
            None: [
                _frameio_video_node("vid-1", "Main_Interview.mp4", download_url="https://cdn.frame.io/v/1.mp4"),
                _frameio_file_node(
                    "doc-1",
                    "Campaign_Rules.txt",
                    typename="DocumentAsset",
                    mime="text/plain",
                    download_url=rule_dl,
                    filesize=len(rule_bytes),
                ),
            ]
        },
        downloads={rule_dl: (200, "text/plain; charset=utf-8", rule_bytes)},
    )
    monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: _REAL_HTTPX_CLIENT(transport=transport))
    monkeypatch.setattr(rulelinks, "public_client", lambda timeout=15.0: _REAL_HTTPX_CLIENT(transport=transport))

    conn = _fresh_conn(tmp_path, "fio-rules")
    try:
        camp = _clipster_campaign(
            description=f"Get footage and rules here: {FRAMEIO_SHARE_URL}",
            asset_links=[{"url": FRAMEIO_SHARE_URL}],
        )
        db.save_campaign(conn, camp, status="open")

        stored = rulelinks.refresh(conn, camp, NOW, force=True)
        assert stored[FRAMEIO_SHARE_URL]["status"] == "ok"
        combined = rulelinks.text(conn, camp, entries=stored)
        assert "@officialcreator" in combined
        assert "Keep clips between 20 and 45 seconds" in combined
        assert rulelinks.footage_problem(conn, camp, entries=stored) is None
    finally:
        conn.close()


def test_cb7_frameio_pictures_only_folder_refused_by_footage_problem(tmp_path, monkeypatch):
    transport, _ = _frameio_gql_transport(
        downloading_enabled=True,
        folders={
            None: [
                _frameio_image_node("img-1", "poster_01.png", download_url="https://cdn.frame.io/i/1.png"),
                _frameio_image_node("img-2", "poster_02.jpg", download_url="https://cdn.frame.io/i/2.jpg"),
            ]
        },
    )
    monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: _REAL_HTTPX_CLIENT(transport=transport))
    monkeypatch.setattr(rulelinks, "public_client", lambda timeout=15.0: _REAL_HTTPX_CLIENT(transport=transport))

    conn = _fresh_conn(tmp_path, "fio-pics")
    try:
        camp = _clipster_campaign(
            title="Promo Art Folder",
            description=f"Assets folder: {FRAMEIO_SHARE_URL}",
            asset_links=[{"url": FRAMEIO_SHARE_URL}],
        )
        db.save_campaign(conn, camp, status="open")

        stored = rulelinks.refresh(conn, camp, NOW, force=True)
        problem = rulelinks.footage_problem(conn, camp, entries=stored)
        assert problem is not None, f"Pictures-only Frame.io share must report a footage problem; stored={stored!r}"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. CB8: Follower, subscriber, and account-age floors in Clipster prose
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "idx,tag,desc",
    [
        (
            1,
            "min_followers_sentence",
            "Podcast Highlights Wave 2.\n"
            "Clip 20 to 45 second vertical highlights from the weekly founder interview and burn clear captions.\n"
            "Minimum 1,000 followers.\n"
            "Payout rate is $3.00 per 1,000 verified views on Instagram Reels and YouTube Shorts.",
        ),
        (
            2,
            "plus_followers",
            "Creator Documentary Clipping.\n"
            "Deliver punchy edits with strong hooks in the first two seconds.\n"
            "1,000+ followers to participate.\n"
            "Use clear captions inside the safe zone.",
        ),
        (
            3,
            "min_subscribers",
            "Tech Review Shorts Campaign.\n"
            "Cut the best hardware comparisons into 30 second Shorts with legible mobile captions.\n"
            "Minimum 500 subscribers.\n"
            "Include #techreview in your caption.",
        ),
        (
            4,
            "min_account_age_days",
            "Comedy Podcast Clips.\n"
            "Clip the funniest crowd-work moments and add bold centered captions.\n"
            "Minimum account age 30 days.\n"
            "Standard Clipster payout terms apply.",
        ),
    ],
)
def test_cb8_clipster_complete_brief_prose_floor_refused_as_account_minimum(tmp_path, idx, tag, desc):
    from autoclip import compliance

    from autoclip.config import Account

    expected_floors = {
        "min_followers_sentence": 1000,
        "plus_followers": 1000,
        "min_subscribers": 500,
    }
    acct = Account(id="ig_cb8", platform="instagram", niche="general", handle="ig_cb8", profile_dir=tmp_path / "ig_cb8")
    cfg, conn = _fresh_env(tmp_path, f"cb8-refuse-{tag}")
    try:
        camp = _clipster_campaign(
            uuid=f"cb800000-1111-4000-8000-{idx:012x}",
            title=f"Podcast Wave {idx}",
            description=desc,
        )
        db.save_campaign(conn, camp, status="open")
        rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)

        unmet = requirements.unmet(camp)
        if tag == "min_account_age_days":
            assert "account_minimum" in unmet, f"CB8 expected account_minimum for {tag}; got {unmet}"
            blk = loop.campaign_block(conn, camp, NOW, cfg)
            assert blk is not None and "account_minimum" in blk, f"CB8 campaign_block missed {tag}: {blk!r}"
            scored = scoring.score(camp, cfg, now=NOW)
            gates = scored.score_factors.get("gate_reasons", [])
            assert scored.score == 0.0
            assert any("account_minimum" in g for g in gates), f"CB8 scoring missed {tag}: {gates}"
        else:
            floor = expected_floors[tag]
            assert "account_minimum" not in unmet, f"CR12: follower floor must not produce account_minimum: {unmet}"
            assert requirements.follower_floor(camp.brief_text) == floor
            assert loop.campaign_block(conn, camp, NOW, cfg) is None
            scored = scoring.score(camp, cfg, now=NOW)
            assert scored.score > 0.0
            assert f"min_followers_unmet:{floor - 1}<{floor}" in compliance.check_campaign_for_account(
                camp, acct, follower_count=floor - 1
            )
            assert not any(
                r.startswith("min_followers_unmet:")
                for r in compliance.check_campaign_for_account(camp, acct, follower_count=floor)
            )
    finally:
        conn.close()


def test_cb8_clipster_prose_floor_in_linked_rule_page_refused_as_account_minimum(tmp_path):
    from autoclip import compliance

    cfg, conn = _fresh_env(tmp_path, "cb8-linked-floor")
    try:
        rules_url = "https://reachclipping.com/ClipsterFloorRules"
        desc = (
            "Weekly Sports Documentary Clipping.\n"
            "Cut 20 to 45 second highlights with clear captions and strong opening hooks.\n"
            f"Read full campaign rules at {rules_url}."
        )
        rules_html = (
            "<!DOCTYPE html><html><body><h1>Campaign Handbook</h1><p>"
            "Clip the best interviews from our documentary series and keep videos between 20 and 45 seconds. "
            "Add clean mobile captions inside the safe zone and include #sportsdoc on every post. "
            "Account eligibility: Minimum 2,500 followers on Instagram or YouTube to submit clips."
            "</p></body></html>"
        )
        camp = _clipster_campaign(
            uuid="cb800000-aaaa-4bbb-8ccc-000000000010",
            title="Sports Documentary Clipping",
            description=desc,
        )
        db.save_campaign(conn, camp, status="open")

        def _get(url: str) -> tuple[int, str]:
            return (200, GENERAL_RULES_HTML) if "clipster.com" in url else (200, rules_html)

        stored = rulelinks.refresh(conn, camp, NOW, get=_get, force=True)
        assert stored[rules_url]["status"] == "ok", stored

        # CR12: follower floor on linked rule page does not block the campaign; it refuses only accounts below 2,500.
        assert loop.campaign_block(conn, camp, NOW, cfg) is None
        from autoclip.config import Account

        rtext = rulelinks.text(conn, camp)
        assert requirements.follower_floor(rtext) == 2500
        acct = Account(id="ig_cb8", platform="instagram", niche="general", handle="ig_cb8", profile_dir=tmp_path / "ig_cb8")
        assert "min_followers_unmet:2499<2500" in compliance.check_campaign_for_account(
            camp, acct, follower_count=2499, conn=conn, rules_text=rtext
        )
        assert not any(
            r.startswith("min_followers_unmet:")
            for r in compliance.check_campaign_for_account(camp, acct, follower_count=2500, conn=conn, rules_text=rtext)
        )

        # Account-age demand on a linked rule page still blocks the whole campaign as account_minimum.
        age_url = "https://reachclipping.com/ClipsterAgeRules"
        age_html = (
            "<!DOCTYPE html><html><body><h1>Campaign Handbook</h1><p>"
            "Clip the best interviews from our documentary series and keep videos between 20 and 45 seconds. "
            "Add clean mobile captions inside the safe zone and include #sportsdoc on every post. "
            "Account eligibility: Account must be at least 30 days old to submit clips."
            "</p></body></html>"
        )
        camp_age = _clipster_campaign(
            uuid="cb800000-aaaa-4bbb-8ccc-00000000001a",
            title="Sports Documentary Age Clipping",
            description=f"Weekly Sports Documentary Clipping.\nRead full campaign rules at {age_url}.",
        )
        db.save_campaign(conn, camp_age, status="open")
        rulelinks.refresh(
            conn,
            camp_age,
            NOW,
            get=lambda u: (200, GENERAL_RULES_HTML) if "clipster.com" in u else (200, age_html),
            force=True,
        )
        blk_age = loop.campaign_block(conn, camp_age, NOW, cfg)
        assert blk_age is not None and "account_minimum" in blk_age, blk_age
    finally:
        conn.close()


@pytest.mark.parametrize(
    "idx,tag,desc",
    [
        (
            11,
            "no_minimum_followers",
            "Creator Interview Clipping.\n"
            "Cut 20 to 45 second clips from the weekly show and add bold readable captions.\n"
            "No minimum followers.\n"
            "Brand new clipping accounts are welcome to join.",
        ),
        (
            12,
            "no_follower_or_age_minimum",
            "Indie Film Podcast Campaign.\n"
            "Edit engaging vertical highlights with strong hooks and tight pacing.\n"
            "There is no follower minimum or minimum account age.\n"
            "Payout is $3.00 per 1,000 verified views.",
        ),
        (
            13,
            "zero_followers_welcome",
            "Startup Founder Stories.\n"
            "Share the sharpest startup lessons in 15 to 45 second Reels and Shorts.\n"
            "Open to accounts with 0 followers and channels started this week.\n"
            "Keep captions clean and easy to read on phones.",
        ),
        (
            14,
            "view_and_duration_minimums_only",
            "Daily Tech News Clipping.\n"
            "Minimum 15 seconds clip duration and minimum 1,000 views for payout.\n"
            "No minimum followers.\n"
            "Budget is $10,000 total across Instagram Reels and YouTube Shorts.",
        ),
    ],
)
def test_cb8_clipster_complete_brief_with_no_minimum_or_near_misses_stays_allowed(tmp_path, idx, tag, desc):
    cfg, conn = _fresh_env(tmp_path, f"cb8-allow-{tag}")
    try:
        camp = _clipster_campaign(
            uuid=f"cb800000-2222-4000-8000-{idx:012x}",
            title=f"Open Podcast Wave {idx}",
            description=desc,
        )
        db.save_campaign(conn, camp, status="open")
        rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)

        unmet = requirements.unmet(camp)
        assert "account_minimum" not in unmet, f"CB8 false positive on {tag}: {unmet}"

        blk = loop.campaign_block(conn, camp, NOW, cfg)
        assert blk is None, f"CB8 campaign_block falsely blocked {tag}: {blk!r}"

        scored = scoring.score(camp, cfg, now=NOW)
        gates = scored.score_factors.get("gate_reasons", [])
        assert not any("account_minimum" in g for g in gates), f"CB8 scoring false positive on {tag}: {gates}"
        assert scored.score > 0.0
    finally:
        conn.close()


def test_cb8_must_have_at_least_followers_refused_as_account_minimum_not_needs_a_look(tmp_path):
    from autoclip import compliance

    cfg, conn = _fresh_env(tmp_path, "cb8-musthave")
    try:
        camp = _clipster_campaign(
            uuid="cb800000-3333-4000-8000-000000000001",
            title="Documentary Highlights",
            description=(
                "Weekly Founder Documentary Wave 4.\n"
                "Cut 20 to 45 second vertical highlights with crisp mobile captions.\n"
                "Accounts must have at least 5,000 followers.\n"
                "Payout is $3.00 per 1,000 verified views on Reels and Shorts."
            ),
        )
        db.save_campaign(conn, camp, status="open")
        rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        blk = loop.campaign_block(conn, camp, NOW, cfg)
        assert blk is None, f"CR12: follower floor must not hold campaign as Needs a look or account_minimum; got {blk!r}"
        from autoclip.config import Account

        assert requirements.follower_floor(camp.brief_text) == 5000
        acct = Account(id="ig_cb8", platform="instagram", niche="general", handle="ig_cb8", profile_dir=tmp_path / "ig_cb8")
        assert "min_followers_unmet:4999<5000" in compliance.check_campaign_for_account(camp, acct, follower_count=4999)
        assert not any(
            r.startswith("min_followers_unmet:")
            for r in compliance.check_campaign_for_account(camp, acct, follower_count=5000)
        )

        # Account-age demand still answers requirements: account_minimum, not Needs a look.
        camp_age = _clipster_campaign(
            uuid="cb800000-3333-4000-8000-00000000000a",
            title="Documentary Highlights Age",
            description=(
                "Weekly Founder Documentary Wave 4.\n"
                "Cut 20 to 45 second vertical highlights with crisp mobile captions.\n"
                "Accounts must be at least 30 days old.\n"
                "Payout is $3.00 per 1,000 verified views on Reels and Shorts."
            ),
        )
        db.save_campaign(conn, camp_age, status="open")
        rulelinks.refresh(conn, camp_age, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        assert loop.campaign_block(conn, camp_age, NOW, cfg) == "requirements: account_minimum"
    finally:
        conn.close()


def test_cb8_no_minimum_followers_required_stays_allowed_in_campaign_block(tmp_path):
    cfg, conn = _fresh_env(tmp_path, "cb8-nominreq")
    try:
        camp = _clipster_campaign(
            uuid="cb800000-3333-4000-8000-000000000002",
            title="Open Creator Highlights",
            description=(
                "Creator Podcast Clipping Wave 6.\n"
                "Clip the best 20 to 45 second founder stories and add readable mobile captions.\n"
                "No minimum followers required.\n"
                "Tag @creatorpod and keep captions inside the vertical safe area."
            ),
        )
        db.save_campaign(conn, camp, status="open")
        rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        assert loop.campaign_block(conn, camp, NOW, cfg) is None
    finally:
        conn.close()


def test_cb8_near_miss_floor_next_to_owner_judgment_line_answers_account_minimum(tmp_path):
    """A follower floor alongside a line only the owner can judge answers 'requirements: account_minimum'."""
    cfg, conn = _fresh_env(tmp_path, "cb8-nm-owner")
    try:
        owner_only_line = "Only post clips that genuinely match the host's dry deadpan comedic taste and approval."

        # Control: without the floor, the owner-judgment line holds the campaign with 'Needs a look'.
        ctrl = _clipster_campaign(
            uuid="cb800000-3333-4000-8000-000000000011",
            title="Deadpan Comedy Podcast",
            description="Clip 20 to 45 second vertical highlights with clean captions.",
            guidelines=[owner_only_line],
        )
        db.save_campaign(conn, ctrl, status="open")
        rulelinks.refresh(conn, ctrl, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        ctrl_blk = loop.campaign_block(conn, ctrl, NOW, cfg)
        assert ctrl_blk is not None and "Needs a look" in ctrl_blk, f"Expected owner-judgment hold; got {ctrl_blk!r}"

        from autoclip import compliance

        # With an account-age floor next to that owner-judgment line, campaign_block answers requirements: account_minimum.
        camp_age = _clipster_campaign(
            uuid="cb800000-3333-4000-8000-000000000012",
            title="Deadpan Comedy Podcast",
            description=(
                "Clip 20 to 45 second vertical highlights with clean captions.\n"
                "Accounts must be at least 30 days old to submit clips."
            ),
            guidelines=[owner_only_line],
        )
        db.save_campaign(conn, camp_age, status="open")
        rulelinks.refresh(conn, camp_age, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        assert loop.campaign_block(conn, camp_age, NOW, cfg) == "requirements: account_minimum"

        # With a follower floor next to that owner-judgment line, the floor filters per account and the owner line stays Needs a look.
        camp = _clipster_campaign(
            uuid="cb800000-3333-4000-8000-00000000001f",
            title="Deadpan Comedy Podcast Followers",
            description=(
                "Clip 20 to 45 second vertical highlights with clean captions.\n"
                "Accounts must have at least 2,500 followers to submit clips."
            ),
            guidelines=[owner_only_line],
        )
        db.save_campaign(conn, camp, status="open")
        rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        blk = loop.campaign_block(conn, camp, NOW, cfg)
        assert blk is not None and "Needs a look" in blk, blk
        from autoclip.config import Account

        assert requirements.follower_floor(camp.brief_text) == 2500
        acct = Account(id="ig_cb8", platform="instagram", niche="general", handle="ig_cb8", profile_dir=tmp_path / "ig_cb8")
        assert "min_followers_unmet:2499<2500" in compliance.check_campaign_for_account(camp, acct, follower_count=2499)
        assert not any(
            r.startswith("min_followers_unmet:")
            for r in compliance.check_campaign_for_account(camp, acct, follower_count=2500)
        )
    finally:
        conn.close()


def test_cb8_near_miss_cannot_artwork_line_still_answers_with_cannot_line(tmp_path):
    """A Clipster brief with a fixed-artwork 'cannot' line still stops on that cannot line even next to a floor."""
    cfg, conn = _fresh_env(tmp_path, "cb8-nm-cannot")
    try:
        camp = _clipster_campaign(
            uuid="cb800000-3333-4000-8000-000000000013",
            title="Studio Branded Clips",
            description=(
                "Weekly Studio Podcast Highlights.\n"
                "Minimum 1,000 followers to participate.\n"
                "Keep clips between 20 and 45 seconds with clean captions."
            ),
            guidelines=[
                "Add our custom animated logo watermark and branded intro card to every clip.",
            ],
        )
        db.save_campaign(conn, camp, status="open")
        rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        blk = loop.campaign_block(conn, camp, NOW, cfg)
        assert blk is not None and blk.startswith("Clipster brief:"), (
            f"Expected fixed-artwork cannot stop to win; got {blk!r}"
        )
        assert "account_minimum" not in blk, blk
    finally:
        conn.close()


def test_cb8_near_miss_no_minimum_followers_with_real_floor_in_another_line_is_refused(tmp_path):
    """'No minimum followers required.' in one line does not excuse a real floor in another line."""
    from autoclip import compliance

    cfg, conn = _fresh_env(tmp_path, "cb8-nm-mixed-floor")
    try:
        camp = _clipster_campaign(
            uuid="cb800000-3333-4000-8000-000000000014",
            title="Tech Podcast Shorts",
            description=(
                "Weekly Hardware Teardown Clipping.\n"
                "No minimum followers required.\n"
                "YouTube channels must have at least 1,000 subscribers to submit clips.\n"
                "Keep clips 20 to 45 seconds with clean captions."
            ),
        )
        db.save_campaign(conn, camp, status="open")
        rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        assert "account_minimum" not in requirements.unmet(camp)
        assert loop.campaign_block(conn, camp, NOW, cfg) is None
        from autoclip.config import Account

        assert requirements.follower_floor(camp.brief_text) == 1000
        acct = Account(id="ig_cb8", platform="instagram", niche="general", handle="ig_cb8", profile_dir=tmp_path / "ig_cb8")
        assert "min_followers_unmet:999<1000" in compliance.check_campaign_for_account(camp, acct, follower_count=999)
        assert not any(
            r.startswith("min_followers_unmet:")
            for r in compliance.check_campaign_for_account(camp, acct, follower_count=1000)
        )

        # And a real account-age demand on another line still refuses the campaign.
        camp_age = _clipster_campaign(
            uuid="cb800000-3333-4000-8000-00000000001e",
            title="Tech Podcast Age Shorts",
            description=(
                "Weekly Hardware Teardown Clipping.\n"
                "No minimum followers required.\n"
                "Account must be at least 30 days old to submit clips.\n"
                "Keep clips 20 to 45 seconds with clean captions."
            ),
        )
        db.save_campaign(conn, camp_age, status="open")
        rulelinks.refresh(conn, camp_age, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        assert "account_minimum" in requirements.unmet(camp_age)
        assert loop.campaign_block(conn, camp_age, NOW, cfg) == "requirements: account_minimum"
    finally:
        conn.close()


def test_cb8_near_miss_no_subscribers_needed_stays_allowed(tmp_path):
    """A realistic whole brief saying 'No subscribers needed' stays allowed."""
    cfg, conn = _fresh_env(tmp_path, "cb8-nm-nosubs")
    try:
        camp = _clipster_campaign(
            uuid="cb800000-3333-4000-8000-000000000015",
            title="Creator Tech Shorts",
            description=(
                "Weekly Hardware & AI Podcast Clipping.\n"
                "Cut 20 to 45 second vertical highlights with legible mobile captions.\n"
                "No subscribers needed.\n"
                "Payout is $3.00 per 1,000 verified views on YouTube Shorts and Instagram Reels."
            ),
        )
        db.save_campaign(conn, camp, status="open")
        rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        assert "account_minimum" not in requirements.unmet(camp)
        assert loop.campaign_block(conn, camp, NOW, cfg) is None
        scored = scoring.score(camp, cfg, now=NOW)
        assert scored.score > 0.0
    finally:
        conn.close()


def test_cb8_near_miss_unreadable_or_incomplete_brief_says_so_first_before_floor(tmp_path):
    """A Clipster brief that could not be read fully reports that first, ahead of a prose floor."""
    cfg, conn = _fresh_env(tmp_path, "cb8-nm-unreadable")
    try:
        # Case A: unread/unreadable linked rule page alongside a prose floor
        unreadable_doc = "https://docs.google.com/document/d/1UnreadableFloorDoc/edit?usp=sharing"
        camp_link = _clipster_campaign(
            uuid="cb800000-3333-4000-8000-000000000016",
            title="Documentary Podcast Wave",
            description=(
                "Weekly Documentary Highlights.\n"
                "Minimum 1,000 followers to submit clips.\n"
                f"Full rules document: {unreadable_doc}"
            ),
        )
        db.save_campaign(conn, camp_link, status="open")
        shot_html = _gdoc_html(title="Screenshots Only", body_text="", with_img=True)
        getter, _ = _strict_gdoc_get(shot_html)
        rulelinks.refresh(conn, camp_link, NOW, get=getter, force=True)
        blk_link = loop.campaign_block(conn, camp_link, NOW, cfg)
        assert blk_link is not None and "Could not read" in blk_link, (
            f"Expected unreadable rule page message first; got {blk_link!r}"
        )

        # Case B: incomplete Clipster API record (missing guidelines/detail) alongside a prose floor
        raw_incomplete = {
            "id": "cb800000-3333-4000-8000-000000000017",
            "title": "Incomplete Brief Wave",
            "type": "CAMPAIGN_TYPE_CLIPPING",
            "status": "CAMPAIGN_STATUS_ACTIVE",
            "rate_per_one_thousand_views": 3.0,
            "minimum_views_for_earnings": 0,
            "max_earnings": 10000.0,
            "statistics": {"potential_earnings": 4000.0},
            "max_earnings_per_submission": 500.0,
            "is_application_only": False,
            "disable_dashboard_submissions": False,
            "description": "Minimum 2,000 followers to join this clipping wave.",
            "allowed_platforms": ["INSTAGRAM", "YOUTUBE_SHORTS"],
        }
        camp_inc = scout_clipster.campaign_from_api(raw_incomplete, NOW_ISO)
        db.save_campaign(conn, camp_inc, status="open")
        rulelinks.refresh(conn, camp_inc, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        blk_inc = loop.campaign_block(conn, camp_inc, NOW, cfg)
        assert blk_inc is not None and "Clipster brief:" in blk_inc and "account_minimum" not in blk_inc, (
            f"Expected incomplete brief message first; got {blk_inc!r}"
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 6. Property tests for rules CB7 and CB8 (Hypothesis, fixed seeds)
# ---------------------------------------------------------------------------


def test_cb7_property_media_threshold_and_child_page_cap(tmp_path):
    conn = _fresh_conn(tmp_path, "prop-shared")
    counter = {"i": 0}
    try:
        @seed(202612282)
        @settings(**PROP_SETTINGS)
        @given(
            body_len=st.integers(min_value=0, max_value=140),
            n_children=st.integers(min_value=0, max_value=7),
        )
        def _prop(body_len, n_children):
            counter["i"] += 1
            body = _make_body_of_exact_length(body_len)
            link_url = "https://drive.google.com/drive/folders/1PropFolderId001"
            html = _gdoc_html(
                title="Property Brief Title",
                body_text=body,
                links=[("Assets", link_url)] if body_len >= 80 else None,
                with_img=True,
            )
            camp = _clipster_campaign(
                uuid=f"cb700000-aaaa-4bbb-8ccc-{counter['i']:012x}",
                description=f"Read rules: {GDOC_URL}",
            )
            db.save_campaign(conn, camp, status="open")
            getter, _ = _strict_gdoc_get(html)
            stored = rulelinks.refresh(conn, camp, NOW, get=getter, force=True)
            entry = stored[GDOC_URL]
            if body_len < fetch.NOTION_STRICT_MEDIA_MIN_TEXT:
                assert entry["status"] == "unreadable"
            else:
                assert entry["status"] == "ok"
                assert body in entry["text"]
                assert link_url in entry["text"]

            root_id = _uuid_for(900)
            blocks: dict[str, dict[str, Any]] = {}
            content_ids: list[str] = []
            pages: dict[str, dict[str, Any]] = {}
            intro_id = _uuid_for(950)
            blocks[intro_id] = _notion_block(
                intro_id,
                "text",
                title=[["Campaign guidelines with enough written text to satisfy every strict reading rule cleanly."]],
            )
            content_ids.append(intro_id)
            for i in range(1, n_children + 1):
                cid = _uuid_for(900 + i)
                tid = _uuid_for(960 + i)
                blocks[cid] = _notion_block(cid, "page", title=[[f"Child {i}"]])
                content_ids.append(cid)
                pages[cid] = _notion_page_response(
                    cid,
                    f"Child {i}",
                    {tid: _notion_block(tid, "text", title=[[f"Child {i} instructions."]])},
                    [tid],
                )
            pages[root_id] = _notion_page_response(root_id, "Root Prop Rules", blocks, content_ids)

            notion_out = fetch.notion_text(_notion_url(root_id), post=lambda _ep, b: pages[b["pageId"]], strict=True)
            if n_children <= fetch.NOTION_MAX_CHILD_PAGES:
                assert "Campaign guidelines" in notion_out
                if n_children > 0:
                    assert f"Child {n_children} instructions." in notion_out
            else:
                assert notion_out == ""

        _prop()
    finally:
        conn.close()


def test_cb8_property_prose_floors_refused_and_no_minimum_allowed(tmp_path):
    cfg, conn = _fresh_env(tmp_path, "cb8-prop")
    counter = {"i": 0}
    try:
        @seed(202612288)
        @settings(**PROP_SETTINGS)
        @given(
            floor_clause=st.sampled_from(
                [
                    "Minimum 1,000 followers.",
                    "Minimum 5,000 followers.",
                    "1,000+ followers to participate.",
                    "Minimum 500 subscribers.",
                    "Minimum 2,000 subscribers.",
                    "Minimum account age 30 days.",
                    "Minimum account age 60 days.",
                ]
            ),
            no_floor_clause=st.sampled_from(
                [
                    "No minimum followers.",
                    "There is no follower minimum.",
                    "There is no follower minimum or minimum account age.",
                    "Minimum 1,000 views for payout. No minimum followers.",
                ]
            ),
        )
        def _prop(floor_clause, no_floor_clause):
            counter["i"] += 1
            from autoclip import compliance

            floor_map = {
                "Minimum 1,000 followers.": 1000,
                "Minimum 5,000 followers.": 5000,
                "1,000+ followers to participate.": 1000,
                "Minimum 500 subscribers.": 500,
                "Minimum 2,000 subscribers.": 2000,
            }
            bad_camp = _clipster_campaign(
                uuid=f"cb800000-4444-4000-8000-{counter['i']:012x}",
                title="Creator Podcast Clipping",
                description=(
                    "Clip 20 to 45 second highlights with clear mobile captions.\n"
                    f"{floor_clause}"
                ),
            )
            db.save_campaign(conn, bad_camp, status="open")
            rulelinks.refresh(conn, bad_camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
            if floor_clause in floor_map:
                floor = floor_map[floor_clause]
                assert "account_minimum" not in requirements.unmet(bad_camp)
                assert loop.campaign_block(conn, bad_camp, NOW, cfg) is None
                from autoclip.config import Account

                assert requirements.follower_floor(bad_camp.brief_text) == floor
                acct = Account(id="ig_cb8", platform="instagram", niche="general", handle="ig_cb8", profile_dir=tmp_path / "ig_cb8")
                assert f"min_followers_unmet:{floor - 1}<{floor}" in compliance.check_campaign_for_account(
                    bad_camp, acct, follower_count=floor - 1
                )
                assert not any(
                    r.startswith("min_followers_unmet:")
                    for r in compliance.check_campaign_for_account(bad_camp, acct, follower_count=floor)
                )
            else:
                assert "account_minimum" in requirements.unmet(bad_camp)
                blk = loop.campaign_block(conn, bad_camp, NOW, cfg)
                assert blk is not None and "account_minimum" in blk

            ok_camp = _clipster_campaign(
                uuid=f"cb800000-5555-4000-8000-{counter['i']:012x}",
                title="Creator Podcast Clipping",
                description=(
                    "Clip 20 to 45 second highlights with clear mobile captions.\n"
                    f"{no_floor_clause}"
                ),
            )
            db.save_campaign(conn, ok_camp, status="open")
            rulelinks.refresh(conn, ok_camp, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
            assert "account_minimum" not in requirements.unmet(ok_camp)
            assert requirements.follower_floor(ok_camp.brief_text) == 0
            assert loop.campaign_block(conn, ok_camp, NOW, cfg) is None

        _prop()
    finally:
        conn.close()


def test_cb8_reverse_orderings_floor_vs_no_minimum_owner_cannot_and_unreadable(tmp_path):
    """CB8 and CB7 precedence laws hold regardless of which line or link appears first."""
    cfg, conn = _fresh_env(tmp_path, "cb8-rev-orders")
    try:
        owner_line = "Only post clips that genuinely match the host's dry deadpan comedic taste and approval."
        cannot_line = "Add our custom animated logo watermark and branded intro card to every clip."
        floor_line = "Accounts must have at least 2,500 followers to submit clips."

        from autoclip import compliance

        from autoclip.config import Account

        age_line = "Accounts must be at least 30 days old to submit clips."
        acct = Account(id="ig_cb8", platform="instagram", niche="general", handle="ig_cb8", profile_dir=tmp_path / "ig_cb8")

        # 1. Real follower floor FIRST, 'No minimum followers required.' SECOND -> floor 1000 still applies per account;
        # real account-age floor FIRST -> still refuses the campaign as account_minimum.
        camp_floor_first = _clipster_campaign(
            uuid="cb800000-5555-4000-8000-000000000001",
            title="Podcast Wave Floor First",
            description=(
                "YouTube channels must have at least 1,000 subscribers to submit clips.\n"
                "No minimum followers required.\n"
                "Keep clips between 20 and 45 seconds with clean captions."
            ),
        )
        db.save_campaign(conn, camp_floor_first, status="open")
        rulelinks.refresh(conn, camp_floor_first, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        assert loop.campaign_block(conn, camp_floor_first, NOW, cfg) is None
        assert requirements.follower_floor(camp_floor_first.brief_text) == 1000
        assert "min_followers_unmet:999<1000" in compliance.check_campaign_for_account(
            camp_floor_first, acct, follower_count=999
        )
        assert not any(
            r.startswith("min_followers_unmet:")
            for r in compliance.check_campaign_for_account(camp_floor_first, acct, follower_count=1000)
        )
        camp_age_first = _clipster_campaign(
            uuid="cb800000-5555-4000-8000-000000000002",
            title="Podcast Wave Age First",
            description=(
                f"{age_line}\n"
                "No minimum followers required.\n"
                "Keep clips between 20 and 45 seconds with clean captions."
            ),
        )
        db.save_campaign(conn, camp_age_first, status="open")
        rulelinks.refresh(conn, camp_age_first, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
        assert loop.campaign_block(conn, camp_age_first, NOW, cfg) == "requirements: account_minimum"

        # 2. Age floor BEFORE/AFTER owner-judgment line -> both account_minimum;
        # follower floor BEFORE/AFTER owner-judgment line -> floor 2500 applies per account in both orders.
        for idx, gl in enumerate(([age_line, owner_line], [owner_line, age_line])):
            camp_own = _clipster_campaign(
                uuid=f"cb800000-5555-4000-8000-00000000001{idx}",
                title=f"Deadpan Podcast Order {idx}",
                description="Clip 20 to 45 second vertical highlights.",
                guidelines=gl,
            )
            db.save_campaign(conn, camp_own, status="open")
            rulelinks.refresh(conn, camp_own, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
            assert loop.campaign_block(conn, camp_own, NOW, cfg) == "requirements: account_minimum"
        for idx, gl in enumerate(([floor_line, owner_line], [owner_line, floor_line])):
            camp_own_f = _clipster_campaign(
                uuid=f"cb800000-5555-4000-8000-00000000011{idx}",
                title=f"Deadpan Podcast Floor Order {idx}",
                description="Clip 20 to 45 second vertical highlights.",
                guidelines=gl,
            )
            db.save_campaign(conn, camp_own_f, status="open")
            rulelinks.refresh(conn, camp_own_f, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
            assert requirements.follower_floor(camp_own_f.brief_text) == 2500
            assert "min_followers_unmet:2499<2500" in compliance.check_campaign_for_account(
                camp_own_f, acct, follower_count=2499
            )
            assert not any(
                r.startswith("min_followers_unmet:")
                for r in compliance.check_campaign_for_account(camp_own_f, acct, follower_count=2500)
            )

        # 3. Fixed-artwork 'cannot' BEFORE floor AND AFTER floor -> fixed-artwork stop wins in both orders.
        for idx, gl in enumerate(([cannot_line, floor_line], [floor_line, cannot_line])):
            camp_art = _clipster_campaign(
                uuid=f"cb800000-5555-4000-8000-00000000002{idx}",
                title=f"Branded Clips Order {idx}",
                description="Weekly studio highlights.",
                guidelines=gl,
            )
            db.save_campaign(conn, camp_art, status="open")
            rulelinks.refresh(conn, camp_art, NOW, get=lambda _u: (200, GENERAL_RULES_HTML), force=True)
            blk = loop.campaign_block(conn, camp_art, NOW, cfg)
            assert blk is not None and blk.startswith("Clipster brief:") and "account_minimum" not in blk, blk

        # 4. Unreadable rule link BEFORE floor AND AFTER floor -> unreadable reported first in both orders.
        bad_doc = "https://docs.google.com/document/d/1BadOrderDoc/edit?usp=sharing"
        good_doc = "https://docs.google.com/document/d/1GoodOrderDoc/edit?usp=sharing"
        bad_html = _gdoc_html(title="Images Only", body_text="", with_img=True)
        good_html = _gdoc_html(title="Clean Rules", body_text="Keep clips 20 to 45 seconds with clean captions.")

        def _multi_get(u: str):
            if "1BadOrderDoc" in u:
                return (200, bad_html)
            if "1GoodOrderDoc" in u:
                return (200, good_html)
            return (200, GENERAL_RULES_HTML)

        for idx, desc in enumerate(
            [
                f"Full rules: {bad_doc}\n{floor_line}",
                f"{floor_line}\nFull rules: {bad_doc}",
                f"Part 1: {good_doc}\nPart 2: {bad_doc}",
                f"Part 1: {bad_doc}\nPart 2: {good_doc}",
            ]
        ):
            camp_doc = _clipster_campaign(
                uuid=f"cb800000-5555-4000-8000-00000000003{idx}",
                title=f"Doc Order Wave {idx}",
                description=desc,
            )
            db.save_campaign(conn, camp_doc, status="open")
            rulelinks.refresh(conn, camp_doc, NOW, get=_multi_get, force=True)
            blk = loop.campaign_block(conn, camp_doc, NOW, cfg)
            assert blk is not None and "Could not read" in blk, f"idx={idx}: expected Could not read; got {blk!r}"
    finally:
        conn.close()
