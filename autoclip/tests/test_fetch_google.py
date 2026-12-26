"""Google Drive and Google Docs links in autoclip.fetch.

Written from the spec only. No real network: every request goes through fetch.HTTP_CLIENT_FACTORY, which each
test points at an httpx.MockTransport that records the requests. The fake Google answers like the real one:
Drive downloads carry Content-Disposition headers, private files answer with an HTML virus-scan or sign-in page,
folder listings are embeddedfolderview HTML (flip-entries / flip-entry markup), Doc exports are plain text with a BOM.
"""
from __future__ import annotations

import html
import re
import tempfile
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlsplit

import httpx
import pytest

from autoclip import fetch

FILE_ID = "1AbC_dEf-GhIjKlMnOpQrStUvWxYz0123"
FOLDER_ID = "1FoLdEr_Id-9876xyz"
DOC_ID = "1DocAbC_123-xyz"
FILE_URL = f"https://drive.google.com/file/d/{FILE_ID}/view?usp=sharing"
FOLDER_URL = f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=sharing"
DOC_URL = f"https://docs.google.com/document/d/{DOC_ID}/edit?tab=t.0"
DROPBOX_URL = "https://www.dropbox.com/scl/fi/abc123xyz/Clip%2001.mp4?rlkey=k3y&st=s7t&dl=0"

CD_CLIP_A = "attachment; filename=\"Clip A.mp4\"; filename*=UTF-8''Clip%20A.mp4"

VIRUS_SCAN_PAGE = (
    b"<!DOCTYPE html><html><head><meta http-equiv=\"content-type\" content=\"text/html; charset=utf-8\">"
    b"<title>Google Drive - Virus scan warning</title></head><body>"
    b"<div class=\"uc-main\"><p class=\"uc-warning-caption\">Google Drive can't scan this file for viruses.</p>"
    b"<form id=\"download-form\" action=\"https://drive.usercontent.google.com/download\" method=\"get\">"
    b"<input type=\"submit\" value=\"Download anyway\"></form></div></body></html>"
)
NOT_PUBLIC = "google doc is not public: ask the campaign owner or open it once in the browser"
SIGN_IN_PAGE = (
    b"<!doctype html><html><head><title>Sign in - Google Accounts</title></head>"
    b"<body><h1>Sign in</h1><p>to continue to Google Drive</p></body></html>"
)

pytestmark = pytest.mark.usefixtures("no_ytdlp")


# ---------------------------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------------------------
def fake_video(tag: str, size: int = 3000) -> bytes:
    """Deterministic, tag-specific bytes that look like an mp4 header followed by noise."""
    seed = sum(ord(c) for c in tag) or 1
    head = b"\x00\x00\x00\x18ftypmp42" + tag.encode() + b"\x00"
    return head + bytes((i * 37 + seed) % 256 for i in range(size))


def drive_video_response(data: bytes, cd: str | None = CD_CLIP_A, ctype: str = "application/octet-stream"):
    headers = {"Content-Type": ctype}
    if cd is not None:
        headers["Content-Disposition"] = cd
    return httpx.Response(200, content=data, headers=headers)


def html_response(body: bytes, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=body, headers={"Content-Type": "text/html; charset=utf-8"})


def cd_for(name: str) -> str:
    from urllib.parse import quote
    return f"attachment; filename=\"{name}\"; filename*=UTF-8''{quote(name)}"


def entry_html(kind: str, item_id: str, title: str) -> str:
    """One flip-entry as embeddedfolderview renders it. kind is 'file' or 'folder'."""
    if kind == "folder":
        href = f"https://drive.google.com/drive/folders/{item_id}"
    else:
        href = f"https://drive.google.com/file/d/{item_id}/view?usp=drive_web"
    return (
        f'<div class="flip-entry" id="entry-{item_id}" tabindex="0">'
        f'<div class="flip-entry-last-modified"><div>Nov 3, 2026</div></div>'
        f'<a href="{href}" target="_blank">'
        f'<div class="flip-entry-icon"><img src="https://ssl.gstatic.com/docs/doclist/images/icon_11_video_list.png" alt=""></div>'
        f'<div class="flip-entry-info"><div class="flip-entry-title">{html.escape(title)}</div></div>'
        f"</a></div>"
    )


def folder_page(entries: list[tuple[str, str, str]]) -> bytes:
    body = "".join(entry_html(*e) for e in entries)
    return (
        "<!DOCTYPE html><html><head><title>Shared footage</title>"
        "<style>.flip-entry{display:block}</style></head><body>"
        f'<div class="flip-entries">{body}</div>'
        "<script>window.driveEmbed = {};</script></body></html>"
    ).encode()


EMPTY_FOLDER_PAGE = (
    b"<!DOCTYPE html><html><head><title>Empty</title></head><body>"
    b'<div class="flip-entries"></div></body></html>'
)


def doc_text(*lines: str) -> str:
    """Google Docs txt export: UTF-8 BOM, CRLF line ends."""
    return "﻿" + "\r\n".join(lines) + "\r\n"


def doc_response(text: str) -> httpx.Response:
    return httpx.Response(200, content=text.encode("utf-8"),
                          headers={"Content-Type": "text/plain; charset=utf-8"})


