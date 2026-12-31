"""Notion brief links kept at join time and expanded at fetch time (ROUND-SPEC.md sections 1 and 2, plus live OneState and Tyr).

Written from ROUND-SPEC.md and existing test helpers only. No real network:
  * Section 1 tests drive the real headless Chrome via tests/realbrowser.py against a fake contentrewards.com page
    served from request interception (every other host is aborted).
  * Section 2 and live end-to-end tests replace HTTP via fetch.HTTP_CLIENT_FACTORY (httpx.MockTransport) or the
    `post` argument of fetch.expand_notion.
"""
from __future__ import annotations

import html as htmllib
import json
import socket
import subprocess
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from autoclip import db, fetch
from conftest import make_campaign
from test_contentrewards_submit_form import CAMPAIGN_ID, CAMPAIGN_URL, Site

ONESTATE_BRIEF_URL = (
    "https://app.notion.com/p/ugcninja/"
    "OneState-Graphics-Update-brief-08-10-Virality-STATEUX52-40891845215180faaebcdfbd638c52b0"
)
ONESTATE_PAGE_ID = "40891845-2151-80fa-aebc-dfbd638c52b0"
ONESTATE_GAMEPLAY_ID = "1nW1OmYcwwuUcs6mpI5dSb7lzoRmqTagD"
ONESTATE_GAMEPLAY_URL = f"https://drive.google.com/drive/folders/{ONESTATE_GAMEPLAY_ID}"
ONESTATE_LOGO_ID = "1G9ul4PJDPKPD1p9doxYDW9kOvTgEQPwX"
ONESTATE_LOGO_URL = f"https://drive.google.com/drive/u/1/folders/{ONESTATE_LOGO_ID}"

TYR_BRIEF_URL = (
    "https://app.notion.com/p/"
    "Tyr-Clipping-Full-Rules-Brief-4288e33583238155a1d2f4c5e5c2fbe7?source=copy_link"
)
TYR_PAGE_ID = "4288e335-8323-8155-a1d2-f4c5e5c2fbe7"
TYR_LIBRARY_ID = "1ZxKrPaA7lV32xBk7HqQU7DvMfVhIDC5H"
TYR_LIBRARY_URL = f"https://drive.google.com/drive/folders/{TYR_LIBRARY_ID}"
TYR_EXAMPLES_ID = "1BqRmFTxtrI2PKNPyTPmRkBYWYtomp-1n"
TYR_EXAMPLES_URL = f"https://drive.google.com/drive/folders/{TYR_EXAMPLES_ID}?usp=sharing"

DRIVE_DIRECT_ID = "1DiReCtFiLe_Id9876"
DRIVE_DIRECT_URL = f"https://drive.google.com/file/d/{DRIVE_DIRECT_ID}/view?usp=sharing"
DRIVE_EXTRA_ID = "1ExTrAFiLe_Id5432"
DRIVE_EXTRA_URL = f"https://drive.google.com/file/d/{DRIVE_EXTRA_ID}/view?usp=sharing"
DRIVE_FOLDER_ID = "1DiReCtFoLdEr_Id1234"
DRIVE_FOLDER_URL = f"https://drive.google.com/drive/folders/{DRIVE_FOLDER_ID}"
DROPBOX_URL = "https://www.dropbox.com/scl/fi/abc123xyz/Clip%2001.mp4?rlkey=k3y&st=s7t&dl=0"
GDOC_URL = "https://docs.google.com/document/d/1DocAbC_123-xyz/edit?usp=sharing"


# ---------------------------------------------------------------------------------------------------------------
# Network / subprocess guard: active for every test except real-browser section 1 tests (which abort all external hosts)
# ---------------------------------------------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def guards(request, monkeypatch):
    if "real_chrome" in request.fixturenames:
        return None

    def _net(*a, **k):
        raise OSError("network is blocked in the autoclip test suite")

    def _proc(*a, **k):
        raise OSError("subprocess is blocked in the autoclip test suite")

    monkeypatch.setattr(socket.socket, "connect", _net)
    monkeypatch.setattr(socket, "create_connection", _net)
    monkeypatch.setattr(socket, "getaddrinfo", _net)
    monkeypatch.setattr(subprocess, "Popen", _proc)
    monkeypatch.setattr(subprocess, "run", _proc)
    monkeypatch.setattr(subprocess, "call", _proc)
    monkeypatch.setattr(subprocess, "check_call", _proc)
    monkeypatch.setattr(subprocess, "check_output", _proc)
    return None


@pytest.fixture
def real_chrome(monkeypatch):
    from autoclip.post import browser as B

    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    return True


