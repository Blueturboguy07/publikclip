"""Specification tests for campaign logos and frame.io footage (rules LG1 to LG10).

Written strictly against autoclip/docs/INVARIANTS.md (LG1 to LG10) and public
signatures, without inspecting src/autoclip/campaignlogo.py internals.
Real images are generated with Pillow and real short clips with ffmpeg inside
pytest temp folders; only the HTTP and vision-model process borders are faked.
"""
from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import math
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from PIL import Image, ImageDraw

from autoclip import (
    campaignlogo,
    clip,
    compliance,
    config,
    db,
    fetch,
    joinpolicy,
    loop,
    remote,
    requirements,
)
from autoclip.scout import scoring
from autoclip.config import Account
from autoclip.types import ClipRecord, Source
from conftest import iso, make_campaign

BASE_TIME = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)

HYP_SETTINGS = dict(
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[
        HealthCheck.function_scoped_fixture,
        HealthCheck.too_slow,
        HealthCheck.data_too_large,
        HealthCheck.filter_too_much,
    ],
)

_REAL_HTTPX_CLIENT = httpx.Client
_REAL_RUN = subprocess.run
_REAL_POPEN = subprocess.Popen
_REAL_CALL = subprocess.call
_REAL_CHECK_CALL = subprocess.check_call
_REAL_CHECK_OUTPUT = subprocess.check_output

_ALLOWED_LOCAL_CMDS = {"ffmpeg", "ffprobe"}


def _cmd_exe_name(args: Any) -> str:
    if isinstance(args, (list, tuple)) and args:
        return Path(str(args[0])).name.lower()
    if isinstance(args, str) and args.strip():
        return Path(args.strip().split()[0]).name.lower()
    return ""


def _cmd_stem(args: Any) -> str:
    if isinstance(args, (list, tuple)) and args:
        return Path(str(args[0])).stem.lower()
    if isinstance(args, str) and args.strip():
        return Path(args.strip().split()[0]).stem.lower()
    return ""


@pytest.fixture(autouse=True)
def guards(monkeypatch, tmp_path):
    """Block every socket and every subprocess except ffmpeg, ffprobe, and fake CLIs in tmp_path."""
    proc_calls: list[list[str]] = []

    def _net(*_a, **_k):
        raise OSError("network is blocked in test_campaign_logo")

    def _allowed(args: Any) -> bool:
        if _cmd_stem(args) in _ALLOWED_LOCAL_CMDS:
            return True
        if isinstance(args, (list, tuple)) and args:
            first = Path(str(args[0]))
            try:
                resolved = first.resolve()
                if tmp_path.resolve() in resolved.parents:
                    return True
            except OSError:
                pass
        return False

    def _wrap(real_fn):
        def _checked(*a, **k):
            cmd = a[0] if a else k.get("args")
            if isinstance(cmd, (list, tuple)):
                proc_calls.append([str(x) for x in cmd])
            else:
                proc_calls.append([str(cmd)])
            if _allowed(cmd):
                return real_fn(*a, **k)
            raise OSError(f"subprocess is blocked in test_campaign_logo: {cmd!r}")

        return _checked

    monkeypatch.setattr(socket.socket, "connect", _net)
    monkeypatch.setattr(socket, "create_connection", _net)
    monkeypatch.setattr(socket, "getaddrinfo", _net)
    monkeypatch.setattr(subprocess, "run", _wrap(_REAL_RUN))
    monkeypatch.setattr(subprocess, "Popen", _wrap(_REAL_POPEN))
    monkeypatch.setattr(subprocess, "call", _wrap(_REAL_CALL))
    monkeypatch.setattr(subprocess, "check_call", _wrap(_REAL_CHECK_CALL))
    monkeypatch.setattr(subprocess, "check_output", _wrap(_REAL_CHECK_OUTPUT))
    return proc_calls


# ---------------------------------------------------------------------------
# Real media builders (Pillow + ffmpeg, cached per module where static)
# ---------------------------------------------------------------------------
def _ffmpeg_bin() -> str:
    exe = shutil.which("ffmpeg")
    assert exe, "ffmpeg must be installed"
    return exe


def _ffprobe_bin() -> str:
    exe = shutil.which("ffprobe")
    assert exe, "ffprobe must be installed"
    return exe