def g_redirect(target: str) -> str:
    """The wrapper Google puts around every link in an exported doc."""
    return (f"https://www.google.com/url?q={quote(target, safe='')}&amp;sa=D&amp;source=editors&amp;ust=1764951490123456"
            f"&amp;usg=AOvVaw1QxYzAbCdEfGhIjKlMnO")


def doc_html(*links: tuple[str, str], prose: tuple[str, ...] = ("Footage for the campaign",)) -> httpx.Response:
    """A Docs export?format=html answer: a paragraph of prose, then one paragraph per (url, link text)."""
    paras = "".join(f'<p class="c0"><span class="c2">{html.escape(t)}</span></p>' for t in prose)
    paras += "".join(
        f'<p class="c0"><span class="c2">see </span><span class="c3"><a class="c4" href="{g_redirect(u)}">{html.escape(t)}</a></span></p>'
        for u, t in links)
    body = ('<html><head><meta content="text/html; charset=UTF-8" http-equiv="content-type">'
            '<style type="text/css">ol{margin:0;padding:0}.c3{color:#1155cc;text-decoration:underline}</style>'
            f'</head><body class="c9 doc-content">{paras}</body></html>')
    return httpx.Response(200, content=body.encode("utf-8"), headers={"Content-Type": "text/html; charset=utf-8"})


class World:
    """A fake Google (and Dropbox) behind fetch.HTTP_CLIENT_FACTORY. Records every request."""

    def __init__(self, monkeypatch):
        self.files: dict[str, httpx.Response] = {}       # drive file id -> response
        self.folders: dict[str, httpx.Response] = {}     # folder id -> embeddedfolderview response
        self.docs: dict[str, httpx.Response] = {}        # doc id -> export response
        self.dropbox: dict[str, httpx.Response] = {}     # path -> response
        self.requests: list[httpx.Request] = []

        def handler(req: httpx.Request) -> httpx.Response:
            self.requests.append(req)
            host, path = req.url.host, req.url.path
            if host == "drive.usercontent.google.com" and path == "/download":
                return self.files.get(req.url.params.get("id", ""), html_response(b"<html>404</html>", 404))
            if host == "drive.google.com" and path == "/embeddedfolderview":
                return self.folders.get(req.url.params.get("id", ""), html_response(b"<html>404</html>", 404))
            if host == "docs.google.com" and path.startswith("/document/d/") and (
                    path.endswith("/export") or path.endswith("/mobilebasic")):
                doc_id = path.split("/")[3]
                return self.docs.get(doc_id, html_response(b"<html>404</html>", 404))
            if host == "www.dropbox.com":
                return self.dropbox.get(path, httpx.Response(404, content=b"nope"))
            if host == "accounts.google.com":
                return html_response(SIGN_IN_PAGE)
            return httpx.Response(404, content=b"unexpected host " + host.encode())

        monkeypatch.setattr(
            fetch, "HTTP_CLIENT_FACTORY",
            lambda: httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True))

    @property
    def hosts(self) -> list[str]:
        return [r.url.host for r in self.requests]

    def drive_ids(self) -> list[str]:
        """Ids requested from the Drive file endpoint, in order."""
        return [r.url.params["id"] for r in self.requests
                if r.url.host == "drive.usercontent.google.com" and r.url.path == "/download"]


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


@pytest.fixture
def no_ytdlp(monkeypatch):
    """yt-dlp must never see a Google Doc, a Drive folder or any other Google link that is not a Drive file.
    A Drive file may fall back to yt-dlp by design, so that call only fails like a real failing fallback.
    Violations are recorded and asserted at teardown, so code that catches an exception cannot hide one."""
    violations: list[str] = []

    def guard(url, dest_dir, max_items=3):
        url = str(url)
        if fetch.gdoc_id(url) or fetch.gdrive_folder_id(url) or (fetch.is_google(url) and not fetch.gdrive_file_id(url)):
            violations.append(url)
            raise AssertionError(f"a Google doc or folder link must never reach yt-dlp: {url}")
        raise RuntimeError("yt-dlp could not download this file")

    monkeypatch.setattr(fetch, "_download_ytdlp", guard)
    yield
    assert violations == [], f"yt-dlp was handed Google doc or folder links: {violations}"


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """dest_dir nested two levels deep (so ../ escapes land inside tmp_path and are seen) plus a private
    system temp dir so a temp file left anywhere is detected."""
    systmp = tmp_path / "systmp"
    systmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(systmp))
    monkeypatch.setenv("TMPDIR", str(systmp))
    dest = tmp_path / "a" / "b" / "dest"
    dest.mkdir(parents=True)

    class Box:
        root = tmp_path
        dest_dir = dest
        tmp = systmp

        @staticmethod
        def files(under: Path | None = None) -> list[Path]:
            return sorted(p for p in (under or tmp_path).rglob("*") if p.is_file())

        @staticmethod
        def names() -> list[str]:
            return sorted(p.name for p in dest.iterdir())

        @staticmethod
        def stray_files() -> list[Path]:
            return [p for p in tmp_path.rglob("*") if p.is_file() and dest not in p.parents]

    return Box