# ---------------------------------------------------------------------------------------------------------------
# Helpers: fake Content Rewards campaign page, Notion loadPageChunk JSON, Drive flip-entry HTML
# ---------------------------------------------------------------------------------------------------------------
class BriefSite(Site):
    """Fake contentrewards.com campaign page with a Reference materials card holding plain links."""

    def __init__(self, ref_links: list[tuple[str, str]], **kw):
        super().__init__(**kw)
        self.ref_links = list(ref_links)

    def html(self) -> str:
        base = super().html()
        items = "".join(
            f'<li><a aria-label="{htmllib.escape(aria)}" href="{htmllib.escape(href)}" target="_blank">'
            f"{htmllib.escape(aria)}</a></li>"
            for aria, href in self.ref_links
        )
        card = f'<section id="reference-materials"><h2>Reference materials</h2><ul>{items}</ul></section>'
        head, sep, tail = base.rpartition("</body>")
        return head + card + sep + tail

    def loads(self) -> int:
        return len(self.all("load"))


def fake_video(tag: str, size: int = 2400) -> bytes:
    seed = sum(ord(c) for c in tag) or 1
    head = b"\x00\x00\x00\x18ftypmp42" + tag.encode() + b"\x00"
    return head + bytes((i * 37 + seed) % 256 for i in range(size))


def cd_for(name: str) -> str:
    return f"attachment; filename=\"{name}\"; filename*=UTF-8''{quote(name)}"


def drive_video_response(name: str, tag: str) -> httpx.Response:
    return httpx.Response(
        200,
        content=fake_video(tag),
        headers={"Content-Type": "application/octet-stream", "Content-Disposition": cd_for(name)},
    )


def flip_entry(kind: str, item_id: str, title: str) -> str:
    if kind == "folder":
        return (
            f'<div class="flip-entry" id="entry-{item_id}" tabindex="0">'
            f'<div class="flip-entry-info">'
            f'<a href="https://drive.google.com/drive/folders/{item_id}" target="_blank">'
            f'<div class="flip-entry-icon"><div aria-label="Folder" class="flip-entry-thumb"></div></div>'
            f'<div class="flip-entry-title">{htmllib.escape(title)}</div>'
            f"</a></div></div>"
        )
    return (
        f'<div class="flip-entry" id="entry-{item_id}" tabindex="0">'
        f'<div class="flip-entry-info">'
        f'<a href="https://drive.google.com/file/d/{item_id}/view?usp=drive_web" target="_blank">'
        f'<div class="flip-entry-icon"><img src="https://ssl.gstatic.com/docs/doclist/images/icon_11_video_list.png" alt=""></div>'
        f'<div class="flip-entry-title">{htmllib.escape(title)}</div>'
        f"</a></div></div>"
    )


def folder_html(entries: list[tuple[str, str, str]]) -> httpx.Response:
    body = "".join(flip_entry(*e) for e in entries)
    page = (
        "<!DOCTYPE html><html><head><title>Shared footage</title></head><body>"
        f'<div class="flip-entries">{body}</div></body></html>'
    )
    return httpx.Response(200, content=page.encode("utf-8"), headers={"Content-Type": "text/html; charset=utf-8"})


def notion_chunk(
    page_id: str,
    blocks: list[tuple[str, list]],
    *,
    cursor_stack: list | None = None,
    include_page_block: bool = True,
) -> dict:
    """Build a real loadPageChunk response with the doubled value.value block nesting."""
    block_map: dict[str, dict] = {}
    if include_page_block:
        block_map[page_id] = {
            "role": "reader",
            "value": {
                "value": {
                    "id": page_id,
                    "type": "page",
                    "properties": {"title": [["Campaign Brief"]]},
                    "content": [bid for bid, _ in blocks],
                }
            },
        }
    for bid, title in blocks:
        block_map[bid] = {
            "role": "reader",
            "value": {
                "value": {
                    "id": bid,
                    "type": "text",
                    "properties": {"title": title},
                }
            },
        }
    return {"cursor": {"stack": list(cursor_stack or [])}, "recordMap": {"block": block_map}}


def log_records(env) -> list[dict]:
    out: list[dict] = []
    if env.cfg.logs_dir.exists():
        for p in sorted(env.cfg.logs_dir.glob("*.jsonl")):
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


