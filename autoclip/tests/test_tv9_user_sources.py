"""Specification tests for rule TV9 (user-added sources and `user_sources` in app status).

Written from autoclip/docs/INVARIANTS.md (TV9) and public signatures of:
  - autoclip.appbridge (dispatch, verb_status, verb_source_add, verb_source_remove)
  - autoclip.vod (check_source_url)
  - autoclip.remote (tick, status_path)
  - autoclip.config (load)
  - autoclip.cli (main)

All external boundaries (HTTP, yt-dlp, git, publish) are faked at the lowest public seam.
"""
from __future__ import annotations

import io
import json
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest
import yaml
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import appbridge, cli, config, db, remote, vod
from conftest import make_campaign

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)

DRIVE_FOLDER_URL = (
    "https://drive.google.com/drive/folders/1Tv9DriveFolderId99?usp=sharing&resourcekey=0-AbCdEf123"
)
DRIVE_FILE_URL = (
    "https://drive.google.com/file/d/1Tv9DriveFileId77/view?usp=drive_link&resourcekey=0-XyZ789"
)
FRAMEIO_SHARE_UUID = "cb700000-1111-4222-8333-444444444444"
FRAMEIO_QUERY_URL = f"https://next.frame.io/share/{FRAMEIO_SHARE_UUID}/?v=2&utm_source=clipster"
FRAMEIO_EXPECTED_URL = f"https://next.frame.io/share/{FRAMEIO_SHARE_UUID}/?v=2"
DROPBOX_FOLDER_RLKEY_URL = (
    "https://www.dropbox.com/scl/fo/abc1234567890/h?rlkey=SecretRlKey99&st=xyz123&dl=0"
)
DIRECT_MP4_URL = (
    "https://cdn.example.com/episodes/ep42_raw.mp4?token=sig98765&expires=1799999999"
)

_REAL_HTTPX_CLIENT = httpx.Client


def _fresh_home(tmp_path: Path, tag: str, *, camp_id: str = "tv9-camp-1") -> Path:
    home = Path(tempfile.mkdtemp(prefix=f"tv9-{tag}-", dir=tmp_path))
    cfg = config.load(home)
    conn = db.connect(cfg)
    camp = make_campaign(
        id=camp_id,
        source="contentrewards",
        title="Founder Podcast Clipping",
        brief_text="Clip 20 to 45 second vertical highlights with clean captions.",
        url="https://whop.com/content-rewards/founder-podcast/",
        source_footage_urls=[],
        ends_at=None,
    )
    db.save_campaign(conn, camp, status="joined")
    conn.close()
    return home


def _dispatch_fresh(home: Path, *args: str) -> dict[str, Any]:
    """Run appbridge.dispatch against a freshly loaded Config from disk (restart semantics)."""
    return appbridge.dispatch(config.load(home), list(args))