# ---------------------------------------------------------------------------------------------------------------
# is_google
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("url", [
    "https://drive.google.com/file/d/abc/view?usp=sharing",
    "https://docs.google.com/document/d/abc/edit?tab=t.0",
    "https://drive.usercontent.google.com/download?id=abc&export=download",
    "https://Drive.Google.COM/drive/folders/abc",
    "HTTPS://DOCS.GOOGLE.COM/spreadsheets/d/abc/edit",
    "https://DRIVE.USERCONTENT.GOOGLE.COM/download?id=abc",
])
def test_is_google_true_for_google_hosts_any_case(url):
    assert fetch.is_google(url) is True


@pytest.mark.parametrize("url", [
    "https://drive.google.com.evil.io/file/d/abc/view",
    "https://evil.io/drive.google.com/file/d/abc/view",
    "https://notdrive.google.com.example/file/d/abc/view",
    "https://example.com/a.mp4?next=https://drive.google.com/file/d/abc/view",
    "https://www.dropbox.com/scl/fi/abc/x.mp4?dl=0",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://example.com/episode-1",
    "",
])
def test_is_google_false_for_lookalikes_and_other_hosts(url):
    assert fetch.is_google(url) is False


# ---------------------------------------------------------------------------------------------------------------
# id extraction
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("url", [
    f"https://drive.google.com/file/d/{FILE_ID}/view?usp=sharing",
    f"https://drive.google.com/file/d/{FILE_ID}/view",
    f"https://drive.google.com/file/d/{FILE_ID}",
    f"https://drive.google.com/open?id={FILE_ID}",
    f"https://drive.google.com/uc?id={FILE_ID}",
    f"https://drive.google.com/uc?export=download&id={FILE_ID}",
    f"https://drive.google.com/uc?export=download&confirm=t&id={FILE_ID}&authuser=0",
    f"https://drive.usercontent.google.com/download?id={FILE_ID}&export=download&authuser=0",
])
def test_gdrive_file_id_extracts_the_id(url):
    assert fetch.gdrive_file_id(url) == FILE_ID


@pytest.mark.parametrize("url", [
    f"https://drive.google.com/drive/folders/{FOLDER_ID}",
    f"https://drive.google.com/drive/u/0/folders/{FOLDER_ID}",
    f"https://docs.google.com/document/d/{DOC_ID}/edit",
    "https://drive.google.com/drive/my-drive",
    "https://drive.google.com/",
    "https://drive.usercontent.google.com/download?export=download",
    "https://www.dropbox.com/scl/fi/abc/x.mp4?dl=0",
])
def test_gdrive_file_id_none_for_folder_doc_and_unrelated_links(url):
    assert fetch.gdrive_file_id(url) is None


@pytest.mark.parametrize("url", [
    f"https://drive.google.com/drive/folders/{FOLDER_ID}",
    f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=sharing",
    f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=drive_link&resourcekey=0-AbC",
    f"https://drive.google.com/drive/folders/{FOLDER_ID}/",
    f"https://drive.google.com/drive/u/0/folders/{FOLDER_ID}",
    f"https://drive.google.com/drive/u/3/folders/{FOLDER_ID}?usp=sharing",
])
def test_gdrive_folder_id_extracts_the_id_ignoring_query_and_trailing_segments(url):
    assert fetch.gdrive_folder_id(url) == FOLDER_ID


@pytest.mark.parametrize("url", [
    FILE_URL,
    f"https://drive.google.com/open?id={FILE_ID}",
    DOC_URL,
    "https://drive.google.com/drive/my-drive",
    "https://drive.google.com/drive/shared-with-me",
])
def test_gdrive_folder_id_none_for_non_folder_links(url):
    assert fetch.gdrive_folder_id(url) is None


@pytest.mark.parametrize("url", [
    f"https://docs.google.com/document/d/{DOC_ID}/edit?tab=t.0",
    f"https://docs.google.com/document/d/{DOC_ID}/edit?usp=sharing",
    f"https://docs.google.com/document/d/{DOC_ID}/view",
    f"https://docs.google.com/document/d/{DOC_ID}",
])
def test_gdoc_id_extracts_the_id(url):
    assert fetch.gdoc_id(url) == DOC_ID


@pytest.mark.parametrize("url", [
    "https://docs.google.com/spreadsheets/d/1SheetId/edit",
    "https://docs.google.com/forms/d/e/1FormId/viewform",
    "https://docs.google.com/presentation/d/1SlidesId/edit",
    FILE_URL,
    FOLDER_URL,
    "https://www.dropbox.com/scl/fi/abc/x.mp4?dl=0",
])
def test_gdoc_id_none_for_everything_but_documents(url):
    assert fetch.gdoc_id(url) is None


# ---------------------------------------------------------------------------------------------------------------
# Drive file downloads
# ---------------------------------------------------------------------------------------------------------------
def test_file_link_requests_usercontent_download_and_saves_under_content_disposition_name(world, sandbox):
    video = fake_video("clipA")
    world.files[FILE_ID] = drive_video_response(video)

    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir, max_items=3)

    assert len(world.requests) == 1
    req = world.requests[0]
    assert req.method == "GET"
    assert (req.url.scheme, req.url.host, req.url.path) == ("https", "drive.usercontent.google.com", "/download")
    assert dict(parse_qsl(req.url.query.decode())) == {"id": FILE_ID, "export": "download", "confirm": "t"}
    assert [Path(p) for p in out] == [sandbox.dest_dir / "Clip A.mp4"]
    assert (sandbox.dest_dir / "Clip A.mp4").read_bytes() == video
    assert sandbox.names() == ["Clip A.mp4"]  # no .part file left behind
    assert sandbox.files(sandbox.tmp) == []


