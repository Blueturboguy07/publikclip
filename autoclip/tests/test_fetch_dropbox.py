"""Dropbox links in autoclip.fetch, plus the classify_error "stream is offline" kinds.

Written from the spec only. No real network: every Dropbox request goes through
fetch.HTTP_CLIENT_FACTORY, which each test points at an httpx.MockTransport that records the requests.
Zip bodies are real zip bytes built in memory; non-zip answers are HTML like Dropbox's sign-in or preview page.
"""
from __future__ import annotations

import io
import re
import stat
import struct
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from autoclip import fetch
from autoclip.research.extract import classify_error

FILE_URL = "https://www.dropbox.com/scl/fi/abc123xyz/Clip%2001.mp4?rlkey=k3y&st=s7t&dl=0"
FOLDER_URL = "https://www.dropbox.com/scl/fo/fld456/AAbbCC?rlkey=k3y&st=s7t&dl=0"
SAFE_NAME = re.compile(r"^[A-Za-z0-9._ -]+$")

HTML_PAGE = (b"<!DOCTYPE html><html><head><title>Dropbox</title></head>"
             b"<body><h1>Sign in to view this folder</h1></body></html>")


# ---------------------------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------------------------
def fake_video(tag: str, size: int = 3000) -> bytes:
    """Deterministic, tag-specific bytes that look like an mp4 header followed by noise."""
    seed = sum(ord(c) for c in tag) or 1
    head = b"\x00\x00\x00\x18ftypmp42" + tag.encode() + b"\x00"
    body = bytes((i * 31 + seed) % 256 for i in range(size))
    return head + body


