"""Footage fetch fixes from live failures (spec: fetch-spec.md, R1 to R6). Written from the spec and the public names.

Public surface used:
  autoclip.fetch.classify(url) -> "gdoc" | "gdrive_file" | "gdrive_folder" | "dropbox" | "video_site" | "direct_file" | "unknown"
  autoclip.fetch.links_from_gdoc_html(html) -> list[str]
  autoclip.fetch.gdrive_file_id(url) -> str | None
  autoclip.fetch.default_downloader(url, dest_dir, max_items=3) -> list[Path]   (raises with the error text)
  autoclip.fetch.run(conn, cfg, campaign_id, downloader=None) -> list[Source]
  autoclip.loop.fetch_allowed(conn, cfg, campaign_id, now, head=...) -> bool, and loop.heavy_job(cfg)

Seams (discovered from the existing suite; the spec only says "injectable functions"):
  * Network: `fetch.HTTP_CLIENT_FACTORY` (a zero argument callable returning an httpx.Client), pointed at an
    httpx.MockTransport. This is what test_fetch_google.py and test_fetch_dropbox.py use. The fake Google answers
    like the real one: Docs export HTML, Drive downloads with Content-Disposition, HTML sign-in, virus-scan and
    quota pages, embeddedfolderview folder listings, 302 redirects to accounts.google.com for a private doc.
  * The yt-dlp runner: `fetch._download_ytdlp(url, dest_dir, max_items)` is replaced by a recording fake (the same
    name the older tests patch). For the "newest yt-dlp" rule the real runner is used and subprocess.run and Popen
    are replaced by a capture (the boundary it crosses).
  * The head the loop records at a failure and compares in fetch_allowed is read through
    `autoclip.selfupdate.default_git` (the one git runner of the code base), replaced here by a fake that answers
    the head under test. A failure is produced the way the loop produces it: heavy_job with fetch.run failing.
  * Time is the movable FakeClock (the loop reads the clock itself in heavy_job); fetch_allowed gets `now`.

Not covered, and why: "log the yt-dlp version used once per process" (no seam or field is named for it), and the exact
field names of the "fetch produced no sources" event beyond the campaign id (the spec names the content, not the keys;
the tests look for the link kinds and reasons anywhere in the record).
"""
from __future__ import annotations

import html as htmllib
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from conftest import make_campaign
from loopclock import active_clock
from loopkit import utcnow  # noqa: F401  (importing it installs the fixed midday clock for this module, see conftest)
from test_join_gate_nospeech import MAX_FAILS, add_joined, env, kv, kv_set, loop, now  # noqa: F401  (pytest fixtures)

from autoclip import fetch

REAL_FETCH_RUN = fetch.run  # the join gate env fixture replaces fetch.run by a no-op; the real one is kept here

DOC_ID = "1DocAbC_123-xyz"
DOC2_ID = "1SecondDoc_456-uvw"
DOC3_ID = "1ThirdDoc_789-rst"
FILE_ID = "1AbC_dEf-GhIjKlMnOpQrStUvWxYz0123"
FOLDER_ID = "1FoLdEr_Id-9876xyz"
YT_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
DROPBOX_FOLDER = "https://www.dropbox.com/scl/fo/abc123def/AAxyzQ?rlkey=key123&e=1&dl=0"
FILE_URL = f"https://drive.google.com/file/d/{FILE_ID}/view?usp=sharing"
FOLDER_URL = f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=sharing"
DOC_URL = f"https://docs.google.com/document/d/{DOC_ID}/edit?tab=t.0"

NOT_PUBLIC = "google doc is not public: ask the campaign owner or open it once in the browser"


def fake_video(tag: str, size: int = 3000) -> bytes:
    seed = sum(ord(c) for c in tag) or 1
    return b"\x00\x00\x00\x18ftypmp42" + tag.encode() + b"\x00" + bytes((i * 37 + seed) % 256 for i in range(size))


# ================================================================================================================
# R1 classify
# ================================================================================================================
GDOC_URLS = [
    f"https://docs.google.com/document/d/{DOC_ID}/edit",
    f"https://docs.google.com/document/d/{DOC_ID}/edit?tab=t.0",
    f"https://docs.google.com/document/d/{DOC_ID}/edit?usp=sharing",
    f"https://docs.google.com/document/d/{DOC_ID}/edit?tab=t.abc123#heading=h.x1y2z3",
    f"https://docs.google.com/document/d/{DOC_ID}/view",
    f"https://docs.google.com/document/d/{DOC_ID}/preview",
    f"https://docs.google.com/document/d/{DOC_ID}/pub",
    f"https://docs.google.com/document/d/{DOC_ID}",
    f"https://docs.google.com/document/d/{DOC_ID}/",
    f"https://docs.google.com/document/u/0/d/{DOC_ID}/edit",
    f"https://docs.google.com/document/u/1/d/{DOC_ID}/edit?tab=t.0",
    "https://docs.google.com/document/d/e/2PACX-1vQ_abcDEF123-ghiJKL/pub",
    f"HTTPS://DOCS.GOOGLE.COM/document/d/{DOC_ID}/edit",
]


@pytest.mark.parametrize("url", GDOC_URLS)
def test_every_google_doc_shape_is_classified_gdoc(url):
    assert fetch.classify(url) == "gdoc"


@pytest.mark.parametrize("url", [
    f"https://drive.google.com/file/d/{FILE_ID}/view",
    f"https://drive.google.com/file/d/{FILE_ID}/view?usp=sharing",
    f"https://drive.google.com/file/d/{FILE_ID}/view?usp=drive_link&resourcekey=0-AbCdEf",
    f"https://drive.google.com/file/d/{FILE_ID}",
    f"https://drive.google.com/file/u/0/d/{FILE_ID}/view",
    f"https://drive.google.com/file/u/2/d/{FILE_ID}/view?usp=sharing",
    f"https://drive.google.com/open?id={FILE_ID}",
    f"https://drive.google.com/uc?id={FILE_ID}",
    f"https://drive.google.com/uc?export=download&id={FILE_ID}",
    f"https://drive.usercontent.google.com/download?id={FILE_ID}&export=download&authuser=0",
])
def test_drive_file_shapes_are_classified_gdrive_file(url):
    assert fetch.classify(url) == "gdrive_file"