@pytest.mark.parametrize("url", [
    f"https://drive.google.com/open?id={FILE_ID}",
    f"https://drive.google.com/uc?export=download&id={FILE_ID}",
    f"https://drive.usercontent.google.com/download?id={FILE_ID}&export=download&authuser=0",
])
def test_every_file_link_shape_ends_up_at_the_same_download_request(world, sandbox, url):
    video = fake_video("shapes")
    world.files[FILE_ID] = drive_video_response(video)

    out = fetch.default_downloader(url, sandbox.dest_dir, max_items=3)

    assert world.hosts == ["drive.usercontent.google.com"]
    params = dict(parse_qsl(world.requests[0].url.query.decode()))
    assert params["id"] == FILE_ID and params["export"] == "download" and params["confirm"] == "t"
    assert [Path(p).read_bytes() for p in out] == [video]


def test_file_without_content_disposition_is_saved_as_gdrive_id_mp4(world, sandbox):
    video = fake_video("anon")
    world.files[FILE_ID] = drive_video_response(video, cd=None, ctype="video/mp4")

    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir)

    assert sandbox.names() == [f"gdrive_{FILE_ID}.mp4"]
    assert [Path(p) for p in out] == [sandbox.dest_dir / f"gdrive_{FILE_ID}.mp4"]
    assert (sandbox.dest_dir / f"gdrive_{FILE_ID}.mp4").read_bytes() == video


def test_filename_star_wins_over_plain_filename_and_other_video_extensions_are_kept(world, sandbox):
    video = fake_video("mov")
    world.files[FILE_ID] = drive_video_response(
        video, "attachment; filename=\"fallback.mp4\"; filename*=UTF-8''Real%20Name.MOV")

    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir)

    assert sandbox.names() == ["Real Name.MOV"]
    assert Path(out[0]).read_bytes() == video


def test_content_disposition_path_traversal_cannot_escape_dest_dir(world, sandbox):
    video = fake_video("evil")
    world.files[FILE_ID] = drive_video_response(
        video, "attachment; filename=\"x.mp4\"; filename*=UTF-8''..%2F..%2Fevil.mp4")

    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir)

    assert sandbox.stray_files() == []
    assert [Path(p).parent for p in out] == [sandbox.dest_dir]
    assert Path(out[0]).read_bytes() == video


@pytest.mark.parametrize("ctype", ["text/html", "text/html; charset=utf-8"])
def test_private_file_virus_scan_page_raises_not_publicly_downloadable_and_leaves_nothing(world, sandbox, ctype):
    world.files[FILE_ID] = httpx.Response(200, content=VIRUS_SCAN_PAGE, headers={"Content-Type": ctype})

    with pytest.raises(RuntimeError, match="not publicly downloadable"):
        fetch.default_downloader(FILE_URL, sandbox.dest_dir)

    assert sandbox.names() == []
    assert sandbox.files() == []


def test_private_file_that_redirects_to_google_sign_in_raises_not_publicly_downloadable(world, sandbox):
    world.files[FILE_ID] = httpx.Response(
        302, headers={"Location": "https://accounts.google.com/ServiceLogin?service=wise&continue=https%3A%2F%2Fdrive.google.com"})

    with pytest.raises(RuntimeError, match="not publicly downloadable"):
        fetch.default_downloader(FILE_URL, sandbox.dest_dir)

    assert world.hosts == ["drive.usercontent.google.com", "accounts.google.com"]
    assert sandbox.files() == []


@pytest.mark.parametrize("name,ctype", [
    ("Brief.pdf", "application/pdf"),
    ("cover.jpg", "image/jpeg"),
    ("notes.txt", "text/plain"),
])
def test_non_video_file_is_not_kept_and_returns_empty_list(world, sandbox, name, ctype):
    world.files[FILE_ID] = drive_video_response(b"not a video at all" * 50, cd_for(name), ctype)

    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir)

    assert list(out) == []
    assert sandbox.files() == []


@pytest.mark.parametrize("status", [403, 404, 429, 500])
def test_non_2xx_answer_raises_and_leaves_no_file(world, sandbox, status):
    world.files[FILE_ID] = html_response(b"<html><body>Error</body></html>", status)

    with pytest.raises(Exception):
        fetch.default_downloader(FILE_URL, sandbox.dest_dir)

    assert sandbox.files() == []


def test_failed_stream_midway_leaves_no_part_file(world, sandbox):
    def chunks():
        yield b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000
        raise httpx.ReadError("connection reset")

    world.files[FILE_ID] = httpx.Response(
        200, content=chunks(), headers={"Content-Type": "application/octet-stream",
                                        "Content-Disposition": CD_CLIP_A})

    with pytest.raises(Exception):
        fetch.default_downloader(FILE_URL, sandbox.dest_dir)

    assert sandbox.files() == []


