"""Google Drive folders with subfolders (ROUND-SPEC.md section 3, plus live Humanagains).

Written from ROUND-SPEC.md and existing fetch test helpers only. No real network: every request goes through
fetch.HTTP_CLIENT_FACTORY pointed at an httpx.MockTransport serving embeddedfolderview HTML and Drive file responses.
"""
from __future__ import annotations

import html as htmllib
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from autoclip import fetch
from conftest import make_campaign

ROOT_ID = "1RoOtFoLdEr_SubTest001"
ROOT_URL = f"https://drive.google.com/drive/folders/{ROOT_ID}"

HUMANAGAINS_FOLDER_ID = "1dt3BCpXoS0WW_D0o39EBUGlPC3opBlfV"
HUMANAGAINS_FOLDER_URL = f"https://drive.google.com/drive/folders/{HUMANAGAINS_FOLDER_ID}"

SIGN_IN_PAGE = b"<!DOCTYPE html><html><head><title>Sign in - Google Accounts</title></head><body><h1>Sign in</h1></body></html>"
EMPTY_FOLDER_PAGE = b'<!DOCTYPE html><html><head><title>Empty</title></head><body><div class="flip-entries"></div></body></html>'


# ---------------------------------------------------------------------------------------------------------------
# Helpers: real embeddedfolderview flip-entry markup from ROUND-SPEC.md
# ---------------------------------------------------------------------------------------------------------------
def fake_video(tag: str, size: int = 2400) -> bytes:
    seed = sum(ord(c) for c in tag) or 1
    head = b"\x00\x00\x00\x18ftypmp42" + tag.encode() + b"\x00"
    return head + bytes((i * 29 + seed) % 256 for i in range(size))


def cd_for(name: str) -> str:
    return f"attachment; filename=\"{name}\"; filename*=UTF-8''{quote(name)}"


def drive_video_response(name: str, tag: str) -> httpx.Response:
    return httpx.Response(
        200,
        content=fake_video(tag),
        headers={"Content-Type": "application/octet-stream", "Content-Disposition": cd_for(name)},
    )


def flip_entry_html(kind: str, item_id: str, title: str, *, href: str | None = None) -> str:
    """Real embeddedfolderview flip-entry markup as documented in ROUND-SPEC.md."""
    if kind == "folder":
        link = href or f"https://drive.google.com/drive/folders/{item_id}"
        return (
            f'<div class="flip-entry" id="entry-{item_id}" tabindex="0">'
            f'<div class="flip-entry-info">'
            f'<a href="{link}" target="_blank">'
            f'<div class="flip-entry-icon"><div aria-label="Folder" class="flip-entry-thumb"></div></div>'
            f'<div class="flip-entry-title">{htmllib.escape(title)}</div>'
            f"</a></div></div>"
        )
    link = href or f"https://drive.google.com/file/d/{item_id}/view?usp=drive_web"
    return (
        f'<div class="flip-entry" id="entry-{item_id}" tabindex="0">'
        f'<div class="flip-entry-info">'
        f'<a href="{link}" target="_blank">'
        f'<div class="flip-entry-icon"><img src="https://ssl.gstatic.com/docs/doclist/images/icon_11_video_list.png" alt=""></div>'
        f'<div class="flip-entry-title">{htmllib.escape(title)}</div>'
        f"</a></div></div>"
    )


def folder_page_html(entries: list[tuple[str, str, str]]) -> str:
    body = "".join(flip_entry_html(*e) for e in entries)
    return (
        "<!DOCTYPE html><html><head><title>Shared footage</title></head><body>"
        f'<div class="flip-entries">{body}</div>'
        "<script>window.driveEmbed = {};</script></body></html>"
    )


def folder_response(entries: list[tuple[str, str, str]]) -> httpx.Response:
    return httpx.Response(
        200,
        content=folder_page_html(entries).encode("utf-8"),
        headers={"Content-Type": "text/html; charset=utf-8"},
    )