class FetchWorld:
    """Fake Notion + Google Drive behind fetch.HTTP_CLIENT_FACTORY. Records every HTTP request."""

    def __init__(self, monkeypatch):
        self.notion_chunks: dict[tuple[str, int], httpx.Response | dict] = {}
        self.folders: dict[str, httpx.Response] = {}
        self.files: dict[str, httpx.Response] = {}
        self.requests: list[httpx.Request] = []
        self.ytdlp_calls: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            self.requests.append(req)
            host, path = req.url.host, req.url.path
            if path == "/api/v3/loadPageChunk" and req.method == "POST":
                body = json.loads(req.content.decode("utf-8") or "{}")
                key = (str(body.get("pageId", "")).lower(), int(body.get("chunkNumber", 0)))
                ans = self.notion_chunks.get(key)
                if ans is None:
                    return httpx.Response(404, content=b"missing chunk")
                if isinstance(ans, httpx.Response):
                    return ans
                return httpx.Response(200, json=ans)
            if host == "drive.google.com" and path == "/embeddedfolderview":
                fid = req.url.params.get("id", "")
                return self.folders.get(fid, httpx.Response(404, content=b"<html>404</html>"))
            if host == "drive.usercontent.google.com" and path == "/download":
                fid = req.url.params.get("id", "")
                return self.files.get(fid, httpx.Response(404, content=b"<html>404</html>"))
            return httpx.Response(404, content=b"unexpected " + host.encode())

        monkeypatch.setattr(
            fetch,
            "HTTP_CLIENT_FACTORY",
            lambda: httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True),
        )

        def guard_ytdlp(url, dest_dir, max_items=3):
            self.ytdlp_calls.append(str(url))
            raise AssertionError(f"unexpected yt-dlp call for {url}")

        monkeypatch.setattr(fetch, "_download_ytdlp", guard_ytdlp)

    def folder_ids_listed(self) -> list[str]:
        return [
            r.url.params["id"]
            for r in self.requests
            if r.url.host == "drive.google.com" and r.url.path == "/embeddedfolderview"
        ]

    def file_ids_downloaded(self) -> list[str]:
        return [
            r.url.params["id"]
            for r in self.requests
            if r.url.host == "drive.usercontent.google.com" and r.url.path == "/download"
        ]

    def notion_posts(self) -> list[tuple[httpx.Request, dict]]:
        out = []
        for r in self.requests:
            if r.url.path == "/api/v3/loadPageChunk" and r.method == "POST":
                out.append((r, json.loads(r.content.decode("utf-8") or "{}")))
        return out


@pytest.fixture
def world(monkeypatch):
    return FetchWorld(monkeypatch)


# ================================================================================================================
# Section 1: Brief links are kept on Content Rewards join / read_campaign_footage
# ================================================================================================================
@pytest.mark.parametrize("aria, url", [
    ("Open BRIEF", ONESTATE_BRIEF_URL),
    ("Open Notion page", TYR_BRIEF_URL),
    ("Open Notion", "https://notion.com/p/Brief-4288e33583238155a1d2f4c5e5c2fbe7"),
    ("Open Notion SO", "https://www.notion.so/Brand-Brief-4288e33583238155a1d2f4c5e5c2fbe7"),
    ("Open Bare Notion SO", "https://notion.so/Brand-Brief-4288e33583238155a1d2f4c5e5c2fbe7"),
    ("Open Notion Site", "https://ugcninja.notion.site/OneState-Brief-40891845215180faaebcdfbd638c52b0"),
    ("Open Subdomain Site", "https://my-brand.notion.site/Campaign-40891845215180faaebcdfbd638c52b0"),
])
def test_read_campaign_footage_keeps_every_notion_host_variant(make_env, monkeypatch, real_chrome, aria, url):
    from autoclip.submit import contentrewards as cr
    from realbrowser import patched_browser

    env = make_env()
    site = BriefSite([(aria, url)])
    with patched_browser(monkeypatch, site):
        res = cr.read_campaign_footage(env.cfg, CAMPAIGN_URL)
    assert site.loads() >= 1
    assert url in res.footage_urls, f"expected Notion link {url!r} in footage_urls={res.footage_urls!r}"


def test_join_campaign_keeps_notion_brief_links_alongside_drive_links(make_env, monkeypatch, real_chrome):
    from autoclip.submit import contentrewards as cr
    from realbrowser import patched_browser

    env = make_env()
    site = BriefSite([
        ("Open BRIEF", ONESTATE_BRIEF_URL),
        ("Open Notion page", TYR_BRIEF_URL),
        ("Open Drive folder", DRIVE_FOLDER_URL),
    ])
    with patched_browser(monkeypatch, site):
        res = cr.join_campaign(env.cfg, CAMPAIGN_URL)
    assert site.loads() >= 1
    assert ONESTATE_BRIEF_URL in res.footage_urls
    assert TYR_BRIEF_URL in res.footage_urls
    assert DRIVE_FOLDER_URL in res.footage_urls


def test_read_campaign_footage_still_keeps_known_footage_hosts_control(make_env, monkeypatch, real_chrome):
    from autoclip.submit import contentrewards as cr
    from realbrowser import patched_browser

    env = make_env()
    site = BriefSite([
        ("Open Drive folder", DRIVE_FOLDER_URL),
        ("Open Dropbox", DROPBOX_URL),
        ("Open Doc", GDOC_URL),
    ])
    with patched_browser(monkeypatch, site):
        res = cr.read_campaign_footage(env.cfg, CAMPAIGN_URL)
    assert site.loads() >= 1
    assert DRIVE_FOLDER_URL in res.footage_urls
    assert DROPBOX_URL in res.footage_urls
    assert GDOC_URL in res.footage_urls