def _cli_app(home: Path, *args: str) -> dict[str, Any]:
    """Run `autoclip --home <home> app <args>` through cli.main and assert single-line JSON + exit 0."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["--home", str(home), "app", *args])
    assert rc == 0, f"cli.main exited {rc}"
    lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    assert len(lines) == 1, f"Expected single JSON line, got {len(lines)}"
    return json.loads(lines[0])


def _find_campaign_row(status_doc: dict[str, Any], camp_id: str) -> dict[str, Any]:
    desk = status_doc.get("desk") or {}
    rows = [c for c in desk.get("campaigns") or [] if c.get("id") == camp_id]
    assert len(rows) == 1, f"Expected exactly 1 row for {camp_id!r}, got {len(rows)}"
    return rows[0]


def _saved_allowed_sources(home: Path, camp_id: str = "tv9-camp-1") -> list[str]:
    acct_path = home / "accounts.yaml"
    if not acct_path.exists():
        return []
    data = yaml.safe_load(acct_path.read_text(encoding="utf-8")) or {}
    allowed = (((data.get("settings") or {}).get("research") or {}).get("allowed_sources") or {})
    val = allowed.get(camp_id)
    if val is None:
        return []
    if isinstance(val, str):
        return [val]
    return list(val)


def _install_mock_http(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    """Force every httpx.Client created during a test to use a fake MockTransport (zero real network)."""
    transport = httpx.MockTransport(handler)

    def _fake_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = transport
        return _REAL_HTTPX_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _fake_client)


class _FailYdl:
    def __init__(self, _opts: dict[str, Any]):
        pass

    def __enter__(self) -> "_FailYdl":
        return self

    def __exit__(self, *args: Any) -> bool:
        return False

    def extract_info(self, url: str, download: bool = False) -> Any:
        raise RuntimeError(f"yt-dlp should not be invoked for {url}")


def _frameio_graphql_handler(
    share_obj: dict[str, Any] | None = None,
    *,
    errors: list[dict[str, Any]] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    def _handler(req: httpx.Request) -> httpx.Response:
        if "frame.io" in req.url.host and "graphql" in str(req.url):
            payload: dict[str, Any] = {"data": {"share": share_obj}}
            if errors is not None:
                payload["errors"] = errors
            return httpx.Response(200, json=payload)
        return httpx.Response(200, text="<html><body>Frame.io Share</body></html>")

    return _handler


def _usable_frameio_share() -> dict[str, Any]:
    return {
        "__typename": "AssetAggregate",
        "id": FRAMEIO_SHARE_UUID,
        "name": "Episode Footage",
        "access": "PUBLIC",
        "downloadingEnabled": True,
        "assets": {
            "pageInfo": {"endCursor": None, "hasNextPage": False},
            "nodes": [
                {
                    "__typename": "VideoAsset",
                    "id": "vid-1",
                    "name": "Episode_01.mp4",
                    "media": {
                        "duration": 60.0,
                        "filesize": 4096,
                        "mimeType": "video/mp4",
                        "original": {
                            "downloadUrl": "https://cdn.frame.io/v/1.mp4",
                            "inlineUrl": None,
                            "filesizeInBytes": 4096,
                            "key": "original",
                        },
                        "videoTranscodes": [],
                    },
                }
            ],
        },
    }


# ---------------------------------------------------------------------------
# 1. Source add / remove persistence and `user_sources` in `autoclip app status`
# ---------------------------------------------------------------------------


def test_tv9_source_add_and_remove_persist_query_string_links_in_order(tmp_path):
    home = _fresh_home(tmp_path, "add-rm")

    r1 = _dispatch_fresh(home, "source-add", "--campaign-id", "tv9-camp-1", "--url", DRIVE_FOLDER_URL)
    assert r1["ok"] is True, r1
    assert r1["sources"] == [DRIVE_FOLDER_URL]

    r2 = _dispatch_fresh(home, "source-add", "--campaign-id", "tv9-camp-1", "--url", DRIVE_FILE_URL)
    assert r2["ok"] is True, r2
    assert r2["sources"] == [DRIVE_FOLDER_URL, DRIVE_FILE_URL]

    assert _saved_allowed_sources(home) == [DRIVE_FOLDER_URL, DRIVE_FILE_URL]
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["--home", str(home), "source", "list", "tv9-camp-1"])
    assert rc == 0
    out = buf.getvalue()
    assert out.index(DRIVE_FOLDER_URL) < out.index(DRIVE_FILE_URL)

    rm1 = _dispatch_fresh(home, "source-remove", "--campaign-id", "tv9-camp-1", "--url", DRIVE_FOLDER_URL)
    assert rm1["ok"] is True, rm1
    assert rm1["sources"] == [DRIVE_FILE_URL]

    rm2 = _dispatch_fresh(home, "source-remove", "--campaign-id", "tv9-camp-1", "--url", DRIVE_FILE_URL)
    assert rm2["ok"] is True, rm2
    assert rm2["sources"] == []


def test_tv9_source_add_rejects_unusable_link_and_never_stores_it(tmp_path):
    home = _fresh_home(tmp_path, "reject")

    res = _dispatch_fresh(home, "source-add", "--campaign-id", "tv9-camp-1", "--url", "ftp://example.com/raw.mp4")
    assert res["ok"] is False, res
    assert _saved_allowed_sources(home) == []


def test_tv9_app_status_lists_saved_user_sources_in_order_and_removes_them(tmp_path):
    home = _fresh_home(tmp_path, "status-order")

    r1 = _cli_app(home, "source-add", "--campaign-id", "tv9-camp-1", "--url", DRIVE_FOLDER_URL)
    assert r1["ok"] is True
    r2 = _cli_app(home, "source-add", "--campaign-id", "tv9-camp-1", "--url", DRIVE_FILE_URL)
    assert r2["ok"] is True

    # Simulate a restart: fresh `autoclip app status` reads saved links from accounts.yaml.
    st_after_add = _cli_app(home, "status")
    row = _find_campaign_row(st_after_add, "tv9-camp-1")
    assert row.get("user_sources") == [DRIVE_FOLDER_URL, DRIVE_FILE_URL]

    # After source-remove, removed link is gone.
    rm1 = _cli_app(home, "source-remove", "--campaign-id", "tv9-camp-1", "--url", DRIVE_FOLDER_URL)
    assert rm1["ok"] is True
    st_after_rm1 = _cli_app(home, "status")
    assert _find_campaign_row(st_after_rm1, "tv9-camp-1").get("user_sources") == [DRIVE_FILE_URL]

    rm2 = _cli_app(home, "source-remove", "--campaign-id", "tv9-camp-1", "--url", DRIVE_FILE_URL)
    assert rm2["ok"] is True
    st_after_rm2 = _cli_app(home, "status")
    assert _find_campaign_row(st_after_rm2, "tv9-camp-1").get("user_sources") == []


def test_tv9_single_string_saved_by_hand_in_accounts_yaml_works(tmp_path):
    home = _fresh_home(tmp_path, "single-str")
    (home / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "settings": {
                    "research": {
                        "allowed_sources": {
                            "tv9-camp-1": DRIVE_FOLDER_URL,
                        }
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    st = _dispatch_fresh(home, "status")
    row = _find_campaign_row(st, "tv9-camp-1")
    assert row.get("user_sources") == [DRIVE_FOLDER_URL]


def test_tv9_local_paths_and_non_http_entries_are_not_listed_in_user_sources(tmp_path):
    home = _fresh_home(tmp_path, "non-http")
    local_clip = home / "local_episode.mp4"
    local_clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)
    (home / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "settings": {
                    "research": {
                        "allowed_sources": {
                            "tv9-camp-1": [
                                str(local_clip),
                                f"file://{local_clip}",
                                "~/Desktop/raw_footage.mp4",
                                "ftp://files.example.com/episode.mp4",
                                "javascript:alert(1)",
                                DRIVE_FOLDER_URL,
                                DRIVE_FILE_URL,
                            ]
                        }
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    st = _dispatch_fresh(home, "status")
    row = _find_campaign_row(st, "tv9-camp-1")
    assert row.get("user_sources") == [DRIVE_FOLDER_URL, DRIVE_FILE_URL]


# ---------------------------------------------------------------------------
# 2. Published status (remote.py) NEVER contains `user_sources` or saved links
# ---------------------------------------------------------------------------


def test_tv9_published_remote_status_never_contains_user_sources_or_link(tmp_path):
    home = _fresh_home(tmp_path, "remote-clean")

    r1 = _dispatch_fresh(home, "source-add", "--campaign-id", "tv9-camp-1", "--url", DRIVE_FOLDER_URL)
    assert r1["ok"] is True, r1
    r2 = _dispatch_fresh(home, "source-add", "--campaign-id", "tv9-camp-1", "--url", DRIVE_FILE_URL)
    assert r2["ok"] is True, r2

    cfg = config.load(home)
    conn = db.connect(cfg)
    published_docs: list[dict[str, Any]] = []
    try:
        doc = remote.tick(
            conn,
            cfg,
            now=NOW,
            git=lambda args, cwd: (0, "abc1234\n", ""),
            runner=lambda action, args: (True, "ok"),
            loop_alive=lambda: True,
            start_loop=lambda: True,
            publish=lambda st, repo, git=None: (published_docs.append(st), (True, "ok"))[1],
        )
    finally:
        conn.close()

    candidates: list[str] = [json.dumps(doc)]
    for pdoc in published_docs:
        candidates.append(json.dumps(pdoc))
    st_path = remote.status_path(cfg)
    if st_path.exists():
        candidates.append(st_path.read_text(encoding="utf-8"))

    for blob in candidates:
        assert "user_sources" not in blob, "Published remote status must never carry user_sources"
        assert DRIVE_FOLDER_URL not in blob, "Published remote status must never carry saved Drive folder URL"
        assert DRIVE_FILE_URL not in blob, "Published remote status must never carry saved Drive file URL"
        assert "1Tv9DriveFolderId99" not in blob
        assert "0-AbCdEf123" not in blob


# ---------------------------------------------------------------------------
# 3. Pasted footage checks (fake network only): Frame.io, Dropbox, direct .mp4
# ---------------------------------------------------------------------------


def test_tv9_frameio_share_url_with_query_string_accepted_and_shown_in_status(tmp_path, monkeypatch):
    handler = _frameio_graphql_handler(_usable_frameio_share())
    with _REAL_HTTPX_CLIENT(transport=httpx.MockTransport(handler)) as client:
        res = vod.check_source_url(FRAMEIO_QUERY_URL, client=client, ydl_factory=_FailYdl)
    assert res.ok is True, res
    assert "frame" in res.platform.lower(), res
    assert "?v=2" in res.canonical_url

    home = _fresh_home(tmp_path, "frameio-ok")
    _install_mock_http(monkeypatch, handler)
    cfg = config.load(home)
    add = appbridge.dispatch(cfg, ["source-add", "--campaign-id", "tv9-camp-1", "--url", FRAMEIO_QUERY_URL])
    assert add["ok"] is True, add
    assert _saved_allowed_sources(home) == [FRAMEIO_EXPECTED_URL]

    reloaded = config.load(home)
    st = appbridge.dispatch(reloaded, ["status"])
    assert _find_campaign_row(st, "tv9-camp-1").get("user_sources") == [FRAMEIO_EXPECTED_URL]


def test_tv9_frameio_downloads_switched_off_refused_and_stores_nothing(tmp_path, monkeypatch):
    share = _usable_frameio_share()
    share["downloadingEnabled"] = False
    share["assets"]["nodes"][0]["media"]["original"] = None
    handler = _frameio_graphql_handler(share)

    with _REAL_HTTPX_CLIENT(transport=httpx.MockTransport(handler)) as client:
        res = vod.check_source_url(FRAMEIO_QUERY_URL, client=client, ydl_factory=_FailYdl)
    assert res.ok is False, res
    assert "frame" in res.platform.lower(), res
    assert "download" in res.reason.lower(), f"Expected actionable download reason; got {res.reason!r}"

    home = _fresh_home(tmp_path, "frameio-nodl")
    _install_mock_http(monkeypatch, handler)
    cfg = config.load(home)
    add = appbridge.dispatch(cfg, ["source-add", "--campaign-id", "tv9-camp-1", "--url", FRAMEIO_QUERY_URL])
    assert add["ok"] is False, add
    assert "download" in (add.get("error") or add.get("message") or "").lower(), add
    assert _saved_allowed_sources(home) == []
    st = appbridge.dispatch(config.load(home), ["status"])
    assert _find_campaign_row(st, "tv9-camp-1").get("user_sources") == []


@pytest.mark.parametrize(
    "case_tag,handler",
    [
        (
            "passcode-field",
            _frameio_graphql_handler(
                {
                    "__typename": "AssetAggregate",
                    "id": FRAMEIO_SHARE_UUID,
                    "name": "Protected Footage",
                    "access": "PASSCODE",
                    "downloadingEnabled": True,
                    "assets": {"pageInfo": {"endCursor": None, "hasNextPage": False}, "nodes": []},
                }
            ),
        ),
        (
            "passphrase-error",
            _frameio_graphql_handler(
                None,
                errors=[{"message": "Passphrase required", "extensions": {"code": "UNAUTHORIZED"}}],
            ),
        ),
    ],
)
def test_tv9_frameio_password_protected_refused_and_stores_nothing(tmp_path, monkeypatch, case_tag, handler):
    with _REAL_HTTPX_CLIENT(transport=httpx.MockTransport(handler)) as client:
        res = vod.check_source_url(FRAMEIO_QUERY_URL, client=client, ydl_factory=_FailYdl)
    assert res.ok is False, res
    assert "frame" in res.platform.lower(), res
    assert "password" in res.reason.lower() or "passphrase" in res.reason.lower(), res.reason

    home = _fresh_home(tmp_path, f"frameio-pw-{case_tag}")
    _install_mock_http(monkeypatch, handler)
    cfg = config.load(home)
    add = appbridge.dispatch(cfg, ["source-add", "--campaign-id", "tv9-camp-1", "--url", FRAMEIO_QUERY_URL])
    assert add["ok"] is False, add
    msg = (add.get("error") or add.get("message") or "").lower()
    assert "password" in msg or "passphrase" in msg, add
    assert _saved_allowed_sources(home) == []
    st = appbridge.dispatch(config.load(home), ["status"])
    assert _find_campaign_row(st, "tv9-camp-1").get("user_sources") == []


def test_tv9_frameio_only_pictures_refused_and_stores_nothing(tmp_path, monkeypatch):
    pics_only_share = {
        "__typename": "AssetAggregate",
        "id": FRAMEIO_SHARE_UUID,
        "name": "Thumbnails and Stills",
        "access": "PUBLIC",
        "downloadingEnabled": True,
        "assets": {
            "pageInfo": {"endCursor": None, "hasNextPage": False},
            "nodes": [
                {
                    "__typename": "ImageAsset",
                    "id": "img-1",
                    "name": "thumbnail.png",
                    "media": {
                        "filesize": 2048,
                        "mimeType": "image/png",
                        "original": {
                            "downloadUrl": "https://cdn.frame.io/img-1.png",
                            "filesizeInBytes": 2048,
                            "key": "original",
                        },
                    },
                },
                {
                    "__typename": "ImageAsset",
                    "id": "img-2",
                    "name": "keyart.jpg",
                    "media": {
                        "filesize": 4096,
                        "mimeType": "image/jpeg",
                        "original": {
                            "downloadUrl": "https://cdn.frame.io/img-2.jpg",
                            "filesizeInBytes": 4096,
                            "key": "original",
                        },
                    },
                },
            ],
        },
    }
    handler = _frameio_graphql_handler(pics_only_share)

    with _REAL_HTTPX_CLIENT(transport=httpx.MockTransport(handler)) as client:
        res = vod.check_source_url(FRAMEIO_QUERY_URL, client=client, ydl_factory=_FailYdl)
    assert res.ok is False, res
    assert "frame" in res.platform.lower(), res
    assert "no video" in res.reason.lower() or "video" in res.reason.lower(), res.reason

    home = _fresh_home(tmp_path, "frameio-pics")
    _install_mock_http(monkeypatch, handler)
    cfg = config.load(home)
    add = appbridge.dispatch(cfg, ["source-add", "--campaign-id", "tv9-camp-1", "--url", FRAMEIO_QUERY_URL])
    assert add["ok"] is False, add
    assert "video" in (add.get("error") or add.get("message") or "").lower(), add
    assert _saved_allowed_sources(home) == []
    st = appbridge.dispatch(config.load(home), ["status"])
    assert _find_campaign_row(st, "tv9-camp-1").get("user_sources") == []


def test_tv9_frameio_unreachable_refused_and_stores_nothing(tmp_path, monkeypatch):
    def _unreachable(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=req)

    with _REAL_HTTPX_CLIENT(transport=httpx.MockTransport(_unreachable)) as client:
        res = vod.check_source_url(FRAMEIO_QUERY_URL, client=client, ydl_factory=_FailYdl)
    assert res.ok is False, res
    assert "frame" in res.platform.lower(), res
    assert res.code == "network", res
    assert "reach" in res.reason.lower() or "try again" in res.reason.lower(), res.reason

    home = _fresh_home(tmp_path, "frameio-down")
    _install_mock_http(monkeypatch, _unreachable)
    cfg = config.load(home)
    add = appbridge.dispatch(cfg, ["source-add", "--campaign-id", "tv9-camp-1", "--url", FRAMEIO_QUERY_URL])
    assert add["ok"] is False, add
    msg = (add.get("error") or add.get("message") or "").lower()
    assert "reach" in msg or "try again" in msg, add
    assert _saved_allowed_sources(home) == []
    st = appbridge.dispatch(config.load(home), ["status"])
    assert _find_campaign_row(st, "tv9-camp-1").get("user_sources") == []


def test_tv9_dropbox_folder_with_rlkey_and_direct_https_mp4_accepted_and_preserve_open_params(
    tmp_path, monkeypatch
):
    def _handler(req: httpx.Request) -> httpx.Response:
        if "dropbox.com" in req.url.host:
            return httpx.Response(200, text="<html><body>Dropbox Shared Folder</body></html>")
        if "cdn.example.com" in req.url.host:
            return httpx.Response(
                200,
                headers={"Content-Type": "video/mp4", "Content-Length": "10485760"},
            )
        return httpx.Response(404, text="not found")

    with _REAL_HTTPX_CLIENT(transport=httpx.MockTransport(_handler)) as client:
        dbx = vod.check_source_url(DROPBOX_FOLDER_RLKEY_URL, client=client, ydl_factory=_FailYdl)
        mp4 = vod.check_source_url(DIRECT_MP4_URL, client=client, ydl_factory=_FailYdl)

    assert dbx.ok is True, dbx
    assert dbx.platform == "dropbox", dbx
    assert "rlkey=SecretRlKey99" in dbx.canonical_url

    assert mp4.ok is True, mp4
    assert mp4.platform == "direct_file", mp4
    assert "token=sig98765" in mp4.canonical_url
    assert "expires=1799999999" in mp4.canonical_url
    assert ".mp4" in mp4.canonical_url

    home = _fresh_home(tmp_path, "dbx-mp4")
    _install_mock_http(monkeypatch, _handler)

    cfg = config.load(home)
    r_dbx = appbridge.dispatch(
        cfg, ["source-add", "--campaign-id", "tv9-camp-1", "--url", DROPBOX_FOLDER_RLKEY_URL]
    )
    assert r_dbx["ok"] is True, r_dbx

    r_mp4 = appbridge.dispatch(
        config.load(home), ["source-add", "--campaign-id", "tv9-camp-1", "--url", DIRECT_MP4_URL]
    )
    assert r_mp4["ok"] is True, r_mp4

    # Saved links on disk and in restarted `autoclip app status` preserve order and query params needed to open them.
    saved = _saved_allowed_sources(home)
    assert len(saved) == 2
    assert saved[0].startswith("https://www.dropbox.com/scl/fo/abc1234567890/h")
    assert "rlkey=SecretRlKey99" in saved[0]
    assert saved[1].startswith("https://cdn.example.com/episodes/ep42_raw.mp4")
    assert "token=sig98765" in saved[1]
    assert "expires=1799999999" in saved[1]

    st = appbridge.dispatch(config.load(home), ["status"])
    assert _find_campaign_row(st, "tv9-camp-1").get("user_sources") == saved


# ---------------------------------------------------------------------------
# 4. Realistic Frame.io share trees: subfolders, nested folders, logo/images,
#    cursor pagination, missing download URLs, version stacks, and property test
# ---------------------------------------------------------------------------


def _mk_video_node(
    vid_id: str,
    name: str,
    *,
    download_url: str | None = None,
    transcode_url: str | None = None,
    duration: float = 60.0,
) -> dict[str, Any]:
    original = (
        {
            "downloadUrl": download_url,
            "inlineUrl": None,
            "filesizeInBytes": 8192,
            "key": "original",
        }
        if download_url is not None
        else None
    )
    transcodes = (
        [
            {
                "key": "h264_1080_best",
                "downloadUrl": transcode_url,
                "inlineUrl": None,
                "filesizeInBytes": 4096,
                "width": 1920,
                "height": 1080,
                "state": "COMPLETE",
            }
        ]
        if transcode_url is not None
        else []
    )
    return {
        "__typename": "VideoAsset",
        "id": vid_id,
        "name": name,
        "media": {
            "duration": duration,
            "filesize": 8192,
            "mimeType": "video/mp4",
            "original": original,
            "videoTranscodes": transcodes,
        },
    }


def _mk_image_node(img_id: str, name: str, mime: str = "image/png") -> dict[str, Any]:
    return {
        "__typename": "ImageAsset",
        "id": img_id,
        "name": name,
        "media": {
            "filesize": 2048,
            "mimeType": mime,
            "original": {
                "downloadUrl": f"https://cdn.frame.io/{img_id}/{name}",
                "filesizeInBytes": 2048,
                "key": "original",
            },
        },
    }


def _mk_folder_node(folder_id: str, name: str, item_count: int = 1) -> dict[str, Any]:
    return {
        "__typename": "FolderAsset",
        "id": folder_id,
        "name": name,
        "itemCount": item_count,
    }


def _mk_version_stack_node(stack_id: str, name: str, versions: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "__typename": "VersionStackAsset",
        "id": stack_id,
        "name": name,
        "versions": versions,
    }


def _frameio_tree_handler(
    pages_by_folder: dict[str | None, list[list[dict[str, Any]]]],
    *,
    share_name: str = "Campaign Footage",
    downloading_enabled: bool = True,
) -> Callable[[httpx.Request], httpx.Response]:
    """Fake Frame.io GraphQL handler supporting folderId BFS and page.after cursor pagination."""

    def _handler(req: httpx.Request) -> httpx.Response:
        if "frame.io" in req.url.host and "graphql" in str(req.url):
            body = json.loads(req.content.decode("utf-8"))
            variables = body.get("variables") or {}
            folder_id = variables.get("folderId")
            page_in = variables.get("page") or {}
            after = page_in.get("after")

            folder_pages = pages_by_folder.get(folder_id, [[]])
            if after is None:
                page_idx = 0
            else:
                # Cursors are encoded as "<folder_key>::p<next_idx>"
                try:
                    page_idx = int(str(after).rsplit("::p", 1)[1])
                except (IndexError, ValueError):
                    page_idx = len(folder_pages)

            nodes = folder_pages[page_idx] if page_idx < len(folder_pages) else []
            has_next = (page_idx + 1) < len(folder_pages)
            fkey = folder_id if folder_id is not None else "root"
            end_cursor = f"{fkey}::p{page_idx + 1}" if has_next else None

            return httpx.Response(
                200,
                json={
                    "data": {
                        "share": {
                            "__typename": "AssetAggregate",
                            "id": folder_id or FRAMEIO_SHARE_UUID,
                            "name": share_name,
                            "access": "PUBLIC",
                            "downloadingEnabled": downloading_enabled,
                            "assets": {
                                "pageInfo": {"endCursor": end_cursor, "hasNextPage": has_next},
                                "nodes": nodes,
                            },
                        }
                    }
                },
            )
        return httpx.Response(200, text="<html><body>Frame.io Share</body></html>")

    return _handler


def _check_frameio_tree(pages_by_folder: dict[str | None, list[list[dict[str, Any]]]]) -> vod.SourceCheckResult:
    handler = _frameio_tree_handler(pages_by_folder)
    with _REAL_HTTPX_CLIENT(transport=httpx.MockTransport(handler)) as client:
        return vod.check_source_url(FRAMEIO_QUERY_URL, client=client, ydl_factory=_FailYdl)


def test_tv9_frameio_videos_only_inside_subfolder_and_nested_subfolder(tmp_path, monkeypatch):
    # Case 1: videos only inside a single subfolder (root has no direct videos).
    sub_tree = {
        None: [[_mk_folder_node("fld-raw", "Raw Footage", 2)]],
        "fld-raw": [
            [
                _mk_video_node("v1", "Episode_01.mp4", download_url="https://cdn.frame.io/v1.mp4"),
                _mk_video_node("v2", "Episode_02.mp4", download_url="https://cdn.frame.io/v2.mp4"),
            ]
        ],
    }
    res_sub = _check_frameio_tree(sub_tree)
    assert res_sub.ok is True, res_sub
    assert res_sub.details.get("videos") == 2, res_sub
    assert "2 video(s)" in res_sub.reason, res_sub.reason

    # Case 2: videos only inside a depth-3 nested subfolder (within FRAMEIO_MAX_DEPTH = 3).
    nested_tree = {
        None: [[_mk_folder_node("fld-s1", "Season 1", 1)]],
        "fld-s1": [[_mk_folder_node("fld-ep4", "Episode 4", 1)]],
        "fld-ep4": [[_mk_folder_node("fld-cama", "Camera A", 3)]],
        "fld-cama": [
            [
                _mk_video_node("n1", "CamA_01.mp4", download_url="https://cdn.frame.io/n1.mp4"),
                _mk_video_node("n2", "CamA_02.mp4", download_url="https://cdn.frame.io/n2.mp4"),
                _mk_video_node("n3", "CamA_03.mp4", download_url="https://cdn.frame.io/n3.mp4"),
            ]
        ],
    }
    res_nested = _check_frameio_tree(nested_tree)
    assert res_nested.ok is True, res_nested
    assert res_nested.details.get("videos") == 3, res_nested
    assert "3 video(s)" in res_nested.reason, res_nested.reason

    # Verify source-add accepts and persists the nested share link.
    home = _fresh_home(tmp_path, "frameio-nested")
    _install_mock_http(monkeypatch, _frameio_tree_handler(nested_tree))
    add = _dispatch_fresh(home, "source-add", "--campaign-id", "tv9-camp-1", "--url", FRAMEIO_QUERY_URL)
    assert add["ok"] is True, add
    assert _saved_allowed_sources(home) == [FRAMEIO_EXPECTED_URL]


def test_tv9_frameio_mixed_with_pictures_and_logo_folder_counts_only_videos():
    tree = {
        None: [
            [
                _mk_image_node("img-root", "cover_thumbnail.png"),
                _mk_folder_node("fld-logos", "Logos", 2),
                _mk_folder_node("fld-stills", "Press Stills", 2),
                _mk_folder_node("fld-clips", "Podcast Footage", 3),
            ]
        ],
        "fld-logos": [
            [
                _mk_image_node("logo-1", "brand_logo_white.png"),
                _mk_image_node("logo-2", "brand_mark.svg", mime="image/svg+xml"),
            ]
        ],
        "fld-stills": [
            [
                _mk_image_node("still-1", "studio_wide.jpg", mime="image/jpeg"),
                _mk_image_node("still-2", "host_closeup.jpg", mime="image/jpeg"),
            ]
        ],
        "fld-clips": [
            [
                _mk_image_node("clip-thumb", "episode_card.png"),
                _mk_video_node("vid-a", "Interview_Full.mp4", download_url="https://cdn.frame.io/va.mp4"),
                _mk_video_node("vid-b", "QandA_Segment.mp4", download_url="https://cdn.frame.io/vb.mp4"),
            ]
        ],
    }
    res = _check_frameio_tree(tree)
    assert res.ok is True, res
    assert res.details.get("videos") == 2, res
    assert "2 video(s)" in res.reason, res.reason


def test_tv9_frameio_two_result_pages_with_cursor_pagination():
    # Case A: page 1 has only pictures, page 2 has 2 downloadable videos.
    tree_p2_only = {
        None: [
            [
                _mk_image_node("p1-img1", "banner_1.png"),
                _mk_image_node("p1-img2", "banner_2.jpg", mime="image/jpeg"),
            ],
            [
                _mk_video_node("p2-v1", "Episode_10.mp4", download_url="https://cdn.frame.io/p2v1.mp4"),
                _mk_video_node("p2-v2", "Episode_11.mp4", download_url="https://cdn.frame.io/p2v2.mp4"),
            ],
        ]
    }
    res_a = _check_frameio_tree(tree_p2_only)
    assert res_a.ok is True, res_a
    assert res_a.details.get("videos") == 2, res_a
    assert "2 video(s)" in res_a.reason, res_a.reason

    # Case B: videos split across 2 root pages AND 2 subfolder pages (total 5).
    tree_multi = {
        None: [
            [
                _mk_video_node("r1-v1", "Root_P1.mp4", download_url="https://cdn.frame.io/r1v1.mp4"),
                _mk_folder_node("fld-sub", "Extras", 2),
            ],
            [
                _mk_video_node("r2-v1", "Root_P2_A.mp4", download_url="https://cdn.frame.io/r2v1.mp4"),
                _mk_video_node("r2-v2", "Root_P2_B.mp4", download_url="https://cdn.frame.io/r2v2.mp4"),
            ],
        ],
        "fld-sub": [
            [_mk_video_node("s1-v1", "Sub_P1.mp4", download_url="https://cdn.frame.io/s1v1.mp4")],
            [_mk_video_node("s2-v1", "Sub_P2.mp4", download_url="https://cdn.frame.io/s2v1.mp4")],
        ],
    }
    res_b = _check_frameio_tree(tree_multi)
    assert res_b.ok is True, res_b
    assert res_b.details.get("videos") == 5, res_b
    assert "5 video(s)" in res_b.reason, res_b.reason


def test_tv9_frameio_video_without_download_url_next_to_downloadable_video_both_orders(
    tmp_path, monkeypatch
):
    broken = _mk_video_node("v-broken", "NoLink.mp4", download_url=None)
    good = _mk_video_node("v-good", "Usable.mp4", download_url="https://cdn.frame.io/good.mp4")

    # Both orderings: [broken, good] and [good, broken] -> accepted with count 1.
    for order in ([broken, good], [good, broken]):
        res = _check_frameio_tree({None: [order]})
        assert res.ok is True, res
        assert res.details.get("videos") == 1, res
        assert "1 video(s)" in res.reason, res.reason

    # Share with ONLY videos lacking a download address -> refused and source-add stores nothing.
    none_dl_tree = {
        None: [
            [
                _mk_video_node("v-b1", "NoLink1.mp4", download_url=None),
                _mk_video_node("v-b2", "NoLink2.mp4", download_url=None),
            ]
        ]
    }
    res_none = _check_frameio_tree(none_dl_tree)
    assert res_none.ok is False, res_none
    assert res_none.code == "no_vods", res_none

    home = _fresh_home(tmp_path, "frameio-nodl-url")
    _install_mock_http(monkeypatch, _frameio_tree_handler(none_dl_tree))
    add = _dispatch_fresh(home, "source-add", "--campaign-id", "tv9-camp-1", "--url", FRAMEIO_QUERY_URL)
    assert add["ok"] is False, add
    assert _saved_allowed_sources(home) == []


def test_tv9_frameio_newer_version_stack_counts_latest_downloadable_version():
    # Stack with 2 downloadable versions (newest first) -> counts as 1 video, not 2.
    stack_two = _mk_version_stack_node(
        "vs-1",
        "Episode_Master_Stack",
        [
            _mk_video_node("v3", "Episode_v3.mp4", download_url="https://cdn.frame.io/ep_v3.mp4"),
            _mk_video_node("v2", "Episode_v2.mp4", download_url="https://cdn.frame.io/ep_v2.mp4"),
        ],
    )
    res1 = _check_frameio_tree({None: [[stack_two]]})
    assert res1.ok is True, res1
    assert res1.details.get("videos") == 1, res1
    assert "1 video(s)" in res1.reason, res1.reason

    # Stack where newest version only has a videoTranscodes preview URL (original=None) -> accepted, count 1.
    stack_transcode = _mk_version_stack_node(
        "vs-2",
        "Podcast_Transcode_Stack",
        [
            _mk_video_node("v4", "Podcast_v4.mp4", download_url=None, transcode_url="https://cdn.frame.io/v4_1080.mp4"),
            _mk_video_node("v1", "Podcast_v1.mp4", download_url="https://cdn.frame.io/v1.mp4"),
        ],
    )
    res2 = _check_frameio_tree({None: [[stack_transcode]]})
    assert res2.ok is True, res2
    assert res2.details.get("videos") == 1, res2
    assert "1 video(s)" in res2.reason, res2.reason

    # Non-downloadable newest version stack next to a downloadable stack -> count 1.
    stack_broken = _mk_version_stack_node(
        "vs-3",
        "Broken_Stack",
        [_mk_video_node("vb", "Broken_v2.mp4", download_url=None)],
    )
    res3 = _check_frameio_tree({None: [[stack_broken, stack_two]]})
    assert res3.ok is True, res3
    assert res3.details.get("videos") == 1, res3

    # Non-downloadable stack alone -> refused.
    res4 = _check_frameio_tree({None: [[stack_broken]]})
    assert res4.ok is False, res4
    assert res4.code == "no_vods", res4


def test_tv9_property_frameio_generated_folder_trees_count_and_accept_iff_downloadable():
    """Fixed-seed property test over generated Frame.io folder trees respecting LG1 limits."""
    # Item specs per page: 'vid_dl', 'vid_transcode', 'vid_nodl', 'img', 'stack_dl', 'stack_nodl'
    item_kind = st.sampled_from(["vid_dl", "vid_transcode", "vid_nodl", "img", "stack_dl", "stack_nodl"])
    page_spec = st.lists(item_kind, min_size=0, max_size=3)
    folder_spec = st.tuples(
        st.integers(min_value=0, max_value=2),  # parent depth bucket (maps to valid parent with depth <= 2 -> child <= 3)
        st.booleans(),  # is logo-only folder?
        st.lists(page_spec, min_size=1, max_size=2),  # pages (<= FRAMEIO_MAX_PAGES=10)
    )

    @seed(202612287)
    @settings(
        max_examples=35,
        deadline=None,
        derandomize=True,
        database=None,
        suppress_health_check=[HealthCheck.too_slow],
    )
    @given(
        root_pages=st.lists(page_spec, min_size=1, max_size=2),
        subfolders=st.lists(folder_spec, min_size=0, max_size=5),  # total folders <= 6 <= FRAMEIO_MAX_FOLDERS=40
    )
    def _prop(root_pages: list[list[str]], subfolders: list[tuple[int, bool, list[list[str]]]]) -> None:
        pages_by_folder: dict[str | None, list[list[dict[str, Any]]]] = {None: [[] for _ in root_pages]}
        folder_depths: list[tuple[str | None, int]] = [(None, 0)]
        counter = {"n": 0}
        expected_downloadable = 0

        def _materialize(kind: str) -> dict[str, Any]:
            nonlocal expected_downloadable
            counter["n"] += 1
            k = counter["n"]
            if kind == "vid_dl":
                expected_downloadable += 1
                return _mk_video_node(f"v-{k}", f"Clip_{k}.mp4", download_url=f"https://cdn.frame.io/v{k}.mp4")
            if kind == "vid_transcode":
                expected_downloadable += 1
                return _mk_video_node(
                    f"vt-{k}", f"Preview_{k}.mp4", download_url=None, transcode_url=f"https://cdn.frame.io/vt{k}.mp4"
                )
            if kind == "vid_nodl":
                return _mk_video_node(f"vn-{k}", f"NoUrl_{k}.mp4", download_url=None)
            if kind == "img":
                return _mk_image_node(f"im-{k}", f"Photo_{k}.png")
            if kind == "stack_dl":
                expected_downloadable += 1
                return _mk_version_stack_node(
                    f"vs-{k}",
                    f"Stack_{k}",
                    [
                        _mk_video_node(f"vsn-{k}", f"Stack_{k}_v2.mp4", download_url=f"https://cdn.frame.io/vs{k}.mp4"),
                        _mk_video_node(f"vso-{k}", f"Stack_{k}_v1.mp4", download_url=f"https://cdn.frame.io/vso{k}.mp4"),
                    ],
                )
            return _mk_version_stack_node(
                f"vsx-{k}",
                f"EmptyStack_{k}",
                [_mk_video_node(f"vsxn-{k}", f"EmptyStack_{k}_v1.mp4", download_url=None)],
            )

        for p_idx, p_items in enumerate(root_pages):
            for kind in p_items:
                pages_by_folder[None][p_idx].append(_materialize(kind))

        for f_idx, (parent_pick, is_logo_folder, f_pages) in enumerate(subfolders):
            # Pick a parent whose depth is <= 2 so child depth stays <= 3 (FRAMEIO_MAX_DEPTH = 3).
            eligible_parents = [(fid, d) for fid, d in folder_depths if d <= 2]
            parent_id, parent_depth = eligible_parents[parent_pick % len(eligible_parents)]
            fid = f"fld-{f_idx}"
            fname = f"Logos_{f_idx}" if is_logo_folder else f"Folder_{f_idx}"
            folder_depths.append((fid, parent_depth + 1))

            # Attach folder node to the last page of its parent.
            pages_by_folder[parent_id][-1].append(_mk_folder_node(fid, fname, item_count=len(f_pages)))

            if is_logo_folder:
                pages_by_folder[fid] = [[_mk_image_node(f"lg-{f_idx}", f"logo_{f_idx}.png")]]
            else:
                pages_by_folder[fid] = []
                for p_items in f_pages:
                    pages_by_folder[fid].append([_materialize(kind) for kind in p_items])

        res = _check_frameio_tree(pages_by_folder)
        if expected_downloadable > 0:
            assert res.ok is True, f"Expected ok for {expected_downloadable} videos; got {res}"
            assert res.details.get("videos") == expected_downloadable, (
                f"Expected count {expected_downloadable}; got {res.details}"
            )
            assert f"{expected_downloadable} video(s)" in res.reason, (
                f"Expected '{expected_downloadable} video(s)' in reason; got {res.reason!r}"
            )
        else:
            assert res.ok is False, f"Expected refusal for 0 downloadable videos; got {res}"
            assert res.code == "no_vods", res

    _prop()


# ---------------------------------------------------------------------------
# 5. TV9 ordering & interleaving completeness
# ---------------------------------------------------------------------------


def test_tv9_interleaved_non_http_entries_and_middle_source_removal_preserve_order(tmp_path):
    home = _fresh_home(tmp_path, "interleave-order")
    third_url = "https://drive.google.com/drive/folders/1Tv9ThirdFolder33?usp=sharing&resourcekey=0-Third"
    local_clip = home / "local_clip.mp4"
    local_clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 128)

    # Interleave non-http entries BEFORE, BETWEEN, and AFTER valid http(s) links.
    (home / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "settings": {
                    "research": {
                        "allowed_sources": {
                            "tv9-camp-1": [
                                str(local_clip),
                                DRIVE_FOLDER_URL,
                                "ftp://files.example.com/mid.mp4",
                                DRIVE_FILE_URL,
                                f"file://{local_clip}",
                                third_url,
                                "~/Desktop/trailing.mp4",
                            ]
                        }
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    st = _dispatch_fresh(home, "status")
    assert _find_campaign_row(st, "tv9-camp-1").get("user_sources") == [
        DRIVE_FOLDER_URL,
        DRIVE_FILE_URL,
        third_url,
    ]

    # Remove the MIDDLE link -> first and third stay in exact order.
    rm_mid = _dispatch_fresh(home, "source-remove", "--campaign-id", "tv9-camp-1", "--url", DRIVE_FILE_URL)
    assert rm_mid["ok"] is True, rm_mid
    st_after = _dispatch_fresh(home, "status")
    assert _find_campaign_row(st_after, "tv9-camp-1").get("user_sources") == [
        DRIVE_FOLDER_URL,
        third_url,
    ]