# ---------------------------------------------------------------------------------------------------------------
# Drive folders
# ---------------------------------------------------------------------------------------------------------------
def serve_videos(world, entries):
    """Register a download response for each (kind, id, title) file entry; return {id: bytes}."""
    blobs = {}
    for kind, item_id, title in entries:
        if kind == "file":
            blobs[item_id] = fake_video(title)
            world.files[item_id] = drive_video_response(blobs[item_id], cd_for(title))
    return blobs


def test_folder_lists_embeddedfolderview_then_downloads_each_video_sorted_by_title(world, sandbox):
    # ids are in the opposite order to the titles, and the markup order is neither, so only a title sort passes
    entries = [
        ("file", "mm5BBB", "ep02_main.mov"),
        ("file", "aa1CCC", "ep03_outro.mkv"),
        ("file", "zz9AAA", "ep01_intro.mp4"),
    ]
    world.folders[FOLDER_ID] = httpx.Response(
        200, content=folder_page(entries), headers={"Content-Type": "text/html; charset=utf-8"})
    blobs = serve_videos(world, entries)

    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir, max_items=3)

    first = world.requests[0]
    assert first.method == "GET"
    assert (first.url.host, first.url.path) == ("drive.google.com", "/embeddedfolderview")
    assert first.url.params["id"] == FOLDER_ID
    assert world.drive_ids() == ["zz9AAA", "mm5BBB", "aa1CCC"]
    for r in world.requests[1:]:
        assert dict(parse_qsl(r.url.query.decode()))["export"] == "download"
        assert dict(parse_qsl(r.url.query.decode()))["confirm"] == "t"
    assert sandbox.names() == ["ep01_intro.mp4", "ep02_main.mov", "ep03_outro.mkv"]
    assert {Path(p).name for p in out} == set(sandbox.names())
    assert (sandbox.dest_dir / "ep01_intro.mp4").read_bytes() == blobs["zz9AAA"]
    assert (sandbox.dest_dir / "ep02_main.mov").read_bytes() == blobs["mm5BBB"]
    assert (sandbox.dest_dir / "ep03_outro.mkv").read_bytes() == blobs["aa1CCC"]
    assert sandbox.files(sandbox.tmp) == []


@pytest.mark.parametrize("folder_url", [
    f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=drive_link",
    f"https://drive.google.com/drive/u/0/folders/{FOLDER_ID}",
])
def test_folder_link_variants_list_the_same_folder_id(world, sandbox, folder_url):
    entries = [("file", "only1", "solo.mp4")]
    world.folders[FOLDER_ID] = httpx.Response(
        200, content=folder_page(entries), headers={"Content-Type": "text/html"})
    serve_videos(world, entries)

    out = fetch.default_downloader(folder_url, sandbox.dest_dir)

    assert world.requests[0].url.params["id"] == FOLDER_ID
    assert [Path(p).name for p in out] == ["solo.mp4"]


def test_folder_video_extensions_match_case_insensitively(world, sandbox):
    entries = [
        ("file", "idU1", "d1_Final.MP4"),
        ("file", "idU2", "d2_b.Mov"),
        ("file", "idU3", "d3_c.M4V"),
        ("file", "idU4", "d4_raw.mpeg"),
        ("file", "idU5", "d5_cut.TS"),
    ]
    world.folders[FOLDER_ID] = httpx.Response(200, content=folder_page(entries), headers={"Content-Type": "text/html"})
    serve_videos(world, entries)

    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)

    assert world.drive_ids() == ["idU1", "idU2", "idU3", "idU4", "idU5"]
    assert sandbox.names() == sorted(t for _, _, t in entries)
    assert len(out) == 5


def test_folder_skips_non_footage_subfolders_and_non_video_files(world, sandbox):
    entries = [
        ("folder", "subFolderId77", "Logos"),
        ("file", "pdfId1", "brief.pdf"),
        ("file", "v1Id", "v1_good.mp4"),
        ("file", "jpgId2", "thumb.jpg"),
        ("file", "txtId3", "notes.mp4.txt"),
        ("file", "docxId4", "script.docx"),
        ("file", "v2Id", "v2_good.webm"),
    ]
    world.folders[FOLDER_ID] = httpx.Response(200, content=folder_page(entries), headers={"Content-Type": "text/html"})
    serve_videos(world, entries)

    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)

    assert world.drive_ids() == ["v1Id", "v2Id"]
    assert len(world.requests) == 3  # the listing and two downloads: nothing for the non-footage subfolder, pdf, jpg, txt, docx
    assert not any("subFolderId77" in str(r.url) for r in world.requests)
    assert sandbox.names() == ["v1_good.mp4", "v2_good.webm"]
    assert len(out) == 2


def test_folder_downloads_at_most_max_folder_items_first_by_title(world, sandbox):
    assert fetch.MAX_FOLDER_ITEMS == 10
    entries = [("file", f"f{n:02d}", f"clip{n:02d}.mp4") for n in range(13, 0, -1)]  # markup in reverse
    world.folders[FOLDER_ID] = httpx.Response(200, content=folder_page(entries), headers={"Content-Type": "text/html"})
    serve_videos(world, entries)

    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir, max_items=3)

    assert world.drive_ids() == [f"f{n:02d}" for n in range(1, 11)]
    assert len(out) == 10
    assert sandbox.names() == [f"clip{n:02d}.mp4" for n in range(1, 11)]