def test_read_campaign_footage_drops_notion_lookalikes_and_non_footage_links_control(make_env, monkeypatch, real_chrome):
    from autoclip.submit import contentrewards as cr
    from realbrowser import patched_browser

    env = make_env()
    bad_links = [
        ("Open Fake 1", "https://notion.com.evil.example/p/4288e33583238155a1d2f4c5e5c2fbe7"),
        ("Open Fake 2", "https://notnotion.site/Brief-4288e33583238155a1d2f4c5e5c2fbe7"),
        ("Open Fake 3", "https://evil-notion.so/Brief-4288e33583238155a1d2f4c5e5c2fbe7"),
        ("Open Help", "https://contentrewards.com/help"),
        ("Open Discord", "https://discord.gg/example"),
    ]
    site = BriefSite(bad_links + [("Open Drive", DRIVE_FOLDER_URL)])
    with patched_browser(monkeypatch, site):
        res = cr.read_campaign_footage(env.cfg, CAMPAIGN_URL)
    assert site.loads() >= 1
    assert DRIVE_FOLDER_URL in res.footage_urls
    for _, bad in bad_links:
        assert bad not in res.footage_urls, f"lookalike/non-footage link should be dropped: {bad}"


def test_join_stage_stores_notion_link_and_counts_it_in_footage_links_log_event(make_env, monkeypatch, real_chrome):
    from autoclip import loop
    from realbrowser import patched_browser

    env = make_env()
    env.seed.campaign(make_campaign(id="cr-notion-join", url=CAMPAIGN_URL, source_footage_urls=[]))
    env.conn.execute("UPDATE campaigns SET status='open', score=95 WHERE id='cr-notion-join'")
    env.conn.commit()
    site = BriefSite([
        ("Open BRIEF", ONESTATE_BRIEF_URL),
        ("Open Drive folder", DRIVE_FOLDER_URL),
    ])
    with patched_browser(monkeypatch, site):
        loop.join_stage(env.conn, env.cfg, "cr-notion-join")
    stored = db.get_campaign(env.conn, "cr-notion-join")
    assert ONESTATE_BRIEF_URL in stored.source_footage_urls
    assert DRIVE_FOLDER_URL in stored.source_footage_urls
    join_events = [r for r in log_records(env) if "footage_links" in r]
    assert join_events, f"expected a join event with footage_links in {log_records(env)}"
    assert join_events[-1]["footage_links"] == 2, f"expected footage_links == 2, got {join_events[-1]}"


def test_join_stage_counts_direct_footage_link_in_footage_links_log_event_control(make_env, monkeypatch, real_chrome):
    from autoclip import loop
    from realbrowser import patched_browser

    env = make_env()
    env.seed.campaign(make_campaign(id="cr-direct-join", url=CAMPAIGN_URL, source_footage_urls=[]))
    env.conn.execute("UPDATE campaigns SET status='open', score=95 WHERE id='cr-direct-join'")
    env.conn.commit()
    site = BriefSite([("Open Drive folder", DRIVE_FOLDER_URL)])
    with patched_browser(monkeypatch, site):
        loop.join_stage(env.conn, env.cfg, "cr-direct-join")
    stored = db.get_campaign(env.conn, "cr-direct-join")
    assert DRIVE_FOLDER_URL in stored.source_footage_urls
    join_events = [r for r in log_records(env) if "footage_links" in r]
    assert join_events, f"expected a join event with footage_links in {log_records(env)}"
    assert join_events[-1]["footage_links"] == 1


# ================================================================================================================
# Section 2a: fetch.expand_notion(url, post=None)
# ================================================================================================================
@pytest.mark.parametrize("url, expected_id", [
    (ONESTATE_BRIEF_URL, ONESTATE_PAGE_ID),
    (TYR_BRIEF_URL, TYR_PAGE_ID),
    (f"https://www.notion.so/Tyr-Brief-{TYR_PAGE_ID.replace('-', '')}", TYR_PAGE_ID),
    (f"https://ugcninja.notion.site/OneState-{ONESTATE_PAGE_ID.replace('-', '')}#top", ONESTATE_PAGE_ID),
    (f"https://app.notion.com/p/deadbeef00112233445566778899aabb/Real-Brief-{TYR_PAGE_ID.replace('-', '')}", TYR_PAGE_ID),
    (f"https://app.notion.com/p/Upper-{TYR_PAGE_ID.replace('-', '').upper()}", TYR_PAGE_ID),
])
def test_expand_notion_extracts_page_id_and_posts_load_page_chunk_body(url, expected_id):
    seen: list[tuple[str, dict]] = []

    def fake_post(endpoint: str, body: dict) -> dict:
        seen.append((endpoint, body))
        return notion_chunk(expected_id, [("b1", [["Gameplay: ", [["b"]]], ["Link", [["a", ONESTATE_GAMEPLAY_URL]]]])])

    out = fetch.expand_notion(url, post=fake_post)
    assert len(seen) == 1
    endpoint, body = seen[0]
    assert endpoint.endswith("/api/v3/loadPageChunk")
    assert body["pageId"].lower() == expected_id
    assert body["limit"] == 100
    assert body["cursor"] == {"stack": []}
    assert body["chunkNumber"] == 0
    assert body["verticalColumns"] is False
    assert out == [{"url": ONESTATE_GAMEPLAY_URL, "label": "Gameplay: Link"}]