class DriveWorld:
    """Fake Google Drive behind fetch.HTTP_CLIENT_FACTORY. Records every listing and download request."""

    def __init__(self, monkeypatch):
        self.folders: dict[str, httpx.Response] = {}
        self.files: dict[str, httpx.Response] = {}
        self.requests: list[httpx.Request] = []

        def handler(req: httpx.Request) -> httpx.Response:
            self.requests.append(req)
            host, path = req.url.host, req.url.path
            if host == "drive.google.com" and path == "/embeddedfolderview":
                return self.folders.get(req.url.params.get("id", ""), httpx.Response(404, content=b"<html>404</html>"))
            if host == "drive.usercontent.google.com" and path == "/download":
                return self.files.get(req.url.params.get("id", ""), httpx.Response(404, content=b"<html>404</html>"))
            return httpx.Response(404, content=b"unexpected " + host.encode())

        monkeypatch.setattr(
            fetch,
            "HTTP_CLIENT_FACTORY",
            lambda: httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True),
        )

        def no_ytdlp(url, dest_dir, max_items=3):
            raise AssertionError(f"Drive folder must never reach yt-dlp: {url}")

        monkeypatch.setattr(fetch, "_download_ytdlp", no_ytdlp)

    def listed_folders(self) -> list[str]:
        return [
            r.url.params["id"]
            for r in self.requests
            if r.url.host == "drive.google.com" and r.url.path == "/embeddedfolderview"
        ]

    def downloaded_files(self) -> list[str]:
        return [
            r.url.params["id"]
            for r in self.requests
            if r.url.host == "drive.usercontent.google.com" and r.url.path == "/download"
        ]


@pytest.fixture
def world(monkeypatch):
    return DriveWorld(monkeypatch)


@pytest.fixture
def dest(tmp_path):
    d = tmp_path / "dest"
    d.mkdir()
    return d


# ================================================================================================================
# 3a. fetch.parse_gdrive_folder_entries(html)
# ================================================================================================================
def test_parse_gdrive_folder_entries_reads_folders_and_files_in_listing_order():
    html = folder_page_html([
        ("folder", "f_assets", "Assets"),
        ("folder", "f_socials", "Links to Our Socials"),
        ("file", "v_final", "G FINAL V4.mp4"),
        ("folder", "f_ep3", "Podcast Ep 3"),
        ("file", "f_brief", "B-Roll & Trailers brief.pdf"),
    ])
    got = fetch.parse_gdrive_folder_entries(html)
    assert got == [
        {"id": "f_assets", "name": "Assets", "kind": "folder"},
        {"id": "f_socials", "name": "Links to Our Socials", "kind": "folder"},
        {"id": "v_final", "name": "G FINAL V4.mp4", "kind": "file"},
        {"id": "f_ep3", "name": "Podcast Ep 3", "kind": "folder"},
        {"id": "f_brief", "name": "B-Roll & Trailers brief.pdf", "kind": "file"},
    ]


def test_parse_gdrive_folder_entries_handles_u_n_folder_urls_and_query_params():
    html = (
        '<div class="flip-entries">'
        + flip_entry_html("folder", "subU1", "Season 1", href="https://drive.google.com/drive/u/1/folders/subU1?usp=drive_web")
        + flip_entry_html("file", "vidU1", "ep1.mov", href="https://drive.google.com/file/d/vidU1/view?usp=sharing")
        + "</div>"
    )
    assert fetch.parse_gdrive_folder_entries(html) == [
        {"id": "subU1", "name": "Season 1", "kind": "folder"},
        {"id": "vidU1", "name": "ep1.mov", "kind": "file"},
    ]


@pytest.mark.parametrize("page", [
    "",
    EMPTY_FOLDER_PAGE.decode("utf-8"),
    SIGN_IN_PAGE.decode("utf-8"),
    "<html><body><div class='flip-entry'></div></body></html>",
])
def test_parse_gdrive_folder_entries_empty_for_empty_signin_or_garbage_html(page):
    assert fetch.parse_gdrive_folder_entries(page) == []


# ================================================================================================================
# 3b. fetch.is_non_footage_folder(name)
# ================================================================================================================
@pytest.mark.parametrize("name", [
    "Logo",
    "Logos Fonts Colors",
    "Custom Fonts",
    "Brand Colors",
    "Team Colours",
    "Posed Tank PNGs",
    "Screenshots",
    "Minimaps",
    "Links to Our Socials",
    "Clip Examples",
    "Thumbnails",
    "Brand Kit",
    "Media Codes",
    "Banners",
    "Promo banner",
])
def test_is_non_footage_folder_true_for_every_spec_substring_any_case(name):
    assert fetch.is_non_footage_folder(name) is True
    assert fetch.is_non_footage_folder(name.upper()) is True
    assert fetch.is_non_footage_folder(name.lower()) is True


def test_is_non_footage_folder_false_for_b_roll_control():
    assert fetch.is_non_footage_folder("B-Roll") is False


@pytest.mark.parametrize("name", ["art", "Art", "ART", "  Art  ", "assets", "Assets", "ASSETS", "  assets \t"])
def test_is_non_footage_folder_true_for_exact_art_and_assets_ignoring_case_and_spaces(name):
    assert fetch.is_non_footage_folder(name) is True