def make_zip(members) -> bytes:
    """members: list of (name_or_ZipInfo, bytes). Real deflated zip, built in memory."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


def zip_response(data: bytes, name: str = "Folder.zip") -> httpx.Response:
    return httpx.Response(200, content=data, headers={
        "Content-Type": "application/zip",
        "Content-Disposition": f"attachment; filename=\"{name}\"; filename*=UTF-8''{name}",
    })


def video_response(data: bytes, cd: str | None = None) -> httpx.Response:
    headers = {"Content-Type": "video/mp4"}
    if cd is not None:
        headers["Content-Disposition"] = cd
    return httpx.Response(200, content=data, headers=headers)


class Wire:
    """Installs a MockTransport client factory and records every request."""

    def __init__(self, monkeypatch, responder):
        self.requests: list[httpx.Request] = []
        self.responder = responder

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.responder(request)

        monkeypatch.setattr(
            fetch, "HTTP_CLIENT_FACTORY",
            lambda: httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True))


@pytest.fixture
def no_ytdlp(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a Dropbox link must never reach yt-dlp")
    monkeypatch.setattr(fetch, "_download_ytdlp", boom)


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """A dest_dir nested two levels deep (so ../../ escapes would land inside tmp_path and be seen), plus a
    private system temp dir so a temp zip left anywhere is detected."""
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
            """Every file under tmp_path that is not inside dest_dir."""
            return [p for p in tmp_path.rglob("*") if p.is_file() and dest not in p.parents]

    return Box


def folder_wire(monkeypatch, members):
    data = make_zip(members)
    return Wire(monkeypatch, lambda req: zip_response(data))


# ---------------------------------------------------------------------------------------------------------------
# is_dropbox / is_dropbox_folder / dropbox_download_url
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("url", [
    "https://dropbox.com/scl/fi/abc/x.mp4?dl=0",
    "https://www.dropbox.com/scl/fo/abc/AAx?dl=0",
    "https://dl.dropboxusercontent.com/cd/0/get/Abc/file.mp4",
    "https://WWW.DropBox.COM/s/abc/clip.mp4",
    "HTTPS://DL.DROPBOXUSERCONTENT.COM/cd/0/get/Abc/file.mp4",
])
def test_is_dropbox_true_for_dropbox_hosts_any_case(url):
    assert fetch.is_dropbox(url) is True


@pytest.mark.parametrize("url", [
    "https://dropbox.com.evil.net/scl/fo/abc/AAx?dl=0",
    "https://evil.net/www.dropbox.com/scl/fi/abc/x.mp4",
    "https://notdropbox.com/scl/fi/abc/x.mp4",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://example.com/a.mp4?next=https://www.dropbox.com/s/x/y.mp4",
    "",
])
def test_is_dropbox_false_for_other_hosts(url):
    assert fetch.is_dropbox(url) is False


@pytest.mark.parametrize("url", [
    "https://www.dropbox.com/scl/fo/fld456/AAbbCC?rlkey=k&dl=0",
    "https://www.dropbox.com/sh/abc123/AAxyz?dl=0",
    "https://dropbox.com/sh/abc123/AAxyz",
])
def test_is_dropbox_folder_true_for_folder_paths(url):
    assert fetch.is_dropbox_folder(url) is True


@pytest.mark.parametrize("url", [
    "https://www.dropbox.com/scl/fi/abc123/Clip.mp4?rlkey=k&dl=0",
    "https://www.dropbox.com/s/abc123/Clip.mp4?dl=0",
    "https://dropbox.com.evil.net/scl/fo/fld456/AAbbCC",
    "https://www.youtube.com/sh/abc/def",
])
def test_is_dropbox_folder_false_for_files_and_non_dropbox(url):
    assert fetch.is_dropbox_folder(url) is False


def test_download_url_replaces_dl0_keeps_other_params_in_order_and_drops_fragment():
    out = fetch.dropbox_download_url(
        "https://www.dropbox.com/scl/fi/abc/Clip.mp4?rlkey=k3y&st=s7t&dl=0#preview")
    parts = urlsplit(out)
    assert parts.fragment == "" and "#" not in out
    assert parts.netloc == "www.dropbox.com" and parts.path == "/scl/fi/abc/Clip.mp4"
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    assert [k for k, _ in pairs].count("dl") == 1
    assert dict(pairs)["dl"] == "1"
    assert [(k, v) for k, v in pairs if k != "dl"] == [("rlkey", "k3y"), ("st", "s7t")]


def test_download_url_adds_dl1_when_missing():
    out = fetch.dropbox_download_url("https://www.dropbox.com/scl/fo/fld/AAx?rlkey=k3y&st=s7t")
    pairs = parse_qsl(urlsplit(out).query)
    assert dict(pairs)["dl"] == "1"
    assert [(k, v) for k, v in pairs if k != "dl"] == [("rlkey", "k3y"), ("st", "s7t")]


def test_download_url_adds_dl1_when_there_is_no_query_at_all():
    out = fetch.dropbox_download_url("https://www.dropbox.com/sh/abc123/AAxyz")
    assert parse_qsl(urlsplit(out).query) == [("dl", "1")]


def test_download_url_leaves_dl1_as_dl1():
    out = fetch.dropbox_download_url("https://www.dropbox.com/s/abc/c.mp4?dl=1&rlkey=k")
    pairs = parse_qsl(urlsplit(out).query)
    assert [k for k, _ in pairs].count("dl") == 1 and dict(pairs)["dl"] == "1"
    assert dict(pairs)["rlkey"] == "k"


# ---------------------------------------------------------------------------------------------------------------
# default_downloader: Dropbox file links
# ---------------------------------------------------------------------------------------------------------------
def test_file_link_requests_dl1_url_and_saves_under_content_disposition_name(monkeypatch, sandbox, no_ytdlp):
    video = fake_video("clip01")
    wire = Wire(monkeypatch, lambda req: video_response(
        video, "attachment; filename=\"Clip 01.mp4\"; filename*=UTF-8''Clip%2001.mp4"))

    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir, max_items=3)

    assert len(wire.requests) == 1
    req = wire.requests[0]
    assert req.method == "GET" and req.url.host == "www.dropbox.com"
    assert req.url.raw_path == b"/scl/fi/abc123xyz/Clip%2001.mp4?rlkey=k3y&st=s7t&dl=1"
    assert [Path(p) for p in out] == [sandbox.dest_dir / "Clip 01.mp4"]
    assert (sandbox.dest_dir / "Clip 01.mp4").read_bytes() == video
    assert sandbox.names() == ["Clip 01.mp4"]  # no .part file left behind
    assert sandbox.files(sandbox.tmp) == []


def test_file_link_follows_dropbox_redirect_to_the_content_host(monkeypatch, sandbox, no_ytdlp):
    video = fake_video("redirected")
    cdn = "https://uc1a2b3c.dl.dropboxusercontent.com/cd/0/get/Axyz/file?dl=1"

    def responder(req):
        if req.url.host == "www.dropbox.com":
            return httpx.Response(302, headers={"Location": cdn})
        return video_response(video, "attachment; filename=\"Clip 01.mp4\"; filename*=UTF-8''Clip%2001.mp4")

    wire = Wire(monkeypatch, responder)
    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir)

    assert [r.url.host for r in wire.requests] == ["www.dropbox.com", "uc1a2b3c.dl.dropboxusercontent.com"]
    assert wire.requests[0].url.params["dl"] == "1"
    assert [Path(p).read_bytes() for p in out] == [video]
    assert sandbox.names() == ["Clip 01.mp4"]


def test_filename_star_wins_over_plain_filename(monkeypatch, sandbox, no_ytdlp):
    video = fake_video("star")
    Wire(monkeypatch, lambda req: video_response(
        video, "attachment; filename=\"fallback.mp4\"; filename*=UTF-8''Real%20Name.mp4"))
    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir)
    assert sandbox.names() == ["Real Name.mp4"]
    assert Path(out[0]).read_bytes() == video


def test_plain_filename_used_when_there_is_no_filename_star(monkeypatch, sandbox, no_ytdlp):
    video = fake_video("plain")
    Wire(monkeypatch, lambda req: video_response(video, "attachment; filename=\"plain_name.mkv\""))
    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir)
    assert sandbox.names() == ["plain_name.mkv"]
    assert Path(out[0]).read_bytes() == video


def test_content_disposition_path_traversal_keeps_basename_only(monkeypatch, sandbox, no_ytdlp):
    video = fake_video("evil")
    Wire(monkeypatch, lambda req: video_response(
        video, "attachment; filename=\"x.mp4\"; filename*=UTF-8''..%2F..%2Fevil.mp4"))
    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir)
    assert sandbox.names() == ["evil.mp4"]
    assert [p.name for p in sandbox.stray_files()] == []
    assert Path(out[0]) == sandbox.dest_dir / "evil.mp4"
    assert (sandbox.dest_dir / "evil.mp4").read_bytes() == video


def test_content_disposition_unsafe_characters_become_underscores(monkeypatch, sandbox, no_ytdlp):
    video = fake_video("unsafe")
    Wire(monkeypatch, lambda req: video_response(
        video, "attachment; filename*=UTF-8''My%20Clip%20%28final%29%21.mp4"))
    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir)
    assert sandbox.names() == ["My Clip _final__.mp4"]
    assert Path(out[0]).read_bytes() == video


def test_content_disposition_non_ascii_name_is_sanitized_to_safe_charset(monkeypatch, sandbox, no_ytdlp):
    video = fake_video("unicode")
    Wire(monkeypatch, lambda req: video_response(
        video, "attachment; filename=\"clip.mp4\"; filename*=UTF-8''%E3%82%AF%E3%83%AA%E3%83%83%E3%83%97%20A.mp4"))
    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir)
    names = sandbox.names()
    assert len(names) == 1 and SAFE_NAME.match(names[0]) and names[0].endswith(" A.mp4")
    assert Path(out[0]).read_bytes() == video


def test_without_content_disposition_name_comes_from_last_url_path_segment(monkeypatch, sandbox, no_ytdlp):
    video = fake_video("seg")
    Wire(monkeypatch, lambda req: video_response(video))
    url = "https://dl.dropboxusercontent.com/cd/0/get/Abc123/episode_one.webm?dl=0"
    out = fetch.default_downloader(url, sandbox.dest_dir)
    assert sandbox.names() == ["episode_one.webm"]
    assert Path(out[0]).read_bytes() == video


def test_without_any_name_falls_back_to_dropbox_source_mp4(monkeypatch, sandbox, no_ytdlp):
    video = fake_video("anon")
    Wire(monkeypatch, lambda req: video_response(video))
    out = fetch.default_downloader("https://dl.dropboxusercontent.com/", sandbox.dest_dir)
    assert sandbox.names() == ["dropbox_source.mp4"]
    assert Path(out[0]).read_bytes() == video


@pytest.mark.parametrize("cd", [
    "attachment; filename=\"notes.pdf\"; filename*=UTF-8''notes.pdf",
    "attachment; filename=\"thumb.jpg\"",
    "attachment; filename=\"README\"",
])
def test_non_video_extension_is_deleted_and_nothing_returned(monkeypatch, sandbox, no_ytdlp, cd):
    Wire(monkeypatch, lambda req: httpx.Response(200, content=b"%PDF-1.7 not a video", headers={
        "Content-Disposition": cd}))
    out = fetch.default_downloader(FILE_URL, sandbox.dest_dir)
    assert list(out) == []
    assert sandbox.names() == []
    assert sandbox.files() == []


@pytest.mark.parametrize("status", [403, 404, 429, 500, 503])
def test_file_link_non_2xx_raises_and_leaves_no_file(monkeypatch, sandbox, no_ytdlp, status):
    Wire(monkeypatch, lambda req: httpx.Response(status, content=HTML_PAGE, headers={"Content-Type": "text/html"}))
    with pytest.raises(Exception):
        fetch.default_downloader(FILE_URL, sandbox.dest_dir)
    assert [p for p in sandbox.files() if p.suffix in fetch.VIDEO_EXTS] == []


@pytest.mark.parametrize("url", [
    "https://www.dropbox.com/s/abc123/clip.mp4?dl=0",
    "https://dl.dropboxusercontent.com/cd/0/get/Abc123/clip.mp4",
])
def test_other_dropbox_file_url_shapes_are_fetched_with_dl1(monkeypatch, sandbox, no_ytdlp, url):
    video = fake_video("shape")
    wire = Wire(monkeypatch, lambda req: video_response(video, "attachment; filename=\"clip.mp4\""))
    out = fetch.default_downloader(url, sandbox.dest_dir)
    assert len(wire.requests) == 1
    assert wire.requests[0].url.params["dl"] == "1"
    assert [Path(p).read_bytes() for p in out] == [video]


# ---------------------------------------------------------------------------------------------------------------
# default_downloader: Dropbox folder links (zip)
# ---------------------------------------------------------------------------------------------------------------
def test_max_folder_items_is_ten():
    assert fetch.MAX_FOLDER_ITEMS == 10


def test_folder_extracts_only_videos_sorted_by_member_name(monkeypatch, sandbox, no_ytdlp):
    members = [
        ("03_gamma.mp4", fake_video("gamma")),
        ("notes.txt", b"call the client"),
        ("01_alpha.mov", fake_video("alpha")),
        ("cover.jpg", b"\xff\xd8\xff\xe0 jpeg"),
        ("02_beta.webm", fake_video("beta")),
        ("voiceover.wav", b"RIFF....WAVE"),
    ]
    wire = folder_wire(monkeypatch, members)

    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir, max_items=3)

    assert len(wire.requests) == 1
    assert wire.requests[0].url.path == "/scl/fo/fld456/AAbbCC"
    assert wire.requests[0].url.query == b"rlkey=k3y&st=s7t&dl=1"
    assert [Path(p).name for p in out] == ["01_alpha.mov", "02_beta.webm", "03_gamma.mp4"]
    assert sandbox.names() == ["01_alpha.mov", "02_beta.webm", "03_gamma.mp4"]
    assert (sandbox.dest_dir / "01_alpha.mov").read_bytes() == fake_video("alpha")
    assert (sandbox.dest_dir / "02_beta.webm").read_bytes() == fake_video("beta")
    assert (sandbox.dest_dir / "03_gamma.mp4").read_bytes() == fake_video("gamma")
    assert all(Path(p).parent == sandbox.dest_dir for p in out)
    assert sandbox.files(sandbox.tmp) == []  # the temp zip is gone


def test_folder_via_sh_link_and_uppercase_extension(monkeypatch, sandbox, no_ytdlp):
    folder_wire(monkeypatch, [("A.mp4", fake_video("a")), ("B.MP4", fake_video("b"))])
    out = fetch.default_downloader("https://www.dropbox.com/sh/abc123/AAxyz?dl=0", sandbox.dest_dir)
    assert sandbox.names() == ["A.mp4", "B.MP4"]
    assert (sandbox.dest_dir / "B.MP4").read_bytes() == fake_video("b")
    assert sorted(Path(p).name for p in out) == ["A.mp4", "B.MP4"]


def test_folder_is_capped_at_ten_videos_taking_the_first_by_name(monkeypatch, sandbox, no_ytdlp):
    order = [7, 11, 2, 9, 0, 5, 10, 3, 8, 1, 6, 4]  # shuffled on purpose
    folder_wire(monkeypatch, [(f"clip_{i:02d}.mp4", fake_video(f"c{i}")) for i in order])
    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)
    expected = [f"clip_{i:02d}.mp4" for i in range(10)]
    assert [Path(p).name for p in out] == expected
    assert sandbox.names() == expected
    assert not (sandbox.dest_dir / "clip_10.mp4").exists() and not (sandbox.dest_dir / "clip_11.mp4").exists()
    assert (sandbox.dest_dir / "clip_09.mp4").read_bytes() == fake_video("c9")


def test_cap_counts_only_videos_not_other_members(monkeypatch, sandbox, no_ytdlp):
    members = [(f"a_note_{i}.txt", b"x") for i in range(15)]
    members += [(f"v_{i:02d}.mp4", fake_video(f"v{i}")) for i in range(4)]
    folder_wire(monkeypatch, members)
    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)
    assert sandbox.names() == ["v_00.mp4", "v_01.mp4", "v_02.mp4", "v_03.mp4"]
    assert len(out) == 4


def test_folder_never_writes_outside_dest_dir_for_hostile_member_names(monkeypatch, sandbox, no_ytdlp):
    members = [
        ("../../evil.mp4", fake_video("evil")),
        ("/abs/x.mp4", fake_video("abs")),
        ("sub/dir/a.mp4", fake_video("nested")),
    ]
    folder_wire(monkeypatch, members)

    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)

    assert sandbox.names() == ["a.mp4", "evil.mp4", "x.mp4"]
    assert (sandbox.dest_dir / "evil.mp4").read_bytes() == fake_video("evil")
    assert (sandbox.dest_dir / "x.mp4").read_bytes() == fake_video("abs")
    assert (sandbox.dest_dir / "a.mp4").read_bytes() == fake_video("nested")
    assert all(p.is_file() for p in sandbox.dest_dir.iterdir())  # no member directories were created
    assert sandbox.stray_files() == []
    assert not (sandbox.root / "evil.mp4").exists() and not (sandbox.root / "a" / "evil.mp4").exists()
    assert not Path("/abs/x.mp4").exists()
    assert sorted(Path(p).parent for p in out) == [sandbox.dest_dir] * 3


def test_folder_member_names_are_sanitized(monkeypatch, sandbox, no_ytdlp):
    folder_wire(monkeypatch, [("Final Cut (v2)!.mp4", fake_video("fc")), ("clip: 1.mov", fake_video("c1"))])
    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)
    names = sandbox.names()
    assert names == ["Final Cut _v2__.mp4", "clip_ 1.mov"]
    assert all(SAFE_NAME.match(n) for n in names)
    assert (sandbox.dest_dir / "Final Cut _v2__.mp4").read_bytes() == fake_video("fc")
    assert len(out) == 2


def test_folder_skips_directory_entries_even_when_named_like_a_video(monkeypatch, sandbox, no_ytdlp):
    members = [
        ("Episodes/", b""),
        ("Raw.mp4/", b""),
        ("Episodes/real.mp4", fake_video("real")),
    ]
    folder_wire(monkeypatch, members)
    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)
    assert sandbox.names() == ["real.mp4"]
    assert (sandbox.dest_dir / "real.mp4").is_file()
    assert [Path(p).name for p in out] == ["real.mp4"]


def test_folder_skips_symlink_members_named_like_videos(monkeypatch, sandbox, no_ytdlp):
    link = zipfile.ZipInfo("link.mp4")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    folder_wire(monkeypatch, [(link, b"/etc/passwd"), ("ok.mp4", fake_video("ok"))])
    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)
    assert sandbox.names() == ["ok.mp4"]
    assert [Path(p).name for p in out] == ["ok.mp4"]


def test_folder_duplicate_basenames_get_numeric_suffixes_before_extension(monkeypatch, sandbox, no_ytdlp):
    members = [
        ("a/clip.mp4", fake_video("first")),
        ("b/clip.mp4", fake_video("second")),
        ("c/clip.mp4", fake_video("third")),
    ]
    folder_wire(monkeypatch, members)
    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)
    assert sandbox.names() == ["clip.mp4", "clip_2.mp4", "clip_3.mp4"]
    assert (sandbox.dest_dir / "clip.mp4").read_bytes() == fake_video("first")
    assert (sandbox.dest_dir / "clip_2.mp4").read_bytes() == fake_video("second")
    assert (sandbox.dest_dir / "clip_3.mp4").read_bytes() == fake_video("third")
    assert [Path(p).name for p in out] == ["clip.mp4", "clip_2.mp4", "clip_3.mp4"]


def test_folder_skips_members_over_4_gib_uncompressed(monkeypatch, sandbox, no_ytdlp):
    # Real zip whose central directory declares the first member as 5 GiB via a zip64 extra field.
    # No big memory is allocated: only the metadata claims the size.
    five_gib = 5 * 1024 ** 3
    data = bytearray(make_zip([("big.mp4", b"tiny body"), ("ok.mp4", fake_video("ok"))]))
    eocd = data.rfind(b"PK\x05\x06")
    cd_size, cd_off = struct.unpack("<II", data[eocd + 12:eocd + 20])
    assert data[cd_off:cd_off + 4] == b"PK\x01\x02"
    name_len, extra_len, _ = struct.unpack("<HHH", data[cd_off + 28:cd_off + 34])
    struct.pack_into("<I", data, cd_off + 24, 0xFFFFFFFF)               # uncompressed size -> look in zip64 extra
    struct.pack_into("<H", data, cd_off + 30, extra_len + 12)
    data[cd_off + 46 + name_len:cd_off + 46 + name_len] = struct.pack("<HHQ", 1, 8, five_gib)
    eocd += 12
    struct.pack_into("<I", data, eocd + 12, cd_size + 12)
    forged = bytes(data)
    assert zipfile.ZipFile(io.BytesIO(forged)).getinfo("big.mp4").file_size == five_gib  # the forgery works

    Wire(monkeypatch, lambda req: zip_response(forged))
    out = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)

    assert sandbox.names() == ["ok.mp4"]
    assert [Path(p).name for p in out] == ["ok.mp4"]
    assert (sandbox.dest_dir / "ok.mp4").read_bytes() == fake_video("ok")


def test_folder_html_answer_raises_did_not_return_a_zip_and_leaves_no_zip(monkeypatch, sandbox, no_ytdlp):
    wire = Wire(monkeypatch, lambda req: httpx.Response(200, content=HTML_PAGE, headers={
        "Content-Type": "text/html; charset=utf-8"}))
    with pytest.raises(RuntimeError, match="did not return a zip"):
        fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)
    assert wire.requests[0].url.params["dl"] == "1"
    assert sandbox.names() == []
    assert sandbox.files() == []  # nothing anywhere: no zip, no temp file


def test_folder_non_2xx_raises_and_leaves_nothing(monkeypatch, sandbox, no_ytdlp):
    Wire(monkeypatch, lambda req: httpx.Response(404, content=HTML_PAGE, headers={"Content-Type": "text/html"}))
    with pytest.raises(Exception):
        fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)
    assert sandbox.files() == []


def test_folder_temp_zip_is_deleted_even_when_extraction_raises(monkeypatch, sandbox, no_ytdlp):
    folder_wire(monkeypatch, [("one.mp4", fake_video("one")), ("two.mp4", fake_video("two"))])

    def explode(self, *a, **k):
        raise OSError("disk exploded while reading the member")

    monkeypatch.setattr(zipfile.ZipFile, "open", explode)
    with pytest.raises(Exception):
        fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)
    leftovers = [p for p in sandbox.files() if p.suffix.lower() not in fetch.VIDEO_EXTS]
    assert leftovers == []


def test_folder_rerun_reuses_existing_same_size_files(monkeypatch, sandbox, no_ytdlp):
    first = [("one.mp4", fake_video("one")), ("two.mp4", fake_video("two"))]
    folder_wire(monkeypatch, first)
    out1 = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)
    stamp = {p.name: p.stat().st_mtime_ns for p in sandbox.dest_dir.iterdir()}

    # Same sizes, different bytes: if the second run rewrote the files, the bytes would change.
    second = [("one.mp4", bytes(len(fake_video("one")))), ("two.mp4", bytes(len(fake_video("two"))))]
    wire2 = folder_wire(monkeypatch, second)
    out2 = fetch.default_downloader(FOLDER_URL, sandbox.dest_dir)

    assert len(wire2.requests) == 1  # the zip is fetched again, the files are not rewritten
    assert [Path(p) for p in out2] == [Path(p) for p in out1]
    assert sandbox.names() == ["one.mp4", "two.mp4"]  # no one_2.mp4 duplicates
    assert (sandbox.dest_dir / "one.mp4").read_bytes() == fake_video("one")
    assert (sandbox.dest_dir / "two.mp4").read_bytes() == fake_video("two")
    assert {p.name: p.stat().st_mtime_ns for p in sandbox.dest_dir.iterdir()} == stamp
    assert sandbox.files(sandbox.tmp) == []


# ---------------------------------------------------------------------------------------------------------------
# routing: Dropbox never reaches yt-dlp, other page links still do
# ---------------------------------------------------------------------------------------------------------------
def test_dropbox_file_and_folder_work_with_ytdlp_forbidden(monkeypatch, sandbox, no_ytdlp):
    video = fake_video("solo")
    data = make_zip([("z.mp4", fake_video("z"))])

    def responder(req):
        if req.url.path.startswith("/scl/fo/"):
            return zip_response(data)
        return video_response(video, "attachment; filename=\"solo.mp4\"")

    wire = Wire(monkeypatch, responder)
    file_dir = sandbox.dest_dir / "files"
    folder_dir = sandbox.dest_dir / "folders"
    file_dir.mkdir()
    folder_dir.mkdir()

    f_out = fetch.default_downloader(FILE_URL, file_dir)
    d_out = fetch.default_downloader(FOLDER_URL, folder_dir)

    assert [Path(p).name for p in f_out] == ["solo.mp4"]
    assert [Path(p).name for p in d_out] == ["z.mp4"]
    assert len(wire.requests) == 2


def test_non_dropbox_page_link_still_goes_to_ytdlp(monkeypatch, sandbox):
    calls = []

    def record(url, dest_dir, max_items):
        calls.append((url, Path(dest_dir), max_items))
        return []

    def factory_must_not_be_used():
        raise AssertionError("non-Dropbox page links must not use the Dropbox HTTP client")

    monkeypatch.setattr(fetch, "_download_ytdlp", record)
    monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", factory_must_not_be_used)

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    out = fetch.default_downloader(url, sandbox.dest_dir, max_items=3)

    assert list(out) == []
    assert len(calls) == 1
    assert calls[0][0] == url and calls[0][1] == sandbox.dest_dir and calls[0][2] == 3


def test_lookalike_dropbox_host_goes_to_ytdlp_not_the_dropbox_path(monkeypatch, sandbox):
    calls = []
    monkeypatch.setattr(fetch, "_download_ytdlp", lambda url, dest_dir, max_items: calls.append(url) or [])
    monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: pytest.fail("Dropbox client used for a lookalike host"))
    url = "https://dropbox.com.evil.net/scl/fo/fld456/AAbbCC?dl=0"
    assert fetch.default_downloader(url, sandbox.dest_dir) == []
    assert calls == [url]


# ---------------------------------------------------------------------------------------------------------------
# classify_error
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("message", [
    "ERROR: [twitch:stream] skiimasktimmy: The channel is not currently live",
    "ERROR: [twitch:stream] someone: THE CHANNEL IS NOT CURRENTLY LIVE",
    "ERROR: [youtube] abc123: This live event is offline",
    "ERROR: [kick] streamer is offline",
    "ERROR: [twitch:stream] The stream is not live",
    "Streamer Is Not Live right now",
])
def test_classify_error_offline_streams_are_unavailable(message):
    assert classify_error(message) == "unavailable"


@pytest.mark.parametrize("message, kind", [
    ("ERROR: HTTP Error 429: Too Many Requests", "rate_limited"),
    ("ERROR: [youtube] abc: Private video. Sign in if you've been granted access to this video", "private"),
    ("ERROR: [youtube] abc: Sign in to confirm your age. This video may be inappropriate for some users.", "login_wall"),
    ("ERROR: Connection reset by peer", "network"),
])
def test_classify_error_existing_kinds_still_work(message, kind):
    assert classify_error(message) == kind