def test_expand_notion_returns_links_with_whole_block_plain_text_labels_in_page_order():
    blocks = [
        ("blk-1", [["Gameplay footage:", [["b"]]], [" "], ["Link", [["a", ONESTATE_GAMEPLAY_URL]]]]),
        ("blk-2", [["TYR CONTENT LIBRARY: B-ROLL + TRAILERS", [["a", TYR_LIBRARY_URL], ["b"]]]]),
        (
            "blk-3",
            [
                ["Clip Examples:", [["b"]]],
                [" "],
                ["View the Tyr example clips", [["a", TYR_EXAMPLES_URL]]],
                [". Use them as a guide, do not reupload an example unchanged."],
            ],
        ),
        ("blk-4", [["Logo:", [["b"]]], [" "], ["New Logo - Google Drive", [["a", ONESTATE_LOGO_URL]]]]),
    ]
    out = fetch.expand_notion(TYR_BRIEF_URL, post=lambda _u, _b: notion_chunk(TYR_PAGE_ID, blocks))
    assert out == [
        {"url": ONESTATE_GAMEPLAY_URL, "label": "Gameplay footage: Link"},
        {"url": TYR_LIBRARY_URL, "label": "TYR CONTENT LIBRARY: B-ROLL + TRAILERS"},
        {
            "url": TYR_EXAMPLES_URL,
            "label": "Clip Examples: View the Tyr example clips. Use them as a guide, do not reupload an example unchanged.",
        },
        {"url": ONESTATE_LOGO_URL, "label": "Logo: New Logo - Google Drive"},
    ]


def test_expand_notion_extracts_multiple_links_from_one_block_with_whole_block_label():
    blocks = [
        (
            "blk-multi",
            [
                ["Downloads: "],
                ["Main Drive", [["a", DRIVE_DIRECT_URL]]],
                [" and "],
                ["Mirror Dropbox", [["a", DROPBOX_URL]]],
            ],
        ),
    ]
    out = fetch.expand_notion(TYR_BRIEF_URL, post=lambda _u, _b: notion_chunk(TYR_PAGE_ID, blocks))
    assert out == [
        {"url": DRIVE_DIRECT_URL, "label": "Downloads: Main Drive and Mirror Dropbox"},
        {"url": DROPBOX_URL, "label": "Downloads: Main Drive and Mirror Dropbox"},
    ]


def test_expand_notion_follows_cursor_until_stack_is_empty():
    cur1 = [{"id": "blk-1", "index": 1, "table": "block"}]
    cur2 = [{"id": "blk-2", "index": 2, "table": "block"}]
    pages = {
        0: notion_chunk(TYR_PAGE_ID, [("blk-1", [["Part 1", [["a", DRIVE_DIRECT_URL]]]])], cursor_stack=cur1),
        1: notion_chunk(
            TYR_PAGE_ID,
            [("blk-2", [["Part 2", [["a", DRIVE_EXTRA_URL]]]])],
            cursor_stack=cur2,
            include_page_block=False,
        ),
        2: notion_chunk(
            TYR_PAGE_ID,
            [("blk-3", [["Part 3", [["a", DROPBOX_URL]]]])],
            cursor_stack=[],
            include_page_block=False,
        ),
    }
    bodies: list[dict] = []

    def fake_post(_u: str, body: dict) -> dict:
        bodies.append(body)
        return pages[body["chunkNumber"]]

    out = fetch.expand_notion(TYR_BRIEF_URL, post=fake_post)
    assert [(b["chunkNumber"], b["cursor"]) for b in bodies] == [
        (0, {"stack": []}),
        (1, {"stack": cur1}),
        (2, {"stack": cur2}),
    ]
    assert [item["url"] for item in out] == [DRIVE_DIRECT_URL, DRIVE_EXTRA_URL, DROPBOX_URL]


def test_expand_notion_stops_after_ten_chunks_when_cursor_never_empties():
    bodies: list[dict] = []

    def fake_post(_u: str, body: dict) -> dict:
        n = body["chunkNumber"]
        bodies.append(body)
        link = f"https://drive.google.com/file/d/1ChunkFile{n:02d}/view"
        return notion_chunk(
            TYR_PAGE_ID,
            [(f"blk-{n}", [[f"Chunk {n}", [["a", link]]]])],
            cursor_stack=[{"id": f"blk-{n}", "index": n + 1, "table": "block"}],
            include_page_block=(n == 0),
        )

    out = fetch.expand_notion(TYR_BRIEF_URL, post=fake_post)
    assert len(bodies) == 10
    assert [b["chunkNumber"] for b in bodies] == list(range(10))
    assert len(out) == 10
    assert out[0]["url"].endswith("1ChunkFile00/view")
    assert out[-1]["url"].endswith("1ChunkFile09/view")