@pytest.mark.parametrize("name", [
    "Part 1",
    "Start Here",
    "Cartoon Clips",
    "Video Assets",
    "Podcast Ep 3",
    "Podcast Episode 2",
    "B-Roll",
    "Trailers",
    "1.3 (Graphics Update)",
    "1.4 Update",
    "New Gameplay (October 2026)",
    "Raw Footage",
])
def test_is_non_footage_folder_false_for_footage_names_and_partial_art_or_assets_matches(name):
    assert fetch.is_non_footage_folder(name) is False


# ================================================================================================================
# 3c. Folder walk behaviour
# ================================================================================================================
def test_direct_video_files_in_top_folder_are_downloaded_control(world, dest):
    world.folders[ROOT_ID] = folder_response([
        ("file", "v1", "clip1.mp4"),
        ("file", "v2", "clip2.mov"),
    ])
    world.files["v1"] = drive_video_response("clip1.mp4", "v1")
    world.files["v2"] = drive_video_response("clip2.mov", "v2")

    out = fetch.default_downloader(ROOT_URL, dest)

    assert sorted(Path(p).name for p in out) == ["clip1.mp4", "clip2.mov"]
    assert world.listed_folders() == [ROOT_ID]


def test_folder_with_only_subfolders_enters_them_and_downloads_videos(world, dest):
    world.folders[ROOT_ID] = folder_response([
        ("folder", "subA", "Episode 1"),
        ("folder", "subB", "Episode 2"),
    ])
    world.folders["subA"] = folder_response([("file", "vidA", "ep1.mp4")])
    world.folders["subB"] = folder_response([("file", "vidB", "ep2.mp4")])
    world.files["vidA"] = drive_video_response("ep1.mp4", "a")
    world.files["vidB"] = drive_video_response("ep2.mp4", "b")

    out = fetch.default_downloader(ROOT_URL, dest)

    assert world.listed_folders() == [ROOT_ID, "subA", "subB"]
    assert sorted(Path(p).name for p in out) == ["ep1.mp4", "ep2.mp4"]


def test_folder_walk_reaches_depth_3_and_stops_before_depth_4(world, dest):
    # ROOT (depth 0) -> d1 (depth 1) -> d2 (depth 2) -> d3 (depth 3, video here!) -> d4 (depth 4, must NOT be entered)
    world.folders[ROOT_ID] = folder_response([("folder", "d1", "Level 1")])
    world.folders["d1"] = folder_response([("folder", "d2", "Level 2")])
    world.folders["d2"] = folder_response([("folder", "d3", "Level 3")])
    world.folders["d3"] = folder_response([
        ("file", "vid3", "depth3.mp4"),
        ("folder", "d4", "Level 4"),
    ])
    world.folders["d4"] = folder_response([("file", "vid4", "depth4.mp4")])
    world.files["vid3"] = drive_video_response("depth3.mp4", "d3")
    world.files["vid4"] = drive_video_response("depth4.mp4", "d4")

    out = fetch.default_downloader(ROOT_URL, dest)

    assert world.listed_folders() == [ROOT_ID, "d1", "d2", "d3"]
    assert "d4" not in world.listed_folders()
    assert [Path(p).name for p in out] == ["depth3.mp4"]
    assert "vid4" not in world.downloaded_files()


def test_folder_walk_stops_at_40_folders_total_per_linked_folder(world, dest):
    # 60 empty footage subfolders directly under ROOT: total folders listed must not exceed 40.
    entries = [("folder", f"sub_{i:02d}", f"Episode {i:02d}") for i in range(60)]
    world.folders[ROOT_ID] = folder_response(entries)
    for i in range(60):
        world.folders[f"sub_{i:02d}"] = httpx.Response(200, content=EMPTY_FOLDER_PAGE, headers={"Content-Type": "text/html"})

    with pytest.raises(RuntimeError, match=r"drive folder has no video files \(\d+ subfolders searched\)"):
        fetch.default_downloader(ROOT_URL, dest)

    listed = world.listed_folders()
    assert 2 <= len(listed) <= 40, f"expected at most 40 folders listed in total, got {len(listed)}"


def test_non_footage_subfolders_are_skipped_when_footage_folder_exists(world, dest):
    world.folders[ROOT_ID] = folder_response([
        ("folder", "skip_logo", "Logos"),
        ("folder", "skip_assets", "Assets"),
        ("folder", "keep_ep", "Podcast Ep 1"),
        ("folder", "skip_social", "Links to Our Socials"),
    ])
    world.folders["keep_ep"] = folder_response([("file", "v1", "ep1.mp4")])
    world.folders["skip_logo"] = folder_response([("file", "vlogo", "logo.mp4")])
    world.files["v1"] = drive_video_response("ep1.mp4", "v1")
    world.files["vlogo"] = drive_video_response("logo.mp4", "vlogo")

    out = fetch.default_downloader(ROOT_URL, dest)

    assert world.listed_folders() == [ROOT_ID, "keep_ep"]
    assert [Path(p).name for p in out] == ["ep1.mp4"]