@pytest.mark.parametrize("page", [
    EMPTY_FOLDER_PAGE,
    SIGN_IN_PAGE,
    b"<html><body>You need access. Request access to this folder.</body></html>",
])
def test_folder_with_no_entries_raises_listing_empty_or_private(world, sandbox, page):
    world.folders[FOLDER_ID] = html_response(page)

    with pytest.raises(RuntimeError, match="folder listing empty or private"):
        fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)

    assert world.drive_ids() == []
    assert sandbox.files() == []


def test_folder_with_entries_but_no_videos_raises_no_video_files(world, sandbox):
    entries = [
        ("folder", "subA", "Raw footage"),
        ("file", "pdf1", "brief.pdf"),
        ("file", "img1", "cover.png"),
    ]
    world.folders[FOLDER_ID] = httpx.Response(200, content=folder_page(entries), headers={"Content-Type": "text/html"})
    world.folders["subA"] = html_response(EMPTY_FOLDER_PAGE)

    with pytest.raises(RuntimeError, match=re.escape("drive folder has no video files (1 subfolders searched)")):
        fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)

    assert world.drive_ids() == []
    assert sandbox.files() == []


# ---------------------------------------------------------------------------------------------------------------
# Google Docs
# ---------------------------------------------------------------------------------------------------------------
def drive_link(item_id: str) -> str:
    return f"https://drive.google.com/file/d/{item_id}/view?usp=sharing"


def test_doc_requests_html_export_and_downloads_dropbox_and_drive_links(world, sandbox):
    drop_video, drive_video = fake_video("dropbox-clip"), fake_video("drive-clip")
    world.docs[DOC_ID] = doc_html(
        (DROPBOX_URL, "Main episode (Dropbox)"),
        (drive_link(FILE_ID), "B-roll on Drive, please credit the host"),
    )
    world.dropbox["/scl/fi/abc123xyz/Clip 01.mp4"] = drive_video_response(
        drop_video, cd_for("Clip 01.mp4"), "video/mp4")  # httpx decodes %20 in url.path
    world.files[FILE_ID] = drive_video_response(drive_video, CD_CLIP_A)

    out = fetch.default_downloader(DOC_URL, sandbox.dest_dir, max_items=3)

    export = world.requests[0]
    assert export.method == "GET"
    assert (export.url.scheme, export.url.host, export.url.path) == (
        "https", "docs.google.com", f"/document/d/{DOC_ID}/export")
    assert dict(parse_qsl(export.url.query.decode())) == {"format": "html"}
    assert world.hosts == ["docs.google.com", "www.dropbox.com", "drive.usercontent.google.com"]
    dropbox_req = world.requests[1]
    assert dict(parse_qsl(dropbox_req.url.query.decode()))["dl"] == "1"
    assert sandbox.names() == ["Clip 01.mp4", "Clip A.mp4"]
    assert (sandbox.dest_dir / "Clip 01.mp4").read_bytes() == drop_video
    assert (sandbox.dest_dir / "Clip A.mp4").read_bytes() == drive_video
    assert {Path(p).name for p in out} == {"Clip 01.mp4", "Clip A.mp4"}
    assert sandbox.files(sandbox.tmp) == []


@pytest.mark.parametrize("trail", [")", ".", ",", ";", '"', "'", ">", "]", ").", '".', ">."])
def test_doc_link_trailing_punctuation_is_stripped_before_download(world, sandbox, trail):
    video = fake_video("punct")
    world.docs[DOC_ID] = doc_response(doc_text(
        "Raw footage",
        f"see https://www.dropbox.com/s/abc123/raw_clip.mp4{trail} for the full file",
    ))
    world.dropbox["/s/abc123/raw_clip.mp4"] = drive_video_response(video, cd_for("raw_clip.mp4"), "video/mp4")

    out = fetch.default_downloader(DOC_URL, sandbox.dest_dir)

    assert [r.url.host for r in world.requests] == ["docs.google.com", "www.dropbox.com"]
    assert world.requests[1].url.path == "/s/abc123/raw_clip.mp4"
    assert dict(parse_qsl(world.requests[1].url.query.decode()))["dl"] == "1"
    assert [Path(p).read_bytes() for p in out] == [video]


def test_doc_links_wrapped_in_brackets_and_quotes_are_extracted(world, sandbox):
    world.docs[DOC_ID] = doc_response(doc_text(
        f'<{drive_link("idAngle")}>',
        f'["{drive_link("idQuote")}"]',
        f"({drive_link('idParen')})",
    ))
    for item in ("idAngle", "idQuote", "idParen"):
        world.files[item] = drive_video_response(fake_video(item), cd_for(f"{item}.mp4"))

    out = fetch.default_downloader(DOC_URL, sandbox.dest_dir)

    assert world.drive_ids() == ["idAngle", "idQuote", "idParen"]
    assert sandbox.names() == ["idAngle.mp4", "idParen.mp4", "idQuote.mp4"]
    assert len(out) == 3