def test_expand_notion_deduplicates_urls_keeping_first_position_and_first_label():
    pages = {
        0: notion_chunk(
            TYR_PAGE_ID,
            [
                ("b1", [["First label: ", [["b"]]], ["Drive", [["a", ONESTATE_GAMEPLAY_URL]]]]),
                ("b2", [["Middle: ", [["b"]]], ["Dropbox", [["a", DROPBOX_URL]]]]),
                ("b3", [["Duplicate in chunk 0: ", [["a", ONESTATE_GAMEPLAY_URL]]]]),
            ],
            cursor_stack=[{"id": "b3", "index": 3, "table": "block"}],
        ),
        1: notion_chunk(
            TYR_PAGE_ID,
            [
                ("b4", [["Duplicate in chunk 1: ", [["a", ONESTATE_GAMEPLAY_URL]]]]),
                ("b5", [["Third: ", [["a", DRIVE_DIRECT_URL]]]]),
            ],
            cursor_stack=[],
            include_page_block=False,
        ),
    }
    out = fetch.expand_notion(TYR_BRIEF_URL, post=lambda _u, b: pages[b["chunkNumber"]])
    assert out == [
        {"url": ONESTATE_GAMEPLAY_URL, "label": "First label: Drive"},
        {"url": DROPBOX_URL, "label": "Middle: Dropbox"},
        {"url": DRIVE_DIRECT_URL, "label": "Third: "},
    ]


def test_expand_notion_drops_links_back_to_notion_itself():
    blocks = [
        ("b1", [["Other brief", [["a", ONESTATE_BRIEF_URL]]]]),
        ("b2", [["Notion SO", [["a", "https://www.notion.so/Rules-1234567890abcdef1234567890abcdef"]]]]),
        ("b3", [["Notion bare", [["a", "https://notion.so/Rules-1234567890abcdef1234567890abcdef"]]]]),
        ("b4", [["Notion com", [["a", "https://notion.com/p/Rules-1234567890abcdef1234567890abcdef"]]]]),
        ("b5", [["Notion site", [["a", "https://team.notion.site/FAQ-1234567890abcdef1234567890abcdef"]]]]),
        ("b6", [["Real footage", [["a", TYR_LIBRARY_URL]]]]),
    ]
    out = fetch.expand_notion(TYR_BRIEF_URL, post=lambda _u, _b: notion_chunk(TYR_PAGE_ID, blocks))
    assert out == [{"url": TYR_LIBRARY_URL, "label": "Real footage"}]


def test_expand_notion_uses_http_client_factory_without_cookies_when_post_is_none(world):
    world.notion_chunks[(TYR_PAGE_ID, 0)] = notion_chunk(
        TYR_PAGE_ID,
        [("b1", [["TYR CONTENT LIBRARY: B-ROLL + TRAILERS", [["a", TYR_LIBRARY_URL], ["b"]]]])],
    )
    out = fetch.expand_notion(TYR_BRIEF_URL)
    assert out == [{"url": TYR_LIBRARY_URL, "label": "TYR CONTENT LIBRARY: B-ROLL + TRAILERS"}]
    posts = world.notion_posts()
    assert len(posts) == 1
    req, body = posts[0]
    assert req.url.host in ("app.notion.com", "www.notion.so")
    assert "cookie" not in {k.lower() for k in req.headers}
    assert body["pageId"].lower() == TYR_PAGE_ID


@pytest.mark.parametrize("bad_url", [
    "https://app.notion.com/p/no-hex-id-here",
    "https://www.notion.so/",
    "https://app.notion.com/p/short-4288e33583238155a1d2f4c5e5c2fbe",  # 31 hex chars
    "https://app.notion.com/p/bad-zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz",
    "",
    "not a url",
])
def test_expand_notion_returns_empty_without_calling_post_for_url_without_32_hex_id(bad_url):
    calls: list = []
    out = fetch.expand_notion(bad_url, post=lambda u, b: calls.append((u, b)) or {})
    assert out == []
    assert calls == []


@pytest.mark.parametrize("bad_response", [
    {},
    {"cursor": {"stack": []}},
    {"recordMap": None},
    None,
])
def test_expand_notion_returns_empty_for_response_without_record_map(bad_response):
    assert fetch.expand_notion(TYR_BRIEF_URL, post=lambda _u, _b: bad_response) == []


def test_expand_notion_returns_empty_and_never_raises_when_post_fails(world):
    def boom(_u, _b):
        raise RuntimeError("notion down")

    assert fetch.expand_notion(TYR_BRIEF_URL, post=boom) == []

    world.notion_chunks[(TYR_PAGE_ID, 0)] = httpx.Response(500, content=b"server error")
    assert fetch.expand_notion(TYR_BRIEF_URL) == []


# ================================================================================================================
# Section 2b: fetch.is_non_footage_label(text)
# ================================================================================================================
@pytest.mark.parametrize("text", [
    "example",
    "Clip Examples: View the Tyr example clips. Use them as a guide, do not reupload an example unchanged.",
    "INSPIRATION board for editors",
    "Logo: New Logo - Google Drive",
    "Official Fonts pack",
    "Download the Brand Kit here",
    "Brand Assets (icons and banners)",
    "Promo Code end screen",
    "End Card video",
    "Thumbnail templates",
    "Required Watermark PNG",
    "HUD Overlay pack",
    "Please DO NOT REUPLOAD unchanged clips",
    "Reference only - don't reupload",
    "Use the banner from this folder.",
    "Banner pack",
])
def test_is_non_footage_label_true_for_every_spec_phrase_any_case(text):
    assert fetch.is_non_footage_label(text) is True