def test_non_footage_subfolders_are_skipped_when_direct_video_exists_at_same_level(world, dest):
    world.folders[ROOT_ID] = folder_response([
        ("file", "v_top", "main.mp4"),
        ("folder", "skip_brand", "Brand Kit"),
        ("folder", "skip_art", "Art"),
    ])
    world.folders["skip_brand"] = folder_response([("file", "v_brand", "bumper.mp4")])
    world.files["v_top"] = drive_video_response("main.mp4", "top")
    world.files["v_brand"] = drive_video_response("bumper.mp4", "brand")

    out = fetch.default_downloader(ROOT_URL, dest)

    assert world.listed_folders() == [ROOT_ID]
    assert [Path(p).name for p in out] == ["main.mp4"]


def test_all_non_footage_subfolders_with_no_video_file_at_that_level_are_all_entered(world, dest):
    world.folders[ROOT_ID] = folder_response([
        ("folder", "nf1", "Assets"),
        ("folder", "nf2", "Brand Kit"),
    ])
    world.folders["nf1"] = folder_response([("file", "v_a", "inside_assets.mp4")])
    world.folders["nf2"] = folder_response([("file", "v_b", "inside_brand.mp4")])
    world.files["v_a"] = drive_video_response("inside_assets.mp4", "va")
    world.files["v_b"] = drive_video_response("inside_brand.mp4", "vb")

    out = fetch.default_downloader(ROOT_URL, dest)

    assert world.listed_folders() == [ROOT_ID, "nf1", "nf2"]
    assert sorted(Path(p).name for p in out) == ["inside_assets.mp4", "inside_brand.mp4"]


def test_subfolders_matching_campaign_title_dotted_number_token_come_first(make_env, world):
    env = make_env()
    env.seed.campaign(make_campaign(
        id="cr-tok-num",
        title="OneState 1.3 Release",
        source_footage_urls=[ROOT_URL],
    ))
    world.folders[ROOT_ID] = folder_response([
        ("folder", "f_14", "1.4 Update"),
        ("folder", "f_oct", "New Gameplay (October 2026)"),
        ("folder", "f_13", "1.3 (Graphics Update)"),
        ("folder", "f_rel", "Release Archive"),
    ])
    for fid in ("f_14", "f_oct", "f_13", "f_rel"):
        world.folders[fid] = folder_response([("file", f"v_{fid}", f"{fid}.mp4")])
        world.files[f"v_{fid}"] = drive_video_response(f"{fid}.mp4", fid)

    fetch.run(env.conn, env.cfg, "cr-tok-num")

    # Matching folders ("1.3 (Graphics Update)" and "Release Archive") come first in listing order,
    # then non-matching ("1.4 Update", "New Gameplay (October 2026)") in listing order.
    assert world.listed_folders() == [ROOT_ID, "f_13", "f_rel", "f_14", "f_oct"]


def test_subfolders_ignore_single_char_title_tokens_and_match_case_insensitively(make_env, world):
    env = make_env()
    env.seed.campaign(make_campaign(
        id="cr-tok-len",
        title="A B Summer Finals",
        source_footage_urls=[ROOT_URL],
    ))
    world.folders[ROOT_ID] = folder_response([
        ("folder", "f_a", "A Archive"),
        ("folder", "f_b", "B Archive"),
        ("folder", "f_fin", "FINALS Day 1"),
        ("folder", "f_sum", "summer clips"),
    ])
    for fid in ("f_a", "f_b", "f_fin", "f_sum"):
        world.folders[fid] = folder_response([("file", f"v_{fid}", f"{fid}.mp4")])
        world.files[f"v_{fid}"] = drive_video_response(f"{fid}.mp4", fid)

    fetch.run(env.conn, env.cfg, "cr-tok-len")

    assert world.listed_folders() == [ROOT_ID, "f_fin", "f_sum", "f_a", "f_b"]