@pytest.mark.parametrize("url", [
    f"https://drive.google.com/drive/folders/{FOLDER_ID}",
    f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=sharing",
    f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=drive_link&resourcekey=0-AbC",
    f"https://drive.google.com/drive/folders/{FOLDER_ID}/",
    f"https://drive.google.com/drive/u/0/folders/{FOLDER_ID}",
    f"https://drive.google.com/drive/u/3/folders/{FOLDER_ID}?usp=sharing",
])
def test_drive_folder_shapes_are_classified_gdrive_folder(url):
    assert fetch.classify(url) == "gdrive_folder"


@pytest.mark.parametrize("url", [
    "https://www.dropbox.com/scl/fi/abc123xyz/Clip%2001.mp4?rlkey=k3y&st=s7t&dl=0",
    DROPBOX_FOLDER,
    "https://www.dropbox.com/s/abc123/episode.mp4?dl=0",
    "https://www.dropbox.com/sh/abc123/AAxyz?dl=0",
    "https://dropbox.com/scl/fi/abc/x.mov?rlkey=k",
    "https://dl.dropboxusercontent.com/s/abc123/episode.mp4",
])
def test_dropbox_links_are_classified_dropbox_even_when_they_end_in_a_video_extension(url):
    assert fetch.classify(url) == "dropbox"


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
    "https://youtu.be/dQw4w9WgXcQ",
    "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com/shorts/abc123XYZ_-",
    "https://www.youtube.com/@TheTourPodcast/videos",
    "https://www.youtube.com/playlist?list=PLabc123",
    "https://www.twitch.tv/videos/2012345678",
    "https://www.twitch.tv/somestreamer/clip/FunnyClipSlug-AbC123",
    "https://clips.twitch.tv/FunnyClipSlug-AbC123",
])
def test_youtube_and_twitch_links_are_classified_video_site(url):
    assert fetch.classify(url) == "video_site"


@pytest.mark.parametrize("url", [
    "https://cdn.example.com/files/episode-1.mp4",
    "https://cdn.example.com/files/episode-1.MP4?token=abc&expires=123",
    "https://example.com/a/b/clip.mov",
    "https://example.com/dl/clip.webm?x=1",
    "https://example.com/a.mkv",
])
def test_a_link_to_a_video_file_is_classified_direct_file(url):
    assert fetch.classify(url) == "direct_file"


@pytest.mark.parametrize("url", [
    "",
    "   ",
    "not a url",
    "ftp://example.com/episode.mp4",
    "mailto:owner@example.com",
    "javascript:alert(1)",
    "https://example.com/episode-1",
    "https://example.com/brief.pdf",
    "https://www.example.com/",
    "https://drive.google.com.evil.io/file/d/abc/view",
    "https://evil.io/drive.google.com/file/d/abc/view",
    "https://example.com/?next=https://docs.google.com/document/d/abc/edit",
    "https://example.com/?u=https://www.youtube.com/watch?v=abc",
    "https://docs.google.com.evil.io/document/d/abc/edit",
])
def test_junk_and_lookalikes_are_classified_unknown(url):
    assert fetch.classify(url) == "unknown"


def test_classify_always_answers_one_of_the_seven_words_and_never_raises():
    allowed = {"gdoc", "gdrive_file", "gdrive_folder", "dropbox", "video_site", "direct_file", "unknown"}
    for url in [*GDOC_URLS, FILE_URL, FOLDER_URL, DROPBOX_FOLDER, YT_URL, "", "\x00", "http://[bad", "é" * 300, None]:
        assert fetch.classify(url) in allowed


@pytest.mark.parametrize("url", [
    f"https://drive.google.com/file/u/0/d/{FILE_ID}/view",
    f"https://drive.google.com/file/u/2/d/{FILE_ID}/view?usp=sharing",
])
def test_gdrive_file_id_reads_the_id_from_the_u_n_shape_too(url):
    assert fetch.gdrive_file_id(url) == FILE_ID


# ================================================================================================================
# R2 links_from_gdoc_html on HTML shaped like a real Google Docs export
# ================================================================================================================
def g_redirect(target: str, *, encode: bool = True) -> str:
    """The wrapper Google puts around every link in an exported doc."""
    q = quote(target, safe="") if encode else target
    return (f"https://www.google.com/url?q={q}&amp;sa=D&amp;source=editors&amp;ust=1764951490123456"
            f"&amp;usg=AOvVaw1QxYzAbCdEfGhIjKlMnO")


def gdoc_html(*sections: str) -> str:
    style = ("<style type=\"text/css\">@import url('https://themes.googleusercontent.com/fonts/css?kit=abc');"
             "ol{margin:0;padding:0}table td,table th{padding:0}.c3{color:#1155cc;text-decoration:underline}"
             ".c0{padding-top:0pt;padding-bottom:0pt;line-height:1.15;text-align:left}</style>")
    body = "".join(f'<div class="tab" id="t.{i}">{s}</div>' for i, s in enumerate(sections))
    return ('<html><head><meta content="text/html; charset=UTF-8" http-equiv="content-type">' + style +
            '</head><body class="c9 doc-content">' + body + "</body></html>")


def para(inner: str) -> str:
    return f'<p class="c0"><span class="c2">{inner}</span></p>'


def anchor(href: str, text: str) -> str:
    return f'<span class="c3"><a class="c4" href="{href}">{text}</a></span>'