def test_is_non_footage_label_false_for_gameplay_footage_control():
    assert fetch.is_non_footage_label("Gameplay footage: Link") is False


@pytest.mark.parametrize("text", [
    "Gameplay footage: Link",
    "TYR CONTENT LIBRARY: B-ROLL + TRAILERS",
    "Raw Podcast Episodes",
    "Full Interview Footage (Google Drive)",
    "Official Trailers and B-Roll",
    "",
])
def test_is_non_footage_label_false_for_footage_labels(text):
    assert fetch.is_non_footage_label(text) is False


# ================================================================================================================
# Section 2c: Fetch-time Notion expansion in fetch.run
# ================================================================================================================
def test_fetch_run_expands_notion_after_direct_links_skips_non_footage_and_unknown_hosts_and_logs_skipped(make_env, world):
    env = make_env()
    env.seed.campaign(make_campaign(
        id="cr-expand",
        title="Expand Test",
        source_footage_urls=[TYR_BRIEF_URL, DRIVE_DIRECT_URL],
    ))
    world.notion_chunks[(TYR_PAGE_ID, 0)] = notion_chunk(
        TYR_PAGE_ID,
        [
            ("b1", [["Main Gameplay:", [["b"]]], [" "], ["File", [["a", DRIVE_EXTRA_URL]]]]),
            ("b2", [["Logo:", [["b"]]], [" "], ["New Logo - Google Drive", [["a", ONESTATE_LOGO_URL]]]]),
            (
                "b3",
                [
                    ["Clip Examples:", [["b"]]],
                    [" "],
                    ["View the Tyr example clips", [["a", TYR_EXAMPLES_URL]]],
                    [". Use them as a guide, do not reupload an example unchanged."],
                ],
            ),
            ("b4", [["Community Discord", [["a", "https://discord.gg/tyrclipping"]]]]),
            ("b5", [["Brand Website", [["a", "https://example.com/about"]]]]),
        ],
    )
    world.files[DRIVE_DIRECT_ID] = drive_video_response("direct.mp4", "direct")
    world.files[DRIVE_EXTRA_ID] = drive_video_response("from_brief.mp4", "brief")

    sources = fetch.run(env.conn, env.cfg, "cr-expand")

    assert world.file_ids_downloaded() == [DRIVE_DIRECT_ID, DRIVE_EXTRA_ID], (
        f"direct links must be fetched before expanded brief links: {world.file_ids_downloaded()}"
    )
    assert ONESTATE_LOGO_ID not in world.folder_ids_listed()
    assert TYR_EXAMPLES_ID not in world.folder_ids_listed()
    assert not any(r.url.host in ("discord.gg", "example.com") for r in world.requests)
    assert world.ytdlp_calls == []
    assert sorted(Path(s.path).name for s in sources) == ["direct.mp4", "from_brief.mp4"]

    skipped = [r for r in log_records(env) if r.get("msg") == "brief link skipped"]
    assert len(skipped) == 2, f"expected two 'brief link skipped' log events, got {skipped}"
    by_url = {r.get("url"): r.get("label") for r in skipped}
    assert by_url == {
        ONESTATE_LOGO_URL: "Logo: New Logo - Google Drive",
        TYR_EXAMPLES_URL: "Clip Examples: View the Tyr example clips. Use them as a guide, do not reupload an example unchanged.",
    }


def test_fetch_run_direct_drive_link_without_notion_still_works_control(make_env, world):
    env = make_env()
    env.seed.campaign(make_campaign(
        id="cr-direct-ctrl",
        title="Direct Control",
        source_footage_urls=[DRIVE_DIRECT_URL],
    ))
    world.files[DRIVE_DIRECT_ID] = drive_video_response("direct_ctrl.mp4", "ctrl")

    sources = fetch.run(env.conn, env.cfg, "cr-direct-ctrl")

    assert [Path(s.path).name for s in sources] == ["direct_ctrl.mp4"]
    assert world.notion_posts() == []