def test_doc_links_are_deduplicated_keeping_first_seen_order(world, sandbox):
    world.docs[DOC_ID] = doc_response(doc_text(
        f"First: {drive_link('idOne')}",
        f"Second: {drive_link('idTwo')}",
        f"First again: {drive_link('idOne')}",
        f"Third: {drive_link('idThree')}.",
        f"Second again: {drive_link('idTwo')}",
    ))
    for item in ("idOne", "idTwo", "idThree"):
        world.files[item] = drive_video_response(fake_video(item), cd_for(f"{item}.mp4"))

    out = fetch.default_downloader(DOC_URL, sandbox.dest_dir)

    assert world.drive_ids() == ["idOne", "idTwo", "idThree"]
    assert len(out) == 3


def test_doc_follows_a_nested_google_doc_one_level_and_drops_sheets_forms_slides_and_itself(world, sandbox):
    other_id, nested_file = "1OtherDoc", "idNested"
    world.docs[DOC_ID] = doc_html(
        ("https://docs.google.com/spreadsheets/d/1SheetId/edit?usp=sharing", "Tracker"),
        ("https://docs.google.com/forms/d/e/1FormId/viewform", "Signup"),
        ("https://docs.google.com/presentation/d/1SlidesId/edit#slide=id.p", "Deck"),
        (f"https://docs.google.com/document/d/{other_id}/edit", "Other doc"),
        (f"https://docs.google.com/document/d/{DOC_ID}/edit?usp=sharing", "This doc"),
        (drive_link(FILE_ID), "Footage"),
    )
    world.docs[other_id] = doc_html((drive_link(nested_file), "More footage"))
    video, nested_video = fake_video("only"), fake_video("nested")
    world.files[FILE_ID] = drive_video_response(video, CD_CLIP_A)
    world.files[nested_file] = drive_video_response(nested_video, cd_for("Nested.mp4"))

    out = fetch.default_downloader(DOC_URL, sandbox.dest_dir)

    doc_requests = [r for r in world.requests if r.url.host == "docs.google.com"]
    assert sorted(r.url.path.split("/")[3] for r in doc_requests) == sorted([DOC_ID, other_id]), \
        "only the doc and the one nested doc are fetched; sheets, forms, slides and the doc itself are not"
    assert all(r.url.path.startswith("/document/d/") for r in doc_requests)
    assert sorted(world.drive_ids()) == sorted([FILE_ID, nested_file])
    assert sorted(Path(p).read_bytes() for p in out) == sorted([video, nested_video])


def test_doc_takes_at_most_ten_links(world, sandbox):
    ids = [f"vid{n:02d}" for n in range(14)]
    world.docs[DOC_ID] = doc_response(doc_text(*[f"clip {i}: {drive_link(i)}" for i in ids]))
    for item in ids:
        world.files[item] = drive_video_response(fake_video(item), cd_for(f"{item}.mp4"))

    out = fetch.default_downloader(DOC_URL, sandbox.dest_dir, max_items=3)

    assert world.drive_ids() == ids[:10]
    assert len(world.requests) == 11
    assert len(out) == 10


def test_doc_with_a_drive_folder_link_downloads_the_folder_videos(world, sandbox):
    entries = [("file", "inA", "part1.mp4"), ("file", "inB", "part2.mp4")]
    world.folders[FOLDER_ID] = httpx.Response(200, content=folder_page(entries), headers={"Content-Type": "text/html"})
    blobs = serve_videos(world, entries)
    world.docs[DOC_ID] = doc_response(doc_text(f"All the footage lives here: {FOLDER_URL}"))

    out = fetch.default_downloader(DOC_URL, sandbox.dest_dir)

    assert [(r.url.host, r.url.path) for r in world.requests][:2] == [
        ("docs.google.com", f"/document/d/{DOC_ID}/export"),
        ("drive.google.com", "/embeddedfolderview"),
    ]
    assert sandbox.names() == ["part1.mp4", "part2.mp4"]
    assert (sandbox.dest_dir / "part1.mp4").read_bytes() == blobs["inA"]
    assert len(out) == 2


def test_doc_skips_a_failing_link_and_still_downloads_the_others(world, sandbox):
    good = fake_video("good")
    world.docs[DOC_ID] = doc_response(doc_text(
        f"Private one: {drive_link('idPrivate')}",
        f"Deleted one: {drive_link('idMissing')}",
        f"Working one: {drive_link('idGood')}",
    ))
    world.files["idPrivate"] = html_response(VIRUS_SCAN_PAGE)
    world.files["idGood"] = drive_video_response(good, cd_for("good.mp4"))
    # idMissing is not registered: the fake Google answers 404

    out = fetch.default_downloader(DOC_URL, sandbox.dest_dir)

    assert world.drive_ids() == ["idPrivate", "idMissing", "idGood"]
    assert sandbox.names() == ["good.mp4"]
    assert [Path(p).read_bytes() for p in out] == [good]


@pytest.mark.parametrize("response", [
    httpx.Response(404, content=b"<html>Sorry, unable to open the file</html>", headers={"Content-Type": "text/html"}),
    httpx.Response(403, content=b"<html>Forbidden</html>", headers={"Content-Type": "text/html"}),
    httpx.Response(200, content=SIGN_IN_PAGE, headers={"Content-Type": "text/html; charset=utf-8"}),
    httpx.Response(302, headers={"Location": "https://accounts.google.com/ServiceLogin?continue=docs"}),
])
def test_private_doc_raises_google_doc_not_public(world, sandbox, response):
    world.docs[DOC_ID] = response

    with pytest.raises(RuntimeError, match=re.escape(NOT_PUBLIC)):
        fetch.default_downloader(DOC_URL, sandbox.dest_dir)

    assert world.drive_ids() == []
    assert sandbox.files() == []