def make_mp4(
    dest: Path,
    *,
    width: int = 720,
    height: int = 1280,
    duration: float = 1.0,
    fps: int = 24,
    bg_rgb: tuple[int, int, int] = (30, 30, 30),
    bands: list[tuple[int, int, tuple[int, int, int]]] | None = None,
    with_audio: bool = True,
) -> Path:
    """Render a real short MP4 video from a Pillow frame using ffmpeg."""
    frame_png = dest.with_suffix(".seed.png")
    img = Image.new("RGB", (width, height), bg_rgb)
    draw = ImageDraw.Draw(img)
    for y0, y1, color in (bands or []):
        draw.rectangle([0, y0, width - 1, y1], fill=color)
    img.save(frame_png, format="PNG")

    cmd = [
        _ffmpeg_bin(),
        "-y",
        "-loop",
        "1",
        "-framerate",
        str(fps),
        "-i",
        str(frame_png),
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
    cmd += [
        "-t",
        f"{duration:.2f}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "ultrafast",
        "-crf",
        "18",
    ]
    if with_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd.append(str(dest))
    res = _REAL_RUN(cmd, capture_output=True, text=True, check=False)
    frame_png.unlink(missing_ok=True)
    assert res.returncode == 0, f"ffmpeg failed creating {dest}: {res.stderr[-400:]}"
    return dest


def extract_frame_rgb(video_path: Path, out_png: Path) -> Image.Image:
    cmd = [
        _ffmpeg_bin(),
        "-y",
        "-i",
        str(video_path),
        "-vf",
        "select=eq(n\\,1)",
        "-vframes",
        "1",
        str(out_png),
    ]
    res = _REAL_RUN(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0 and out_png.is_file(), f"frame extract failed: {res.stderr[-400:]}"
    return Image.open(out_png).convert("RGB")


def probe_video(video_path: Path) -> dict[str, Any]:
    cmd = [
        _ffprobe_bin(),
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(video_path),
    ]
    res = _REAL_RUN(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"ffprobe failed: {res.stderr[-400:]}"
    return json.loads(res.stdout)


def make_logo_bytes(
    width: int,
    height: int,
    *,
    fmt: str = "PNG",
    alpha: bool = True,
    fill_rgb: tuple[int, int, int] = (20, 220, 230),
    margin_frac: float = 0.0,
    seed: int = 0,
) -> bytes:
    """Create a real image in memory with Pillow (PNG, WEBP, JPEG) and optional transparent border."""
    mode = "RGBA" if alpha and fmt.upper() in {"PNG", "WEBP"} else "RGB"
    bg = (0, 0, 0, 0) if mode == "RGBA" else (245, 245, 245)
    img = Image.new(mode, (width, height), bg)
    draw = ImageDraw.Draw(img)
    mx = int(round(width * margin_frac))
    my = int(round(height * margin_frac))
    x0, y0 = min(mx, max(0, width - 2)), min(my, max(0, height - 2))
    x1, y1 = max(x0 + 1, width - 1 - mx), max(y0 + 1, height - 1 - my)
    color = (*fill_rgb, 255) if mode == "RGBA" else fill_rgb
    draw.rectangle([x0, y0, x1, y1], fill=color)
    if seed:
        # Embed deterministic visual variation so sha256 differs across variants.
        px_x = min(x1, x0 + (seed % max(1, x1 - x0)))
        px_y = min(y1, y0 + ((seed // 7) % max(1, y1 - y0)))
        dot_color = ((fill_rgb[0] + seed * 17) % 256, fill_rgb[1], fill_rgb[2], 255) if mode == "RGBA" else (
            (fill_rgb[0] + seed * 17) % 256,
            fill_rgb[1],
            fill_rgb[2],
        )
        draw.point((px_x, px_y), fill=dot_color)
    buf = io.BytesIO()
    if fmt.upper() == "JPEG":
        img.convert("RGB").save(buf, format="JPEG", quality=92)
    else:
        img.save(buf, format=fmt.upper())
    return buf.getvalue()


def make_svg_bytes(width: int = 300, height: int = 100, label: str = "ACME") -> bytes:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">'
        f'<rect width="{width}" height="{height}" fill="#14dce6"/>'
        f'<text x="10" y="55" font-size="32">{html.escape(label)}</text></svg>'
    ).encode("utf-8")


@pytest.fixture(scope="module")
def video_fixtures(tmp_path_factory) -> dict[str, Path]:
    """Generate small real MP4 clips once per test module so runs stay under a minute."""
    root = tmp_path_factory.mktemp("lg_videos")
    return {
        "short_3s": make_mp4(root / "short_3s.mp4", width=160, height=160, duration=3.0, fps=5, with_audio=False),
        "long_9s": make_mp4(root / "long_9s.mp4", width=160, height=160, duration=9.0, fps=5, with_audio=False),
        "bright": make_mp4(root / "bright.mp4", width=720, height=1280, duration=0.4, fps=10, bg_rgb=(235, 235, 235)),
        "dark": make_mp4(root / "dark.mp4", width=720, height=1280, duration=0.4, fps=10, bg_rgb=(20, 20, 20)),
    }


def _install_http_wire(monkeypatch, handler):
    """Route both fetch.HTTP_CLIENT_FACTORY and httpx.Client through MockTransport."""
    requests_log: list[httpx.Request] = []
    real_client_cls = _REAL_HTTPX_CLIENT

    def _recording_handler(request: httpx.Request) -> httpx.Response:
        requests_log.append(request)
        return handler(request)

    def _factory(*a, **k):
        k = dict(k)
        k["transport"] = httpx.MockTransport(_recording_handler)
        k.setdefault("follow_redirects", True)
        return real_client_cls(*a, **k)

    monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", _factory)
    monkeypatch.setattr(httpx, "Client", _factory)
    return requests_log


def _frameio_video_node(
    asset_id: str,
    name: str,
    *,
    duration: float | None = 12.0,
    orig_url: str | None = None,
    orig_inline: str | None = None,
    orig_size: int | None = 1024,
    transcodes: list[dict[str, Any]] | None = None,
    mime: str = "video/mp4",
) -> dict[str, Any]:
    original = None
    if orig_url is not None or orig_inline is not None:
        original = {
            "downloadUrl": orig_url,
            "inlineUrl": orig_inline,
            "filesizeInBytes": orig_size,
            "key": "original",
        }
    return {
        "__typename": "VideoAsset",
        "id": asset_id,
        "name": name,
        "media": {
            "duration": duration,
            "filesize": orig_size,
            "mimeType": mime,
            "original": original,
            "videoTranscodes": transcodes or [],
        },
    }


def _frameio_image_node(
    asset_id: str,
    name: str,
    *,
    orig_url: str | None = None,
    orig_size: int | None = 2048,
    transcodes: list[dict[str, Any]] | None = None,
    mime: str = "image/png",
) -> dict[str, Any]:
    original = (
        {
            "downloadUrl": orig_url,
            "inlineUrl": None,
            "filesizeInBytes": orig_size,
            "key": "original",
        }
        if orig_url is not None
        else None
    )
    return {
        "__typename": "ImageAsset",
        "id": asset_id,
        "name": name,
        "media": {
            "filesize": orig_size,
            "mimeType": mime,
            "original": original,
            "imageTranscodes": transcodes or [],
        },
    }


def _frameio_folder_node(folder_id: str, name: str, item_count: int = 1) -> dict[str, Any]:
    return {
        "__typename": "FolderAsset",
        "id": folder_id,
        "name": name,
        "itemCount": item_count,
    }


def _make_frameio_gql_handler(
    *,
    share_id: str,
    share_name: str = "Campaign Share",
    access: str = "PUBLIC",
    downloading_enabled: bool = True,
    folders: dict[str | None, list[list[dict[str, Any]]]] | None = None,
    downloads: dict[str, bytes | tuple[int, dict[str, str], bytes]] | None = None,
    redirect_from: dict[str, str] | None = None,
    gql_status: int = 200,
    gql_errors: list[dict[str, Any]] | None = None,
):
    """Build a realistic Frame.io HTTP handler for MockTransport."""
    folders = folders or {None: [[]]}
    downloads = downloads or {}
    redirect_from = redirect_from or {}

    def _handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url in redirect_from:
            return httpx.Response(302, headers={"Location": redirect_from[url]})
        if url.startswith("https://next.frame.io/share/"):
            return httpx.Response(200, text="<html><body>Frame.io Share</body></html>")
        if url == "https://api.frame.io/graphql":
            if gql_status != 200:
                return httpx.Response(gql_status, json={"errors": gql_errors or [{"message": f"HTTP {gql_status}"}]})
            if gql_errors:
                return httpx.Response(200, json={"data": {"share": None}, "errors": gql_errors})
            payload = json.loads(req.content.decode("utf-8"))
            variables = payload.get("variables") or {}
            folder_id = variables.get("folderId")
            page = variables.get("page") or {}
            after = page.get("after")
            pages = folders.get(folder_id, [[]])
            page_idx = int(after.split(":")[1]) if isinstance(after, str) and after.startswith("p:") else 0
            nodes = pages[page_idx] if page_idx < len(pages) else []
            has_next = (page_idx + 1) < len(pages)
            end_cursor = f"p:{page_idx + 1}" if has_next else None
            return httpx.Response(
                200,
                json={
                    "data": {
                        "share": {
                            "__typename": "AssetAggregate",
                            "id": share_id,
                            "name": share_name,
                            "access": access,
                            "downloadingEnabled": downloading_enabled,
                            "assets": {
                                "pageInfo": {
                                    "endCursor": end_cursor,
                                    "hasNextPage": has_next,
                                },
                                "nodes": nodes,
                            },
                        }
                    }
                },
            )
        if url in downloads:
            spec = downloads[url]
            if isinstance(spec, tuple):
                status, headers, body = spec
                return httpx.Response(status, headers=headers, content=body)
            return httpx.Response(200, content=spec, headers={"Content-Type": "application/octet-stream"})
        return httpx.Response(404, text="Not Found")

    return _handler


# ===========================================================================
# LG1: frame.io share resolution and bounded listing
# ===========================================================================
@settings(max_examples=25, **HYP_SETTINGS)
@given(
    host=st.sampled_from(["f.io", "frame.io", "app.frame.io", "next.frame.io"]),
    raw_uuid=st.uuids(),
    max_depth=st.integers(min_value=0, max_value=4),
    max_folders=st.integers(min_value=1, max_value=6),
    extra_pages=st.integers(min_value=0, max_value=13),
    branch_count=st.integers(min_value=1, max_value=4),
)
def test_lg1_property_share_resolution_and_bounded_listing(
    host: str,
    raw_uuid: uuid.UUID,
    max_depth: int,
    max_folders: int,
    extra_pages: int,
    branch_count: int,
):
    sid = str(raw_uuid)
    canonical = f"https://next.frame.io/share/{sid}/"
    start_url = canonical if host == "next.frame.io" else f"https://{host}/s/{sid[:8]}"

    # Build a folder tree deeper than max_depth and wider than max_folders,
    # plus multiple pages on the root folder to test FRAMEIO_MAX_PAGES=10.
    folders: dict[str | None, list[list[dict[str, Any]]]] = {}
    root_pages: list[list[dict[str, Any]]] = []
    first_page: list[dict[str, Any]] = [
        _frameio_video_node("root-v0", "root0.mp4", orig_url="https://cdn.frame.test/root0.mp4"),
    ]
    for b in range(branch_count):
        fid = f"f-d1-{b}"
        first_page.append(_frameio_folder_node(fid, f"Level1_{b}", item_count=2))
        # Build a chain down to depth 5
        cur = fid
        for depth in range(2, 6):
            nxt = f"f-d{depth}-{b}"
            folders[cur] = [[
                _frameio_video_node(f"v-{cur}", f"clip_{cur}.mp4", orig_url=f"https://cdn.frame.test/{cur}.mp4"),
                _frameio_folder_node(nxt, f"Level{depth}_{b}", item_count=1),
            ]]
            cur = nxt
        folders[cur] = [[
            _frameio_video_node(f"v-{cur}", f"leaf_{cur}.mp4", orig_url=f"https://cdn.frame.test/{cur}.mp4"),
        ]]
    root_pages.append(first_page)
    for p in range(1, extra_pages + 1):
        root_pages.append([
            _frameio_video_node(f"root-p{p}", f"page_{p}.mp4", orig_url=f"https://cdn.frame.test/p{p}.mp4")
        ])
    folders[None] = root_pages

    gql_requests: list[httpx.Request] = []
    base_handler = _make_frameio_gql_handler(
        share_id=sid,
        folders=folders,
        redirect_from={start_url: canonical} if start_url != canonical else {},
    )

    def _spy(req: httpx.Request) -> httpx.Response:
        if str(req.url) == "https://api.frame.io/graphql":
            gql_requests.append(req)
        return base_handler(req)

    with httpx.Client(transport=httpx.MockTransport(_spy), follow_redirects=True) as client:
        resolved = fetch.frameio_share_id(start_url, client=client)
        assert resolved == sid and len(resolved) == 36

        res = fetch.list_frameio_share(
            start_url,
            max_depth=max_depth,
            max_folders=max_folders,
            client=client,
        )

    assert gql_requests, "list_frameio_share must query https://api.frame.io/graphql"
    expected_auth = base64.b64encode(sid.encode("ascii")).decode("ascii")
    pages_per_folder: dict[str | None, int] = {}
    for req in gql_requests:
        hdrs = {k.lower(): v for k, v in req.headers.items()}
        assert hdrs.get("apollographql-client-name") == "next-web-app"
        assert hdrs.get("x-frameio-share-authentication") == expected_auth
        assert hdrs.get("x-frameio-secure-media") == "true"
        body = json.loads(req.content.decode("utf-8"))
        variables = body.get("variables") or {}
        fid = variables.get("folderId")
        page = variables.get("page") or {}
        assert page.get("first") == 50
        pages_per_folder[fid] = pages_per_folder.get(fid, 0) + 1

    # LG1 bounds
    assert all(count <= 10 for count in pages_per_folder.values()), (
        f"fetched > 10 pages for a folder: {pages_per_folder}"
    )
    folders_listed = res.get("folders_listed", len(pages_per_folder))
    assert 1 <= folders_listed <= max(1, max_folders)
    assert 1 <= len(pages_per_folder) <= max(1, max_folders)
    for entry in res["entries"]:
        assert len(entry.folder_path) <= max(0, max_depth), (
            f"entry exceeded max_depth={max_depth}: {entry}"
        )


def test_lg1_share_gone_404_raises_clean_error():
    sid = "11111111-2222-3333-4444-555555555555"
    url = f"https://next.frame.io/share/{sid}/"
    handler = _make_frameio_gql_handler(share_id=sid, gql_status=404, gql_errors=[{"message": "Share not found"}])
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        with pytest.raises(RuntimeError):
            fetch.list_frameio_share(url, client=client)


def test_lg1_non_frameio_url_returns_none():
    called = []

    def _fail(req: httpx.Request) -> httpx.Response:
        called.append(str(req.url))
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(_fail), follow_redirects=True) as client:
        assert fetch.frameio_share_id("https://example.com/share/11111111-2222-3333-4444-555555555555/", client=client) is None
    assert not called


# ===========================================================================
# LG2: frame.io plain errors for password and disabled downloads
# ===========================================================================
@settings(max_examples=25, **HYP_SETTINGS)
@given(
    failure_kind=st.sampled_from(["http_401", "http_403", "gql_code", "non_public_access"]),
    gql_code=st.sampled_from(["PERMISSION_DENIED", "UNAUTHENTICATED", "FORBIDDEN", "PASSPHRASE_REQUIRED"]),
    access_val=st.sampled_from(["PRIVATE", "PASSWORD", "TEAM", "INVITE_ONLY", "RESTRICTED"]),
)
def test_lg2_property_password_and_signin_plain_errors(
    failure_kind: str,
    gql_code: str,
    access_val: str,
):
    sid = "22222222-3333-4444-5555-666666666666"
    url = f"https://next.frame.io/share/{sid}/"
    if failure_kind == "http_401":
        handler = _make_frameio_gql_handler(share_id=sid, gql_status=401)
    elif failure_kind == "http_403":
        handler = _make_frameio_gql_handler(share_id=sid, gql_status=403)
    elif failure_kind == "gql_code":
        handler = _make_frameio_gql_handler(
            share_id=sid,
            gql_errors=[{"message": "Denied", "extensions": {"code": gql_code}}],
        )
    else:
        handler = _make_frameio_gql_handler(share_id=sid, access=access_val)

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        with pytest.raises(RuntimeError) as exc_info:
            fetch.list_frameio_share(url, client=client)
    msg = str(exc_info.value).lower()
    assert ("password" in msg) or ("sign-in" in msg), f"unexpected error text: {exc_info.value!r}"


def test_lg2_disabled_downloads_raises_switched_off_without_ytdlp(monkeypatch, tmp_path, guards):
    sid = "33333333-4444-5555-6666-777777777777"
    url = f"https://next.frame.io/share/{sid}/"
    handler = _make_frameio_gql_handler(
        share_id=sid,
        downloading_enabled=False,
        folders={
            None: [[
                _frameio_video_node("v1", "clip.mp4", orig_url="https://cdn.frame.test/clip.mp4"),
            ]]
        },
    )
    _install_http_wire(monkeypatch, handler)

    # Listing with require_downloads=False still works
    listed = fetch.list_frameio_share(url, require_downloads=False)
    assert len(listed["entries"]) == 1

    # Listing with require_downloads=True fails with "switched off"
    with pytest.raises(RuntimeError) as exc1:
        fetch.list_frameio_share(url, require_downloads=True)
    assert "switched off" in str(exc1.value).lower()

    # _download_frameio fails with "switched off" and never invokes yt-dlp
    with pytest.raises(RuntimeError) as exc2:
        fetch._download_frameio(url, tmp_path / "dl", max_items=2)
    assert "switched off" in str(exc2.value).lower()
    assert not any("yt-dlp" in " ".join(cmd).lower() for cmd in guards), (
        f"_download_frameio fell back to yt-dlp: {guards}"
    )


# ===========================================================================
# LG3: frame.io rendition preference, download limits, view priority, source_meta
# ===========================================================================
_FOUR_GIB = 4 * 1024**3


@settings(max_examples=30, **HYP_SETTINGS)
@given(
    has_original=st.booleans(),
    orig_too_big=st.booleans(),
    use_inline_only=st.booleans(),
    low_h=st.sampled_from([360, 480]),
    high_h=st.sampled_from([720, 1080]),
    high_failed=st.booleans(),
    high_too_big=st.booleans(),
)
def test_lg3_property_rendition_preference(
    has_original: bool,
    orig_too_big: bool,
    use_inline_only: bool,
    low_h: int,
    high_h: int,
    high_failed: bool,
    high_too_big: bool,
):
    sid = "44444444-5555-6666-7777-888888888888"
    url = f"https://next.frame.io/share/{sid}/"
    orig_size = _FOUR_GIB + 1024 if orig_too_big else 5_000_000
    orig_dl = None if (not has_original or use_inline_only) else "https://cdn.frame.test/original.mp4"
    orig_in = "https://cdn.frame.test/original_inline.mp4" if (has_original and use_inline_only) else None

    transcodes = [
        # key == 'original' inside transcodes must be excluded from preview selection
        {
            "key": "original",
            "downloadUrl": "https://cdn.frame.test/tr_original.mp4",
            "streamUrl": None,
            "width": 3840,
            "height": 2160,
            "filesizeInBytes": 1_000_000,
            "encodeStatus": "COMPLETED",
        },
        {
            "key": "h264_1080",
            "downloadUrl": "https://cdn.frame.test/high.mp4",
            "streamUrl": None,
            "width": int(high_h * 16 / 9),
            "height": high_h,
            "filesizeInBytes": _FOUR_GIB + 4096 if high_too_big else 2_000_000,
            "encodeStatus": "FAILED" if high_failed else "COMPLETED",
        },
        {
            "key": "h264_360",
            "downloadUrl": "https://cdn.frame.test/low.mp4",
            "streamUrl": None,
            "width": int(low_h * 16 / 9),
            "height": low_h,
            "filesizeInBytes": 500_000,
            "encodeStatus": "COMPLETED",
        },
    ]
    node = _frameio_video_node(
        "vid-1",
        "episode.mp4",
        orig_url=orig_dl,
        orig_inline=orig_in,
        orig_size=orig_size,
        transcodes=transcodes,
    )
    handler = _make_frameio_gql_handler(share_id=sid, folders={None: [[node]]})
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        res = fetch.list_frameio_share(url, client=client)

    assert len(res["entries"]) == 1
    entry = res["entries"][0]
    if has_original and not orig_too_big:
        assert entry.is_original is True
        expected_url = orig_in if use_inline_only else orig_dl
        assert entry.download_url == expected_url
    else:
        assert entry.is_original is False
        assert entry.download_url != "https://cdn.frame.test/tr_original.mp4"
        if not high_failed and not high_too_big:
            assert entry.download_url == "https://cdn.frame.test/high.mp4"
        else:
            assert entry.download_url == "https://cdn.frame.test/low.mp4"


@settings(max_examples=5, **HYP_SETTINGS)
@given(
    counts=st.lists(
        st.tuples(
            st.integers(min_value=1, max_value=999),
            st.sampled_from(["", "K", "M"]),
        ),
        min_size=3,
        max_size=5,
        unique=True,
    ),
    max_items=st.integers(min_value=1, max_value=3),
)
def test_lg3_property_view_priority_and_max_items_bound(
    monkeypatch,
    video_fixtures,
    counts: list[tuple[int, str]],
    max_items: int,
):
    sid = "55555555-6666-7777-8888-999999999999"
    url = f"https://next.frame.io/share/{sid}/"
    valid_bytes = video_fixtures["long_9s"].read_bytes()
    mult = {"": 1, "K": 1_000, "M": 1_000_000}

    # Ensure strictly distinct numeric view counts so expected top-K order is unique.
    seen_vals: set[int] = set()
    items: list[tuple[int, str, str]] = []
    for idx, (num, suffix) in enumerate(counts):
        val = num * mult[suffix]
        if val in seen_vals:
            continue
        seen_vals.add(val)
        fname = f"clip {idx} - {num}{suffix} views.mp4"
        dl_url = f"https://cdn.frame.test/v_{idx}.mp4"
        items.append((val, fname, dl_url))
    if len(items) < 2:
        return

    nodes = [
        _frameio_video_node(f"a-{i}", fname, duration=9.0, orig_url=dl_url, orig_size=len(valid_bytes))
        for i, (_val, fname, dl_url) in enumerate(items)
    ]
    downloads = {dl_url: valid_bytes for (_val, _fname, dl_url) in items}
    handler = _make_frameio_gql_handler(share_id=sid, folders={None: [nodes]}, downloads=downloads)
    _install_http_wire(monkeypatch, handler)

    with tempfile.TemporaryDirectory(prefix="lg3-views-") as td:
        dest = Path(td)
        out = fetch._download_frameio(url, dest, max_items=max_items)
        assert len(out) <= max(1, max_items)
        expected_top = [fname for (_v, fname, _u) in sorted(items, key=lambda t: t[0], reverse=True)[:max_items]]
        assert [p.name for p in out] == expected_top


def test_lg3_short_videos_skipped_and_case_insensitive_unique_names(monkeypatch, tmp_path, video_fixtures):
    sid = "66666666-7777-8888-9999-aaaaaaaaaaaa"
    url = f"https://next.frame.io/share/{sid}/"
    short_bytes = video_fixtures["short_3s"].read_bytes()
    long_bytes = video_fixtures["long_9s"].read_bytes()

    nodes = [
        # Metadata says 5.0s (< 8.0s): skipped without consuming a slot
        _frameio_video_node("s-meta", "intro.mp4", duration=5.0, orig_url="https://cdn.frame.test/s_meta.mp4", orig_size=len(short_bytes)),
        # Metadata omits duration, but real probed video is 3.0s (< 8.0s): deleted & skipped
        _frameio_video_node("s-probe", "bumper.mp4", duration=None, orig_url="https://cdn.frame.test/s_probe.mp4", orig_size=len(short_bytes)),
        # Two valid 9.0s videos with case-colliding filenames
        _frameio_video_node("v-1", "Episode.mp4", duration=9.0, orig_url="https://cdn.frame.test/v1.mp4", orig_size=len(long_bytes)),
        _frameio_video_node("v-2", "episode.mp4", duration=9.0, orig_url="https://cdn.frame.test/v2.mp4", orig_size=len(long_bytes)),
    ]
    downloads = {
        "https://cdn.frame.test/s_meta.mp4": short_bytes,
        "https://cdn.frame.test/s_probe.mp4": short_bytes,
        "https://cdn.frame.test/v1.mp4": long_bytes,
        "https://cdn.frame.test/v2.mp4": long_bytes,
    }
    handler = _make_frameio_gql_handler(share_id=sid, folders={None: [nodes]}, downloads=downloads)
    _install_http_wire(monkeypatch, handler)

    dest = tmp_path / "dl"
    out = fetch._download_frameio(url, dest, max_items=2)
    assert len(out) == 2
    lowered = [p.name.lower() for p in out]
    assert len(set(lowered)) == 2, f"filenames must be case-insensitively unique: {out}"
    assert not any(p.name.lower() in {"intro.mp4", "bumper.mp4"} for p in dest.iterdir()), (
        f"short videos must be deleted from dest: {list(dest.iterdir())}"
    )


def test_lg3_short_skip_max_stops_after_30_short_skips(monkeypatch, tmp_path, video_fixtures):
    """LG3 specifies stopping after SHORT_SKIP_MAX = 30 short skips."""
    sid = "66666666-7777-8888-9999-bbbbbbbbbbbb"
    url = f"https://next.frame.io/share/{sid}/"
    short_bytes = video_fixtures["short_3s"].read_bytes()
    long_bytes = video_fixtures["long_9s"].read_bytes()

    # 35 probed-short clips followed by 1 valid 9s clip.
    nodes = [
        _frameio_video_node(
            f"short-{i}",
            f"short_{i:02d}.mp4",
            duration=None,
            orig_url=f"https://cdn.frame.test/short_{i}.mp4",
            orig_size=len(short_bytes),
        )
        for i in range(35)
    ]
    nodes.append(
        _frameio_video_node(
            "valid-after-35",
            "valid_final.mp4",
            duration=9.0,
            orig_url="https://cdn.frame.test/valid_final.mp4",
            orig_size=len(long_bytes),
        )
    )
    downloads = {f"https://cdn.frame.test/short_{i}.mp4": short_bytes for i in range(35)}
    downloads["https://cdn.frame.test/valid_final.mp4"] = long_bytes
    handler = _make_frameio_gql_handler(share_id=sid, folders={None: [nodes]}, downloads=downloads)
    reqs = _install_http_wire(monkeypatch, handler)

    dest = tmp_path / "dl30"
    with pytest.raises(RuntimeError, match="shorter than 8 seconds"):
        fetch._download_frameio(url, dest, max_items=1)
    short_downloads = [r for r in reqs if "/short_" in str(r.url)]
    assert len(short_downloads) == 30, (
        f"LG3 specifies SHORT_SKIP_MAX = 30 short skips, but downloaded {len(short_downloads)}"
    )
    assert not any("valid_final.mp4" in str(r.url) for r in reqs)
    assert not list(dest.iterdir())


def test_lg3_oversized_and_broken_download_cleans_part_files(monkeypatch, tmp_path, video_fixtures):
    sid = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
    url = f"https://next.frame.io/share/{sid}/"
    long_bytes = video_fixtures["long_9s"].read_bytes()

    nodes = [
        _frameio_video_node("too-big", "huge.mp4", duration=12.0, orig_url="https://cdn.frame.test/huge.mp4", orig_size=1000),
        _frameio_video_node("broken", "broken.mp4", duration=12.0, orig_url="https://cdn.frame.test/broken.mp4", orig_size=1000),
        _frameio_video_node("good", "good.mp4", duration=9.0, orig_url="https://cdn.frame.test/good.mp4", orig_size=len(long_bytes)),
    ]
    base_handler = _make_frameio_gql_handler(
        share_id=sid,
        folders={None: [nodes]},
        downloads={
            "https://cdn.frame.test/huge.mp4": (
                200,
                {"Content-Type": "video/mp4", "Content-Length": str(_FOUR_GIB + 10)},
                b"\x00" * 64,
            ),
            "https://cdn.frame.test/good.mp4": long_bytes,
        },
    )

    def _handler(req: httpx.Request) -> httpx.Response:
        if str(req.url) == "https://cdn.frame.test/broken.mp4":
            raise httpx.ReadError("connection dropped mid-stream", request=req)
        return base_handler(req)

    _install_http_wire(monkeypatch, _handler)
    dest = tmp_path / "dl_broken"
    out = fetch._download_frameio(url, dest, max_items=3)
    assert [p.name for p in out] == ["good.mp4"]
    leftover_parts = [p for p in dest.iterdir() if p.name.endswith(".part")]
    assert not leftover_parts, f"stale .part files left behind: {leftover_parts}"


def test_lg3_fetch_run_persists_source_meta_in_kv(make_env, monkeypatch, video_fixtures):
    env = make_env()
    sid = "88888888-9999-aaaa-bbbb-cccccccccccc"
    share_url = f"https://next.frame.io/share/{sid}/"
    long_bytes = video_fixtures["long_9s"].read_bytes()
    expected_sha = hashlib.sha256(long_bytes).hexdigest()

    folders = {
        None: [[_frameio_folder_node("fld-1", "Episodes")]],
        "fld-1": [[
            _frameio_video_node(
                "asset-42",
                "Ep1_500K views.mp4",
                duration=9.0,
                orig_url="https://cdn.frame.test/ep1.mp4",
                orig_size=len(long_bytes),
            )
        ]],
    }
    handler = _make_frameio_gql_handler(
        share_id=sid,
        share_name="Podcast Footage",
        folders=folders,
        downloads={"https://cdn.frame.test/ep1.mp4": long_bytes},
    )
    _install_http_wire(monkeypatch, handler)

    camp = make_campaign(
        id="lg3-camp",
        title="Podcast Footage Campaign",
        source_footage_urls=[share_url],
    )
    db.save_campaign(env.conn, camp, status="joined")

    sources = fetch.run(env.conn, env.cfg, camp.id)
    assert len(sources) == 1
    assert sources[0].sha256 == expected_sha

    meta = fetch.source_meta(env.conn, expected_sha)
    assert meta is not None, "fetch.run must persist source_meta:<sha256> in sqlite kv"
    for key in (
        "file_name",
        "folder_path",
        "share_name",
        "share_id",
        "asset_id",
        "duration_s",
        "filesize",
        "is_original",
        "origin_url",
    ):
        assert key in meta, f"missing source_meta key {key!r}: {meta!r}"
    assert meta["file_name"] == "Ep1_500K views.mp4"
    assert list(meta["folder_path"]) == ["Episodes"]
    assert meta["share_name"] == "Podcast Footage"
    assert meta["share_id"] == sid
    assert meta["asset_id"] == "asset-42"
    assert meta["is_original"] is True
    assert meta["origin_url"] == share_url


def test_lg3_view_priority_underscore_filename_separator(monkeypatch, tmp_path, video_fixtures):
    """LG3: explicit view counts in filenames like clip_1_5M views.mp4 should sort descending."""
    sid = "55555555-6666-7777-8888-aaaaaaaaaaaa"
    url = f"https://next.frame.io/share/{sid}/"
    valid_bytes = video_fixtures["long_9s"].read_bytes()
    nodes = [
        _frameio_video_node("a-0", "clip_0_10 views.mp4", duration=9.0, orig_url="https://cdn.frame.test/u0.mp4", orig_size=len(valid_bytes)),
        _frameio_video_node("a-1", "clip_1_5M views.mp4", duration=9.0, orig_url="https://cdn.frame.test/u1.mp4", orig_size=len(valid_bytes)),
    ]
    handler = _make_frameio_gql_handler(
        share_id=sid,
        folders={None: [nodes]},
        downloads={"https://cdn.frame.test/u0.mp4": valid_bytes, "https://cdn.frame.test/u1.mp4": valid_bytes},
    )
    _install_http_wire(monkeypatch, handler)
    out = fetch._download_frameio(url, tmp_path / "dl_u", max_items=1)
    assert [p.name for p in out] == ["clip_1_5M views.mp4"]


# ===========================================================================
# Helpers for LG4 to LG10
# ===========================================================================
def _approved_judgement(brand: str = "Acme", text: str = "") -> dict[str, Any]:
    return {
        "visible_text": text or brand,
        "what_it_shows": f"Clean wordmark logo for {brand}",
        "brand_name": brand,
        "is_logo_or_sponsor_mark": True,
        "prohibited_categories": [],
        "clear": True,
    }


def _make_zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def _gdrive_folder_html(items: list[tuple[str, str, str]]) -> bytes:
    """Build embeddedfolderview HTML for fake Google Drive folders. items: (kind, id, title)."""
    chunks = ["<!doctype html><html><body><div class='flip-entries'>"]
    for kind, item_id, title in items:
        href = (
            f"https://drive.google.com/drive/folders/{item_id}"
            if kind == "folder"
            else f"https://drive.google.com/file/d/{item_id}/view?usp=drive_web"
        )
        chunks.append(
            f'<div class="flip-entry" id="entry-{item_id}" tabindex="0">'
            f'<div class="flip-entry-info"><a href="{href}">'
            f'<div class="flip-entry-title">{html.escape(title)}</div>'
            f"</a></div></div>"
        )
    chunks.append("</div></body></html>")
    return "".join(chunks).encode("utf-8")


def _color_dist(a: tuple[int, int, int], b: tuple[int, int, int]) -> int:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


def _measure_changed_bbox(
    img: Image.Image,
    bg_rgb: tuple[int, int, int],
    *,
    threshold: int = 35,
    ignore_bands: list[tuple[int, int]] | None = None,
) -> tuple[int, int, int, int] | None:
    """Return (x0, y0, x1, y1) inclusive bbox of pixels differing from bg_rgb."""
    w, h = img.size
    px = img.load()
    x0, y0, x1, y1 = w, h, -1, -1
    bands = ignore_bands or []
    for y in range(h):
        if any(b0 <= y <= b1 for b0, b1 in bands):
            continue
        for x in range(w):
            if _color_dist(px[x, y], bg_rgb) > threshold:
                if x < x0:
                    x0 = x
                if y < y0:
                    y0 = y
                if x > x1:
                    x1 = x
                if y > y1:
                    y1 = y
    if x1 < 0:
        return None
    return (x0, y0, x1, y1)


# ===========================================================================
# LG4: logo candidate ranking, format preference, same-brand variants, anti-guessing
# ===========================================================================
_FORMAT_RANK = {
    "png_alpha": 6,
    "svg": 5,
    "png_opaque": 4,
    "webp_alpha": 3,
    "webp_opaque": 2,
    "jpeg": 1,
}


@settings(max_examples=12, **HYP_SETTINGS)
@given(
    fmts=st.sets(
        st.sampled_from(["png_alpha", "svg", "png_opaque", "webp_alpha", "webp_opaque", "jpeg"]),
        min_size=2,
        max_size=5,
    ),
)
def test_lg4_property_format_preference_order(monkeypatch, make_env, fmts: set[str]):
    """LG4: PNG-alpha > SVG (only when converter available) > opaque PNG > WebP-alpha > opaque WebP > JPEG."""
    # Force svg_converter_available() to None to verify SVGs are never returned when unavailable.
    monkeypatch.setattr(campaignlogo, "svg_converter_available", lambda: None)
    sid = "99999999-aaaa-bbbb-cccc-000000000001"
    share_url = f"https://next.frame.io/share/{sid}/"

    spec_map = {
        "png_alpha": ("brand_logo_pa.png", "image/png", make_logo_bytes(240, 120, fmt="PNG", alpha=True, margin_frac=0.1, seed=1)),
        "svg": ("brand_logo_sv.svg", "image/svg+xml", make_svg_bytes(240, 120, "ACME")),
        "png_opaque": ("brand_logo_po.png", "image/png", make_logo_bytes(240, 120, fmt="PNG", alpha=False, seed=2)),
        "webp_alpha": ("brand_logo_wa.webp", "image/webp", make_logo_bytes(240, 120, fmt="WEBP", alpha=True, margin_frac=0.1, seed=3)),
        "webp_opaque": ("brand_logo_wo.webp", "image/webp", make_logo_bytes(240, 120, fmt="WEBP", alpha=False, seed=4)),
        "jpeg": ("brand_logo_jp.jpg", "image/jpeg", make_logo_bytes(240, 120, fmt="JPEG", alpha=False, seed=5)),
    }

    nodes = []
    downloads: dict[str, bytes] = {}
    sha_to_kind: dict[str, str] = {}
    for idx, kind in enumerate(sorted(fmts)):
        fname, mime, raw = spec_map[kind]
        dl = f"https://cdn.frame.test/fmt_{idx}_{fname}"
        nodes.append(_frameio_image_node(f"img-{idx}", fname, orig_url=dl, orig_size=len(raw), mime=mime))
        downloads[dl] = raw
        sha_to_kind[hashlib.sha256(raw).hexdigest()] = kind

    handler = _make_frameio_gql_handler(share_id=sid, folders={None: [nodes]}, downloads=downloads)
    _install_http_wire(monkeypatch, handler)

    usable = [k for k in fmts if k != "svg"]
    env = make_env(home_name=f"lg4-fmt-{abs(hash(tuple(sorted(fmts)))) % 100000}")
    camp = make_campaign(
        id="lg4-fmt",
        brief_text=f"Please put our brand logo on every clip. Logo folder: {share_url}",
        source_footage_urls=[],
    )
    res = campaignlogo.find_and_store_logo(
        env.conn,
        env.cfg,
        camp,
        now=BASE_TIME,
        judge_fn=lambda _b, _n: _approved_judgement("Acme"),
    )
    assert res["status"] == "found", f"expected found for {fmts}, got {res}"
    expected_best = max(usable, key=lambda k: _FORMAT_RANK[k])
    assert sha_to_kind.get(res["sha256"]) == expected_best, (
        f"for formats {sorted(fmts)}, expected {expected_best} but got {sha_to_kind.get(res['sha256'])} ({res})"
    )


@settings(max_examples=12, **HYP_SETTINGS)
@given(
    dims=st.lists(
        st.tuples(
            st.integers(min_value=64, max_value=640),
            st.integers(min_value=64, max_value=320),
        ),
        min_size=2,
        max_size=4,
        unique=True,
    )
)
def test_lg4_property_same_brand_variants_pick_widest(monkeypatch, make_env, dims: list[tuple[int, int]]):
    """LG4: multiple approved same-brand variants in one share pick highest width/height, tie-broken by largest width."""
    sid = "99999999-aaaa-bbbb-cccc-000000000002"
    share_url = f"https://next.frame.io/share/{sid}/"

    nodes = []
    downloads: dict[str, bytes] = {}
    sha_to_dim: dict[str, tuple[int, int]] = {}
    for idx, (w, h) in enumerate(dims):
        raw = make_logo_bytes(w, h, fmt="PNG", alpha=True, margin_frac=0.1, seed=idx + 11)
        fname = f"acme_logo_v{idx}.png"
        dl = f"https://cdn.frame.test/var_{idx}.png"
        nodes.append(_frameio_image_node(f"v-{idx}", fname, orig_url=dl, orig_size=len(raw)))
        downloads[dl] = raw
        sha_to_dim[hashlib.sha256(raw).hexdigest()] = (w, h)

    handler = _make_frameio_gql_handler(share_id=sid, folders={None: [nodes]}, downloads=downloads)
    _install_http_wire(monkeypatch, handler)

    env = make_env(home_name=f"lg4-var-{abs(hash(tuple(dims))) % 100000}")
    camp = make_campaign(
        id="lg4-var",
        brief_text=f"Must include our official logo on every clip. Brand logo assets: {share_url}",
        source_footage_urls=[],
    )
    res = campaignlogo.find_and_store_logo(
        env.conn,
        env.cfg,
        camp,
        now=BASE_TIME,
        judge_fn=lambda _b, _n: _approved_judgement("Acme Studio"),
    )
    assert res["status"] == "found", f"expected found for same-brand variants {dims}, got {res}"
    expected_dim = max(dims, key=lambda wh: (wh[0] / wh[1], wh[0]))
    picked_dim = sha_to_dim[res["sha256"]]
    assert picked_dim == expected_dim or (
        math.isclose(picked_dim[0] / picked_dim[1], expected_dim[0] / expected_dim[1], rel_tol=1e-9)
        and picked_dim[0] == expected_dim[0]
    ), f"expected widest {expected_dim} from {dims}, picked {picked_dim}"


def test_lg4_two_different_brands_in_one_folder_refuses_to_guess(monkeypatch, make_env):
    sid = "99999999-aaaa-bbbb-cccc-000000000003"
    share_url = f"https://next.frame.io/share/{sid}/"
    raw_a = make_logo_bytes(320, 120, fmt="PNG", alpha=True, fill_rgb=(10, 120, 240), seed=1)
    raw_b = make_logo_bytes(320, 120, fmt="PNG", alpha=True, fill_rgb=(240, 80, 10), seed=2)
    nodes = [
        _frameio_image_node("a", "acme_logo.png", orig_url="https://cdn.frame.test/a.png", orig_size=len(raw_a)),
        _frameio_image_node("b", "zenith_logo.png", orig_url="https://cdn.frame.test/b.png", orig_size=len(raw_b)),
    ]
    handler = _make_frameio_gql_handler(
        share_id=sid,
        folders={None: [nodes]},
        downloads={"https://cdn.frame.test/a.png": raw_a, "https://cdn.frame.test/b.png": raw_b},
    )
    _install_http_wire(monkeypatch, handler)

    env = make_env()
    camp = make_campaign(
        id="lg4-two-brands",
        brief_text=f"Add the campaign logo to every clip. Logos: {share_url}",
        source_footage_urls=[],
    )

    def _judge(img_bytes: bytes, _name: str) -> dict[str, Any]:
        return _approved_judgement("Acme") if img_bytes == raw_a else _approved_judgement("Zenith")

    res = campaignlogo.find_and_store_logo(env.conn, env.cfg, camp, now=BASE_TIME, judge_fn=_judge)
    assert res["status"] == "not_found"
    assert "ambiguous:" in str(res.get("reason", "")).lower()
    assert campaignlogo.has_logo(env.conn, camp.id) is False
    logos_dir = env.home / "logos"
    if logos_dir.exists():
        assert list(logos_dir.iterdir()) == [], f"ambiguous lookup must write no file: {list(logos_dir.iterdir())}"


def test_lg4_several_versions_of_one_logo_and_byte_duplicate_dedupe(monkeypatch, make_env):
    sid = "99999999-aaaa-bbbb-cccc-000000000004"
    share_url = f"https://next.frame.io/share/{sid}/"
    square_png = make_logo_bytes(240, 240, fmt="PNG", alpha=True, margin_frac=0.1, seed=1)
    wide_png = make_logo_bytes(600, 150, fmt="PNG", alpha=True, margin_frac=0.1, seed=2)
    wide_jpg = make_logo_bytes(800, 120, fmt="JPEG", alpha=False, seed=3)

    nodes = [
        _frameio_image_node("sq", "brand_logo_stacked.png", orig_url="https://cdn.frame.test/sq.png", orig_size=len(square_png)),
        _frameio_image_node("w1", "brand_logo_horizontal.png", orig_url="https://cdn.frame.test/w1.png", orig_size=len(wide_png)),
        # Byte-identical duplicate of wide_png
        _frameio_image_node("w2", "brand_logo_horizontal_copy.png", orig_url="https://cdn.frame.test/w2.png", orig_size=len(wide_png)),
        _frameio_image_node("jp", "brand_logo_wide.jpg", orig_url="https://cdn.frame.test/jp.jpg", orig_size=len(wide_jpg), mime="image/jpeg"),
    ]
    handler = _make_frameio_gql_handler(
        share_id=sid,
        folders={None: [nodes]},
        downloads={
            "https://cdn.frame.test/sq.png": square_png,
            "https://cdn.frame.test/w1.png": wide_png,
            "https://cdn.frame.test/w2.png": wide_png,
            "https://cdn.frame.test/jp.jpg": wide_jpg,
        },
    )
    _install_http_wire(monkeypatch, handler)

    judge_calls: list[str] = []

    def _judge(img_bytes: bytes, _name: str) -> dict[str, Any]:
        judge_calls.append(hashlib.sha256(img_bytes).hexdigest())
        return _approved_judgement("Northstar Media")

    env = make_env()
    camp = make_campaign(
        id="lg4-versions",
        brief_text=f"Place the official logo on all clips. Logo pack: {share_url}",
        source_footage_urls=[],
    )
    res = campaignlogo.find_and_store_logo(env.conn, env.cfg, camp, now=BASE_TIME, judge_fn=_judge)
    assert res["status"] == "found"
    assert res["sha256"] == hashlib.sha256(wide_png).hexdigest()
    assert res["width"] == 600 and res["height"] == 150
    # Byte-identical wide_png must only be judged once (not twice).
    assert judge_calls.count(hashlib.sha256(wide_png).hexdigest()) == 1


def test_lg4_rank_tiers_logo_subfolder_beats_root_and_misc(monkeypatch, make_env):
    sid = "99999999-aaaa-bbbb-cccc-000000000005"
    share_url = f"https://next.frame.io/share/{sid}/"
    sub_logo = make_logo_bytes(320, 120, fmt="PNG", alpha=True, margin_frac=0.1, seed=10)
    root_logo = make_logo_bytes(320, 120, fmt="PNG", alpha=True, margin_frac=0.1, seed=20)
    misc_logo = make_logo_bytes(320, 120, fmt="PNG", alpha=True, margin_frac=0.1, seed=30)

    folders = {
        None: [[
            _frameio_folder_node("f-logo", "Logos"),
            _frameio_folder_node("f-misc", "RandomStuff"),
            _frameio_image_node("r1", "root_logo.png", orig_url="https://cdn.frame.test/root.png", orig_size=len(root_logo)),
        ]],
        "f-logo": [[
            _frameio_image_node("s1", "official_logo.png", orig_url="https://cdn.frame.test/sub.png", orig_size=len(sub_logo)),
        ]],
        "f-misc": [[
            _frameio_image_node("m1", "other_logo.png", orig_url="https://cdn.frame.test/misc.png", orig_size=len(misc_logo)),
        ]],
    }
    handler = _make_frameio_gql_handler(
        share_id=sid,
        folders=folders,
        downloads={
            "https://cdn.frame.test/sub.png": sub_logo,
            "https://cdn.frame.test/root.png": root_logo,
            "https://cdn.frame.test/misc.png": misc_logo,
        },
    )
    _install_http_wire(monkeypatch, handler)

    env = make_env()
    camp = make_campaign(
        id="lg4-tiers",
        brief_text="Include our logo on every clip.",
        source_footage_urls=[share_url],
    )
    res = campaignlogo.find_and_store_logo(
        env.conn,
        env.cfg,
        camp,
        now=BASE_TIME,
        judge_fn=lambda b, _n: _approved_judgement(f"Brand-{hashlib.sha256(b).hexdigest()[:6]}"),
    )
    assert res["status"] == "found"
    assert res["sha256"] == hashlib.sha256(sub_logo).hexdigest()


def test_lg4_gdrive_folder_and_dropbox_zip_discovery(monkeypatch, make_env):
    # 1) Google Drive folder discovery
    gd_png = make_logo_bytes(300, 100, fmt="PNG", alpha=True, margin_frac=0.1, seed=41)
    folder_id = "1GdLogoFolder_abc123"
    file_id = "1GdLogoFile_xyz789"
    folder_url = f"https://drive.google.com/drive/folders/{folder_id}?usp=sharing"

    def _gd_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "embeddedfolderview" in u and folder_id in u:
            return httpx.Response(200, content=_gdrive_folder_html([("file", file_id, "Acme_Logo.png")]))
        if file_id in u:
            return httpx.Response(
                200,
                content=gd_png,
                headers={"Content-Type": "image/png", "Content-Disposition": 'attachment; filename="Acme_Logo.png"'},
            )
        return httpx.Response(404)

    _install_http_wire(monkeypatch, _gd_handler)
    env1 = make_env(home_name="lg4-gd")
    camp1 = make_campaign(
        id="lg4-gd-camp",
        brief_text=f"Add our logo on every clip. Brand logo: {folder_url}",
        source_footage_urls=[],
    )
    res1 = campaignlogo.find_and_store_logo(
        env1.conn, env1.cfg, camp1, now=BASE_TIME, judge_fn=lambda _b, _n: _approved_judgement("Acme")
    )
    assert res1["status"] == "found"
    assert res1["sha256"] == hashlib.sha256(gd_png).hexdigest()
    assert campaignlogo.has_logo(env1.conn, camp1.id) is True

    # 2) Dropbox zip folder discovery
    db_png = make_logo_bytes(360, 120, fmt="PNG", alpha=True, margin_frac=0.1, seed=42)
    zbytes = _make_zip_bytes([("Logos/Brand_Logo.png", db_png), ("README.txt", b"use the png")])
    db_url = "https://www.dropbox.com/scl/fo/fld777/AAbbCC?rlkey=k3y&st=s7t&dl=0"

    def _db_handler(req: httpx.Request) -> httpx.Response:
        if "dropbox.com" in str(req.url):
            return httpx.Response(
                200,
                content=zbytes,
                headers={"Content-Type": "application/zip", "Content-Disposition": 'attachment; filename="Logos.zip"'},
            )
        return httpx.Response(404)

    _install_http_wire(monkeypatch, _db_handler)
    env2 = make_env(home_name="lg4-db")
    camp2 = make_campaign(
        id="lg4-db-camp",
        brief_text=f"Show our brand logo in every clip. Logo folder: {db_url}",
        source_footage_urls=[],
    )
    res2 = campaignlogo.find_and_store_logo(
        env2.conn, env2.cfg, camp2, now=BASE_TIME, judge_fn=lambda _b, _n: _approved_judgement("Acme")
    )
    assert res2["status"] == "found"
    assert res2["sha256"] == hashlib.sha256(db_png).hexdigest()
    assert campaignlogo.has_logo(env2.conn, camp2.id) is True


def test_lg4_gone_share_broken_download_and_invalid_dimensions(monkeypatch, make_env):
    sid = "99999999-aaaa-bbbb-cccc-000000000006"
    gone_share = f"https://next.frame.io/share/{sid}/"
    tiny_png = make_logo_bytes(8, 8, fmt="PNG", alpha=True, seed=9)
    corrupt_bytes = b"\x89PNG\r\n\x1a\nbroken_truncated_data"

    def _handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == "https://api.frame.io/graphql":
            return httpx.Response(404, json={"errors": [{"message": "Share gone"}]})
        if u.endswith("/tiny_logo.png"):
            return httpx.Response(200, content=tiny_png, headers={"Content-Type": "image/png"})
        if u.endswith("/broken_logo.png"):
            return httpx.Response(200, content=corrupt_bytes, headers={"Content-Type": "image/png"})
        if u.endswith("/huge_logo.png"):
            return httpx.Response(
                200,
                content=b"\x89PNG\r\n\x1a\n",
                headers={"Content-Type": "image/png", "Content-Length": str(30 * 1024 * 1024)},
            )
        return httpx.Response(404)

    _install_http_wire(monkeypatch, _handler)
    env = make_env()
    camp = make_campaign(
        id="lg4-broken",
        brief_text=(
            f"Put our brand logo on every clip. "
            f"Logo share: {gone_share} "
            f"Logo tiny: https://assets.example/tiny_logo.png "
            f"Logo broken: https://assets.example/broken_logo.png "
            f"Logo huge: https://assets.example/huge_logo.png"
        ),
        source_footage_urls=[],
    )
    res = campaignlogo.find_and_store_logo(
        env.conn, env.cfg, camp, now=BASE_TIME, judge_fn=lambda _b, _n: _approved_judgement("Acme")
    )
    assert res["status"] == "not_found"
    assert campaignlogo.has_logo(env.conn, camp.id) is False


def test_lg4_same_brand_split_across_two_shares_is_ambiguous(monkeypatch, make_env):
    raw1 = make_logo_bytes(320, 120, fmt="PNG", alpha=True, margin_frac=0.1, seed=51)
    raw2 = make_logo_bytes(480, 120, fmt="PNG", alpha=True, margin_frac=0.1, seed=52)
    sid1 = "aaaaaaaa-0000-0000-0000-000000000001"
    sid2 = "bbbbbbbb-0000-0000-0000-000000000002"
    url1 = f"https://next.frame.io/share/{sid1}/"
    url2 = f"https://next.frame.io/share/{sid2}/"

    def _handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == "https://api.frame.io/graphql":
            body = json.loads(req.content.decode("utf-8"))
            sid = body["variables"]["shareId"]
            node = (
                _frameio_image_node("i1", "acme_logo.png", orig_url="https://cdn.frame.test/s1.png", orig_size=len(raw1))
                if sid == sid1
                else _frameio_image_node("i2", "acme_logo.png", orig_url="https://cdn.frame.test/s2.png", orig_size=len(raw2))
            )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "share": {
                            "__typename": "AssetAggregate",
                            "id": sid,
                            "name": f"Share {sid[:4]}",
                            "access": "PUBLIC",
                            "downloadingEnabled": True,
                            "assets": {"pageInfo": {"endCursor": None, "hasNextPage": False}, "nodes": [node]},
                        }
                    }
                },
            )
        if u == "https://cdn.frame.test/s1.png":
            return httpx.Response(200, content=raw1)
        if u == "https://cdn.frame.test/s2.png":
            return httpx.Response(200, content=raw2)
        return httpx.Response(404)

    _install_http_wire(monkeypatch, _handler)
    env = make_env()
    camp = make_campaign(
        id="lg4-two-shares",
        brief_text=f"Include our brand logo on every clip. Logo pack A: {url1} Logo pack B: {url2}",
        source_footage_urls=[],
    )
    res = campaignlogo.find_and_store_logo(
        env.conn, env.cfg, camp, now=BASE_TIME, judge_fn=lambda _b, _n: _approved_judgement("Acme")
    )
    assert res["status"] == "not_found"
    assert "ambiguous:" in str(res.get("reason", "")).lower()
    assert campaignlogo.has_logo(env.conn, camp.id) is False


# ===========================================================================
# LG5: logo storage integrity and check cadence
# ===========================================================================
@pytest.fixture
def _lg5_env(make_env):
    return make_env(home_name="lg5-shared")


@settings(max_examples=25, **HYP_SETTINGS)
@given(
    prior_status=st.sampled_from(["none", "not_found", "unjudged", "refused", "found"]),
    elapsed_min=st.integers(min_value=0, max_value=1600),
    demands_logo_flag=st.booleans(),
    tamper=st.sampled_from(["none", "delete_file", "modify_bytes", "delete_review", "refuse_review"]),
)
def test_lg5_property_storage_integrity_and_check_cadence(
    _lg5_env,
    prior_status: str,
    elapsed_min: int,
    demands_logo_flag: bool,
    tamper: str,
):
    env = _lg5_env
    cid = f"lg5-{prior_status}-{elapsed_min}-{int(demands_logo_flag)}-{tamper}"
    brief = (
        "Must place our brand logo on every clip."
        if demands_logo_flag
        else "Clip funny podcast moments with captions."
    )
    camp = make_campaign(id=cid, brief_text=brief)
    db.save_campaign(env.conn, camp, status="open")

    logo_bytes = make_logo_bytes(240, 100, fmt="PNG", alpha=True, margin_frac=0.1, seed=abs(hash(cid)) % 5000 + 1)
    sha = hashlib.sha256(logo_bytes).hexdigest()
    logos_dir = env.home / "logos"
    logos_dir.mkdir(parents=True, exist_ok=True)
    logo_path = logos_dir / f"{cid}.png"

    checked_at = BASE_TIME
    now = checked_at + timedelta(minutes=elapsed_min)

    if prior_status == "found":
        logo_path.write_bytes(logo_bytes)
        db.kv_set(
            env.conn,
            f"logo_review:{sha}",
            json.dumps({"verdict": "approved", "sha256": sha, "brand_name": "Acme", "campaign_blocking": False}),
        )
        db.kv_set(
            env.conn,
            f"campaign_logo:{cid}",
            json.dumps({
                "status": "found",
                "path": str(logo_path),
                "sha256": sha,
                "width": 240,
                "height": 100,
                "format": "PNG",
                "has_alpha": True,
                "is_preplaced": False,
                "brand_name": "Acme",
                "checked_at": iso(checked_at),
            }),
        )
        if tamper == "delete_file":
            logo_path.unlink()
        elif tamper == "modify_bytes":
            logo_path.write_bytes(logo_bytes + b"tampered")
        elif tamper == "delete_review":
            env.conn.execute("DELETE FROM kv WHERE key = ?", (f"logo_review:{sha}",))
            env.conn.commit()
        elif tamper == "refuse_review":
            db.kv_set(
                env.conn,
                f"logo_review:{sha}",
                json.dumps({"verdict": "refused", "sha256": sha, "reason": "betting ad", "campaign_blocking": True}),
            )
    elif prior_status != "none":
        db.kv_set(
            env.conn,
            f"campaign_logo:{cid}",
            json.dumps({
                "status": prior_status,
                "reason": "test",
                "checked_at": iso(checked_at),
            }),
        )

    expected_valid = prior_status == "found" and tamper == "none"
    assert campaignlogo.has_logo(env.conn, cid) is expected_valid
    assert (campaignlogo.stored_logo(env.conn, cid) is not None) is expected_valid

    ttl_min = 15 if prior_status == "unjudged" else 24 * 60
    expected_due = (
        demands_logo_flag
        and (not expected_valid)
        and (prior_status == "none" or elapsed_min >= ttl_min)
    )
    assert campaignlogo.due(env.conn, camp, now=now) is expected_due, (
        f"prior={prior_status} elapsed={elapsed_min}m demands={demands_logo_flag} tamper={tamper} "
        f"expected_due={expected_due}"
    )


def test_lg5_refresh_campaign_logos_respects_limit_cadence_and_rescores(monkeypatch, make_env):
    env = make_env()
    png = make_logo_bytes(320, 120, fmt="PNG", alpha=True, margin_frac=0.1, seed=88)

    def _handler(req: httpx.Request) -> httpx.Response:
        if str(req.url).endswith("/logo.png"):
            return httpx.Response(200, content=png, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    _install_http_wire(monkeypatch, _handler)
    checked_ids: list[str] = []
    real_find = campaignlogo.find_and_store_logo

    def _spy_find(conn, cfg, campaign, **kw):
        checked_ids.append(campaign.id)
        kw["judge_fn"] = lambda _b, _n: _approved_judgement("Acme")
        return real_find(conn, cfg, campaign, **kw)

    monkeypatch.setattr(campaignlogo, "find_and_store_logo", _spy_find)

    for i in range(6):
        c = make_campaign(
            id=f"lg5-r-{i}",
            title=f"Podcast Logo Show {i}",
            brief_text=f"Include our brand logo on every clip. Logo: https://assets.example/c{i}/logo.png",
            source_footage_urls=["https://example.com/ep"],
            cpm_by_platform={"instagram": 4.0},
            budget_total=50000.0,
            budget_spent=1000.0,
            ends_at=iso(BASE_TIME + timedelta(days=30)),
        )
        scored = scoring.score(c, env.cfg, now=BASE_TIME, has_logo=False)
        assert scored.score == 0.0
        db.save_campaign(env.conn, scored, status="open")

    # Pass 1: limit=3 checks at most 3 campaigns and re-scores them with has_logo=True
    n1 = loop.refresh_campaign_logos(env.conn, env.cfg, BASE_TIME, limit=3)
    assert len(checked_ids) <= 3
    assert n1 <= 3
    assert len(checked_ids) == 3

    for cid in checked_ids:
        assert campaignlogo.has_logo(env.conn, cid) is True
        reloaded = db.get_campaign(env.conn, cid)
        assert reloaded is not None and reloaded.score > 0.0, (
            f"campaign {cid} should be immediately rescored with has_logo=True, got score={reloaded.score if reloaded else None}"
        )

    # Pass 2 one hour later: already-checked campaigns must not be re-checked
    first_batch = set(checked_ids)
    checked_ids.clear()
    loop.refresh_campaign_logos(env.conn, env.cfg, BASE_TIME + timedelta(hours=1), limit=3)
    assert set(checked_ids).isdisjoint(first_batch)
    assert len(checked_ids) == 3


# ===========================================================================
# LG6: safe-area logo geometry, clear-gap inequality, aspect & real pixels
# ===========================================================================
@settings(max_examples=60, **HYP_SETTINGS)
@given(
    frame_w=st.integers(min_value=360, max_value=1440).map(lambda x: x - (x % 2)),
    frame_h=st.integers(min_value=640, max_value=2560).map(lambda x: x - (x % 2)),
    logo_w=st.integers(min_value=20, max_value=1200),
    logo_h=st.integers(min_value=20, max_value=1200),
    placement=st.sampled_from(["default", "top", "bottom", "top_left", "top_right", "bottom_left", "bottom_right"]),
    headline_kind=st.sampled_from(["none", "1line", "2line", "3line"]),
    with_captions=st.booleans(),
)
def test_lg6_property_overlay_geometry_inequalities(
    frame_w: int,
    frame_h: int,
    logo_w: int,
    logo_h: int,
    placement: str,
    headline_kind: str,
    with_captions: bool,
):
    hb_map = {
        "none": None,
        "1line": (round(0.14 * frame_h), round(0.19 * frame_h)),
        "2line": (round(0.14 * frame_h), round(0.25 * frame_h)),
        "3line": (round(0.14 * frame_h), round(0.31 * frame_h)),
    }
    hb = hb_map[headline_kind]
    cb = (round(0.60 * frame_h), round(0.77 * frame_h)) if with_captions else None
    clip_meta = {"originality": [], "card_style": "", "headline": ""} if headline_kind == "none" else None

    g = campaignlogo.compute_overlay_geometry(
        frame_w,
        frame_h,
        logo_w,
        logo_h,
        placement,
        clip_meta=clip_meta,
        headline_band=hb,
        caption_band=cb,
    )
    x, y, w, h = g["x"], g["y"], g["width"], g["height"]
    assert all(isinstance(v, int) for v in (x, y, w, h))
    assert w >= 2 and h >= 2

    # Aspect ratio preservation within 5% (unless tiny integer clamping at height <= 10 or width <= 10)
    src_ar = logo_w / logo_h
    out_ar = w / h
    if w > 12 and h > 12:
        assert abs(out_ar - src_ar) / src_ar <= 0.05, f"aspect ratio drift: src={src_ar:.3f} out={out_ar:.3f} ({g})"

    # Size bounds
    assert h <= round(0.14 * frame_h) + 1
    assert w <= round(0.36 * frame_w) + 1

    # Clear-gap inequalities from LG6
    gap = math.ceil(0.015 * frame_h)
    safe_left = max(round(0.06 * frame_w), gap)
    is_lower = (y + h / 2.0) > (0.50 * frame_h) or placement in {"bottom", "bottom_left", "bottom_right"}
    safe_right = round(0.84 * frame_w) if is_lower else round(0.94 * frame_w)
    # Note: placement="bottom" may still resolve into upper safe area if lower band has no room;
    # enforce upper safe_right strictly and lower safe_right whenever the logo actually sits in the lower half.
    actual_safe_right = round(0.84 * frame_w) if (y + h) > round(0.55 * frame_h) else round(0.94 * frame_w)
    assert x >= safe_left, f"left edge violated: x={x} < {safe_left} ({g})"
    assert x + w <= min(actual_safe_right, frame_w - gap), (
        f"right edge violated: x+w={x+w} > {min(actual_safe_right, frame_w - gap)} ({g})"
    )
    assert y >= round(0.14 * frame_h) + gap, f"top safe zone violated: y={y} < {round(0.14 * frame_h) + gap} ({g})"
    assert y + h <= round(0.79 * frame_h) - gap, (
        f"bottom safe zone violated: y+h={y+h} > {round(0.79 * frame_h) - gap} ({g})"
    )

    min_gap_px = 0.015 * frame_h
    if hb is not None:
        hb_top, hb_bottom = hb
        clears_hb = ((y - hb_bottom) >= min_gap_px) or ((hb_top - (y + h)) >= min_gap_px)
        assert clears_hb, f"headline band {hb} not cleared by >= {min_gap_px:.1f}px: y={y}..{y+h} ({g})"
    if cb is not None:
        cb_top, cb_bottom = cb
        clears_cb = ((cb_top - (y + h)) >= min_gap_px) or ((y - cb_bottom) >= min_gap_px)
        assert clears_cb, f"caption band {cb} not cleared by >= {min_gap_px:.1f}px: y={y}..{y+h} ({g})"


def test_lg6_real_video_transparency_on_bright_and_dark_frames(tmp_path: Path, video_fixtures):
    logo_color = (220, 25, 190)
    logo_path = tmp_path / "alpha_logo.png"
    logo_path.write_bytes(
        make_logo_bytes(320, 120, fmt="PNG", alpha=True, fill_rgb=logo_color, margin_frac=0.25)
    )

    for label, bg_rgb in [("bright", (235, 235, 235)), ("dark", (20, 20, 20))]:
        src_clip = tmp_path / f"{label}_in.mp4"
        shutil.copy2(video_fixtures[label], src_clip)
        out_clip = tmp_path / f"{label}_out.mp4"

        meta = campaignlogo.draw_logo(src_clip, logo_path, output_path=out_clip)
        assert out_clip.is_file()
        x, y, w, h = int(meta["x"]), int(meta["y"]), int(meta["width"]), int(meta["height"])

        frame = extract_frame_rgb(out_clip, tmp_path / f"{label}_frame.png")
        assert frame.size == (720, 1280)

        # 1) Center of logo bbox must visibly show the magenta logo color
        center_px = frame.getpixel((x + w // 2, y + h // 2))
        assert _color_dist(center_px, logo_color) < 35, (
            f"{label}: expected logo color near {logo_color} at center, got {center_px}"
        )

        # 2) Transparent outer ring INSIDE the logo bbox must preserve the bright/dark background
        ring_samples = [
            frame.getpixel((x + 4, y + 4)),
            frame.getpixel((x + w - 5, y + 4)),
            frame.getpixel((x + 4, y + h - 5)),
            frame.getpixel((x + w - 5, y + h - 5)),
        ]
        for px in ring_samples:
            assert _color_dist(px, bg_rgb) < 25, (
                f"{label}: transparent border inside bbox lost alpha (bg={bg_rgb}, got={px})"
            )

        # 3) Far corner outside logo bbox must remain untouched background
        far_px = frame.getpixel((30, 30))
        assert _color_dist(far_px, bg_rgb) < 20

        # 4) Dimensions, duration, and audio stream preserved
        info = probe_video(out_clip)
        vstreams = [s for s in info["streams"] if s["codec_type"] == "video"]
        astreams = [s for s in info["streams"] if s["codec_type"] == "audio"]
        assert len(vstreams) == 1 and int(vstreams[0]["width"]) == 720 and int(vstreams[0]["height"]) == 1280
        assert len(astreams) == 1
        dur = float(info["format"]["duration"])
        assert abs(dur - 0.4) <= 0.25


def test_lg6_real_video_wide_and_square_logos_pixel_measured(tmp_path: Path, video_fixtures):
    bg_rgb = (20, 20, 20)
    logo_color = (20, 225, 235)
    wide_logo = tmp_path / "wide_800x100.png"
    square_logo = tmp_path / "square_400x400.png"
    wide_logo.write_bytes(make_logo_bytes(800, 100, fmt="PNG", alpha=True, fill_rgb=logo_color, margin_frac=0.0))
    square_logo.write_bytes(make_logo_bytes(400, 400, fmt="PNG", alpha=True, fill_rgb=logo_color, margin_frac=0.0))

    measured: dict[str, tuple[int, int, int, int]] = {}
    returned: dict[str, dict[str, Any]] = {}
    for tag, lpath in [("wide", wide_logo), ("square", square_logo)]:
        out_mp4 = tmp_path / f"{tag}_out.mp4"
        res = campaignlogo.draw_logo(video_fixtures["dark"], lpath, output_path=out_mp4)
        returned[tag] = res
        frame = extract_frame_rgb(out_mp4, tmp_path / f"{tag}_frame.png")
        bbox = _measure_changed_bbox(frame, bg_rgb, threshold=35)
        assert bbox is not None, f"{tag} logo produced no visible pixels on rendered frame"
        measured[tag] = bbox
        px0, py0, px1, py1 = bbox
        pw, ph = (px1 - px0 + 1), (py1 - py0 + 1)
        # Independently measured pixels must match the reported geometry (within small H.264 chroma tolerance)
        assert abs(px0 - int(res["x"])) <= 4
        assert abs(py0 - int(res["y"])) <= 4
        assert abs(pw - int(res["width"])) <= 6
        assert abs(ph - int(res["height"])) <= 6

    w_x0, w_y0, w_x1, w_y1 = measured["wide"]
    s_x0, s_y0, s_x1, s_y1 = measured["square"]
    wide_pw, wide_ph = (w_x1 - w_x0 + 1), (w_y1 - w_y0 + 1)
    sq_pw, sq_ph = (s_x1 - s_x0 + 1), (s_y1 - s_y0 + 1)

    # Wide logo (~0.34 * 720 = 245px) must be clearly wider than compact square logo (~0.22 * 720 = 158px)
    assert wide_pw >= round(0.30 * 720), f"wide logo too narrow on phone: {wide_pw}px"
    assert wide_pw <= round(0.36 * 720) + 6
    assert sq_pw <= round(0.24 * 720) + 6
    assert wide_pw > sq_pw + 40
    # Aspect ratios verified from rendered pixels
    assert abs((wide_pw / wide_ph) - 8.0) / 8.0 <= 0.15
    assert abs((sq_pw / sq_ph) - 1.0) <= 0.10


def test_lg6_real_video_headlines_0_1_2_3_lines_and_caption_clearance_pixels(tmp_path: Path):
    W, H = 720, 1280
    bg_rgb = (20, 20, 20)
    hl_rgb = (245, 220, 20)
    cap_rgb = (30, 210, 60)
    logo_rgb = (220, 20, 200)

    logo_path = tmp_path / "hl_logo.png"
    logo_path.write_bytes(make_logo_bytes(360, 90, fmt="PNG", alpha=True, fill_rgb=logo_rgb, margin_frac=0.0))

    cap_band = (round(0.60 * H), round(0.77 * H))
    cases = [
        (0, None, {"originality": [], "card_style": "", "headline": ""}),
        (1, (round(0.14 * H), round(0.20 * H)), {"originality": ["context_card"], "headline_lines": 1}),
        (2, (round(0.14 * H), round(0.24 * H)), {"originality": ["context_card"], "headline_lines": 2}),
        (3, (round(0.14 * H), round(0.31 * H)), {"originality": ["context_card"], "headline_lines": 3}),
    ]
    min_gap = 0.015 * H
    measured_y: dict[int, int] = {}

    for lines, hl_band, clip_meta in cases:
        bands = [(cap_band[0], cap_band[1], cap_rgb)]
        if hl_band is not None:
            bands.append((hl_band[0], hl_band[1], hl_rgb))
        in_mp4 = make_mp4(tmp_path / f"hl_{lines}_in.mp4", width=W, height=H, duration=0.3, fps=10, bg_rgb=bg_rgb, bands=bands, with_audio=False)
        out_mp4 = tmp_path / f"hl_{lines}_out.mp4"

        campaignlogo.draw_logo(
            in_mp4,
            logo_path,
            brief_text="Place our logo at the top.",
            output_path=out_mp4,
            clip_meta=clip_meta,
        )
        frame = extract_frame_rgb(out_mp4, tmp_path / f"hl_{lines}_frame.png")

        # Locate magenta logo pixels independently on the rendered frame
        px = frame.load()
        ly0, ly1 = H, -1
        for y in range(H):
            for x in range(W):
                if _color_dist(px[x, y], logo_rgb) < 45:
                    ly0 = min(ly0, y)
                    ly1 = max(ly1, y)
        assert ly1 >= ly0, f"{lines}-line clip: logo pixels not found on rendered frame"
        measured_y[lines] = ly0

        # Verify caption band pixels are completely untouched and separated by >= 1.5% H
        for sy in range(cap_band[0] + 6, cap_band[1] - 6, 12):
            assert _color_dist(px[W // 2, sy], cap_rgb) < 35, f"{lines}-line clip: logo overlapped caption band at y={sy}"
        cap_gap = min(abs(cap_band[0] - ly1), abs(ly0 - cap_band[1]))
        assert cap_gap >= min_gap - 3, f"{lines}-line clip: caption pixel gap {cap_gap}px < {min_gap:.1f}px"

        # Verify headline band pixels (when present) are untouched and separated by >= 1.5% H
        if hl_band is not None:
            for sy in range(hl_band[0] + 6, hl_band[1] - 6, 10):
                assert _color_dist(px[W // 2, sy], hl_rgb) < 35, f"{lines}-line clip: logo overlapped headline at y={sy}"
            hl_gap = (ly0 - hl_band[1]) if ly0 >= hl_band[1] else (hl_band[0] - ly1)
            assert hl_gap >= min_gap - 3, (
                f"{lines}-line clip: headline pixel gap {hl_gap}px < {min_gap:.1f}px (logo y={ly0}..{ly1}, hl={hl_band})"
            )

    # 0-line clip (no headline) should place the top logo noticeably higher than 3-line clip
    assert measured_y[0] + 80 < measured_y[3], f"expected 0-line logo higher than 3-line logo: {measured_y}"


def test_lg6_preplaced_overlay_matching_and_mismatched_aspect():
    g_match = campaignlogo.compute_overlay_geometry(1080, 1920, 1080, 1920, "default", is_preplaced=True)
    assert g_match["placement"] == "preplaced"
    assert (g_match["x"], g_match["y"], g_match["width"], g_match["height"]) == (0, 0, 1080, 1920)

    # Within 3% aspect ratio tolerance (9:16 = 0.5625; 1060x1920 = 0.5521 -> ~1.85% diff)
    g_close = campaignlogo.compute_overlay_geometry(1080, 1920, 1060, 1920, "default", is_preplaced=True)
    assert g_close["placement"] == "preplaced"
    assert (g_close["x"], g_close["y"], g_close["width"], g_close["height"]) == (0, 0, 1080, 1920)

    # Mismatched aspect ratio (square on 9:16) must NOT stretch full-frame
    g_mismatch = campaignlogo.compute_overlay_geometry(1080, 1920, 400, 400, "default", is_preplaced=True)
    assert g_mismatch["placement"] != "preplaced"
    assert g_mismatch["width"] < 1080 and g_mismatch["height"] < 1920


def test_lg6_three_line_short_headline_with_newlines_clears_3line_band():
    """LG6: a 3-line headline with explicit newlines must reserve a 3-line band, not 2 lines."""
    W, H = 720, 1280
    g_by_count = campaignlogo.compute_overlay_geometry(
        W, H, 360, 90, "top",
        clip_meta={"originality": ["context_card"], "headline_lines": 3},
    )
    g_by_text = campaignlogo.compute_overlay_geometry(
        W, H, 360, 90, "top",
        clip_meta={"originality": ["context_card"], "headline": "Line one\nLine two\nLine three"},
    )
    assert g_by_text["y"] >= g_by_count["y"], (
        f"3-line newline headline placed logo at y={g_by_text['y']}, inside 3-line clearance y>={g_by_count['y']}"
    )


# ===========================================================================
# LG7: clip.run ordering and failure safety
# ===========================================================================
def _seed_approved_logo(conn, home: Path, cid: str, logo_bytes: bytes, *, brand: str = "Acme") -> tuple[Path, str]:
    sha = hashlib.sha256(logo_bytes).hexdigest()
    logos_dir = home / "logos"
    logos_dir.mkdir(parents=True, exist_ok=True)
    path = logos_dir / f"{cid}.png"
    path.write_bytes(logo_bytes)
    db.kv_set(
        conn,
        f"logo_review:{sha}",
        json.dumps({
            "verdict": "approved",
            "sha256": sha,
            "brand_name": brand,
            "is_logo_or_sponsor_mark": True,
            "campaign_blocking": False,
        }),
    )
    db.kv_set(
        conn,
        f"campaign_logo:{cid}",
        json.dumps({
            "status": "found",
            "path": str(path),
            "sha256": sha,
            "width": 320,
            "height": 100,
            "format": "PNG",
            "has_alpha": True,
            "is_preplaced": False,
            "brand_name": brand,
            "checked_at": iso(BASE_TIME),
        }),
    )
    return path, sha


def _install_fake_clip_engine(monkeypatch, env, src_mp4: Path, *, job_id: str = "lg7-job"):
    job_dir = env.cfg.home / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = job_dir / "clip_1.mp4"
    shutil.copy2(src_mp4, out_mp4)
    (job_dir / "render.json").write_text(
        json.dumps({
            "job_id": job_id,
            "captions_burned": True,
            "outputs": [{
                "clip": 0,
                "clip_index": 0,
                "job_id": job_id,
                "path": str(out_mp4),
                "segments": [{"start": 0.0, "end": 25.0}],
                "duration": 25.0,
                "score": 8.8,
                "mode": "spoken",
                "captions_burned": True,
                "caption_preset": "viral_gold",
                "card_style": "headline",
                "hook_archetype": "bold_claim",
                "hook_overlay": {"text": "Great moment", "archetype": "bold_claim"},
                "originality": ["captions", "headline"],
                "cap_dialogue_count": 6,
                "qc": {"ok": True},
            }],
        }),
        encoding="utf-8",
    )
    (job_dir / "score.json").write_text(
        json.dumps({
            "job_id": job_id,
            "clips": [{
                "clip": 0,
                "score": 8.8,
                "best_platform": "instagram",
                "summary": "Great moment.",
                "quote": "Great moment.",
                "mode": "spoken",
                "hashtags": ["#podcast", "#clips"],
            }],
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(clip, "_run_pipeline", lambda _cfg, _src, _opt: (job_dir, {"job_id": job_id}))
    monkeypatch.setattr(clip, "_probe_duration", lambda _p: 25.0, raising=False)
    return out_mp4


@settings(max_examples=8, **HYP_SETTINGS)
@given(
    demands_logo_flag=st.booleans(),
    logo_available=st.booleans(),
    draw_raises=st.booleans(),
)
def test_lg7_property_clip_run_ordering_and_failure_safety(
    make_env,
    monkeypatch,
    video_fixtures,
    demands_logo_flag: bool,
    logo_available: bool,
    draw_raises: bool,
):
    case_tag = f"{int(demands_logo_flag)}{int(logo_available)}{int(draw_raises)}"
    env = make_env(home_name=f"lg7-{case_tag}")
    cid = f"lg7-camp-{case_tag}"
    brief = (
        "Put our brand logo on every clip."
        if demands_logo_flag
        else "Vertical podcast clips with captions."
    )
    camp = make_campaign(id=cid, title="LG7 Show", brief_text=brief)
    db.save_campaign(env.conn, camp, status="active")

    src_video = env.home / "source.mp4"
    shutil.copy2(video_fixtures["dark"], src_video)
    pre_logo_sha = hashlib.sha256(src_video.read_bytes()).hexdigest()
    source = Source(campaign_id=cid, path=str(src_video), sha256=pre_logo_sha)
    db.save_source(env.conn, source)

    logo_bytes = make_logo_bytes(320, 100, fmt="PNG", alpha=True, fill_rgb=(20, 220, 230), margin_frac=0.1, seed=7)
    if logo_available:
        _seed_approved_logo(env.conn, env.home, cid, logo_bytes)

    phash_file_shas: list[str] = []

    def _spy_phash(p):
        phash_file_shas.append(hashlib.sha256(Path(p).read_bytes()).hexdigest())
        return "a" * 16

    with monkeypatch.context() as mp:
        _install_fake_clip_engine(mp, env, src_video, job_id=f"lg7-job-{case_tag}")
        mp.setattr(clip, "_compute_clip_phash", _spy_phash)
        if draw_raises:
            def _boom(*_a, **_k):
                raise RuntimeError("ffmpeg overlay failure")
            mp.setattr(campaignlogo, "draw_logo", _boom)
        ready = clip.run(env.conn, env.cfg, source, camp)
    rows = env.conn.execute("SELECT id, path, status FROM clips WHERE campaign_id = ?", (cid,)).fetchall()

    if demands_logo_flag and logo_available and not draw_raises:
        assert len(ready) == 1
        rec = ready[0]
        clip_path = Path(rec.path)
        post_logo_sha = hashlib.sha256(clip_path.read_bytes()).hexdigest()
        assert post_logo_sha != pre_logo_sha, "clip file on disk was not actually modified by draw_logo"
        ev_path = clip_path.with_suffix(".evidence.json")
        assert ev_path.is_file(), f"missing evidence sidecar {ev_path}"
        ev = json.loads(ev_path.read_text(encoding="utf-8"))
        logo_ev = ev.get("logo")
        assert isinstance(logo_ev, dict) and logo_ev.get("drawn") is True
        for k in ("path", "sha256", "placement", "x", "y", "width", "height", "clip_sha256"):
            assert k in logo_ev, f"missing evidence logo key {k!r}: {logo_ev}"
        assert logo_ev["clip_sha256"] == post_logo_sha
        assert campaignlogo.evidence_has_drawn_logo(ev, clip_path) is True
        # Ordering proof: _compute_phash saw the post-logo bytes, never the pre-logo bytes
        assert phash_file_shas == [post_logo_sha]
        assert any(r[2] == "ready" for r in rows)
    elif demands_logo_flag:
        assert ready == [], f"logo-demanding clip must never be ready on missing/failed logo: {ready}"
        assert all(r[2] != "ready" for r in rows), f"no clip may be saved ready without drawn logo: {rows}"
        if rows:
            assert all(r[2] == "excluded" for r in rows)
    else:
        assert len(ready) == 1
        assert any(r[2] == "ready" for r in rows)


# ===========================================================================
# LG8: split required_logo vs required_overlay gate and pure API
# ===========================================================================
def test_lg8_codes_order_has_required_logo_after_required_overlay():
    codes = list(requirements.CODES)
    assert "required_overlay" in codes and "required_logo" in codes
    assert codes.index("required_logo") == codes.index("required_overlay") + 1


@settings(max_examples=24, **HYP_SETTINGS)
@given(
    demand_kind=st.sampled_from(["none", "logo_only", "plain_watermark", "both"]),
    has_logo=st.booleans(),
    variant=st.integers(min_value=0, max_value=2),
)
def test_lg8_property_split_logo_vs_overlay_and_pure_api(
    demand_kind: str,
    has_logo: bool,
    variant: int,
):
    briefs = {
        "none": [
            "Clip funny podcast stories with dynamic captions.",
            "Upload 9:16 vertical highlights with good hooks.",
            "Keep clips between 20 and 60 seconds with clear audio.",
        ],
        "logo_only": [
            "You must include our brand logo on every clip.",
            "Must add our official logo on every clip.",
            "Place our sponsor logo on screen throughout the clip.",
        ],
        "plain_watermark": [
            "Every clip must carry our plain text watermark across the video.",
            "Use our branded overlay template on every clip.",
            "Must add a required watermark on every clip.",
        ],
        "both": [
            "Include our brand logo on every clip and also add our plain text watermark on every clip.",
            "Place our sponsor logo on every clip and use our branded overlay template on every clip.",
            "Must include our brand logo and must add a required watermark on every clip.",
        ],
    }
    camp = make_campaign(id="lg8-c", brief_text=briefs[demand_kind][variant])

    blk = requirements.blocking(camp, has_logo=has_logo)
    unmet = requirements.unmet(camp, has_logo=has_logo)
    assert set(blk).issubset(set(unmet))

    if demand_kind == "none":
        assert "required_logo" not in blk
        assert "required_overlay" not in blk
    elif demand_kind == "logo_only":
        assert requirements.demands_logo(camp) is True
        assert "required_overlay" not in blk
        if has_logo:
            assert "required_logo" not in blk
        else:
            assert "required_logo" in blk
    elif demand_kind == "plain_watermark":
        assert "required_overlay" in blk, f"plain watermark must block as required_overlay even with has_logo={has_logo}"
        assert "required_logo" not in blk
    else:
        assert "required_overlay" in blk
        if has_logo:
            assert "required_logo" not in blk
        else:
            assert "required_logo" in blk
            assert blk.index("required_overlay") < blk.index("required_logo")


def test_lg8_callers_agree_on_has_logo_and_plain_watermark(make_env):
    env = make_env()
    logo_camp = make_campaign(
        id="lg8-logo-camp",
        title="Logo Podcast",
        brief_text="Must display our brand logo on every clip.",
        source_footage_urls=["https://example.com/ep1"],
        cpm_by_platform={"instagram": 4.0},
        budget_total=50000.0,
        budget_spent=1000.0,
        ends_at=iso(BASE_TIME + timedelta(days=30)),
    )
    wm_camp = make_campaign(
        id="lg8-wm-camp",
        title="Watermark Show",
        brief_text="Must add our fixed border overlay frame on every clip.",
        source_footage_urls=["https://example.com/ep2"],
        cpm_by_platform={"instagram": 4.0},
        budget_total=50000.0,
        budget_spent=1000.0,
        ends_at=iso(BASE_TIME + timedelta(days=30)),
    )
    db.save_campaign(env.conn, logo_camp, status="joined")
    db.save_campaign(env.conn, wm_camp, status="joined")

    # Before logo is stored: both blocked
    assert scoring.score(logo_camp, env.cfg, now=BASE_TIME, has_logo=False).score == 0.0
    blk_before = loop.campaign_block(env.conn, logo_camp, now=BASE_TIME, cfg=env.cfg)
    assert blk_before is not None and "required_logo" in blk_before
    rem_before = {r["id"]: r for r in remote._campaigns(env.conn, BASE_TIME, cfg=env.cfg)}
    assert "lg8-logo-camp" in rem_before
    assert "required_logo" in str(rem_before["lg8-logo-camp"])

    # Store approved logo for both campaigns
    png = make_logo_bytes(320, 100, fmt="PNG", alpha=True, margin_frac=0.1, seed=8)
    _seed_approved_logo(env.conn, env.home, logo_camp.id, png)
    _seed_approved_logo(env.conn, env.home, wm_camp.id, png)

    # After logo is stored: logo_camp unblocks across all callers, wm_camp stays blocked!
    assert scoring.score(logo_camp, env.cfg, now=BASE_TIME, has_logo=True).score > 0.0
    assert loop.campaign_block(env.conn, logo_camp, now=BASE_TIME, cfg=env.cfg) is None
    rem_after = {r["id"]: r for r in remote._campaigns(env.conn, BASE_TIME, cfg=env.cfg)}
    assert "required_logo" not in str(rem_after["lg8-logo-camp"].get("blocked_reason", ""))

    assert scoring.score(wm_camp, env.cfg, now=BASE_TIME, has_logo=True).score == 0.0
    wm_blk = loop.campaign_block(env.conn, wm_camp, now=BASE_TIME, cfg=env.cfg)
    assert wm_blk is not None and "required_overlay" in wm_blk


# ===========================================================================
# LG9: compliance requires real drawn-logo clip evidence
# ===========================================================================
@pytest.fixture
def _lg9_env(make_env):
    return make_env(home_name="lg9-shared")


@settings(max_examples=20, **HYP_SETTINGS)
@given(
    watermark_configured=st.booleans(),
    demand_kind=st.sampled_from(["logo_only", "plain_watermark"]),
    evidence_state=st.sampled_from(["none", "drawn_false", "bad_logo_sha", "tampered_clip", "valid_drawn"]),
)
def test_lg9_property_watermark_configured_never_satisfies_compliance(
    _lg9_env,
    watermark_configured: bool,
    demand_kind: str,
    evidence_state: str,
):
    tag = f"{int(watermark_configured)}-{demand_kind}-{evidence_state}"
    env = _lg9_env
    brief = (
        "Must include our brand logo on every clip."
        if demand_kind == "logo_only"
        else "Must put our plain text watermark on every clip."
    )
    camp = make_campaign(id=f"lg9-{tag}", brief_text=brief)
    acct = Account(id="acc1", platform="instagram", profile_dir=env.home / "profiles" / "acc1", niche="podcast", handle="@clipper1")

    clip_path = env.cfg.clips_dir / camp.id / "c1.mp4"
    clip_path.parent.mkdir(parents=True, exist_ok=True)
    clip_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"video-data-bytes")
    clip_sha = hashlib.sha256(clip_path.read_bytes()).hexdigest()

    logo_bytes = make_logo_bytes(200, 80, fmt="PNG", alpha=True, margin_frac=0.1, seed=9)
    logo_path, logo_sha = _seed_approved_logo(env.conn, env.home, camp.id, logo_bytes)

    evidence: dict[str, Any] | None
    if evidence_state == "none":
        evidence = {}
    elif evidence_state == "drawn_false":
        evidence = {"logo": {"drawn": False, "path": str(logo_path), "sha256": logo_sha, "clip_sha256": clip_sha}}
    elif evidence_state == "bad_logo_sha":
        evidence = {"logo": {"drawn": True, "path": str(logo_path), "sha256": "not-hex", "clip_sha256": clip_sha}}
    elif evidence_state == "tampered_clip":
        evidence = {"logo": {"drawn": True, "path": str(logo_path), "sha256": logo_sha, "clip_sha256": "f" * 64}}
    else:
        evidence = {
            "logo": {
                "drawn": True,
                "path": str(logo_path),
                "sha256": logo_sha,
                "placement": "default",
                "x": 100,
                "y": 300,
                "width": 200,
                "height": 80,
                "clip_sha256": clip_sha,
            }
        }

    clip_path.with_suffix(".evidence.json").write_text(json.dumps(evidence), encoding="utf-8")

    # 1) evidence_has_drawn_logo contract
    expected_drawn = evidence_state == "valid_drawn"
    assert campaignlogo.evidence_has_drawn_logo(evidence, clip_path) is expected_drawn

    # 2) detect_requires_watermark NEVER clears from watermark_configured=True
    assert compliance.detect_requires_watermark(
        brief, watermark_configured=watermark_configured, logo_drawn=False
    ) is True

    # 3) check_campaign_for_account: watermark_configured=True NEVER clears requires_watermark;
    #    only real drawn-logo evidence on a logo-only campaign clears it.
    res = compliance.check_campaign_for_account(
        camp,
        acct,
        follower_count=10_000,
        watermark_configured=watermark_configured,
        conn=env.conn,
        clip_evidence=evidence,
        clip_path=clip_path,
    )
    reasons = list(res) if isinstance(res, list) else list(res.get("reasons") or res.get("issues") or [])
    has_req_wm = any("requires_watermark" in str(r) for r in reasons)
    expected_omitted = (demand_kind == "logo_only") and expected_drawn
    assert has_req_wm is (not expected_omitted), (
        f"wm_cfg={watermark_configured} kind={demand_kind} ev={evidence_state} -> reasons={reasons}"
    )

    # 4) check_clip_and_caption_compliance agrees
    clip_rec = ClipRecord(
        id=f"clip-{tag}",
        campaign_id=camp.id,
        source_sha256="a" * 64,
        path=str(clip_path),
        duration_s=25.0,
        score=8.5,
    )
    res_clip = compliance.check_clip_and_caption_compliance(
        camp, clip_rec, {"caption": "great clip", "hashtags": ["#clips"], "title": "great clip"}, "instagram"
    )
    clip_reasons = list(res_clip) if isinstance(res_clip, list) else list(res_clip.get("reasons") or res_clip.get("issues") or [])
    clip_has_req_wm = any("requires_watermark" in str(r) for r in clip_reasons)
    assert clip_has_req_wm is (not expected_omitted), (
        f"check_clip_and_caption_compliance kind={demand_kind} ev={evidence_state} -> reasons={clip_reasons}"
    )


def test_lg9_quarantine_and_loop_last_check_require_real_drawn_evidence(make_env):
    env = make_env()
    # Even if settings has watermark_path set, it must NEVER satisfy compliance!
    env.cfg.settings["watermark_path"] = str(env.home / "fake_wm.png")

    logo_camp = make_campaign(id="lg9-q-logo", brief_text="Must include our brand logo on every clip.", required_tags=[], required_mentions=[])
    wm_camp = make_campaign(id="lg9-q-wm", brief_text="Must add a required watermark on every clip.", required_tags=[], required_mentions=[])
    db.save_campaign(env.conn, logo_camp, status="joined")
    db.save_campaign(env.conn, wm_camp, status="joined")

    logo_bytes = make_logo_bytes(240, 80, fmt="PNG", alpha=True, margin_frac=0.1, seed=99)
    logo_path, logo_sha = _seed_approved_logo(env.conn, env.home, logo_camp.id, logo_bytes)
    _seed_approved_logo(env.conn, env.home, wm_camp.id, logo_bytes)

    def _add_ready_clip(cid: str, clip_id: str, ev: dict[str, Any] | None, *, tamper: bool = False) -> ClipRecord:
        p = env.cfg.clips_dir / cid / f"{clip_id}.mp4"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + clip_id.encode())
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        if ev is not None:
            if ev.get("logo") and ev["logo"].get("clip_sha256") == "AUTO":
                ev["logo"]["clip_sha256"] = ("0" * 64) if tamper else sha
            p.with_suffix(".evidence.json").write_text(json.dumps(ev), encoding="utf-8")
        rec = ClipRecord(
            id=clip_id,
            campaign_id=cid,
            source_sha256="b" * 64,
            path=str(p),
            duration_s=25.0,
            score=8.5,
        )
        db.save_clip(env.conn, rec, status="ready")
        return rec

    c_no_ev = _add_ready_clip(logo_camp.id, "c-no-ev", {})
    c_tampered = _add_ready_clip(
        logo_camp.id,
        "c-tampered",
        {"logo": {"drawn": True, "path": str(logo_path), "sha256": logo_sha, "clip_sha256": "AUTO"}},
        tamper=True,
    )
    c_valid = _add_ready_clip(
        logo_camp.id,
        "c-valid",
        {"logo": {"drawn": True, "path": str(logo_path), "sha256": logo_sha, "clip_sha256": "AUTO"}},
    )
    c_plain_wm = _add_ready_clip(
        wm_camp.id,
        "c-plain-wm",
        {"logo": {"drawn": True, "path": str(logo_path), "sha256": logo_sha, "clip_sha256": "AUTO"}},
    )

    acct = Account(id="acc1", platform="instagram", profile_dir=env.home / "profiles" / "acc1", niche="podcast", handle="@clipper1")
    def _has_wm_block(lc_res) -> bool:
        flat = [str(x) for part in lc_res for x in (part if isinstance(part, (list, tuple)) else [part])]
        return any("requires_watermark" in s for s in flat)

    # loop.last_check with watermark_ok=True must still block undrawn / tampered / plain-watermark clips
    assert _has_wm_block(loop.last_check(env.conn, acct, c_no_ev, logo_camp, "hi", ["#clips"], "hi", watermark_ok=True))
    assert _has_wm_block(loop.last_check(env.conn, acct, c_tampered, logo_camp, "hi", ["#clips"], "hi", watermark_ok=True))
    assert _has_wm_block(loop.last_check(env.conn, acct, c_plain_wm, wm_camp, "hi", ["#clips"], "hi", watermark_ok=True))
    assert not _has_wm_block(loop.last_check(env.conn, acct, c_valid, logo_camp, "hi", ["#clips"], "hi", watermark_ok=False))

    # Quarantine excludes undrawn, tampered, and plain-watermark clips, keeping only c_valid ready
    compliance.quarantine_noncompliant_ready_clips(env.conn, env.cfg, apply=True)
    statuses = dict(env.conn.execute("SELECT id, status FROM clips").fetchall())
    assert statuses["c-valid"] == "ready"
    assert statuses["c-no-ev"] == "excluded"
    assert statuses["c-tampered"] == "excluded"
    assert statuses["c-plain-wm"] == "excluded"


# ===========================================================================
# LG10: logo image judged before use (vision + brief-parity policy, refusal)
# ===========================================================================
_ALL_PROHIBITED_CATS = [
    "gambling_or_betting",
    "deposit_bonus",
    "alcohol",
    "tobacco_or_vapes",
    "adult_content",
    "crypto_or_trading",
    "promo_code_offer",
]

_PROHIBITED_TEXT_SAMPLES = [
    "STAKE CASINO 200% DEPOSIT BONUS",
    "BET ON SPORTS USE CODE WIN50",
    "FREE SPINS SLOTS ONLINE SPORTSBOOK",
    "CRAFT VODKA BOURBON WHISKEY",
    "NICOTINE VAPE POUCHES",
    "ONLYFANS 18+ ADULT VIP",
    "CRYPTO FUTURES 100X LEVERAGE TRADING",
    "USE PROMO CODE SAVE20 AT CHECKOUT",
]


@settings(max_examples=35, **HYP_SETTINGS)
@given(
    scenario=st.sampled_from(["clean_logo", "prohibited_cat", "sneaky_text", "non_logo", "unclear", "missing"]),
    cat=st.sampled_from(_ALL_PROHIBITED_CATS),
    sneaky_text=st.sampled_from(_PROHIBITED_TEXT_SAMPLES),
)
def test_lg10_property_evaluate_logo_judgement_policy_and_brief_parity(
    scenario: str,
    cat: str,
    sneaky_text: str,
):
    sha = "a" * 64
    if scenario == "clean_logo":
        raw = _approved_judgement("Northstar Podcast", "NORTHSTAR")
        ev = campaignlogo.evaluate_logo_judgement(raw)
        assert ev["verdict"] == "approved"
        assert ev["campaign_blocking"] is False
    elif scenario == "prohibited_cat":
        raw = {
            "visible_text": "BRAND",
            "what_it_shows": "Sponsor banner",
            "brand_name": "Sponsor",
            "is_logo_or_sponsor_mark": True,
            "prohibited_categories": [cat],
            "clear": True,
        }
        ev = campaignlogo.evaluate_logo_judgement(raw)
        assert ev["verdict"] == "refused"
        assert ev["campaign_blocking"] is True
    elif scenario == "sneaky_text":
        # Even if the model returned prohibited_categories=[], brief-parity text check MUST refuse & block
        raw = {
            "visible_text": sneaky_text,
            "what_it_shows": f"Logo banner showing {sneaky_text}",
            "brand_name": "PromoBrand",
            "is_logo_or_sponsor_mark": True,
            "prohibited_categories": [],
            "clear": True,
        }
        ev = campaignlogo.evaluate_logo_judgement(raw)
        assert ev["verdict"] == "refused", f"sneaky text {sneaky_text!r} slipped past brief-parity check: {ev}"
        assert ev["campaign_blocking"] is True, f"sneaky text {sneaky_text!r} must block whole campaign: {ev}"
    elif scenario == "non_logo":
        raw = {
            "visible_text": "",
            "what_it_shows": "A landscape photo of mountains at sunset",
            "brand_name": "",
            "is_logo_or_sponsor_mark": False,
            "prohibited_categories": [],
            "clear": True,
        }
        ev = campaignlogo.evaluate_logo_judgement(raw)
        assert ev["verdict"] == "refused"
        assert ev["campaign_blocking"] is False
    elif scenario == "unclear":
        raw = {
            "visible_text": "",
            "what_it_shows": "Blurry unreadable image",
            "brand_name": "",
            "is_logo_or_sponsor_mark": True,
            "prohibited_categories": [],
            "clear": False,
        }
        ev = campaignlogo.evaluate_logo_judgement(raw)
        assert ev["verdict"] == "unjudged"
        assert ev["campaign_blocking"] is False
    else:
        ev = campaignlogo.evaluate_logo_judgement(None)
        assert ev["verdict"] == "unjudged"
        assert ev["campaign_blocking"] is False


def _gemini_vision_ok_response(payload_dict: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": json.dumps(payload_dict)}],
                    }
                }
            ]
        },
    )


def test_lg10_betting_ad_refused_and_blocks_campaign_before_requirements(monkeypatch, make_env):
    env = make_env()
    env.cfg.llm_mode = "publik"
    env.cfg.settings["llm"] = "publik"
    monkeypatch.setenv("PUBLIK_API_KEY", "pk-test-key-123")

    betting_png = make_logo_bytes(420, 140, fmt="PNG", alpha=True, fill_rgb=(20, 180, 60), margin_frac=0.05, seed=77)
    sha = hashlib.sha256(betting_png).hexdigest()
    vision_hits = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal vision_hits
        u = str(req.url)
        if u.endswith("/bet_logo.png"):
            return httpx.Response(200, content=betting_png, headers={"Content-Type": "image/png"})
        if "publikhq.com/api/v1/gemini/v1beta/models/publik-vision:generateContent" in u:
            vision_hits += 1
            return _gemini_vision_ok_response({
                "visible_text": "STAKE CASINO 200% DEPOSIT BONUS CODE BET50",
                "what_it_shows": "Online casino betting advertisement with deposit bonus offer",
                "brand_name": "Stake",
                "is_logo_or_sponsor_mark": True,
                "prohibited_categories": ["gambling_or_betting", "deposit_bonus", "promo_code_offer"],
                "clear": True,
            })
        return httpx.Response(404)

    _install_http_wire(monkeypatch, _handler)

    camp = make_campaign(
        id="lg10-bet-camp",
        title="Sports Talk Show",
        brief_text="Include our sponsor logo on every clip. Logo: https://assets.example/bet_logo.png",
        source_footage_urls=["https://example.com/ep1"],
    )
    db.save_campaign(env.conn, camp, status="open")

    # Full end-to-end find_and_store_logo using the real judge_logo_image over the fake HTTP border
    res = campaignlogo.find_and_store_logo(env.conn, env.cfg, camp, now=BASE_TIME)
    assert res["status"] == "refused"
    assert vision_hits == 1
    assert campaignlogo.has_logo(env.conn, camp.id) is False

    # Cached in logo_review:<sha256>; second judgement call does not hit HTTP again
    review = campaignlogo.logo_review(env.conn, sha)
    assert review is not None and review["verdict"] == "refused" and review["campaign_blocking"] is True
    again = campaignlogo.judge_logo_image(env.conn, env.cfg, betting_png, sha)
    assert again["verdict"] == "refused" and vision_hits == 1

    # Whole-campaign refusal surfaces in campaign_refusal, joinpolicy.block, and loop.campaign_block BEFORE requirements
    refusal = campaignlogo.campaign_refusal(env.conn, camp.id)
    assert refusal is not None and refusal.startswith("not allowed:")
    jp_blk = joinpolicy.block(env.conn, camp)
    assert jp_blk is not None and jp_blk.startswith("not allowed:")
    loop_blk = loop.campaign_block(env.conn, camp, now=BASE_TIME, cfg=env.cfg)
    assert loop_blk is not None and loop_blk.startswith("not allowed:"), (
        f"campaign refusal must preempt requirements.blocking, got {loop_blk!r}"
    )


def test_lg10_model_unreachable_unclear_and_rate_limited_stay_unjudged_and_retry(monkeypatch, make_env, tmp_path):
    png = make_logo_bytes(300, 100, fmt="PNG", alpha=True, margin_frac=0.1, seed=101)
    sha = hashlib.sha256(png).hexdigest()

    # Case A: unreachable (ConnectError), Case B: rate-limited (HTTP 429), Case C: unclear (clear=False)
    for case in ("unreachable", "rate_limited", "unclear", "bad_json"):
        env = make_env(home_name=f"lg10-fail-{case}")
        env.cfg.llm_mode = "gemini"
        env.cfg.settings["llm"] = "gemini"
        monkeypatch.setenv("GEMINI_API_KEY", "gem-test-key")

        def _handler(req: httpx.Request, _case=case) -> httpx.Response:
            u = str(req.url)
            if u.endswith("/logo.png"):
                return httpx.Response(200, content=png, headers={"Content-Type": "image/png"})
            if "generativelanguage.googleapis.com" in u:
                if _case == "unreachable":
                    raise httpx.ConnectError("vision endpoint down", request=req)
                if _case == "rate_limited":
                    return httpx.Response(429, json={"error": {"message": "Quota exceeded"}})
                if _case == "unclear":
                    return _gemini_vision_ok_response({
                        "visible_text": "",
                        "what_it_shows": "Too blurry to read",
                        "brand_name": "",
                        "is_logo_or_sponsor_mark": True,
                        "prohibited_categories": [],
                        "clear": False,
                    })
                return httpx.Response(200, content=b"not-valid-json{{{")
            return httpx.Response(404)

        _install_http_wire(monkeypatch, _handler)
        camp = make_campaign(
            id=f"lg10-u-{case}",
            brief_text="Include our brand logo on every clip. Logo: https://assets.example/logo.png",
        )
        res = campaignlogo.find_and_store_logo(env.conn, env.cfg, camp, now=BASE_TIME)
        assert res["status"] == "unjudged", f"{case}: expected unjudged, got {res}"
        assert campaignlogo.has_logo(env.conn, camp.id) is False
        assert campaignlogo.logo_review(env.conn, sha) is None, f"{case}: unjudged must NOT be cached in logo_review"
        assert campaignlogo.campaign_refusal(env.conn, camp.id) is None
        # Retry TTL is 15 minutes
        assert campaignlogo.due(env.conn, camp, now=BASE_TIME + timedelta(minutes=5)) is False
        assert campaignlogo.due(env.conn, camp, now=BASE_TIME + timedelta(minutes=16)) is True

    # Case D: claude CLI at its weekly limit
    fake_claude = tmp_path / "fake_claude_limit.py"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "sys.stderr.write(\"You've hit your weekly limit\\n\")\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)

    env_cl = make_env(home_name="lg10-claude-limit")
    env_cl.cfg.llm_mode = "claude"
    env_cl.cfg.settings["llm"] = "claude"
    monkeypatch.setenv("PUBLIKCLIP_CLAUDE_BIN", str(fake_claude))
    r_cl = campaignlogo.judge_logo_image(env_cl.conn, env_cl.cfg, png, sha)
    assert r_cl["verdict"] == "unjudged"
    assert campaignlogo.logo_review(env_cl.conn, sha) is None


def test_lg10_allowed_vision_providers_claude_env_strip_and_no_foreign_creds(monkeypatch, make_env, tmp_path, guards):
    png = make_logo_bytes(300, 100, fmt="PNG", alpha=True, margin_frac=0.1, seed=102)
    sha = hashlib.sha256(png).hexdigest()

    # 1) Claude CLI: strips ANTHROPIC_API_KEY and ANTHROPIC_AUTH_TOKEN and returns approved verdict
    env_dump = tmp_path / "claude_seen_env.json"
    fake_claude = tmp_path / "fake_claude_ok.py"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(env_dump)!r}, 'w').write(json.dumps({{\n"
        "    'has_api_key': 'ANTHROPIC_API_KEY' in os.environ,\n"
        "    'has_auth_token': 'ANTHROPIC_AUTH_TOKEN' in os.environ,\n"
        "}))\n"
        "payload = {\n"
        "    'visible_text': 'ACME',\n"
        "    'what_it_shows': 'Clean geometric wordmark for Acme',\n"
        "    'brand_name': 'Acme',\n"
        "    'is_logo_or_sponsor_mark': True,\n"
        "    'prohibited_categories': [],\n"
        "    'clear': True,\n"
        "}\n"
        "print(json.dumps({'type': 'result', 'subtype': 'success', 'result': json.dumps(payload), 'structured_output': payload}))\n",
        encoding="utf-8",
    )
    fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)

    env1 = make_env(home_name="lg10-prov-claude")
    env1.cfg.llm_mode = "claude"
    env1.cfg.settings["llm"] = "claude"
    monkeypatch.setenv("PUBLIKCLIP_CLAUDE_BIN", str(fake_claude))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-be-stripped")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-should-be-stripped")

    r_cl = campaignlogo.judge_logo_image(env1.conn, env1.cfg, png, sha)
    assert r_cl["verdict"] == "approved", f"claude vision failed: {r_cl}"
    seen = json.loads(env_dump.read_text(encoding="utf-8"))
    assert seen["has_api_key"] is False, "ANTHROPIC_API_KEY must be stripped from claude CLI env"
    assert seen["has_auth_token"] is False, "ANTHROPIC_AUTH_TOKEN must be stripped from claude CLI env"

    # 2) Publik via <publikclip_home>/secrets.json
    env2 = make_env(home_name="lg10-prov-publik")
    env2.cfg.llm_mode = "publik"
    env2.cfg.settings["llm"] = "publik"
    monkeypatch.delenv("PUBLIK_API_KEY", raising=False)
    pk_home = tmp_path / "pk_home_secrets"
    pk_home.mkdir()
    (pk_home / "secrets.json").write_text(json.dumps({"publik_api_key": "pk-from-secrets"}), encoding="utf-8")
    env2.cfg.publikclip_home = pk_home

    seen_keys: list[str] = []

    def _pk_handler(req: httpx.Request) -> httpx.Response:
        seen_keys.append(req.headers.get("x-goog-api-key", ""))
        return _gemini_vision_ok_response(_approved_judgement("Acme"))

    _install_http_wire(monkeypatch, _pk_handler)
    r_pk = campaignlogo.judge_logo_image(env2.conn, env2.cfg, png, sha)
    assert r_pk["verdict"] == "approved", f"publik secrets.json vision failed: {r_pk}"
    assert seen_keys == ["pk-from-secrets"]

    # 3) Ollama: does NOT provide vision access -> unjudged with zero HTTP/subprocess calls
    env3 = make_env(home_name="lg10-prov-ollama")
    env3.cfg.llm_mode = "ollama"
    env3.cfg.settings["llm"] = "ollama"
    ollama_http = _install_http_wire(monkeypatch, lambda _r: httpx.Response(500))
    proc_before = len(guards)
    r_ol = campaignlogo.judge_logo_image(env3.conn, env3.cfg, png, sha)
    assert r_ol["verdict"] == "unjudged"
    assert ollama_http == []
    assert len(guards) == proc_before

    # 4) Missing credentials with foreign tool folders present: NEVER reads foreign credentials
    fake_user_home = tmp_path / "fake_user_home"
    (fake_user_home / ".codex").mkdir(parents=True)
    (fake_user_home / ".codex" / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "sk-foreign"}), encoding="utf-8")
    (fake_user_home / ".config" / "gemini").mkdir(parents=True)
    (fake_user_home / ".config" / "gemini" / "credentials.json").write_text(json.dumps({"GEMINI_API_KEY": "foreign-gem"}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_user_home))
    for k in ("GEMINI_API_KEY", "PUBLIKCLIP_GEMINI_API_KEY", "GOOGLE_API_KEY", "PUBLIK_API_KEY"):
        monkeypatch.delenv(k, raising=False)

    env4 = make_env(home_name="lg10-prov-nocreds")
    env4.cfg.llm_mode = "gemini"
    env4.cfg.settings["llm"] = "gemini"
    env4.cfg.publikclip_home = tmp_path / "empty_pk_home"
    env4.cfg.publikclip_home.mkdir()
    nocred_http = _install_http_wire(monkeypatch, lambda _r: httpx.Response(500))
    r_nc = campaignlogo.judge_logo_image(env4.conn, env4.cfg, png, sha)
    assert r_nc["verdict"] == "unjudged"
    assert nocred_http == [], f"must not call vision HTTP with foreign credentials: {nocred_http}"


def test_lg10_brief_parity_catches_sportsbook_parlay_bonus_bet():
    """LG10: deterministic brief-parity check must refuse sportsbook parlay/bonus-bet ads even if model omits categories."""
    ev = campaignlogo.evaluate_logo_judgement({
        "visible_text": "DRAFTKINGS PARLAY BONUS BET",
        "what_it_shows": "Logo banner showing DRAFTKINGS PARLAY BONUS BET",
        "brand_name": "DraftKings",
        "is_logo_or_sponsor_mark": True,
        "prohibited_categories": [],
        "clear": True,
    })
    assert ev["verdict"] == "refused", f"betting ad slipped through brief-parity check: {ev}"
    assert ev["campaign_blocking"] is True