def test_per_campaign_download_limit_stops_the_subfolder_walk(make_env, world):
    env = make_env()
    env.seed.campaign(make_campaign(
        id="cr-limit",
        title="Big Folder",
        source_footage_urls=[ROOT_URL],
    ))
    subs = [("folder", f"ep_{i:02d}", f"Episode {i:02d}") for i in range(15)]
    world.folders[ROOT_ID] = folder_response(subs)
    for i in range(15):
        fid = f"ep_{i:02d}"
        files = [("file", f"v_{i:02d}_{j}", f"ep{i:02d}_part{j}.mp4") for j in range(3)]
        world.folders[fid] = folder_response(files)
        for _, vid, vname in files:
            world.files[vid] = drive_video_response(vname, vid)

    sources = fetch.run(env.conn, env.cfg, "cr-limit")

    assert 1 <= len(sources) <= fetch.MAX_FOLDER_ITEMS
    assert len(world.listed_folders()) < 1 + 15, (
        f"walk should stop once download cap is reached, listed {len(world.listed_folders())} folders"
    )


def test_folder_with_entries_but_no_videos_raises_with_zero_subfolders_searched(world, dest):
    world.folders[ROOT_ID] = folder_response([
        ("file", "p1", "brief.pdf"),
        ("folder", "sk1", "Logos"),
    ])
    with pytest.raises(RuntimeError, match=r"drive folder has no video files \(0 subfolders searched\)"):
        fetch.default_downloader(ROOT_URL, dest)
    assert world.listed_folders() == [ROOT_ID]


def test_folder_with_empty_subfolders_raises_with_searched_subfolder_count(world, dest):
    world.folders[ROOT_ID] = folder_response([
        ("folder", "skip_a", "Assets"),
        ("folder", "ep1", "Podcast Ep 1"),
        ("folder", "ep2", "Podcast Ep 2"),
    ])
    world.folders["ep1"] = folder_response([("folder", "ep1_raw", "Raw Takes")])
    world.folders["ep1_raw"] = folder_response([("file", "n1", "notes.txt")])
    world.folders["ep2"] = httpx.Response(200, content=EMPTY_FOLDER_PAGE, headers={"Content-Type": "text/html"})

    with pytest.raises(RuntimeError, match=r"drive folder has no video files \(3 subfolders searched\)"):
        fetch.default_downloader(ROOT_URL, dest)
    assert world.listed_folders() == [ROOT_ID, "ep1", "ep1_raw", "ep2"]


@pytest.mark.parametrize("resp", [
    httpx.Response(200, content=EMPTY_FOLDER_PAGE, headers={"Content-Type": "text/html"}),
    httpx.Response(200, content=SIGN_IN_PAGE, headers={"Content-Type": "text/html"}),
    httpx.Response(404, content=b"<html>not found</html>", headers={"Content-Type": "text/html"}),
], ids=["empty", "sign-in", "404"])
def test_empty_or_unreadable_top_folder_keeps_empty_or_not_public_error_control(world, dest, resp):
    world.folders[ROOT_ID] = resp
    with pytest.raises(RuntimeError, match="drive folder is empty or not public"):
        fetch.default_downloader(ROOT_URL, dest)


# ================================================================================================================
# Live end-to-end case: Humanagains through fetch.run
# ================================================================================================================
def test_live_case_humanagains_end_to_end(make_env, world):
    env = make_env()
    env.seed.campaign(make_campaign(
        id="cr-humanagains",
        title="Humanagains Podcast",
        source_footage_urls=[HUMANAGAINS_FOLDER_URL],
    ))
    world.folders[HUMANAGAINS_FOLDER_ID] = folder_response([
        ("folder", "hg_assets", "Assets"),
        ("folder", "hg_socials", "Links to Our Socials"),
        ("folder", "hg_ep3", "Podcast Ep 3"),
        ("folder", "hg_ep2", "Podcast Episode 2"),
    ])
    world.folders["hg_ep3"] = folder_response([("file", "hg_gfinal", "G FINAL V4.mp4")])
    world.folders["hg_ep2"] = folder_response([("file", "hg_ep2_v", "Ep2 Full.mp4")])
    world.files["hg_gfinal"] = drive_video_response("G FINAL V4.mp4", "gfinal")
    world.files["hg_ep2_v"] = drive_video_response("Ep2 Full.mp4", "ep2")

    sources = fetch.run(env.conn, env.cfg, "cr-humanagains")

    listed = world.listed_folders()
    assert listed == [HUMANAGAINS_FOLDER_ID, "hg_ep3", "hg_ep2"], f"unexpected folders listed: {listed}"
    assert "hg_assets" not in listed
    assert "hg_socials" not in listed
    names = [Path(s.path).name for s in sources]
    assert "G FINAL V4.mp4" in names
    db_paths = [Path(r[0]).name for r in env.rows("SELECT path FROM sources WHERE campaign_id='cr-humanagains'")]
    assert "G FINAL V4.mp4" in db_paths