@pytest.mark.parametrize("lines", [
    ["Just prose, no links at all.", "Please clip the funniest moments."],
    ["Sheet: https://docs.google.com/spreadsheets/d/1SheetId/edit",
     "Form: https://docs.google.com/forms/d/e/1FormId/viewform",
     f"Self: https://docs.google.com/document/d/{DOC_ID}/edit"],
    [],
])
def test_doc_without_footage_links_raises_has_no_footage_links(world, sandbox, lines):
    world.docs[DOC_ID] = doc_response(doc_text(*lines))

    with pytest.raises(RuntimeError, match="google doc has no footage links"):
        fetch.default_downloader(DOC_URL, sandbox.dest_dir)

    assert [(r.url.host, r.url.path) for r in world.requests] == [
        ("docs.google.com", f"/document/d/{DOC_ID}/export")]


def test_doc_where_every_link_fails_raises_no_footage_link_could_be_downloaded(world, sandbox):
    world.docs[DOC_ID] = doc_response(doc_text(
        f"Private: {drive_link('idPrivate')}",
        f"Gone: {drive_link('idGone')}",
        "Dropbox: https://www.dropbox.com/s/zzz999/lost.mp4?dl=0",
    ))
    world.files["idPrivate"] = html_response(VIRUS_SCAN_PAGE)
    world.files["idGone"] = html_response(b"<html>Not found</html>", 404)
    # the Dropbox path is not registered: 404

    with pytest.raises(RuntimeError, match="no footage link in the google doc could be downloaded"):
        fetch.default_downloader(DOC_URL, sandbox.dest_dir)

    assert world.drive_ids() == ["idPrivate", "idGone"]
    assert "www.dropbox.com" in world.hosts
    assert sandbox.files() == []


def test_doc_youtube_link_goes_to_ytdlp_while_drive_link_is_downloaded_directly(world, sandbox, monkeypatch):
    youtube = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    calls = []

    def record(url, dest_dir, max_items=3):
        calls.append((url, Path(dest_dir), max_items))
        return []

    monkeypatch.setattr(fetch, "_download_ytdlp", record)
    video = fake_video("with-yt")
    world.docs[DOC_ID] = doc_response(doc_text(
        f"Full episode: {youtube}",
        f"Highlights: {drive_link(FILE_ID)}",
    ))
    world.files[FILE_ID] = drive_video_response(video, CD_CLIP_A)

    out = fetch.default_downloader(DOC_URL, sandbox.dest_dir, max_items=3)

    assert [c[0] for c in calls] == [youtube]
    assert calls[0][1] == sandbox.dest_dir
    assert world.drive_ids() == [FILE_ID]
    assert not any(r.url.host.endswith("youtube.com") for r in world.requests)
    assert [Path(p).read_bytes() for p in out] == [video]


# ---------------------------------------------------------------------------------------------------------------
# non-footage and unsupported Google links
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("url", [
    "https://docs.google.com/spreadsheets/d/1SheetId/edit?usp=sharing",
    "https://docs.google.com/spreadsheets/d/1SheetId/edit#gid=0",
    "https://docs.google.com/forms/d/e/1FAIpQLSf_abc/viewform",
    "https://docs.google.com/forms/d/1FormId/edit",
    "https://docs.google.com/presentation/d/1SlidesId/edit?usp=sharing",
    "https://docs.google.com/presentation/d/1SlidesId/present",
])
def test_sheets_forms_and_slides_raise_not_footage_with_zero_requests(world, sandbox, url):
    with pytest.raises(RuntimeError, match="not footage"):
        fetch.default_downloader(url, sandbox.dest_dir)

    assert world.requests == []
    assert sandbox.files() == []


@pytest.mark.parametrize("url", [
    "https://drive.google.com/drive/my-drive",
    "https://drive.google.com/drive/shared-with-me",
    "https://drive.google.com/",
])
def test_unrecognized_google_link_raises_unsupported_and_never_reaches_ytdlp(world, sandbox, url):
    with pytest.raises(RuntimeError, match="unsupported google link"):
        fetch.default_downloader(url, sandbox.dest_dir)

    assert world.requests == []
    assert sandbox.files() == []


@pytest.mark.parametrize("url", [
    FILE_URL,
    FOLDER_URL,
    DOC_URL,
    "https://docs.google.com/spreadsheets/d/1SheetId/edit",
    "https://drive.google.com/drive/my-drive",
])
def test_no_google_link_ever_reaches_ytdlp_even_when_google_answers_with_errors(world, sandbox, url):
    # every Google endpoint answers 500; whatever the outcome, yt-dlp (which raises AssertionError here) is never used
    world.files[FILE_ID] = html_response(b"<html>boom</html>", 500)
    world.folders[FOLDER_ID] = html_response(b"<html>boom</html>", 500)
    world.docs[DOC_ID] = html_response(b"<html>boom</html>", 500)

    try:
        fetch.default_downloader(url, sandbox.dest_dir)
    except AssertionError:
        raise
    except Exception:
        pass

    assert sandbox.files() == []