# ================================================================================================================
# Live end-to-end cases: OneState and Tyr through fetch.run
# ================================================================================================================
def test_live_case_onestate_end_to_end(make_env, world):
    env = make_env()
    env.seed.campaign(make_campaign(
        id="cr-onestate",
        title="OneState 1.3",
        source_footage_urls=[ONESTATE_BRIEF_URL],
    ))
    world.notion_chunks[(ONESTATE_PAGE_ID, 0)] = notion_chunk(
        ONESTATE_PAGE_ID,
        [
            ("b1", [["Gameplay footage:", [["b"]]], [" "], ["Link", [["a", ONESTATE_GAMEPLAY_URL]]]]),
            ("b2", [["Logo:", [["b"]]], [" "], ["New Logo - Google Drive", [["a", ONESTATE_LOGO_URL]]]]),
        ],
    )
    # Put 1.3 AFTER 1.4 Update and New Gameplay in listing order so entering 1.3 first proves title-token priority.
    world.folders[ONESTATE_GAMEPLAY_ID] = folder_html([
        ("folder", "os_14", "1.4 Update"),
        ("folder", "os_codes", "Media Codes"),
        ("folder", "os_oct", "New Gameplay (October 2026)"),
        ("folder", "os_13", "1.3 (Graphics Update)"),
    ])
    world.folders["os_13"] = folder_html([("file", "os_v13", "onestate_1_3_city.mp4")])
    world.folders["os_14"] = folder_html([("file", "os_v14", "onestate_1_4_car.mp4")])
    world.folders["os_oct"] = folder_html([("file", "os_voct", "onestate_oct_chase.mp4")])
    world.files["os_v13"] = drive_video_response("onestate_1_3_city.mp4", "os13")
    world.files["os_v14"] = drive_video_response("onestate_1_4_car.mp4", "os14")
    world.files["os_voct"] = drive_video_response("onestate_oct_chase.mp4", "osoct")

    sources = fetch.run(env.conn, env.cfg, "cr-onestate")

    listed = world.folder_ids_listed()
    assert len(listed) >= 2, f"expected gameplay folder and '1.3 (Graphics Update)' listed, got {listed}"
    assert listed[0] == ONESTATE_GAMEPLAY_ID
    assert listed[1] == "os_13", f"expected '1.3 (Graphics Update)' entered first, got {listed}"
    assert "os_codes" not in listed, f"'Media Codes' must not be entered: {listed}"
    assert ONESTATE_LOGO_ID not in listed, f"'Logo' folder must be skipped by brief label: {listed}"
    assert "onestate_1_3_city.mp4" in [Path(s.path).name for s in sources]
    skipped = [r for r in log_records(env) if r.get("msg") == "brief link skipped"]
    assert len(skipped) == 1 and skipped[0].get("url") == ONESTATE_LOGO_URL
    assert "Logo" in str(skipped[0].get("label", ""))


def test_live_case_tyr_end_to_end(make_env, world):
    env = make_env()
    env.seed.campaign(make_campaign(
        id="cr-tyr",
        title="Tyr Clipping Campaign",
        source_footage_urls=[TYR_BRIEF_URL],
    ))
    world.notion_chunks[(TYR_PAGE_ID, 0)] = notion_chunk(
        TYR_PAGE_ID,
        [
            ("b1", [["TYR CONTENT LIBRARY: B-ROLL + TRAILERS", [["a", TYR_LIBRARY_URL], ["b"]]]]),
            (
                "b2",
                [
                    ["Clip Examples:", [["b"]]],
                    [" "],
                    ["View the Tyr example clips", [["a", TYR_EXAMPLES_URL]]],
                    [". Use them as a guide, do not reupload an example unchanged."],
                ],
            ),
        ],
    )
    world.folders[TYR_LIBRARY_ID] = folder_html([
        ("folder", "tyr_art", "Art"),
        ("folder", "tyr_broll", "B-Roll"),
        ("folder", "tyr_logos", "Logos Fonts Colors"),
        ("folder", "tyr_mini", "Minimaps"),
        ("folder", "tyr_png", "Posed Tank PNGs"),
        ("folder", "tyr_shots", "Screenshots"),
        ("folder", "tyr_trailers", "Trailers"),
        ("file", "tyr_brief_file", "brief"),
    ])
    world.folders["tyr_broll"] = folder_html([("file", "tyr_v1", "tyr_broll_01.mp4")])
    world.folders["tyr_trailers"] = folder_html([("file", "tyr_v2", "tyr_trailer_01.mp4")])
    world.files["tyr_v1"] = drive_video_response("tyr_broll_01.mp4", "tyr1")
    world.files["tyr_v2"] = drive_video_response("tyr_trailer_01.mp4", "tyr2")

    sources = fetch.run(env.conn, env.cfg, "cr-tyr")

    listed = world.folder_ids_listed()
    assert listed == [TYR_LIBRARY_ID, "tyr_broll", "tyr_trailers"], f"unexpected folders listed: {listed}"
    for skip_id in ("tyr_art", "tyr_logos", "tyr_mini", "tyr_png", "tyr_shots", TYR_EXAMPLES_ID):
        assert skip_id not in listed
    assert "tyr_brief_file" not in world.file_ids_downloaded()
    assert sorted(Path(s.path).name for s in sources) == ["tyr_broll_01.mp4", "tyr_trailer_01.mp4"]
    skipped = [r for r in log_records(env) if r.get("msg") == "brief link skipped"]
    assert len(skipped) == 1 and skipped[0].get("url") == TYR_EXAMPLES_URL
    assert "Clip Examples" in str(skipped[0].get("label", ""))
