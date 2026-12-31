"""Tests for YouTube download options passed by fetch._download_ytdlp to yt_dlp.YoutubeDL.

Records constructor options via a fake YoutubeDL that writes a real file to dest_dir
and verifies both js_runtimes and remote_components (containing 'ejs:github') reach
YoutubeDL while _download_ytdlp returns the written file.
"""
from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from autoclip import fetch


MP4_PAYLOAD = b"\x00\x00\x00\x18ftypmp42ytdlpfakevideo" + b"\x00" * 4096


def _make_fake_ytdlp(dest_dir: Path, filename: str = "downloaded_youtube_clip.mp4"):
    recorded: list[dict[str, Any]] = []
    written_files: list[Path] = []
    calls: list[tuple[str, Any]] = []

    class FakeYoutubeDL:
        def __init__(self, params: dict[str, Any] | None = None, *args: Any, **kwargs: Any):
            self.params = dict(params or {})
            recorded.append(self.params)

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, *exc: Any) -> bool:
            return False

        def _write_real_file(self) -> Path:
            out_dir = dest_dir
            paths = self.params.get("paths")
            if isinstance(paths, dict) and paths.get("home"):
                out_dir = Path(paths["home"])
            elif isinstance(self.params.get("outtmpl"), str):
                tmpl_parent = Path(self.params["outtmpl"]).parent
                if str(tmpl_parent) not in ("", "."):
                    out_dir = tmpl_parent
            out_dir.mkdir(parents=True, exist_ok=True)
            target = out_dir / filename
            target.write_bytes(MP4_PAYLOAD)
            written_files.append(target)
            return target

        def download(self, url_list: Any) -> int:
            calls.append(("download", list(url_list)))
            self._write_real_file()
            return 0

        def extract_info(self, url: str, download: bool = True, *args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append(("extract_info", (url, download)))
            target = self._write_real_file() if download else (dest_dir / filename)
            return {
                "id": "aqz-KE-bpKQ",
                "title": "Sample YouTube Source",
                "ext": "mp4",
                "requested_downloads": [{"filepath": str(target)}],
            }

        def prepare_filename(self, info: dict[str, Any], *args: Any, **kwargs: Any) -> str:
            return str(written_files[-1] if written_files else (dest_dir / filename))

    fake_mod = types.ModuleType("yt_dlp")
    fake_mod.YoutubeDL = FakeYoutubeDL  # type: ignore[attr-defined]
    fake_mod.version = types.SimpleNamespace(__version__="2099.01.01")  # type: ignore[attr-defined]
    fake_mod.utils = types.SimpleNamespace(DownloadError=type("DownloadError", (Exception,), {}))  # type: ignore[attr-defined]
    return fake_mod, recorded, written_files, calls


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
        "https://youtu.be/aqz-KE-bpKQ",
        "https://www.youtube.com/shorts/aqz-KE-bpKQ",
    ],
)
def test_download_ytdlp_passes_js_runtimes_and_ejs_github_and_returns_written_file(
    monkeypatch, tmp_path, url
):
    """fetch._download_ytdlp passes js_runtimes and remote_components with 'ejs:github' to
    yt_dlp.YoutubeDL and returns the real file written by YoutubeDL."""
    dest_dir = tmp_path / "yt_dest"
    dest_dir.mkdir()

    fake_mod, recorded, written_files, calls = _make_fake_ytdlp(dest_dir, filename="yt_source_01.mp4")
    for mod_name in ("yt_dlp", "yt_dlp.version", "yt_dlp.utils"):
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_mod)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("unexpected subprocess.run"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("unexpected subprocess.Popen"))

    result = fetch._download_ytdlp(url, dest_dir, 1)

    assert recorded, "expected yt_dlp.YoutubeDL to be constructed"
    assert calls, "expected FakeYoutubeDL to receive a download or extract_info call"
    assert written_files, "expected FakeYoutubeDL to write a real file"

    opts = recorded[0]
    assert "js_runtimes" in opts, f"missing js_runtimes in YoutubeDL options: {opts}"
    assert opts["js_runtimes"], f"js_runtimes must be non-empty: {opts['js_runtimes']!r}"

    assert "remote_components" in opts, f"missing remote_components in YoutubeDL options: {opts}"
    remote_components = opts["remote_components"]
    assert not isinstance(remote_components, str) and "ejs:github" in remote_components, (
        f"remote_components must contain 'ejs:github', got: {remote_components!r}"
    )

    expected_file = written_files[0].resolve()
    returned_resolved = [Path(p).resolve() for p in result]
    assert expected_file in returned_resolved, (
        f"expected written file {expected_file} in returned paths {returned_resolved}"
    )
    assert expected_file.is_file()
    assert expected_file.read_bytes() == MP4_PAYLOAD


def test_download_ytdlp_max_items_still_passes_ejs_options_and_returns_real_file(
    monkeypatch, tmp_path
):
    """With max_items > 1, fetch._download_ytdlp still passes js_runtimes and 'ejs:github'
    in remote_components and returns the real downloaded file."""
    dest_dir = tmp_path / "yt_multi"
    dest_dir.mkdir()

    fake_mod, recorded, written_files, _ = _make_fake_ytdlp(dest_dir, filename="yt_multi_01.mp4")
    for mod_name in ("yt_dlp", "yt_dlp.version", "yt_dlp.utils"):
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_mod)

    result = fetch._download_ytdlp("https://www.youtube.com/watch?v=aqz-KE-bpKQ", dest_dir, 3)

    assert recorded
    opts = recorded[0]
    assert opts.get("js_runtimes"), f"js_runtimes missing or empty: {opts}"
    rc = opts.get("remote_components")
    assert rc is not None and not isinstance(rc, str) and "ejs:github" in rc, (
        f"remote_components must contain 'ejs:github', got: {rc!r}"
    )
    expected_file = written_files[0].resolve()
    assert [Path(p).resolve() for p in result] == [expected_file]
    assert expected_file.read_bytes() == MP4_PAYLOAD