TAB_ONE = (
    para("Footage brief for the Daily Podcast campaign. ")
    + para("Raw folder: " + anchor(g_redirect(DROPBOX_FOLDER), "Download the raw footage here"))
    + para("Episode on youtube: " + anchor(g_redirect(YT_URL, encode=True), "watch the full episode"))
    + para("Drive copy: " + anchor(g_redirect(FILE_URL), "backup copy"))
    + para("Questions? " + anchor("mailto:clips@example.com", "clips@example.com"))
    + para("Jump to " + anchor("#heading=h.abc123xyz", "the rules section"))
    + para("Plain text link: https://cdn.example.com/files/episode-7.mp4 and (https://youtu.be/abcDEF12345).")
    + para("Same raw folder again: " + anchor(g_redirect(DROPBOX_FOLDER), DROPBOX_FOLDER))
)
TAB_TWO = (
    para("Second tab, extra footage")
    + para(anchor(g_redirect(f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=sharing"), "extra folder"))
    + para("Twitch VOD: " + anchor(g_redirect("https://www.twitch.tv/videos/2012345678"), "stream VOD"))
    + para("Plain again: https://youtu.be/abcDEF12345")
)


def links() -> list[str]:
    return fetch.links_from_gdoc_html(gdoc_html(TAB_ONE, TAB_TWO))


def test_google_redirect_wrappers_are_unwrapped_to_the_real_targets():
    out = links()
    assert DROPBOX_FOLDER in out, out
    assert YT_URL in out
    assert FILE_URL in out
    assert f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=sharing" in out
    assert "https://www.twitch.tv/videos/2012345678" in out


def test_no_redirect_wrapper_or_tracking_parameter_survives_in_any_result():
    for url in links():
        assert "google.com/url" not in url, url
        assert "&sa=" not in url and "?sa=" not in url and "ust=" not in url and "usg=" not in url, url
        assert "&amp;" not in url, f"html escapes must be decoded: {url}"


def test_percent_encoded_targets_are_decoded_once_and_keep_their_own_query():
    out = links()
    dropbox = [u for u in out if "dropbox.com/scl/fo" in u]
    assert dropbox == [DROPBOX_FOLDER], f"rlkey, e and dl must stay on the Dropbox link: {dropbox}"


def test_links_whose_text_is_not_the_url_are_collected_by_their_href():
    out = links()
    assert "Download the raw footage here" not in " ".join(out)
    assert DROPBOX_FOLDER in out


def test_plain_text_urls_are_collected_and_trailing_punctuation_is_not_part_of_them():
    out = links()
    assert "https://cdn.example.com/files/episode-7.mp4" in out
    assert "https://youtu.be/abcDEF12345" in out, out
    assert not any(u.endswith((")", ".", ",", ";")) for u in out), out


def test_duplicate_links_appear_once_and_in_first_seen_order():
    out = links()
    assert len(out) == len(set(out)), f"duplicates in {out}"
    assert out.count(DROPBOX_FOLDER) == 1 and out.count("https://youtu.be/abcDEF12345") == 1
    assert out.index(DROPBOX_FOLDER) < out.index(YT_URL) < out.index(FILE_URL)


def test_mailto_and_in_document_links_are_dropped():
    out = links()
    assert not any(u.lower().startswith("mailto:") for u in out), out
    assert not any(u.startswith("#") or "#heading=" in u or "#bookmark=" in u for u in out), out
    assert all(u.lower().startswith(("http://", "https://")) for u in out), out


def test_links_from_every_tab_are_collected():
    out = links()
    assert DROPBOX_FOLDER in out  # tab one
    assert f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=sharing" in out  # tab two
    assert "https://www.twitch.tv/videos/2012345678" in out  # tab two


def test_a_document_without_any_link_gives_an_empty_list():
    assert fetch.links_from_gdoc_html(gdoc_html(para("Nothing to see here, just a brief with no links at all."))) == []
    assert fetch.links_from_gdoc_html("") == []
    assert fetch.links_from_gdoc_html("<html><body></body></html>") == []


def test_an_unwrapped_but_unencoded_redirect_target_is_also_understood():
    h = gdoc_html(para(anchor("https://www.google.com/url?q=https://youtu.be/rawTarget001&amp;sa=D&amp;ust=1764951490123456", "raw")))
    assert fetch.links_from_gdoc_html(h) == ["https://youtu.be/rawTarget001"]


# ================================================================================================================
# a fake Google behind HTTP_CLIENT_FACTORY, and a recording yt-dlp runner
# ================================================================================================================
def spec(body: bytes | str = b"", status: int = 200, ctype: str = "text/html; charset=utf-8", **headers) -> dict:
    b = body.encode() if isinstance(body, str) else body
    return {"status": status, "body": b, "headers": {"Content-Type": ctype, **headers}}


SIGN_IN = spec("<!doctype html><html><head><title>Sign in - Google Accounts</title></head><body><h1>Sign in</h1></body></html>")
VIRUS_SCAN = spec(b"<!DOCTYPE html><html><head><title>Google Drive - Virus scan warning</title></head><body>"
                  b"<p class=\"uc-warning-caption\">Google Drive can't scan this file for viruses.</p></body></html>")
QUOTA = spec(b"<!DOCTYPE html><html><head><title>Google Drive - Quota exceeded</title></head><body>"
             b"<p>Sorry, you can't view or download this file at this time.</p>"
             b"<p>Too many users have viewed or downloaded this file recently. Please try accessing the file again later.</p>"
             b"</body></html>")


def cd_for(name: str) -> str:
    return f"attachment; filename=\"{name}\"; filename*=UTF-8''{quote(name)}"


def video_file(name: str, tag: str) -> dict:
    return spec(fake_video(tag), ctype="application/octet-stream", **{"Content-Disposition": cd_for(name)})


class Web:
    def __init__(self, monkeypatch):
        self.files: dict[str, dict] = {}      # drive file id -> response spec
        self.folders: dict[str, dict] = {}    # folder id -> embeddedfolderview response spec
        self.docs: dict[tuple[str, str], dict] = {}  # (doc id, "export" | "mobilebasic") -> response spec
        self.requests: list[httpx.Request] = []

        def build(s: dict) -> httpx.Response:
            return httpx.Response(s["status"], content=s["body"], headers=s["headers"])

        def handler(req: httpx.Request) -> httpx.Response:
            self.requests.append(req)
            host, path = req.url.host, req.url.path
            if host == "accounts.google.com":
                return build(SIGN_IN)
            if host == "drive.usercontent.google.com" and path == "/download":
                return build(self.files.get(req.url.params.get("id", ""), spec("<html>404</html>", 404)))
            if host == "drive.google.com" and path == "/embeddedfolderview":
                return build(self.folders.get(req.url.params.get("id", ""), spec("<html>404</html>", 404)))
            if host == "docs.google.com" and path.startswith("/document/d/"):
                parts = path.split("/")
                kind = parts[4] if len(parts) > 4 else ""
                return build(self.docs.get((parts[3], kind), spec("<html>404</html>", 404)))
            return httpx.Response(404, content=b"unexpected host " + host.encode())

        monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY",
                            lambda: httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True))

    def paths(self, host: str) -> list[str]:
        return [r.url.path + ("?" + r.url.query.decode() if r.url.query else "") for r in self.requests if r.url.host == host]

    def export(self, doc_id: str, text: str) -> None:
        self.docs[(doc_id, "export")] = spec(text)


class Ytdlp:
    """Replaces fetch._download_ytdlp. Records (url, dest, max_items); writes a small video per call unless it fails."""

    def __init__(self):
        self.calls: list[str] = []
        self.fail: str | None = None

    def __call__(self, url, dest_dir, max_items=3):
        self.calls.append(url)
        if self.fail:
            raise RuntimeError(self.fail)
        p = Path(dest_dir) / f"ytdlp-{len(self.calls)}.mp4"
        p.write_bytes(fake_video(url))
        return [p]


@pytest.fixture
def web(monkeypatch):
    return Web(monkeypatch)


@pytest.fixture
def ytdlp(monkeypatch):
    y = Ytdlp()
    monkeypatch.setattr(fetch, "_download_ytdlp", y)
    return y


@pytest.fixture
def dest(tmp_path):
    d = tmp_path / "a" / "b" / "dest"
    d.mkdir(parents=True)
    return d


def download(url: str, dest: Path, max_items: int = 3):
    return fetch.default_downloader(url, dest, max_items)


def error_of(url: str, dest: Path) -> str:
    with pytest.raises(Exception) as ei:
        download(url, dest)
    return str(ei.value)


# ================================================================================================================
# R1 and R2: a Google Doc is never handed to yt-dlp; the doc is exported as HTML and its links are fetched
# ================================================================================================================
DOC_EXPORT = gdoc_html(
    para("Brief. Footage: " + anchor(g_redirect(FILE_URL), "the raw file"))
    + para("Also on youtube " + anchor(g_redirect(YT_URL), "this video"))
    + para("Contact " + anchor("mailto:clips@example.com", "clips@example.com"))
    + para("See " + anchor("#heading=h.abc123", "rules"))
)


@pytest.mark.parametrize("doc_url", [
    f"https://docs.google.com/document/d/{DOC_ID}/edit",
    f"https://docs.google.com/document/d/{DOC_ID}/edit?tab=t.0",
    f"https://docs.google.com/document/d/{DOC_ID}/view",
    f"https://docs.google.com/document/u/0/d/{DOC_ID}/edit?usp=sharing",
])
def test_a_google_doc_link_is_never_passed_to_ytdlp_and_its_footage_links_are_fetched(web, ytdlp, dest, doc_url):
    web.export(DOC_ID, DOC_EXPORT)
    web.files[FILE_ID] = video_file("Raw Clip.mp4", "rawclip")
    out = download(doc_url, dest)
    assert not any("docs.google.com" in u for u in ytdlp.calls), f"a gdoc link reached yt-dlp: {ytdlp.calls}"
    assert YT_URL in ytdlp.calls, "the youtube link inside the doc is a video site link and goes to yt-dlp"
    assert (dest / "Raw Clip.mp4").read_bytes() == fake_video("rawclip"), "the Drive file inside the doc is downloaded"
    assert len(out) >= 2


def test_the_doc_is_fetched_as_html_through_the_export_endpoint_with_the_right_id(web, ytdlp, dest):
    web.export(DOC_ID, DOC_EXPORT)
    web.files[FILE_ID] = video_file("Raw Clip.mp4", "rawclip")
    download(DOC_URL, dest)
    doc_requests = [r for r in web.requests if r.url.host == "docs.google.com"]
    assert doc_requests, "the doc was never requested"
    first = doc_requests[0]
    assert first.url.path == f"/document/d/{DOC_ID}/export"
    assert first.url.params.get("format") == "html"


def test_when_the_html_export_is_not_available_the_mobilebasic_page_is_used(web, ytdlp, dest):
    web.docs[(DOC_ID, "export")] = spec("<html>Service unavailable</html>", 500)
    web.docs[(DOC_ID, "mobilebasic")] = spec(DOC_EXPORT)
    web.files[FILE_ID] = video_file("Raw Clip.mp4", "rawclip")
    download(DOC_URL, dest)
    paths = web.paths("docs.google.com")
    assert paths[0].startswith(f"/document/d/{DOC_ID}/export") and any(p == f"/document/d/{DOC_ID}/mobilebasic" for p in paths[1:]), paths
    assert (dest / "Raw Clip.mp4").exists()


@pytest.mark.parametrize("answer", [
    spec("", 302, Location="https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Fdocs.google.com%2Fdocument"),
    spec("<html>unauthorized</html>", 401),
    spec("<html>forbidden</html>", 403),
], ids=["login-redirect", "401", "403"])
def test_a_private_doc_gives_the_not_public_error_text(web, ytdlp, dest, answer):
    web.docs[(DOC_ID, "export")] = answer
    web.docs[(DOC_ID, "mobilebasic")] = answer
    msg = error_of(DOC_URL, dest)
    assert NOT_PUBLIC in msg, msg
    assert ytdlp.calls == []


def test_a_doc_without_footage_links_gives_the_no_links_error_with_the_count(web, ytdlp, dest):
    web.export(DOC_ID, gdoc_html(
        para("Our brief. See " + anchor(g_redirect("https://example.com/about"), "about us")
             + " and " + anchor(g_redirect("https://example.com/terms"), "terms") + ".")
        + para(anchor("mailto:clips@example.com", "mail us"))))
    msg = error_of(DOC_URL, dest)
    assert "google doc has no footage links (found 2 links, none to video hosts)" in msg, msg
    assert ytdlp.calls == []


def test_a_doc_with_no_links_at_all_says_found_zero_links(web, ytdlp, dest):
    web.export(DOC_ID, gdoc_html(para("A brief that links nothing.")))
    msg = error_of(DOC_URL, dest)
    assert "google doc has no footage links (found 0 links, none to video hosts)" in msg, msg


def test_a_nested_doc_is_followed_one_level_only(web, ytdlp, dest):
    web.export(DOC_ID, gdoc_html(para(anchor(g_redirect(f"https://docs.google.com/document/d/{DOC2_ID}/edit"), "the real brief"))))
    web.export(DOC2_ID, gdoc_html(
        para(anchor(g_redirect(FILE_URL), "footage"))
        + para(anchor(g_redirect(f"https://docs.google.com/document/d/{DOC3_ID}/edit"), "even more"))))
    web.export(DOC3_ID, gdoc_html(para(anchor(g_redirect(YT_URL), "too deep"))))
    web.files[FILE_ID] = video_file("Nested.mp4", "nested")
    download(DOC_URL, dest)
    assert (dest / "Nested.mp4").exists(), "footage in the doc linked from the doc is fetched"
    requested = {p.split("/")[3] for p in web.paths("docs.google.com")}
    assert DOC2_ID in requested and DOC3_ID not in requested, f"docs requested: {requested}"
    assert ytdlp.calls == []


def test_ytdlp_never_sees_any_doc_url_even_when_the_doc_links_other_docs(web, ytdlp, dest):
    web.export(DOC_ID, gdoc_html(para(anchor(g_redirect(f"https://docs.google.com/document/d/{DOC2_ID}/edit"), "brief 2")
                                      + anchor(g_redirect(YT_URL), "video"))))
    web.export(DOC2_ID, gdoc_html(para("no links here")))
    try:
        download(DOC_URL, dest)
    except Exception:
        pass
    assert not any("docs.google.com" in u for u in ytdlp.calls), ytdlp.calls


# ================================================================================================================
# R3 Drive file: usercontent endpoint first, then yt-dlp; newest yt-dlp
# ================================================================================================================
def test_a_drive_file_goes_to_the_usercontent_endpoint_first_with_the_right_id(web, ytdlp, dest):
    web.files[FILE_ID] = video_file("Clip A.mp4", "clipA")
    out = download(FILE_URL, dest)
    first = web.requests[0]
    assert (first.url.host, first.url.path) == ("drive.usercontent.google.com", "/download")
    assert dict(first.url.params) == {"id": FILE_ID, "export": "download", "confirm": "t"}
    assert ytdlp.calls == [], "a file that downloads directly never reaches yt-dlp"
    assert [Path(p).name for p in out] == ["Clip A.mp4"]
    assert (dest / "Clip A.mp4").read_bytes() == fake_video("clipA")


@pytest.mark.parametrize("page", [VIRUS_SCAN, SIGN_IN, QUOTA], ids=["virus-scan", "sign-in", "quota"])
def test_an_html_answer_instead_of_a_file_falls_back_to_ytdlp_with_the_original_link(web, ytdlp, dest, page):
    web.files[FILE_ID] = page
    out = download(FILE_URL, dest)
    assert ytdlp.calls == [FILE_URL], "the HTML answer must fall back to yt-dlp, with the link the campaign gave"
    assert len(out) == 1
    assert web.requests[0].url.host == "drive.usercontent.google.com", "the endpoint is tried before yt-dlp"


def test_when_the_fallback_fails_too_a_sign_in_page_is_reported_as_not_public(web, ytdlp, dest):
    web.files[FILE_ID] = SIGN_IN
    ytdlp.fail = "[GoogleDrive] unable to download JSON metadata: HTTP Error 400"
    msg = error_of(FILE_URL, dest).lower()
    assert "not public" in msg, msg


def test_when_the_fallback_fails_too_a_quota_page_is_reported_as_quota(web, ytdlp, dest):
    web.files[FILE_ID] = QUOTA
    ytdlp.fail = "[GoogleDrive] unable to download JSON metadata: HTTP Error 400"
    msg = error_of(FILE_URL, dest).lower()
    assert "quota" in msg, msg


def test_a_drive_file_answer_is_written_to_disk_and_recorded_as_a_source(web, ytdlp, renv, tmp_path):
    from autoclip import db

    renv.seed.campaign(make_campaign(id="cr-drive", source_footage_urls=[FILE_URL]))
    web.files[FILE_ID] = video_file("Episode 12.mp4", "ep12")
    got = fetch.run(renv.conn, renv.cfg, "cr-drive")
    assert len(got) == 1, got
    src = got[0]
    assert Path(src.path).exists() and Path(src.path).read_bytes() == fake_video("ep12")
    assert renv.cfg.sources_dir in Path(src.path).parents
    rows = renv.rows("SELECT campaign_id, path, sha256 FROM sources WHERE campaign_id=?", ("cr-drive",))
    assert rows and rows[0][0] == "cr-drive" and rows[0][2] == src.sha256
    assert ytdlp.calls == []


class _Capture:
    def __init__(self):
        self.calls: list[list[str]] = []

    def _rec(self, argv):
        self.calls.append([argv] if isinstance(argv, (str, os.PathLike)) else [str(x) for x in argv])

    def run(self, argv, *a, **k):
        self._rec(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def popen(self, argv, *a, **k):
        self._rec(argv)

        class P:
            returncode = 0
            stdout = iter(())
            stderr = iter(())
            pid = 1

            def communicate(self, *a, **k):
                return "", ""

            def wait(self, *a, **k):
                return 0

            def poll(self):
                return 0

            def kill(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *e):
                return False

        return P()


class _FakeYoutubeDL:
    """Stands in for yt_dlp.YoutubeDL: records its options and every call made on it, downloads nothing."""
    instances: list["_FakeYoutubeDL"] = []

    def __init__(self, params=None, *a, **k):
        self.params = params or {}
        self.calls: list[tuple[str, tuple, dict]] = []
        _FakeYoutubeDL.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def method(*a, **k):
            self.calls.append((name, a, k))
            return {"id": "dQw4w9WgXcQ", "title": "fake", "entries": [], "requested_downloads": []}
        return method


def test_the_yt_dlp_of_the_running_environment_is_preferred_over_the_old_copy_under_the_publikclip_home(
        monkeypatch, tmp_path, dest):
    # yt-dlp runs in process, as the yt_dlp module of the running environment. What can be observed is which module
    # received the link and that no child process was started from the old copy under the publikclip home.
    import types

    home = tmp_path / "publikclip"
    old_bin = home / "bin"
    old_bin.mkdir(parents=True)
    for name in ("yt-dlp", "yt-dlp.exe"):
        (old_bin / name).write_text("#!/bin/sh\necho 2026.08.19\n")
        (old_bin / name).chmod(0o755)
    for var in ("PUBLIKCLIP_HOME", "PUBLIKCLIP_REPO"):
        monkeypatch.setenv(var, str(home))
    _FakeYoutubeDL.instances = []
    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = _FakeYoutubeDL
    fake.__version__ = "2099.01.01"
    fake.version = types.SimpleNamespace(__version__="2099.01.01")
    fake.utils = types.SimpleNamespace(DownloadError=type("DownloadError", (Exception,), {}))
    for mod in ("yt_dlp", "yt_dlp.version", "yt_dlp.utils"):
        monkeypatch.delitem(sys.modules, mod, raising=False)
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    cap = _Capture()
    monkeypatch.setattr(subprocess, "run", cap.run)
    monkeypatch.setattr(subprocess, "Popen", cap.popen)
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    try:
        fetch.default_downloader(url, dest, 1)
    except Exception:
        pass  # the fake produces no file; only who received the link matters here
    seen = [repr((c, inst.params)) for inst in _FakeYoutubeDL.instances for c in inst.calls]
    assert _FakeYoutubeDL.instances, "the YouTube link must be downloaded through the yt_dlp module of the running environment"
    assert any("dQw4w9WgXcQ" in text for text in seen), f"the link never reached YoutubeDL: {seen}"
    flat = [a for call in cap.calls for a in call]
    assert not any(str(old_bin) in a or str(home) in a for a in flat), \
        f"the old copy under the publikclip home was started: {cap.calls}"


# ================================================================================================================
# R4 Drive folders
# ================================================================================================================
def entry(item_id: str, title: str | None, kind: str = "file") -> str:
    href = (f"https://drive.google.com/drive/folders/{item_id}" if kind == "folder"
            else f"https://drive.google.com/file/d/{item_id}/view?usp=drive_web")
    t = "" if title is None else f'<div class="flip-entry-title">{htmllib.escape(title)}</div>'
    return (f'<div class="flip-entry" id="entry-{item_id}" tabindex="0"><div class="flip-entry-last-modified"><div>Nov 3, 2026</div></div>'
            f'<a href="{href}" target="_blank"><div class="flip-entry-icon"><img src="https://ssl.gstatic.com/x.png" alt=""></div>'
            f'<div class="flip-entry-info">{t}</div></a></div>')


def folder_page(entries: list[str], script: str = "window.driveEmbed = {};") -> dict:
    return spec("<!DOCTYPE html><html><head><title>Shared footage</title></head><body>"
                f'<div class="flip-entries">{"".join(entries)}</div><script>{script}</script></body></html>')


def test_a_folder_listing_with_missing_titles_and_boolean_fields_does_not_raise_and_downloads_only_videos(web, ytdlp, dest):
    # Real listings carry noise: entries without a title, ids and titles that are booleans in the embedded JSON.
    web.folders[FOLDER_ID] = folder_page(
        [entry("fileA1", "Clip A.mp4"), entry("fileB1", None), entry("fileC1", "notes.pdf"), entry("fileD1", "cover.jpg"),
         entry("fileE1", "Clip B.MOV"), entry("fileF1", "Interview.webm"), entry("sub1", "Raw", kind="folder"),
         entry("fileG1", "Take 3.mkv"), entry("fileH1", "phone.m4v"), entry("fileI1", "readme.txt")],
        script='window._DRIVE_ivd = {"entries":[{"id":false,"title":true,"mimeType":null},{"id":"fileA1","title":false}],'
               '"hasMore":false,"nextPageToken":null};')
    for fid, name in (("fileA1", "Clip A.mp4"), ("fileE1", "Clip B.MOV"), ("fileF1", "Interview.webm"),
                      ("fileG1", "Take 3.mkv"), ("fileH1", "phone.m4v")):
        web.files[fid] = video_file(name, fid)
    out = download(FOLDER_URL, dest, 10)
    names = sorted(Path(p).name for p in out)
    assert names == sorted(["Clip A.mp4", "Clip B.MOV", "Interview.webm", "Take 3.mkv", "phone.m4v"]), names
    assert sorted(p.name for p in dest.iterdir()) == names, "nothing else may be written"
    requested = {r.url.params.get("id") for r in web.requests if r.url.host == "drive.usercontent.google.com"}
    assert requested == {"fileA1", "fileE1", "fileF1", "fileG1", "fileH1"}, f"only video files are downloaded: {requested}"


def test_a_folder_listing_that_is_all_garbage_fields_never_raises_a_type_error(web, ytdlp, dest):
    web.folders[FOLDER_ID] = spec(
        '<html><body><div class="flip-entries"><div class="flip-entry"><a href=""><div class="flip-entry-title"></div></a></div>'
        '<div class="flip-entry"></div></div><script>var x = {"id": false, "title": true, "name": null};</script></body></html>')
    try:
        download(FOLDER_URL, dest, 10)
    except TypeError as e:  # noqa: PERF203
        pytest.fail(f"a TypeError escaped the folder listing: {e}")
    except Exception as e:
        assert "empty or not public" in str(e).lower() or "drive folder" in str(e).lower()


@pytest.mark.parametrize("page", [
    spec('<!DOCTYPE html><html><body><div class="flip-entries"></div></body></html>'),
    SIGN_IN,
    spec("<html>not found</html>", 404),
], ids=["empty", "sign-in", "404"])
def test_an_empty_or_private_folder_gives_the_clear_error(web, ytdlp, dest, page):
    web.folders[FOLDER_ID] = page
    msg = error_of(FOLDER_URL, dest)
    assert "drive folder is empty or not public" in msg, msg
    assert list(dest.iterdir()) == []


def test_a_folder_download_respects_the_per_url_limit(web, ytdlp, dest):
    web.folders[FOLDER_ID] = folder_page([entry(f"f{i}", f"clip{i}.mp4") for i in range(8)])
    for i in range(8):
        web.files[f"f{i}"] = video_file(f"clip{i}.mp4", f"f{i}")
    out = download(FOLDER_URL, dest, 3)
    assert 1 <= len(out) <= max(3, fetch.MAX_FOLDER_ITEMS), len(out)
    assert len(out) <= fetch.MAX_FOLDER_ITEMS


# ================================================================================================================
# R5 a fetch that ends with nothing is loud and counted
# ================================================================================================================
@pytest.fixture
def renv(env, monkeypatch):
    """The join gate env (accounts, no real scout or clip) with the REAL fetch.run restored."""
    monkeypatch.setattr(fetch, "run", REAL_FETCH_RUN)
    return env


def run_logs(env) -> list[dict]:
    out: list[dict] = []
    if env.cfg.logs_dir.exists():
        for p in sorted(env.cfg.logs_dir.glob("*.jsonl")):
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


def no_source_events(env) -> list[dict]:
    return [r for r in run_logs(env) if str(r.get("msg", "")) == "fetch produced no sources"]


STANDARD = {"ts", "stage", "level", "msg", "campaign_id"}


def test_zero_new_sources_without_an_exception_logs_one_warn_event_with_the_campaign_the_kinds_and_reasons(renv, monkeypatch):
    renv.seed.campaign(make_campaign(id="cr-empty", source_footage_urls=[YT_URL, FOLDER_URL]))
    monkeypatch.setattr(fetch, "default_downloader", lambda url, dest_dir, max_items=3: [])
    got = fetch.run(renv.conn, renv.cfg, "cr-empty")
    assert got == []
    events = no_source_events(renv)
    assert len(events) == 1, f"expected exactly one 'fetch produced no sources' event, got {events}"
    ev = events[0]
    assert ev["level"] == "warn" and ev["campaign_id"] == "cr-empty"
    flat = json.dumps(ev)
    assert "video_site" in flat and "gdrive_folder" in flat, f"the link kinds tried must be in the event: {ev}"
    assert len(set(ev) - STANDARD) >= 2, f"kinds and per-link reasons need their own fields: {ev}"


def test_a_downloader_that_raises_for_every_link_still_reports_the_reasons_when_the_run_returns(renv, monkeypatch):
    renv.seed.campaign(make_campaign(id="cr-bad", source_footage_urls=[YT_URL]))

    def boom(url, dest_dir, max_items=3):
        raise RuntimeError("HTTP Error 403: Forbidden by-the-host-xyz")

    monkeypatch.setattr(fetch, "default_downloader", boom)
    try:
        fetch.run(renv.conn, renv.cfg, "cr-bad")
    except Exception:
        return  # a raising run is the existing failure path; the event is for the silent one
    events = no_source_events(renv)
    assert len(events) == 1 and "by-the-host-xyz" in json.dumps(events[0])


def test_a_fetch_with_sources_logs_no_such_event(renv, monkeypatch, tmp_path):
    renv.seed.campaign(make_campaign(id="cr-ok", source_footage_urls=[YT_URL]))

    def good(url, dest_dir, max_items=3):
        p = Path(dest_dir) / "ok.mp4"
        p.write_bytes(fake_video("ok"))
        return [p]

    monkeypatch.setattr(fetch, "default_downloader", good)
    assert len(fetch.run(renv.conn, renv.cfg, "cr-ok")) == 1
    assert no_source_events(renv) == []


def test_the_loop_counts_a_silent_empty_fetch_as_a_failure_and_logs_it_each_time(renv, loop, monkeypatch):
    add_joined(renv, "cr-quiet")
    renv.conn.execute("UPDATE campaigns SET json=? WHERE id=?", (json.dumps({**json.loads(renv.rows(
        "SELECT json FROM campaigns WHERE id='cr-quiet'")[0][0]), "source_footage_urls": [YT_URL]}), "cr-quiet"))
    renv.conn.commit()
    monkeypatch.setattr(fetch, "default_downloader", lambda url, dest_dir, max_items=3: [])
    for i in range(1, 4):
        loop.heavy_job(renv.cfg)
        assert kv(renv, "fail:fetch:cr-quiet") == str(i), f"after pass {i}"
        assert len(no_source_events(renv)) == i, "every empty fetch must leave a visible warn event"


# ================================================================================================================
# R6 the fail:fetch counter ages out
# ================================================================================================================
@pytest.fixture
def heads(monkeypatch):
    """The ops repo head as the code base's git runner reports it; tests change heads['now']."""
    from autoclip import selfupdate

    state = {"now": "aaaaaaa1" + "0" * 32}

    def fake_git(args, cwd=None, *a, **k):
        return 0, state["now"] + "\n", ""

    monkeypatch.setattr(selfupdate, "default_git", fake_git)
    return state


def fail_fetch_three_times(env, loop, monkeypatch, cid="cr-stuck"):
    """Produce the stuck state the way the loop does: three failed fetches of a joined campaign with no sources."""
    from test_join_gate_nospeech import install_fetch

    add_joined(env, cid)
    state = install_fetch(monkeypatch, env, Path(env.home), fail=True)
    for _ in range(MAX_FAILS):
        loop.heavy_job(env.cfg)
    assert kv(env, f"fail:fetch:{cid}") == str(MAX_FAILS), "setup: the campaign must have reached the limit"
    assert state["ids"] == [cid] * MAX_FAILS
    return state


def allowed(env, loop, cid, minutes_after_failure: float, head=None) -> bool:
    clock = active_clock()
    base = clock.now()
    return loop.fetch_allowed(env.conn, env.cfg, cid, base + timedelta(minutes=minutes_after_failure),
                              head=head if head is not None else "aaaaaaa1" + "0" * 32)


def test_a_campaign_at_the_limit_is_blocked_before_twelve_hours(env, loop, heads, monkeypatch):
    fail_fetch_three_times(env, loop, monkeypatch)
    for minutes in (1, 60, 11 * 60, 12 * 60 - 1):
        assert allowed(env, loop, "cr-stuck", minutes) is False, f"{minutes} min after the last failure"


def test_a_campaign_at_the_limit_is_allowed_again_after_twelve_hours(env, loop, heads, monkeypatch):
    fail_fetch_three_times(env, loop, monkeypatch)
    assert allowed(env, loop, "cr-stuck", 12 * 60 + 1) is True
    assert allowed(env, loop, "cr-stuck", 3 * 24 * 60) is True


def test_the_retry_after_twelve_hours_is_once_not_a_free_for_all(env, loop, heads, monkeypatch):
    state = fail_fetch_three_times(env, loop, monkeypatch)
    clock = active_clock()
    clock.set(clock.now() + timedelta(hours=12, minutes=5))
    loop.heavy_job(env.cfg)  # the one retry, the stub fails again
    assert len(state["ids"]) == MAX_FAILS + 1, "the campaign was tried once more after 12 hours"
    loop.heavy_job(env.cfg)
    loop.heavy_job(env.cfg)
    assert len(state["ids"]) == MAX_FAILS + 1, "and then blocked again until the next 12 hours"
    # the clock now stands at the second failure; 12 hours count from that last failure
    assert allowed(env, loop, "cr-stuck", 60) is False
    assert allowed(env, loop, "cr-stuck", 12 * 60 - 1) is False
    assert allowed(env, loop, "cr-stuck", 12 * 60 + 5) is True, "once more, 12 hours after the second failure"


def test_a_campaign_is_allowed_at_once_when_the_head_differs_from_the_head_at_the_last_failure(env, loop, heads, monkeypatch):
    fail_fetch_three_times(env, loop, monkeypatch)
    assert allowed(env, loop, "cr-stuck", 5) is False
    assert allowed(env, loop, "cr-stuck", 5, head="bbbbbbb2" + "0" * 32) is True, "new code: retry immediately"


def test_a_head_change_resets_the_counter(env, loop, heads, monkeypatch):
    fail_fetch_three_times(env, loop, monkeypatch)
    assert allowed(env, loop, "cr-stuck", 5, head="bbbbbbb2" + "0" * 32) is True
    assert int(kv(env, "fail:fetch:cr-stuck") or 0) < MAX_FAILS, "the counter is reset when new code is seen"


def test_the_same_head_keeps_the_campaign_blocked_however_often_it_is_asked(env, loop, heads, monkeypatch):
    fail_fetch_three_times(env, loop, monkeypatch)
    for _ in range(4):
        assert allowed(env, loop, "cr-stuck", 30) is False
    assert kv(env, "fail:fetch:cr-stuck") == str(MAX_FAILS)


@pytest.mark.parametrize("count", [0, 1, 2])
def test_a_campaign_below_the_limit_is_always_allowed(env, loop, heads, count):
    add_joined(env, "cr-fine")
    if count:
        kv_set(env, "fail:fetch:cr-fine", count)
    assert allowed(env, loop, "cr-fine", 0) is True
    assert allowed(env, loop, "cr-fine", 1) is True
    assert allowed(env, loop, "cr-fine", 5, head="bbbbbbb2" + "0" * 32) is True


def test_a_campaign_that_never_failed_is_allowed_and_another_campaigns_block_does_not_touch_it(env, loop, heads, monkeypatch):
    fail_fetch_three_times(env, loop, monkeypatch, cid="cr-stuck")
    add_joined(env, "cr-other")
    assert allowed(env, loop, "cr-other", 5) is True
    assert allowed(env, loop, "cr-stuck", 5) is False


def test_the_loop_picker_retries_a_stuck_campaign_after_twelve_hours_and_not_before(env, loop, heads, monkeypatch):
    state = fail_fetch_three_times(env, loop, monkeypatch)
    clock = active_clock()
    start = clock.now()
    clock.set(start + timedelta(hours=11))
    assert loop.heavy_job(env.cfg) is not None
    assert len(state["ids"]) == MAX_FAILS, "11 hours after the last failure: still blocked"
    clock.set(start + timedelta(hours=12, minutes=10))
    loop.heavy_job(env.cfg)
    assert len(state["ids"]) == MAX_FAILS + 1, "12 hours after the last failure: tried once more"


def test_the_loop_picker_retries_a_stuck_campaign_at_once_when_new_code_arrives(env, loop, heads, monkeypatch):
    state = fail_fetch_three_times(env, loop, monkeypatch)
    loop.heavy_job(env.cfg)
    assert len(state["ids"]) == MAX_FAILS, "same code: nothing to retry"
    heads["now"] = "bbbbbbb2" + "0" * 32  # the ops repo moved: new code
    loop.heavy_job(env.cfg)
    assert len(state["ids"]) == MAX_FAILS + 1, "new code: the campaign is fetched again at once"
