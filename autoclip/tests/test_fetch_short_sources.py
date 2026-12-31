"""Very short downloaded files are not kept as sources (ROUND-SPEC.md section 4).

Written from ROUND-SPEC.md and existing fetch test helpers only. No real network: sockets are blocked and every
subprocess other than ffprobe/ffmpeg is blocked. Test videos are real tiny MP4/MOV files generated once per module
by ffmpeg with exact durations (2.0s, 7.5s, 8.0s, 12.0s, 3.0s) so both ffprobe and any container parser read the
true duration.
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from autoclip import fetch
from conftest import make_campaign

_REAL_RUN = subprocess.run
_REAL_POPEN = subprocess.Popen
_REAL_CHECK_OUTPUT = subprocess.check_output
_REAL_CALL = subprocess.call
_REAL_CHECK_CALL = subprocess.check_call

ALLOWED_PROBES = {"ffprobe", "ffmpeg"}


def _cmd_name(args) -> str:
    if isinstance(args, (list, tuple)) and args:
        return Path(str(args[0])).stem.lower()
    if isinstance(args, str) and args.strip():
        return Path(args.strip().split()[0]).stem.lower()
    return ""


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    """Block all sockets and every subprocess except ffprobe/ffmpeg."""

    def _net(*a, **k):
        raise OSError("network is blocked in the autoclip test suite")

    def _wrap(real):
        def _checked(*a, **k):
            cmd = a[0] if a else k.get("args")
            if _cmd_name(cmd) in ALLOWED_PROBES:
                return real(*a, **k)
            raise OSError("subprocess is blocked in the autoclip test suite")

        return _checked

    monkeypatch.setattr(socket.socket, "connect", _net)
    monkeypatch.setattr(socket, "create_connection", _net)
    monkeypatch.setattr(socket, "getaddrinfo", _net)
    monkeypatch.setattr(subprocess, "Popen", _wrap(_REAL_POPEN))
    monkeypatch.setattr(subprocess, "run", _wrap(_REAL_RUN))
    monkeypatch.setattr(subprocess, "call", _wrap(_REAL_CALL))
    monkeypatch.setattr(subprocess, "check_call", _wrap(_REAL_CHECK_CALL))
    monkeypatch.setattr(subprocess, "check_output", _wrap(_REAL_CHECK_OUTPUT))
    return None


@pytest.fixture(scope="module")
def media_samples(tmp_path_factory) -> dict[str, bytes]:
    """Generate tiny valid video files with exact durations using ffmpeg once per module."""
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg must be installed to generate exact-duration MP4 fixtures"
    d = tmp_path_factory.mktemp("short_source_samples")
    specs = [
        ("2.0s", "v_2s.mp4", "2"),
        ("7.5s", "v_7_5s.mp4", "7.5"),
        ("8.0s", "v_8s.mp4", "8"),
        ("12.0s", "v_12s.mp4", "12"),
        ("3.0s_mov", "v_3s.mov", "3"),
    ]
    out: dict[str, bytes] = {}
    for key, fname, dur in specs:
        target = d / fname
        res = _REAL_RUN(
            [
                ffmpeg,
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c=black:s=16x16:r=10:d={dur}",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(target),
            ],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"ffmpeg failed generating {fname}: {res.stderr}"
        out[key] = target.read_bytes()
    out["unreadable"] = b"\x00\x00\x00\x18ftypmp42" + b"not-a-valid-mp4-stream" * 120
    return out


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


def short_events(env) -> list[dict]:
    return [r for r in log_records(env) if r.get("msg") == "source too short"]


def stub_downloader(files: list[tuple[str, bytes]]):
    written: list[Path] = []

    def _dl(url, dest_dir, max_items=3):
        out: list[Path] = []
        for name, data in files:
            p = Path(dest_dir) / name
            p.write_bytes(data)
            written.append(p)
            out.append(p)
        return out

    return _dl, written


def test_video_shorter_than_8_seconds_is_deleted_not_stored_and_logged(make_env, media_samples):
    env = make_env()
    env.seed.campaign(make_campaign(id="cr-short-2s", source_footage_urls=["https://example.com/logo.mp4"]))
    dl, written = stub_downloader([("logo_anim.mp4", media_samples["2.0s"])])

    sources = fetch.run(env.conn, env.cfg, "cr-short-2s", downloader=dl)

    assert sources == []
    assert env.rows("SELECT sha256, path FROM sources WHERE campaign_id='cr-short-2s'") == []
    assert len(written) == 1 and not written[0].exists(), "short video file must be deleted from disk"
    ev = short_events(env)
    assert len(ev) == 1, f"expected one 'source too short' log event, got {ev}"
    assert ev[0].get("name") == "logo_anim.mp4"
    assert float(ev[0]["seconds"]) == pytest.approx(2.0, abs=0.25)


def test_video_just_under_8_seconds_is_rejected(make_env, media_samples):
    env = make_env()
    env.seed.campaign(make_campaign(id="cr-short-75", source_footage_urls=["https://example.com/bumper.mp4"]))
    dl, written = stub_downloader([("bumper_7_5s.mp4", media_samples["7.5s"])])

    sources = fetch.run(env.conn, env.cfg, "cr-short-75", downloader=dl)

    assert sources == []
    assert env.rows("SELECT sha256 FROM sources WHERE campaign_id='cr-short-75'") == []
    assert not written[0].exists()
    ev = short_events(env)
    assert len(ev) == 1
    assert ev[0].get("name") == "bumper_7_5s.mp4"
    assert float(ev[0]["seconds"]) == pytest.approx(7.5, abs=0.25)


def test_video_of_exactly_8_seconds_is_kept_as_a_source_control(make_env, media_samples):
    env = make_env()
    env.seed.campaign(make_campaign(id="cr-exact-8s", source_footage_urls=["https://example.com/eight.mp4"]))
    dl, written = stub_downloader([("exact_8s.mp4", media_samples["8.0s"])])

    sources = fetch.run(env.conn, env.cfg, "cr-exact-8s", downloader=dl)

    assert [Path(s.path).name for s in sources] == ["exact_8s.mp4"]
    assert written[0].exists()
    assert len(env.rows("SELECT sha256 FROM sources WHERE campaign_id='cr-exact-8s'")) == 1
    assert short_events(env) == []


def test_video_longer_than_8_seconds_is_kept_as_a_source_control(make_env, media_samples):
    env = make_env()
    env.seed.campaign(make_campaign(id="cr-long-12s", source_footage_urls=["https://example.com/ep.mp4"]))
    dl, written = stub_downloader([("episode_12s.mp4", media_samples["12.0s"])])

    sources = fetch.run(env.conn, env.cfg, "cr-long-12s", downloader=dl)

    assert [Path(s.path).name for s in sources] == ["episode_12s.mp4"]
    assert written[0].exists()
    assert short_events(env) == []


def test_mix_of_short_and_long_videos_keeps_only_the_long_ones(make_env, media_samples):
    env = make_env()
    env.seed.campaign(make_campaign(id="cr-mix", source_footage_urls=["https://example.com/mix"]))
    dl, written = stub_downloader([
        ("logo_2s.mp4", media_samples["2.0s"]),
        ("gameplay_12s.mp4", media_samples["12.0s"]),
        ("endcard_3s.mov", media_samples["3.0s_mov"]),
        ("clip_8s.mp4", media_samples["8.0s"]),
    ])

    sources = fetch.run(env.conn, env.cfg, "cr-mix", downloader=dl)

    assert sorted(Path(s.path).name for s in sources) == ["clip_8s.mp4", "gameplay_12s.mp4"]
    by_name = {p.name: p for p in written}
    assert not by_name["logo_2s.mp4"].exists()
    assert not by_name["endcard_3s.mov"].exists()
    assert by_name["gameplay_12s.mp4"].exists()
    assert by_name["clip_8s.mp4"].exists()
    ev = short_events(env)
    assert len(ev) == 2
    logged = {r["name"]: float(r["seconds"]) for r in ev}
    assert set(logged) == {"logo_2s.mp4", "endcard_3s.mov"}
    assert logged["logo_2s.mp4"] == pytest.approx(2.0, abs=0.25)
    assert logged["endcard_3s.mov"] == pytest.approx(3.0, abs=0.25)


def test_unreadable_video_duration_is_kept_as_today_control(make_env, media_samples):
    env = make_env()
    env.seed.campaign(make_campaign(id="cr-unreadable", source_footage_urls=["https://example.com/raw.mp4"]))
    dl, written = stub_downloader([("unreadable.mp4", media_samples["unreadable"])])

    sources = fetch.run(env.conn, env.cfg, "cr-unreadable", downloader=dl)

    assert [Path(s.path).name for s in sources] == ["unreadable.mp4"]
    assert written[0].exists()
    assert len(env.rows("SELECT sha256 FROM sources WHERE campaign_id='cr-unreadable'")) == 1
    assert short_events(env) == []


def test_short_file_downloaded_from_drive_folder_is_filtered_through_default_downloader(make_env, monkeypatch, media_samples):
    folder_id = "1ShOrTfIlTeR_Folder01"
    folder_url = f"https://drive.google.com/drive/folders/{folder_id}"
    listing = (
        '<!DOCTYPE html><html><body><div class="flip-entries">'
        '<div class="flip-entry" id="entry-f_logo"><div class="flip-entry-info">'
        '<a href="https://drive.google.com/file/d/f_logo/view?usp=drive_web">'
        '<div class="flip-entry-title">logo_sting.mp4</div></a></div></div>'
        '<div class="flip-entry" id="entry-f_game"><div class="flip-entry-info">'
        '<a href="https://drive.google.com/file/d/f_game/view?usp=drive_web">'
        '<div class="flip-entry-title">gameplay_main.mp4</div></a></div></div>'
        "</div></body></html>"
    )

    def cd(name: str) -> str:
        return f"attachment; filename=\"{name}\"; filename*=UTF-8''{quote(name)}"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "drive.google.com" and req.url.path == "/embeddedfolderview":
            return httpx.Response(200, content=listing.encode("utf-8"), headers={"Content-Type": "text/html"})
        if req.url.host == "drive.usercontent.google.com" and req.url.path == "/download":
            fid = req.url.params.get("id")
            if fid == "f_logo":
                return httpx.Response(
                    200,
                    content=media_samples["2.0s"],
                    headers={"Content-Type": "video/mp4", "Content-Disposition": cd("logo_sting.mp4")},
                )
            if fid == "f_game":
                return httpx.Response(
                    200,
                    content=media_samples["12.0s"],
                    headers={"Content-Type": "video/mp4", "Content-Disposition": cd("gameplay_main.mp4")},
                )
        return httpx.Response(404, content=b"404")

    monkeypatch.setattr(
        fetch,
        "HTTP_CLIENT_FACTORY",
        lambda: httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True),
    )

    env = make_env()
    env.seed.campaign(make_campaign(id="cr-drive-short", source_footage_urls=[folder_url]))

    sources = fetch.run(env.conn, env.cfg, "cr-drive-short")

    assert [Path(s.path).name for s in sources] == ["gameplay_main.mp4"]
    dest_dir = Path(sources[0].path).parent
    assert not (dest_dir / "logo_sting.mp4").exists()
    assert (dest_dir / "gameplay_main.mp4").exists()
    ev = short_events(env)
    assert len(ev) == 1
    assert ev[0].get("name") == "logo_sting.mp4"
    assert float(ev[0]["seconds"]) == pytest.approx(2.0, abs=0.25)
