"""Independent specification tests for Clip pictures (TH1 to TH4).

Written from autoclip/docs/INVARIANTS.md (section "Clip pictures (TH)", TH1-TH4, and AD14)
and the public signatures/docstrings of autoclip.thumbnail_publish and autoclip.thumbnails.
Uses real small videos made with ffmpeg, real local bare git repositories as origin,
real worker publication, real status advertisement, and real reader cache resolution.
"""
from __future__ import annotations

import copy
import hashlib
import io
import os
import random
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, Phase, given, seed, settings
from hypothesis import strategies as st
from PIL import Image, ImageStat

from autoclip import appdata, thumbnail_publish, thumbnails
from autoclip.post.cover import cover_path_for

TH_SIZE = (270, 480)
TH_MAX_BYTES = 40_000
TH_NAME_RE = re.compile(r"^([A-Za-z0-9_-]{1,80})\.([0-9a-f]{16})\.jpg$")

HYP_FAST = settings(
    max_examples=25,
    deadline=None,
    derandomize=True,
    database=None,
    phases=[Phase.explicit, Phase.generate],
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

HYP_VIDEO = settings(
    max_examples=6,
    deadline=None,
    derandomize=True,
    database=None,
    phases=[Phase.explicit, Phase.generate],
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    """Keep network sockets strictly blocked while allowing real local ffmpeg and git."""
    def _block_net(*_a, **_k):
        raise OSError("network is blocked in the autoclip test suite")

    monkeypatch.setattr(socket.socket, "connect", _block_net)
    monkeypatch.setattr(socket, "create_connection", _block_net)
    monkeypatch.setattr(socket, "getaddrinfo", _block_net)
    return None


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_AUTHOR_NAME"] = "TH Test Publisher"
    env["GIT_AUTHOR_EMAIL"] = "th-test@local.invalid"
    env["GIT_COMMITTER_NAME"] = "TH Test Publisher"
    env["GIT_COMMITTER_EMAIL"] = "th-test@local.invalid"
    return env


def _run_git(argv: list[str], cwd: Path, *, stdin: bytes | None = None) -> bytes:
    res = subprocess.run(
        ["git", "-c", "core.fsync=none", *argv],
        cwd=str(cwd),
        input=stdin,
        capture_output=True,
        env=_git_env(),
        timeout=30,
    )
    assert res.returncode == 0, f"git {' '.join(argv)} failed: {res.stderr.decode('utf-8', 'replace')}"
    return res.stdout


def _init_git_pair(base: Path) -> tuple[Path, Path]:
    """Create a real local bare origin repository and a working checkout pointing to it."""
    bare = base / "origin.git"
    repo = base / "repo"
    bare.mkdir(parents=True, exist_ok=True)
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(["init", "--bare"], bare)
    _run_git(["init"], repo)
    _run_git(["config", "user.name", "TH Test Publisher"], repo)
    _run_git(["config", "user.email", "th-test@local.invalid"], repo)
    _run_git(["remote", "add", "origin", str(bare)], repo)
    (repo / "README.txt").write_text("seed\n", encoding="utf-8")
    _run_git(["add", "README.txt"], repo)
    _run_git(["commit", "-m", "initial"], repo)
    return bare, repo


def _install_reject_push_hook(bare: Path) -> Path:
    hook = bare / "hooks" / "pre-receive"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\necho 'push rejected by test hook' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return hook


def _make_db(db_path: Path, clips: list[tuple[str, str]]) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS clips (id TEXT PRIMARY KEY, path TEXT)")
        conn.executemany("INSERT OR REPLACE INTO clips (id, path) VALUES (?, ?)", clips)
        conn.commit()
    finally:
        conn.close()
    return db_path


def _run_ffmpeg(args: list[str]) -> None:
    ffmpeg_bin = shutil.which("ffmpeg")
    assert ffmpeg_bin, "ffmpeg must be available on PATH for real video tests"
    res = subprocess.run(
        [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", *args],
        capture_output=True,
        timeout=60,
    )
    assert res.returncode == 0, f"ffmpeg failed: {res.stderr.decode('utf-8', 'replace')}"


def _make_banded_video(
    out: Path,
    bg_hex: str,
    band_hex: str,
    *,
    size: str = "360x640",
    duration: float = 4.0,
) -> Path:
    """Create a real MP4 with high luma contrast (std >= 10) and a clear dominant color."""
    vf = (
        f"drawbox=x=0:y=0:w=iw:h=ih/2:color={band_hex}:t=fill,"
        f"drawbox=x=iw/4:y=ih/2:w=iw/2:h=ih/4:color={band_hex}:t=fill"
    )
    _run_ffmpeg(
        [
            "-f", "lavfi",
            "-i", f"color=c={bg_hex}:s={size}:d={duration}:r=10",
            "-vf", vf,
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-preset", "ultrafast",
            "-movflags", "+faststart",
            str(out),
        ]
    )
    return out


def _make_solid_video(out: Path, color_hex: str, *, size: str = "270x480", duration: float = 4.0) -> Path:
    _run_ffmpeg(
        [
            "-f", "lavfi",
            "-i", f"color=c={color_hex}:s={size}:d={duration}:r=10",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-preset", "ultrafast",
            "-movflags", "+faststart",
            str(out),
        ]
    )
    return out


def _make_black_opening_video(out: Path) -> Path:
    """Create a 6s MP4: first 1.2s nearly black (#040404), remaining 4.8s bright textured green."""
    filter_complex = (
        "[1:v]drawbox=x=0:y=0:w=iw:h=ih/2:color=#70f870:t=fill,"
        "drawbox=x=iw/4:y=ih/2:w=iw/2:h=ih/4:color=#70f870:t=fill[bright];"
        "[0:v][bright]concat=n=2:v=1:a=0[v]"
    )
    _run_ffmpeg(
        [
            "-f", "lavfi", "-i", "color=c=#040404:s=360x640:d=1.2:r=10",
            "-f", "lavfi", "-i", "color=c=#0e4d0e:s=360x640:d=4.8:r=10",
            "-filter_complex", filter_complex,
            "-map", "[v]",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-preset", "ultrafast",
            "-movflags", "+faststart",
            str(out),
        ]
    )
    return out


@pytest.fixture(scope="module")
def video_bank(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("th_video_bank")
    bank = {
        "red": _make_banded_video(root / "red.mp4", "#500a0a", "#fa6464"),
        "green": _make_banded_video(root / "green.mp4", "#0a460a", "#64f064"),
        "blue": _make_banded_video(root / "blue.mp4", "#0a0a5a", "#5a82fa"),
        "black_opening": _make_black_opening_video(root / "black_opening.mp4"),
        "all_black": _make_solid_video(root / "all_black.mp4", "#000000"),
        "flat_grey": _make_solid_video(root / "flat_grey.mp4", "#808080"),
        "all_white": _make_solid_video(root / "all_white.mp4", "#ffffff"),
    }
    corrupt = root / "corrupt.mp4"
    corrupt.write_bytes(b"not a real mp4 file at all" * 20)
    bank["corrupt"] = corrupt
    return bank


def _inspect_jpeg(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    with Image.open(io.BytesIO(raw)) as im:
        fmt = im.format
        size = im.size
        rgb = im.convert("RGB")
        luma = im.convert("L")
        rgb_mean = tuple(ImageStat.Stat(rgb).mean)
        luma_stat = ImageStat.Stat(luma)
        mean_luma = float(luma_stat.mean[0])
        std_luma = float(luma_stat.stddev[0])
    return {
        "format": fmt,
        "size": size,
        "bytes": len(raw),
        "raw": raw,
        "sha16": hashlib.sha256(raw).hexdigest()[:16],
        "rgb_mean": rgb_mean,
        "mean_luma": mean_luma,
        "std_luma": std_luma,
    }


def _assert_th1_jpeg(info: dict[str, Any]) -> None:
    assert info["format"] == "JPEG"
    assert info["size"] == TH_SIZE
    assert 0 < info["bytes"] <= TH_MAX_BYTES
    assert 18.0 < info["mean_luma"] < 245.0, f"mean luma out of TH1 range: {info['mean_luma']}"
    assert info["std_luma"] >= 10.0, f"luma std below TH1 minimum: {info['std_luma']}"


def _make_jpeg_bytes(
    size: tuple[int, int] = TH_SIZE,
    *,
    top_rgb: tuple[int, int, int] = (240, 80, 80),
    bottom_rgb: tuple[int, int, int] = (80, 10, 10),
    exact_bytes: int | None = None,
) -> bytes:
    """Create a real Pillow-decodable JPEG, optionally padded via a valid COM segment to exact_bytes."""
    w, h = size
    im = Image.new("RGB", (w, h), bottom_rgb)
    top = Image.new("RGB", (w, max(1, h // 2)), top_rgb)
    im.paste(top, (0, 0))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=80)
    data = buf.getvalue()
    if exact_bytes is None:
        return data
    assert data.startswith(b"\xff\xd8")
    needed = exact_bytes - len(data)
    assert needed >= 4, f"base JPEG ({len(data)} bytes) already too close to exact_bytes={exact_bytes}"
    payload_len = needed - 4
    assert payload_len + 2 <= 65535
    com_segment = b"\xff\xfe" + (payload_len + 2).to_bytes(2, "big") + (b"P" * payload_len)
    padded = data[:2] + com_segment + data[2:]
    assert len(padded) == exact_bytes
    with Image.open(io.BytesIO(padded)) as check:
        assert check.format == "JPEG"
        assert check.size == size
    return padded


def _make_damaged_jpeg_bytes() -> bytes:
    """Return damaged JPEG-prefixed bytes (<= 40,000 bytes) that cannot decode as a valid JPEG."""
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + (b"\xff\x01\x00\xfe" * 200)


def _make_cutoff_jpeg_bytes(size: tuple[int, int] = TH_SIZE, *, seed_val: int = 42) -> bytes:
    """Return a cut-off (truncated) JPEG (<= 40,000 bytes) whose header still declares `size`."""
    rng = random.Random(seed_val)
    w, h = size
    pixels = bytes(rng.randrange(256) for _ in range(w * h * 3))
    im = Image.frombytes("RGB", (w, h), pixels)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=50)
    full = buf.getvalue()
    # Cut off mid-scan so SOF header is intact (Image.open sees size) but pixel decoding fails.
    cutoff = full[: min(len(full) // 2, 25_000)]
    assert 0 < len(cutoff) <= TH_MAX_BYTES
    assert not cutoff.endswith(b"\xff\xd9")
    with Image.open(io.BytesIO(cutoff)) as check:
        assert check.format == "JPEG"
        assert check.size == size
        with pytest.raises(OSError):
            check.load()
    return cutoff


def _branch_commit_and_tree(bare: Path) -> tuple[str, list[str], list[tuple[str, str, str, str]]]:
    """Return (commit_sha, parents, [(mode, obj_type, sha, path), ...]) for refs/heads/pc-thumbs."""
    rev_line = _run_git(["rev-list", "--parents", "-n", "1", "refs/heads/pc-thumbs"], bare).decode().strip()
    parts = rev_line.split()
    commit = parts[0]
    parents = parts[1:]
    tree_out = _run_git(["ls-tree", "-r", "refs/heads/pc-thumbs"], bare).decode().strip()
    entries: list[tuple[str, str, str, str]] = []
    if tree_out:
        for line in tree_out.splitlines():
            meta, path = line.split("\t", 1)
            mode, obj_type, sha = meta.split()
            entries.append((mode, obj_type, sha, path))
    return commit, parents, entries


def _commit_custom_pc_thumbs(
    bare: Path,
    root_entries: list[tuple[str, str, bytes]],
    subtrees: dict[str, list[tuple[str, str, bytes]]] | None = None,
) -> str:
    """Write a real parentless commit on refs/heads/pc-thumbs in bare with arbitrary git modes and subtrees.

    root_entries: list of (mode, name, content_bytes) e.g. ("100644", "a.0123...jpg", b"...")
                  or ("120000", "sym.0123...jpg", b"target.jpg").
    subtrees: optional mapping of dir_name -> list of (mode, name, content_bytes).
    """
    tree_lines: list[bytes] = []
    for mode, name, content in root_entries:
        blob_sha = _run_git(["hash-object", "-w", "--stdin"], bare, stdin=content).decode().strip()
        tree_lines.append(f"{mode} blob {blob_sha}\t{name}\n".encode("utf-8"))
    for dir_name, entries in (subtrees or {}).items():
        sub_lines: list[bytes] = []
        for mode, name, content in entries:
            blob_sha = _run_git(["hash-object", "-w", "--stdin"], bare, stdin=content).decode().strip()
            sub_lines.append(f"{mode} blob {blob_sha}\t{name}\n".encode("utf-8"))
        sub_tree_sha = _run_git(["mktree"], bare, stdin=b"".join(sub_lines)).decode().strip()
        tree_lines.append(f"040000 tree {sub_tree_sha}\t{dir_name}\n".encode("utf-8"))
    root_tree_sha = _run_git(["mktree"], bare, stdin=b"".join(tree_lines)).decode().strip()
    commit_sha = _run_git(
        ["commit-tree", root_tree_sha, "-m", "custom pc-thumbs for TH4 tests"],
        bare,
    ).decode().strip()
    _run_git(["update-ref", "refs/heads/pc-thumbs", commit_sha], bare)
    return commit_sha


def _status_json_bytes(status: dict[str, Any]) -> int:
    return len(appdata.encode(status).encode("utf-8"))


# ---------------------------------------------------------------------------
# TH1: Identity, visual match, retention after video deletion, black opening,
# and skipping unusable or missing clips without breaking neighbors.
# ---------------------------------------------------------------------------


def test_th1_distinct_pictures_survive_video_deletion(tmp_path: Path, video_bank: dict[str, Path]) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    clips_dir = tmp_path / "clips"
    clips_dir.mkdir()

    red_path = clips_dir / "red_clip.mp4"
    green_path = clips_dir / "green_clip.mp4"
    blue_path = clips_dir / "blue_clip.mp4"
    shutil.copy2(video_bank["red"], red_path)
    shutil.copy2(video_bank["green"], green_path)
    shutil.copy2(video_bank["blue"], blue_path)

    db = _make_db(
        tmp_path / "bot.db",
        [
            ("clip_red", str(red_path)),
            ("clip_green", str(green_path)),
            ("clip_blue", str(blue_path)),
        ],
    )
    status: dict[str, Any] = {
        "posts": [
            {"clip_id": "clip_red", "posted_at": "2026-12-29T12:00:00Z"},
            {"clip_id": "clip_green", "posted_at": "2026-12-29T11:00:00Z"},
        ],
        "stored_clips": [
            {"clip_id": "clip_blue", "made_at": "2026-12-29T10:00:00Z"},
        ],
    }

    assert thumbnail_publish.publish(home, db, repo, status) is True

    # TH1: persisted on PC under <home>/thumbs/<c>.jpg
    for cid in ("clip_red", "clip_green", "clip_blue"):
        local_jpg = home / "thumbs" / f"{cid}.jpg"
        assert local_jpg.is_file(), f"missing persisted PC thumbnail for {cid}"
        _assert_th1_jpeg(_inspect_jpeg(local_jpg))

    # TH3: advertise only basenames, no local paths or raw JPEG bytes in status
    advertised = copy.deepcopy(status)
    thumbnails.attach_published(advertised, home, byte_budget=4096)
    encoded_status = appdata.encode(advertised)
    assert str(home) not in encoded_status
    assert "thumb_path" not in encoded_status

    for row in [*advertised["posts"], *advertised["stored_clips"]]:
        name = row.get("thumb_file")
        assert isinstance(name, str)
        m = TH_NAME_RE.match(name)
        assert m is not None and m.group(1) == row["clip_id"]

    # Delete all source videos on the PC. Pictures must survive on PC and in the reader.
    red_path.unlink()
    green_path.unlink()
    blue_path.unlink()
    for cid in ("clip_red", "clip_green", "clip_blue"):
        assert (home / "thumbs" / f"{cid}.jpg").is_file()

    # Desktop Mac reader in a fresh cache folder
    mac_cache = tmp_path / "mac_cache"
    reader_status = copy.deepcopy(advertised)
    thumbnails.attach_local(reader_status, mac_cache, remote=str(bare))

    by_id = {r["clip_id"]: r for r in [*reader_status["posts"], *reader_status["stored_clips"]]}
    infos: dict[str, dict[str, Any]] = {}
    for cid in ("clip_red", "clip_green", "clip_blue"):
        tpath_raw = by_id[cid].get("thumb_path")
        assert isinstance(tpath_raw, str)
        tpath = Path(tpath_raw)
        assert tpath.is_file()
        assert mac_cache.resolve() in tpath.resolve().parents
        info = _inspect_jpeg(tpath)
        _assert_th1_jpeg(info)
        assert by_id[cid]["thumb_file"] == f"{cid}.{info['sha16']}.jpg"
        infos[cid] = info

    # Colors match each clip and not another clip
    rr, rg, rb = infos["clip_red"]["rgb_mean"]
    gr, gg, gb = infos["clip_green"]["rgb_mean"]
    br, bg, bb = infos["clip_blue"]["rgb_mean"]
    assert rr > rg + 50 and rr > rb + 50, f"clip_red not red-dominant: {infos['clip_red']['rgb_mean']}"
    assert gg > gr + 50 and gg > gb + 50, f"clip_green not green-dominant: {infos['clip_green']['rgb_mean']}"
    assert bb > br + 50 and bb > bg + 30, f"clip_blue not blue-dominant: {infos['clip_blue']['rgb_mean']}"
    assert len({infos[c]["sha16"] for c in infos}) == 3

    # A subsequent publish pass after the videos are gone must keep the persisted pictures
    assert thumbnail_publish.publish(home, db, repo, status) is True
    for cid in ("clip_red", "clip_green", "clip_blue"):
        assert (home / "thumbs" / f"{cid}.jpg").is_file()


def test_th1_nearly_black_opening_does_not_produce_black_picture(
    tmp_path: Path, video_bank: dict[str, Path]
) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    db = _make_db(tmp_path / "bot.db", [("clip_intro", str(video_bank["black_opening"]))])
    status: dict[str, Any] = {
        "posts": [{"clip_id": "clip_intro", "posted_at": "2026-12-29T12:00:00Z"}],
        "stored_clips": [],
    }

    assert thumbnail_publish.publish(home, db, repo, status) is True
    thumbnails.attach_published(status, home, byte_budget=4096)
    assert "thumb_file" in status["posts"][0]

    cache = tmp_path / "cache"
    thumbnails.attach_local(status, cache, remote=str(bare))
    tpath = Path(status["posts"][0]["thumb_path"])
    info = _inspect_jpeg(tpath)
    _assert_th1_jpeg(info)
    r, g, b = info["rgb_mean"]
    assert g > r + 40 and g > b + 40, f"expected green frame after dark opening, got RGB={info['rgb_mean']}"


def test_th1_unusable_frames_and_missing_files_skipped_without_breaking_others(
    tmp_path: Path, video_bank: dict[str, Path]
) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    missing_path = tmp_path / "does_not_exist.mp4"

    db = _make_db(
        tmp_path / "bot.db",
        [
            ("good_red", str(video_bank["red"])),
            ("bad_black", str(video_bank["all_black"])),
            ("bad_flat_grey", str(video_bank["flat_grey"])),
            ("bad_white", str(video_bank["all_white"])),
            ("bad_missing", str(missing_path)),
            ("bad_corrupt", str(video_bank["corrupt"])),
            ("good_blue", str(video_bank["blue"])),
        ],
    )
    status: dict[str, Any] = {
        "posts": [
            {"clip_id": "good_red", "posted_at": "2026-12-29T12:07:00Z"},
            {"clip_id": "bad_black", "posted_at": "2026-12-29T12:06:00Z"},
            {"clip_id": "bad_flat_grey", "posted_at": "2026-12-29T12:05:00Z"},
            {"clip_id": "bad_white", "posted_at": "2026-12-29T12:04:00Z"},
            {"clip_id": "bad_missing", "posted_at": "2026-12-29T12:03:00Z"},
            {"clip_id": "bad_no_db", "posted_at": "2026-12-29T12:02:00Z"},
            {"clip_id": "bad_corrupt", "posted_at": "2026-12-29T12:01:00Z"},
        ],
        "stored_clips": [
            {"clip_id": "good_blue", "made_at": "2026-12-29T12:00:00Z"},
        ],
    }

    assert thumbnail_publish.publish(home, db, repo, status) is True
    thumbnails.attach_published(status, home, byte_budget=8192)
    cache = tmp_path / "cache"
    thumbnails.attach_local(status, cache, remote=str(bare))

    by_id = {r["clip_id"]: r for r in [*status["posts"], *status["stored_clips"]]}
    for bad_id in ("bad_black", "bad_flat_grey", "bad_white", "bad_missing", "bad_no_db", "bad_corrupt"):
        assert not (home / "thumbs" / f"{bad_id}.jpg").exists(), f"unexpected local JPEG for {bad_id}"
        assert "thumb_file" not in by_id[bad_id], f"unexpected thumb_file for {bad_id}"
        assert not by_id[bad_id].get("thumb_path"), f"unexpected thumb_path for {bad_id}"

    for good_id in ("good_red", "good_blue"):
        assert "thumb_file" in by_id[good_id]
        tpath = Path(by_id[good_id]["thumb_path"])
        _assert_th1_jpeg(_inspect_jpeg(tpath))

    red_rgb = _inspect_jpeg(Path(by_id["good_red"]["thumb_path"]))["rgb_mean"]
    blue_rgb = _inspect_jpeg(Path(by_id["good_blue"]["thumb_path"]))["rgb_mean"]
    assert red_rgb[0] > red_rgb[2] + 50
    assert blue_rgb[2] > blue_rgb[0] + 50


def test_th1_sibling_cover_used_and_retained_after_cover_deletion(
    tmp_path: Path, video_bank: dict[str, Path]
) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    clips_dir = tmp_path / "clips"
    clips_dir.mkdir()

    # Clip 1: video file does not exist; only its sibling cover exists (non-target 540x960 size).
    missing_video = clips_dir / "cover_only.mp4"
    blue_cover = cover_path_for(missing_video)
    blue_cover.write_bytes(
        _make_jpeg_bytes((540, 960), top_rgb=(70, 120, 245), bottom_rgb=(10, 20, 90))
    )

    # Clip 2: video file exists but has only unusable all-black frames; sibling cover is textured red.
    black_video = clips_dir / "black_with_cover.mp4"
    shutil.copy2(video_bank["all_black"], black_video)
    red_cover = cover_path_for(black_video)
    red_cover.write_bytes(
        _make_jpeg_bytes((540, 960), top_rgb=(245, 70, 70), bottom_rgb=(85, 10, 10))
    )

    db = _make_db(
        tmp_path / "bot.db",
        [
            ("clip_cover_only", str(missing_video)),
            ("clip_black_with_cover", str(black_video)),
        ],
    )
    status: dict[str, Any] = {
        "posts": [
            {"clip_id": "clip_cover_only", "posted_at": "2026-12-29T12:00:00Z"},
            {"clip_id": "clip_black_with_cover", "posted_at": "2026-12-29T11:00:00Z"},
        ],
        "stored_clips": [],
    }

    assert thumbnail_publish.publish(home, db, repo, status) is True

    # Delete both sibling covers and the black video; persisted TH1 JPEGs must survive.
    blue_cover.unlink()
    red_cover.unlink()
    black_video.unlink()
    missing_jpegs = [
        cid for cid in ("clip_cover_only", "clip_black_with_cover")
        if not (home / "thumbs" / f"{cid}.jpg").is_file()
    ]
    assert not missing_jpegs, f"missing persisted thumbnail(s) from sibling cover: {missing_jpegs}"
    for cid in ("clip_cover_only", "clip_black_with_cover"):
        _assert_th1_jpeg(_inspect_jpeg(home / "thumbs" / f"{cid}.jpg"))

    advertised = copy.deepcopy(status)
    thumbnails.attach_published(advertised, home, byte_budget=4096)
    cache = tmp_path / "mac_cache"
    thumbnails.attach_local(advertised, cache, remote=str(bare))

    by_id = {r["clip_id"]: r for r in advertised["posts"]}
    blue_info = _inspect_jpeg(Path(by_id["clip_cover_only"]["thumb_path"]))
    red_info = _inspect_jpeg(Path(by_id["clip_black_with_cover"]["thumb_path"]))
    _assert_th1_jpeg(blue_info)
    _assert_th1_jpeg(red_info)
    assert blue_info["rgb_mean"][2] > blue_info["rgb_mean"][0] + 50
    assert red_info["rgb_mean"][0] > red_info["rgb_mean"][2] + 50

    # A second publish pass after cover deletion must keep both persisted pictures.
    assert thumbnail_publish.publish(home, db, repo, status) is True
    for cid in ("clip_cover_only", "clip_black_with_cover"):
        assert (home / "thumbs" / f"{cid}.jpg").is_file()


# ---------------------------------------------------------------------------
# TH2 & TH3: Pass cap, idempotency, parentless commit, failure handling,
# and exact byte-budget boundary.
# ---------------------------------------------------------------------------


def test_th2_max_new_pictures_capped_at_12_per_pass(tmp_path: Path, video_bank: dict[str, Path]) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    clip_ids = [f"cap_clip_{i:02d}" for i in range(15)]
    db = _make_db(tmp_path / "bot.db", [(cid, str(video_bank["red"])) for cid in clip_ids])
    status: dict[str, Any] = {
        "posts": [
            {"clip_id": cid, "posted_at": f"2026-12-29T12:{i:02d}:00Z"}
            for i, cid in enumerate(clip_ids)
        ],
        "stored_clips": [],
    }

    assert thumbnail_publish.publish(home, db, repo, status) is True
    thumbs_dir = home / "thumbs"
    made_pass_1 = list(thumbs_dir.glob("*.jpg")) if thumbs_dir.is_dir() else []
    assert 1 <= len(made_pass_1) <= 12, f"TH2 requires <= 12 new JPEGs per pass, got {len(made_pass_1)}"

    assert thumbnail_publish.publish(home, db, repo, status) is True
    made_pass_2 = list(thumbs_dir.glob("*.jpg"))
    assert len(made_pass_2) == 15


def test_th2_unusable_newest_clips_do_not_starve_older_clips_across_passes(
    tmp_path: Path, video_bank: dict[str, Path]
) -> None:
    """Over multiple passes with <= 12 new pictures per pass, newest clips that can never
    produce a picture (all-black, corrupt, missing) must not starve older valid clips."""
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    thumbs_dir = home / "thumbs"

    db_rows: list[tuple[str, str]] = []
    posts: list[dict[str, Any]] = []

    # 16 newest clips that can never give a picture (exceeds the 12-per-pass cap).
    unusable_ids: list[str] = []
    for i in range(16):
        cid = f"unusable_{i:02d}"
        unusable_ids.append(cid)
        if i < 8:
            vpath = str(video_bank["all_black"])
        elif i < 12:
            vpath = str(video_bank["corrupt"])
        else:
            vpath = str(tmp_path / f"never_existed_{i:02d}.mp4")
        db_rows.append((cid, vpath))
        posts.append({"clip_id": cid, "posted_at": f"2026-12-29T15:{59 - i:02d}:00Z"})

    # 15 older valid clips with distinct colors (all strictly older than every unusable clip).
    valid_colors = ("red", "green", "blue")
    valid_ids: list[tuple[str, str]] = []
    for i in range(15):
        cid = f"older_ok_{i:02d}"
        color = valid_colors[i % 3]
        valid_ids.append((cid, color))
        db_rows.append((cid, str(video_bank[color])))
        posts.append({"clip_id": cid, "posted_at": f"2026-12-29T12:{59 - i:02d}:00Z"})

    db = _make_db(tmp_path / "bot.db", db_rows)
    status: dict[str, Any] = {"posts": posts, "stored_clips": []}

    seen_files: set[str] = set()
    passes_needed = 0
    for pass_idx in range(1, 7):
        assert thumbnail_publish.publish(home, db, repo, status) is True
        current_files = {f.name for f in thumbs_dir.glob("*.jpg")} if thumbs_dir.is_dir() else set()
        delta = current_files - seen_files
        assert len(delta) <= 12, f"pass {pass_idx} exceeded TH2 cap of 12 new JPEGs: {len(delta)}"
        seen_files = current_files
        passes_needed = pass_idx
        if all(f"{cid}.jpg" in seen_files for cid, _ in valid_ids):
            break

    # Every older valid clip must have its picture, and no unusable clip may have one.
    missing_valid = [cid for cid, _ in valid_ids if f"{cid}.jpg" not in seen_files]
    assert not missing_valid, (
        f"older valid clips starved after {passes_needed} passes: {missing_valid}"
    )
    for bad_id in unusable_ids:
        assert f"{bad_id}.jpg" not in seen_files

    # Advertise and read back in a fresh cache; verify colors match the right clips.
    advertised = copy.deepcopy(status)
    thumbnails.attach_published(advertised, home, byte_budget=32_768)
    cache = tmp_path / "mac_cache"
    thumbnails.attach_local(advertised, cache, remote=str(bare))
    by_id = {r["clip_id"]: r for r in advertised["posts"]}

    for bad_id in unusable_ids:
        assert "thumb_file" not in by_id[bad_id]
        assert not by_id[bad_id].get("thumb_path")

    for cid, color in valid_ids:
        assert TH_NAME_RE.match(by_id[cid].get("thumb_file", ""))
        info = _inspect_jpeg(Path(by_id[cid]["thumb_path"]))
        _assert_th1_jpeg(info)
        r, g, b = info["rgb_mean"]
        if color == "red":
            assert r > g + 50 and r > b + 50
        elif color == "green":
            assert g > r + 50 and g > b + 50
        else:
            assert b > r + 50 and b > g + 30


def test_th3_idempotent_second_pass_and_parentless_commit_updates(
    tmp_path: Path, video_bank: dict[str, Path]
) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    db = _make_db(
        tmp_path / "bot.db",
        [
            ("clip_red", str(video_bank["red"])),
            ("clip_green", str(video_bank["green"])),
            ("clip_blue", str(video_bank["blue"])),
        ],
    )
    status_v1: dict[str, Any] = {
        "posts": [
            {"clip_id": "clip_red", "posted_at": "2026-12-29T12:00:00Z"},
            {"clip_id": "clip_green", "posted_at": "2026-12-29T11:00:00Z"},
        ],
        "stored_clips": [],
    }

    assert thumbnail_publish.publish(home, db, repo, status_v1) is True
    commit1, parents1, entries1 = _branch_commit_and_tree(bare)
    assert parents1 == [], f"pc-thumbs commit must be parentless, got parents={parents1}"
    names1 = {path for _m, _t, _s, path in entries1}
    assert len(names1) == 2
    for mode, obj_type, _sha, path in entries1:
        assert mode == "100644" and obj_type == "blob"
        assert "/" not in path
        assert TH_NAME_RE.match(path)
    assert {p.split(".")[0] for p in names1} == {"clip_red", "clip_green"}

    # Pass 2 with no change: install a push-rejecting hook to prove no push and no new commit happen.
    hook = _install_reject_push_hook(bare)
    assert thumbnail_publish.publish(home, db, repo, status_v1) is True
    commit2, parents2, entries2 = _branch_commit_and_tree(bare)
    assert commit2 == commit1, "unchanged second pass must not make a new commit"
    assert parents2 == []
    assert {p for *_, p in entries2} == names1

    # Pass 3: add clip_blue and drop clip_green. Must create one new parentless commit with exact set.
    hook.unlink()
    status_v2: dict[str, Any] = {
        "posts": [
            {"clip_id": "clip_blue", "posted_at": "2026-12-29T13:00:00Z"},
            {"clip_id": "clip_red", "posted_at": "2026-12-29T12:00:00Z"},
        ],
        "stored_clips": [],
    }
    assert thumbnail_publish.publish(home, db, repo, status_v2) is True
    commit3, parents3, entries3 = _branch_commit_and_tree(bare)
    assert commit3 != commit1
    assert parents3 == [], f"updated pc-thumbs commit must still be parentless, got parents={parents3}"
    names3 = {path for _m, _t, _s, path in entries3}
    assert len(names3) == 2
    assert {p.split(".")[0] for p in names3} == {"clip_red", "clip_blue"}


def _rmtree(path: Path) -> None:
    """Remove a directory tree including read-only Git object files on Windows."""
    def _clear_readonly(func: Any, target: str, _exc: Any) -> None:
        parent = os.path.dirname(target)
        if parent:
            try:
                os.chmod(parent, stat.S_IRWXU)
            except OSError:
                pass
        os.chmod(target, stat.S_IRWXU if os.path.isdir(target) else (stat.S_IWRITE | stat.S_IREAD))
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_readonly)
    else:
        shutil.rmtree(path, onerror=_clear_readonly)


def _install_failing_ffmpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir(exist_ok=True)
    called_marker = tmp_path / "ffmpeg_called"
    if os.name == "nt":
        bad_ffmpeg = fake_bin / "ffmpeg.cmd"
        safe_marker = str(called_marker).replace("%", "%%")
        bad_ffmpeg.write_text(
            f'@echo off\necho called>>"{safe_marker}"\necho simulated ffmpeg failure 1>&2\nexit /b 1\n',
            encoding="utf-8",
            newline="\r\n",
        )
    else:
        bad_ffmpeg = fake_bin / "ffmpeg"
        bad_ffmpeg.write_text(
            f"#!/bin/sh\necho called >> '{called_marker}'\necho 'simulated ffmpeg failure' >&2\nexit 1\n",
            encoding="utf-8",
        )
        bad_ffmpeg.chmod(bad_ffmpeg.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    return called_marker


def _install_git_only_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bare: Path) -> None:
    git_only_bin = tmp_path / "git_only_bin"
    git_only_bin.mkdir(exist_ok=True)
    real_git = shutil.which("git")
    assert real_git
    if os.name == "nt":
        def _has_ffmpeg(folder: str) -> bool:
            found = shutil.which("ffmpeg", path=folder)
            if not found:
                return False
            return os.path.normcase(os.path.abspath(Path(found).parent)) == os.path.normcase(
                os.path.abspath(folder)
            )

        dirs = [
            entry
            for raw in os.environ.get("PATH", "").split(os.pathsep)
            if (entry := raw.strip()) and not _has_ffmpeg(entry.strip('"'))
        ]
        git_dir = str(Path(real_git).parent)
        if _has_ffmpeg(git_dir):
            git_cmd = git_only_bin / "git.cmd"
            safe_git = str(real_git).replace("%", "%%")
            git_cmd.write_text(f'@"{safe_git}" %*\n', encoding="utf-8", newline="\r\n")
            dirs.insert(0, str(git_only_bin))
        monkeypatch.setenv("PATH", os.pathsep.join(dirs))
    else:
        git_link = git_only_bin / "git"
        if not git_link.exists():
            git_link.symlink_to(real_git)
        monkeypatch.setenv("PATH", str(git_only_bin))
    assert shutil.which("ffmpeg") is None, "ffmpeg must be hidden from PATH in missing-ffmpeg tests"
    assert shutil.which("git") is not None, "git must remain reachable on PATH in missing-ffmpeg tests"
    probe = subprocess.run(
        ["git", "ls-remote", str(bare)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert probe.returncode == 0, (
        f"git ls-remote {bare} failed under missing-ffmpeg PATH "
        f"(rc={probe.returncode}): {probe.stderr.strip() or probe.stdout.strip()}"
    )


def test_th2_th3_ffmpeg_nonzero_exit_returns_true_and_advertises_nothing(
    tmp_path: Path, video_bank: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    db = _make_db(tmp_path / "bot.db", [("clip_red", str(video_bank["red"]))])
    status: dict[str, Any] = {
        "posts": [{"clip_id": "clip_red", "posted_at": "2026-12-29T12:00:00Z"}],
        "stored_clips": [],
    }

    called_marker = _install_failing_ffmpeg(tmp_path, monkeypatch)
    res = thumbnail_publish.publish(home, db, repo, status)
    assert called_marker.exists(), "expected publish() to invoke ffmpeg from PATH"
    assert res is True, "TH2: when S is empty because ffmpeg failed, publish() must return True without raising"
    st_check = copy.deepcopy(status)
    thumbnails.attach_published(st_check, home, byte_budget=4096)
    assert "thumb_file" not in st_check["posts"][0]


def test_th2_th3_ffmpeg_missing_returns_true_and_advertises_nothing(
    tmp_path: Path, video_bank: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home_no_ffmpeg"
    db = _make_db(tmp_path / "bot.db", [("clip_red", str(video_bank["red"]))])
    status: dict[str, Any] = {
        "posts": [{"clip_id": "clip_red", "posted_at": "2026-12-29T12:00:00Z"}],
        "stored_clips": [],
    }

    _install_git_only_path(tmp_path, monkeypatch, bare)
    res = thumbnail_publish.publish(home, db, repo, status)
    assert res is True, "TH2: when S is empty because ffmpeg is missing, publish() must return True without raising"
    st_check = copy.deepcopy(status)
    thumbnails.attach_published(st_check, home, byte_budget=4096)
    assert "thumb_file" not in st_check["posts"][0]


def test_th2_th3_ffmpeg_failing_still_publishes_existing_clip(
    tmp_path: Path, video_bank: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    thumbs_dir = home / "thumbs"
    thumbs_dir.mkdir(parents=True)
    # Valid picture already persisted for clip_ready; clip_needs_ffmpeg has only its video.
    ready_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 240, 70), bottom_rgb=(10, 80, 10))
    (thumbs_dir / "clip_ready.jpg").write_bytes(ready_bytes)

    db = _make_db(
        tmp_path / "bot.db",
        [
            ("clip_needs_ffmpeg", str(video_bank["red"])),
            ("clip_ready", str(video_bank["green"])),
        ],
    )
    status: dict[str, Any] = {
        "posts": [
            {"clip_id": "clip_needs_ffmpeg", "posted_at": "2026-12-29T13:00:00Z"},
            {"clip_id": "clip_ready", "posted_at": "2026-12-29T12:00:00Z"},
        ],
        "stored_clips": [],
    }

    called_marker = _install_failing_ffmpeg(tmp_path, monkeypatch)
    assert thumbnail_publish.publish(home, db, repo, status) is True
    assert called_marker.exists()

    _commit, parents, entries = _branch_commit_and_tree(bare)
    assert parents == []
    assert [path.split(".")[0] for _m, _t, _s, path in entries] == ["clip_ready"]

    advertised = copy.deepcopy(status)
    thumbnails.attach_published(advertised, home, byte_budget=4096)
    by_id = {r["clip_id"]: r for r in advertised["posts"]}
    assert "thumb_file" not in by_id["clip_needs_ffmpeg"]
    assert TH_NAME_RE.match(by_id["clip_ready"].get("thumb_file", ""))

    cache = tmp_path / "reader_cache"
    thumbnails.attach_local(advertised, cache, remote=str(bare))
    by_id_local = {r["clip_id"]: r for r in advertised["posts"]}
    assert not by_id_local["clip_needs_ffmpeg"].get("thumb_path")
    info = _inspect_jpeg(Path(by_id_local["clip_ready"]["thumb_path"]))
    _assert_th1_jpeg(info)
    assert info["rgb_mean"][1] > info["rgb_mean"][0] + 50


def test_th2_th3_ffmpeg_missing_still_publishes_existing_clip(
    tmp_path: Path, video_bank: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    thumbs_dir = home / "thumbs"
    thumbs_dir.mkdir(parents=True)
    ready_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 120, 245), bottom_rgb=(10, 20, 90))
    (thumbs_dir / "clip_ready.jpg").write_bytes(ready_bytes)

    db = _make_db(
        tmp_path / "bot.db",
        [
            ("clip_needs_ffmpeg", str(video_bank["red"])),
            ("clip_ready", str(video_bank["blue"])),
        ],
    )
    status: dict[str, Any] = {
        "posts": [
            {"clip_id": "clip_needs_ffmpeg", "posted_at": "2026-12-29T13:00:00Z"},
            {"clip_id": "clip_ready", "posted_at": "2026-12-29T12:00:00Z"},
        ],
        "stored_clips": [],
    }

    _install_git_only_path(tmp_path, monkeypatch, bare)
    assert thumbnail_publish.publish(home, db, repo, status) is True

    _commit, parents, entries = _branch_commit_and_tree(bare)
    assert parents == []
    assert [path.split(".")[0] for _m, _t, _s, path in entries] == ["clip_ready"]

    advertised = copy.deepcopy(status)
    thumbnails.attach_published(advertised, home, byte_budget=4096)
    by_id = {r["clip_id"]: r for r in advertised["posts"]}
    assert "thumb_file" not in by_id["clip_needs_ffmpeg"]
    assert TH_NAME_RE.match(by_id["clip_ready"].get("thumb_file", ""))

    cache = tmp_path / "reader_cache"
    thumbnails.attach_local(advertised, cache, remote=str(bare))
    by_id_local = {r["clip_id"]: r for r in advertised["posts"]}
    assert not by_id_local["clip_needs_ffmpeg"].get("thumb_path")
    info = _inspect_jpeg(Path(by_id_local["clip_ready"]["thumb_path"]))
    _assert_th1_jpeg(info)
    assert info["rgb_mean"][2] > info["rgb_mean"][0] + 50


def test_th2_th3_git_push_failure_returns_false_never_raises_and_advertises_nothing(
    tmp_path: Path, video_bank: dict[str, Path]
) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    db = _make_db(
        tmp_path / "bot.db",
        [
            ("clip_red", str(video_bank["red"])),
            ("clip_blue", str(video_bank["blue"])),
        ],
    )
    status1: dict[str, Any] = {
        "posts": [{"clip_id": "clip_red", "posted_at": "2026-12-29T12:00:00Z"}],
        "stored_clips": [],
    }

    # Initial publish fails on push: must return False, never raise, and advertise nothing.
    hook = _install_reject_push_hook(bare)
    assert thumbnail_publish.publish(home, db, repo, status1) is False
    st_after_fail = copy.deepcopy(status1)
    thumbnails.attach_published(st_after_fail, home, byte_budget=4096)
    assert "thumb_file" not in st_after_fail["posts"][0]

    # Remove hook -> publish succeeds and clip_red can now be advertised.
    hook.unlink()
    assert thumbnail_publish.publish(home, db, repo, status1) is True
    st_after_ok = copy.deepcopy(status1)
    thumbnails.attach_published(st_after_ok, home, byte_budget=4096)
    assert "thumb_file" in st_after_ok["posts"][0]

    # Re-install hook and add clip_blue -> publish returns False, clip_blue must NOT be advertised.
    _install_reject_push_hook(bare)
    status2: dict[str, Any] = {
        "posts": [
            {"clip_id": "clip_blue", "posted_at": "2026-12-29T13:00:00Z"},
            {"clip_id": "clip_red", "posted_at": "2026-12-29T12:00:00Z"},
        ],
        "stored_clips": [],
    }
    assert thumbnail_publish.publish(home, db, repo, status2) is False
    st_after_second_fail = copy.deepcopy(status2)
    thumbnails.attach_published(st_after_second_fail, home, byte_budget=4096)
    by_id = {r["clip_id"]: r for r in st_after_second_fail["posts"]}
    assert "thumb_file" not in by_id["clip_blue"], "unpublished clip_blue must never be advertised"


def test_th2_th3_unreachable_remote_returns_false_and_advertises_nothing(
    tmp_path: Path, video_bank: dict[str, Path]
) -> None:
    # Case 1: origin points to a missing remote path from the start.
    case1 = tmp_path / "initial_unreachable"
    bare1, repo1 = _init_git_pair(case1)
    _rmtree(bare1)
    home1 = case1 / "pc_home"
    db1 = _make_db(case1 / "bot.db", [("clip_red", str(video_bank["red"]))])
    status1: dict[str, Any] = {
        "posts": [{"clip_id": "clip_red", "posted_at": "2026-12-29T12:00:00Z"}],
        "stored_clips": [],
    }
    assert thumbnail_publish.publish(home1, db1, repo1, status1) is False
    st1_check = copy.deepcopy(status1)
    thumbnails.attach_published(st1_check, home1, byte_budget=4096)
    assert "thumb_file" not in st1_check["posts"][0]

    # Case 2: initial publish succeeds, then remote vanishes before a new clip is added.
    case2 = tmp_path / "vanished_remote"
    bare2, repo2 = _init_git_pair(case2)
    home2 = case2 / "pc_home"
    db2 = _make_db(
        case2 / "bot.db",
        [
            ("clip_red", str(video_bank["red"])),
            ("clip_blue", str(video_bank["blue"])),
        ],
    )
    status_ok: dict[str, Any] = {
        "posts": [{"clip_id": "clip_red", "posted_at": "2026-12-29T12:00:00Z"}],
        "stored_clips": [],
    }
    assert thumbnail_publish.publish(home2, db2, repo2, status_ok) is True

    _rmtree(bare2)
    status_add: dict[str, Any] = {
        "posts": [
            {"clip_id": "clip_blue", "posted_at": "2026-12-29T13:00:00Z"},
            {"clip_id": "clip_red", "posted_at": "2026-12-29T12:00:00Z"},
        ],
        "stored_clips": [],
    }
    assert thumbnail_publish.publish(home2, db2, repo2, status_add) is False
    st2_check = copy.deepcopy(status_add)
    thumbnails.attach_published(st2_check, home2, byte_budget=4096)
    by_id = {r["clip_id"]: r for r in st2_check["posts"]}
    assert "thumb_file" not in by_id["clip_blue"], "name from failed unreachable-remote pass must not be advertised"


def test_th3_byte_budget_exact_boundary(tmp_path: Path, video_bank: dict[str, Path]) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    db = _make_db(
        tmp_path / "bot.db",
        [
            ("clip_01", str(video_bank["red"])),
            ("clip_02", str(video_bank["green"])),
            ("clip_03", str(video_bank["blue"])),
        ],
    )
    base_status: dict[str, Any] = {
        "posts": [
            {"clip_id": "clip_01", "posted_at": "2026-12-29T13:00:00Z"},
            {"clip_id": "clip_02", "posted_at": "2026-12-29T12:00:00Z"},
        ],
        "stored_clips": [
            {"clip_id": "clip_03", "made_at": "2026-12-29T11:00:00Z"},
        ],
    }
    assert thumbnail_publish.publish(home, db, repo, base_status) is True

    # Discover exact published names with generous budget.
    full = copy.deepcopy(base_status)
    thumbnails.attach_published(full, home, byte_budget=100_000)
    full_rows = [*full["posts"], *full["stored_clips"]]
    names = [r["thumb_file"] for r in full_rows]
    assert len(names) == 3

    # Exact JSON byte delta per attached row in AD14 encoding (,"thumb_file":"<name>" = 16 + len(name)).
    costs: list[int] = []
    running = copy.deepcopy(base_status)
    running_rows = [*running["posts"], *running["stored_clips"]]
    for row, name in zip(running_rows, names):
        before = _status_json_bytes(running)
        row["thumb_file"] = name
        after = _status_json_bytes(running)
        costs.append(after - before)

    base_bytes = _status_json_bytes(base_status)

    def _attached_count_and_delta(budget: int) -> tuple[int, int]:
        st_copy = copy.deepcopy(base_status)
        thumbnails.attach_published(st_copy, home, byte_budget=budget)
        rows_out = [*st_copy["posts"], *st_copy["stored_clips"]]
        attached = [r["clip_id"] for r in rows_out if "thumb_file" in r]
        delta = _status_json_bytes(st_copy) - base_bytes
        assert delta <= max(0, budget), f"byte budget exceeded: delta={delta} > budget={budget}"
        return len(attached), delta

    # Zero and negative budgets attach nothing.
    assert _attached_count_and_delta(0) == (0, 0)
    assert _attached_count_and_delta(-50) == (0, 0)

    # Exact boundary around 1st, 2nd, and 3rd clip.
    c1, c2, c3 = costs
    assert _attached_count_and_delta(c1 - 1)[0] == 0
    assert _attached_count_and_delta(c1)[0] == 1
    assert _attached_count_and_delta(c1 + c2 - 1)[0] == 1
    assert _attached_count_and_delta(c1 + c2)[0] == 2
    assert _attached_count_and_delta(c1 + c2 + c3 - 1)[0] == 2
    assert _attached_count_and_delta(c1 + c2 + c3)[0] == 3


def test_th3_branch_12mb_cap_keeps_newest_prefix(tmp_path: Path) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    thumbs_dir = home / "thumbs"
    thumbs_dir.mkdir(parents=True)

    # Pre-persist 305 valid 40,000-byte JPEGs (total 12,200,000 > 12,000,000 byte TH3 cap).
    base_jpg = _make_jpeg_bytes(TH_SIZE, exact_bytes=40_000)
    assert len(base_jpg) == 40_000
    posts: list[dict[str, Any]] = []
    db_rows: list[tuple[str, str]] = []
    for i in range(305):
        cid = f"cap_{i:03d}"
        # Patch 3 bytes inside the COM payload (offset 10..13) so each JPEG has a distinct digest.
        tag = f"{i:03d}".encode("ascii")
        unique_jpg = base_jpg[:10] + tag + base_jpg[13:]
        assert len(unique_jpg) == 40_000
        (thumbs_dir / f"{cid}.jpg").write_bytes(unique_jpg)
        db_rows.append((cid, str(tmp_path / f"gone_{i:03d}.mp4")))
        day = 1 + (i // 24)
        hour = i % 24
        posts.append({"clip_id": cid, "posted_at": f"2026-12-{day:02d}T{hour:02d}:00:00Z"})

    db = _make_db(tmp_path / "bot.db", db_rows)
    status: dict[str, Any] = {"posts": posts, "stored_clips": []}

    assert thumbnail_publish.publish(home, db, repo, status) is True
    _commit, parents, entries = _branch_commit_and_tree(bare)
    assert parents == []
    assert len(entries) == 300, f"300 * 40,000 = 12,000,000 bytes must fit exactly, got {len(entries)}"
    published_ids = {path.split(".")[0] for _m, _t, _s, path in entries}
    expected_newest = {f"cap_{i:03d}" for i in range(5, 305)}
    assert published_ids == expected_newest


def test_th3_equal_timestamp_tie_ordered_by_clip_id_descending_at_12mb_cap(tmp_path: Path) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    thumbs_dir = home / "thumbs"
    thumbs_dir.mkdir(parents=True)

    # 305 valid 40,000-byte JPEGs (12,200,000 > 12,000,000) all sharing the exact same timestamp.
    # Listed in ascending clip ID order so input order disagrees with descending clip ID tie-break.
    same_ts = "2026-12-29T12:00:00Z"
    base_jpg = _make_jpeg_bytes(TH_SIZE, exact_bytes=40_000)
    posts: list[dict[str, Any]] = []
    db_rows: list[tuple[str, str]] = []
    for i in range(305):
        cid = f"tie_{i:03d}"
        tag = f"{i:03d}".encode("ascii")
        unique_jpg = base_jpg[:10] + tag + base_jpg[13:]
        assert len(unique_jpg) == 40_000
        (thumbs_dir / f"{cid}.jpg").write_bytes(unique_jpg)
        db_rows.append((cid, str(tmp_path / f"gone_{i:03d}.mp4")))
        posts.append({"clip_id": cid, "posted_at": same_ts})

    db = _make_db(tmp_path / "bot.db", db_rows)
    status: dict[str, Any] = {"posts": posts, "stored_clips": []}

    assert thumbnail_publish.publish(home, db, repo, status) is True
    _commit, parents, entries = _branch_commit_and_tree(bare)
    assert parents == []
    assert len(entries) == 300
    published_ids = {path.split(".")[0] for _m, _t, _s, path in entries}
    expected_top_ids = {f"tie_{i:03d}" for i in range(5, 305)}
    assert published_ids == expected_top_ids, (
        "TH3 equal-timestamp ties must be ordered by clip ID descending at the 12,000,000-byte cap"
    )

    advertised = copy.deepcopy(status)
    thumbnails.attach_published(advertised, home, byte_budget=100_000)
    by_id = {r["clip_id"]: r for r in advertised["posts"]}
    for dropped in range(5):
        assert "thumb_file" not in by_id[f"tie_{dropped:03d}"]
    for kept in (5, 150, 304):
        assert TH_NAME_RE.match(by_id[f"tie_{kept:03d}"].get("thumb_file", ""))


# ---------------------------------------------------------------------------
# TH4: Reader trust (adversarial branch entries, untrusted incoming thumb_path,
# no branch checkout, and offline cache hits when remote is gone).
# ---------------------------------------------------------------------------


def test_th4_reader_refuses_bad_entries_and_serves_good_neighbors(tmp_path: Path) -> None:
    bare, _repo = _init_git_pair(tmp_path)

    good_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(245, 70, 70), bottom_rgb=(85, 10, 10))
    good_h = hashlib.sha256(good_bytes).hexdigest()[:16]

    other_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 120, 245), bottom_rgb=(10, 20, 90))
    other_h = hashlib.sha256(other_bytes).hexdigest()[:16]

    exact_40k_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 240, 70), bottom_rgb=(10, 80, 10), exact_bytes=40_000)
    exact_40k_h = hashlib.sha256(exact_40k_bytes).hexdigest()[:16]

    too_large_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 240, 70), bottom_rgb=(10, 80, 10), exact_bytes=40_001)
    too_large_h = hashlib.sha256(too_large_bytes).hexdigest()[:16]

    wrong_size_bytes = _make_jpeg_bytes((270, 479), top_rgb=(240, 240, 70), bottom_rgb=(80, 80, 10))
    wrong_size_h = hashlib.sha256(wrong_size_bytes).hexdigest()[:16]

    tampered_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(220, 100, 220), bottom_rgb=(60, 20, 60))
    real_tampered_h = hashlib.sha256(tampered_bytes).hexdigest()[:16]
    wrong_h = ("0" if real_tampered_h[0] != "0" else "1") + real_tampered_h[1:]

    nested_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(240, 180, 60), bottom_rgb=(90, 50, 10))
    nested_h = hashlib.sha256(nested_bytes).hexdigest()[:16]

    good_name = f"good_clip.{good_h}.jpg"
    other_name = f"other_clip.{other_h}.jpg"
    exact_40k_name = f"exact_40k.{exact_40k_h}.jpg"
    too_large_name = f"too_large.{too_large_h}.jpg"
    wrong_size_name = f"wrong_size.{wrong_size_h}.jpg"
    tampered_name = f"tampered.{wrong_h}.jpg"
    symlink_name = f"symlink_clip.{good_h}.jpg"
    nested_leaf = f"nested_clip.{nested_h}.jpg"
    nested_bare_leaf = f"nested_bare.{nested_h}.jpg"

    _commit_custom_pc_thumbs(
        bare,
        root_entries=[
            ("100644", good_name, good_bytes),
            ("100644", other_name, other_bytes),
            ("100644", exact_40k_name, exact_40k_bytes),
            ("100644", too_large_name, too_large_bytes),
            ("100644", wrong_size_name, wrong_size_bytes),
            ("100644", tampered_name, tampered_bytes),
            ("120000", symlink_name, good_name.encode("utf-8")),
        ],
        subtrees={
            "sub": [
                ("100644", nested_leaf, nested_bytes),
                ("100644", nested_bare_leaf, nested_bytes),
            ],
        },
    )

    decoy_file = tmp_path / "decoy.jpg"
    decoy_file.write_bytes(good_bytes)

    status: dict[str, Any] = {
        "posts": [
            # Valid clip carrying an untrusted incoming thumb_path that must be replaced.
            {"clip_id": "good_clip", "thumb_file": good_name, "thumb_path": str(decoy_file)},
            # Valid clip right at the 40,000-byte TH1 ceiling.
            {"clip_id": "exact_40k", "thumb_file": exact_40k_name},
            # 1. Picture named for another clip.
            {"clip_id": "wrong_owner", "thumb_file": other_name},
            # 2. Altered bytes (digest mismatch).
            {"clip_id": "tampered", "thumb_file": tampered_name, "thumb_path": str(decoy_file)},
            # 3. Wrong size in pixels (270x479 instead of 270x480).
            {"clip_id": "wrong_size", "thumb_file": wrong_size_name},
            # 4. File too large (40,001 bytes).
            {"clip_id": "too_large", "thumb_file": too_large_name},
            # 5. Symbolic link in the branch (mode 120000).
            {"clip_id": "symlink_clip", "thumb_file": symlink_name},
        ],
        "stored_clips": [
            # 6a. Nested path with slash.
            {"clip_id": "nested_clip", "thumb_file": f"sub/{nested_leaf}"},
            # 6b. Bare name whose blob only exists inside sub/ (not at root).
            {"clip_id": "nested_bare", "thumb_file": nested_bare_leaf},
            # 6c. Parent traversal path.
            {"clip_id": "traverse_clip", "thumb_file": f"../{good_name}"},
            # 7. Incoming thumb_path with no thumb_file at all.
            {"clip_id": "incoming_only", "thumb_path": str(decoy_file)},
        ],
    }

    cache = tmp_path / "reader_cache"
    thumbnails.attach_local(status, cache, remote=str(bare))

    posts_by_id = {r["clip_id"]: r for r in status["posts"]}
    stored_by_id = {r["clip_id"]: r for r in status["stored_clips"]}

    # Good neighbor 1: valid red JPEG served from cache, NOT from decoy_file.
    good_path = Path(posts_by_id["good_clip"]["thumb_path"])
    assert good_path.resolve() != decoy_file.resolve()
    assert cache.resolve() in good_path.resolve().parents
    good_info = _inspect_jpeg(good_path)
    _assert_th1_jpeg(good_info)
    assert good_info["sha16"] == good_h
    assert good_info["rgb_mean"][0] > good_info["rgb_mean"][2] + 50

    # Good neighbor 2: exact 40,000-byte JPEG accepted.
    exact_path = Path(posts_by_id["exact_40k"]["thumb_path"])
    assert exact_path.is_file()
    exact_info = _inspect_jpeg(exact_path)
    assert exact_info["bytes"] == 40_000
    assert exact_info["size"] == TH_SIZE

    # All bad rows must be refused (no thumb_path served).
    for cid in ("wrong_owner", "tampered", "wrong_size", "too_large", "symlink_clip"):
        assert not posts_by_id[cid].get("thumb_path"), f"reader must refuse {cid}"
    for cid in ("nested_clip", "nested_bare", "traverse_clip", "incoming_only"):
        assert not stored_by_id[cid].get("thumb_path"), f"reader must refuse {cid}"

    # Branch must never be checked out: no symlinks, no sub/ dir, no bad blobs materialized in cache.
    for item in cache.rglob("*"):
        assert not item.is_symlink(), f"branch symlink materialized in cache: {item}"
        assert item.name not in {
            too_large_name,
            wrong_size_name,
            tampered_name,
            symlink_name,
            nested_leaf,
            nested_bare_leaf,
        }


def test_th4_cached_read_works_with_remote_gone_and_zero_fetches(
    tmp_path: Path, video_bank: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, repo = _init_git_pair(tmp_path)
    home = tmp_path / "pc_home"
    db = _make_db(
        tmp_path / "bot.db",
        [
            ("clip_red", str(video_bank["red"])),
            ("clip_blue", str(video_bank["blue"])),
        ],
    )
    status: dict[str, Any] = {
        "posts": [{"clip_id": "clip_red", "posted_at": "2026-12-29T12:00:00Z"}],
        "stored_clips": [{"clip_id": "clip_blue", "made_at": "2026-12-29T11:00:00Z"}],
    }

    assert thumbnail_publish.publish(home, db, repo, status) is True
    thumbnails.attach_published(status, home, byte_budget=4096)

    cache = tmp_path / "reader_cache"
    first_read = copy.deepcopy(status)
    thumbnails.attach_local(first_read, cache, remote=str(bare))
    red_path_1 = Path(first_read["posts"][0]["thumb_path"])
    blue_path_1 = Path(first_read["stored_clips"][0]["thumb_path"])
    assert red_path_1.is_file() and blue_path_1.is_file()

    # Remove the remote completely.
    _rmtree(bare)
    assert not bare.exists()

    # Spy on subprocess launches to verify zero thumbnail fetches on full cache hit.
    spawned: list[str] = []
    real_run = subprocess.run
    real_popen = subprocess.Popen

    def _spy_run(*a, **k):
        spawned.append(repr(a[:1]))
        return real_run(*a, **k)

    def _spy_popen(*a, **k):
        spawned.append(repr(a[:1]))
        return real_popen(*a, **k)

    monkeypatch.setattr(subprocess, "run", _spy_run)
    monkeypatch.setattr(subprocess, "Popen", _spy_popen)

    second_read = copy.deepcopy(status)
    thumbnails.attach_local(second_read, cache, remote=str(bare))

    assert spawned == [], f"TH4 requires zero thumbnail fetches on full cache hit, got {spawned}"
    red_path_2 = Path(second_read["posts"][0]["thumb_path"])
    blue_path_2 = Path(second_read["stored_clips"][0]["thumb_path"])
    assert red_path_2.is_file() and blue_path_2.is_file()
    _assert_th1_jpeg(_inspect_jpeg(red_path_2))
    _assert_th1_jpeg(_inspect_jpeg(blue_path_2))

    # Corrupting a cached JPEG on disk must cause the reader to refuse it rather than serve altered bytes.
    raw_red = bytearray(red_path_2.read_bytes())
    raw_red[-1] ^= 0xFF
    red_path_2.write_bytes(bytes(raw_red))
    third_read = copy.deepcopy(status)
    thumbnails.attach_local(third_read, cache, remote=str(bare))
    assert not third_read["posts"][0].get("thumb_path"), "reader must refuse altered cached bytes"
    assert Path(third_read["stored_clips"][0]["thumb_path"]).is_file()


def test_th4_saved_cache_wrong_clip_bytes_refused_and_recovers(tmp_path: Path) -> None:
    """Saved cache file holding another clip's real valid 270x480 JPEG under this clip's name:
    user must never see the other clip's picture, and sees the right picture again once remote is reachable."""
    bare, _ = _init_git_pair(tmp_path)
    red_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(245, 70, 70), bottom_rgb=(85, 10, 10))
    blue_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 120, 245), bottom_rgb=(10, 20, 90))
    red_h = hashlib.sha256(red_bytes).hexdigest()[:16]
    red_name = f"clip_red.{red_h}.jpg"

    _commit_custom_pc_thumbs(bare, root_entries=[("100644", red_name, red_bytes)])

    cache = tmp_path / "reader_cache"
    cache.mkdir()
    # Plant another clip's real, valid 270x480 blue JPEG under clip_red's advertised name.
    (cache / red_name).write_bytes(blue_bytes)

    missing_remote = tmp_path / "gone.git"
    offline_status: dict[str, Any] = {
        "posts": [{"clip_id": "clip_red", "thumb_file": red_name}],
        "stored_clips": [],
    }
    thumbnails.attach_local(offline_status, cache, remote=str(missing_remote))
    # User sees no picture when source is unreachable, never the blue picture of another clip.
    assert not offline_status["posts"][0].get("thumb_path"), (
        "reader must never serve another clip's valid JPEG saved under this clip's name"
    )

    # Once remote is reachable, reader recovers and user sees clip_red's true red picture.
    online_status: dict[str, Any] = {
        "posts": [{"clip_id": "clip_red", "thumb_file": red_name}],
        "stored_clips": [],
    }
    thumbnails.attach_local(online_status, cache, remote=str(bare))
    tpath = Path(online_status["posts"][0]["thumb_path"])
    assert tpath.is_file() and not tpath.is_symlink()
    info = _inspect_jpeg(tpath)
    _assert_th1_jpeg(info)
    assert info["sha16"] == red_h
    assert info["rgb_mean"][0] > info["rgb_mean"][2] + 50, (
        f"expected red clip picture after recovery, got RGB={info['rgb_mean']}"
    )


def test_th4_saved_cache_damaged_and_cutoff_files_refused_and_recover(tmp_path: Path) -> None:
    """Damaged and cut-off (truncated) files saved in cache must never be served;
    when remote is reachable with valid pictures, user sees the right pictures again."""
    bare, _ = _init_git_pair(tmp_path)
    red_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(245, 70, 70), bottom_rgb=(85, 10, 10))
    blue_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 120, 245), bottom_rgb=(10, 20, 90))
    red_h = hashlib.sha256(red_bytes).hexdigest()[:16]
    blue_h = hashlib.sha256(blue_bytes).hexdigest()[:16]
    red_name = f"clip_dmg.{red_h}.jpg"
    blue_name = f"clip_cut.{blue_h}.jpg"

    damaged_bytes = _make_damaged_jpeg_bytes()
    damaged_h = hashlib.sha256(damaged_bytes).hexdigest()[:16]
    damaged_exact_name = f"clip_dmg_exact.{damaged_h}.jpg"

    cutoff_bytes = _make_cutoff_jpeg_bytes(TH_SIZE, seed_val=101)
    cutoff_h = hashlib.sha256(cutoff_bytes).hexdigest()[:16]
    cutoff_exact_name = f"clip_cut_exact.{cutoff_h}.jpg"

    _commit_custom_pc_thumbs(
        bare,
        root_entries=[
            ("100644", red_name, red_bytes),
            ("100644", blue_name, blue_bytes),
            ("100644", damaged_exact_name, damaged_bytes),
            ("100644", cutoff_exact_name, cutoff_bytes),
        ],
    )

    cache = tmp_path / "reader_cache"
    cache.mkdir()
    (cache / red_name).write_bytes(damaged_bytes)
    (cache / blue_name).write_bytes(cutoff_bytes)
    (cache / damaged_exact_name).write_bytes(damaged_bytes)
    (cache / cutoff_exact_name).write_bytes(cutoff_bytes)

    base_status: dict[str, Any] = {
        "posts": [
            {"clip_id": "clip_dmg", "thumb_file": red_name},
            {"clip_id": "clip_cut", "thumb_file": blue_name},
            {"clip_id": "clip_dmg_exact", "thumb_file": damaged_exact_name},
            {"clip_id": "clip_cut_exact", "thumb_file": cutoff_exact_name},
        ],
        "stored_clips": [],
    }

    # Offline: user sees no picture for any damaged or cut-off cached file.
    offline = copy.deepcopy(base_status)
    thumbnails.attach_local(offline, cache, remote=str(tmp_path / "gone.git"))
    for row in offline["posts"]:
        assert not row.get("thumb_path"), f"must refuse damaged/cut-off cached file for {row['clip_id']}"

    # Online: clips with valid remote pictures recover; matching-digest damaged/cut-off clips stay refused.
    online = copy.deepcopy(base_status)
    thumbnails.attach_local(online, cache, remote=str(bare))
    by_id = {r["clip_id"]: r for r in online["posts"]}

    red_info = _inspect_jpeg(Path(by_id["clip_dmg"]["thumb_path"]))
    _assert_th1_jpeg(red_info)
    assert red_info["sha16"] == red_h and red_info["rgb_mean"][0] > red_info["rgb_mean"][2] + 50

    blue_info = _inspect_jpeg(Path(by_id["clip_cut"]["thumb_path"]))
    _assert_th1_jpeg(blue_info)
    assert blue_info["sha16"] == blue_h and blue_info["rgb_mean"][2] > blue_info["rgb_mean"][0] + 50

    assert not by_id["clip_dmg_exact"].get("thumb_path"), "must refuse damaged JPEG even when digest matches"
    assert not by_id["clip_cut_exact"].get("thumb_path"), "must refuse cut-off JPEG even when digest matches"


def test_th4_saved_cache_replaced_after_earlier_good_read_recovers(tmp_path: Path) -> None:
    """When a cached file is overwritten after an earlier good read (with another clip's valid JPEG
    or with cut-off bytes), the user never sees the replacement and sees the right picture again
    when the source is reachable."""
    bare, _ = _init_git_pair(tmp_path)
    red_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(245, 70, 70), bottom_rgb=(85, 10, 10))
    blue_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 120, 245), bottom_rgb=(10, 20, 90))
    red_h = hashlib.sha256(red_bytes).hexdigest()[:16]
    blue_h = hashlib.sha256(blue_bytes).hexdigest()[:16]
    red_name = f"clip_red.{red_h}.jpg"
    blue_name = f"clip_blue.{blue_h}.jpg"

    _commit_custom_pc_thumbs(
        bare,
        root_entries=[
            ("100644", red_name, red_bytes),
            ("100644", blue_name, blue_bytes),
        ],
    )

    cache = tmp_path / "reader_cache"
    template: dict[str, Any] = {
        "posts": [
            {"clip_id": "clip_red", "thumb_file": red_name},
            {"clip_id": "clip_blue", "thumb_file": blue_name},
        ],
        "stored_clips": [],
    }

    # Earlier good read: both clips arrive with their true colors.
    first = copy.deepcopy(template)
    thumbnails.attach_local(first, cache, remote=str(bare))
    red_saved = Path(first["posts"][0]["thumb_path"])
    blue_saved = Path(first["posts"][1]["thumb_path"])
    assert _inspect_jpeg(red_saved)["rgb_mean"][0] > _inspect_jpeg(red_saved)["rgb_mean"][2] + 50
    assert _inspect_jpeg(blue_saved)["rgb_mean"][2] > _inspect_jpeg(blue_saved)["rgb_mean"][0] + 50

    # Replace cached files on disk after the good read.
    red_saved.write_bytes(blue_bytes)  # Another clip's valid 270x480 blue JPEG
    blue_saved.write_bytes(_make_cutoff_jpeg_bytes(TH_SIZE, seed_val=77))

    # With remote unreachable: user sees no picture for either clip (never blue on clip_red).
    offline = copy.deepcopy(template)
    thumbnails.attach_local(offline, cache, remote=str(tmp_path / "gone.git"))
    assert not offline["posts"][0].get("thumb_path")
    assert not offline["posts"][1].get("thumb_path")

    # With remote reachable: reader repairs both and user sees red for clip_red and blue for clip_blue.
    recovered = copy.deepcopy(template)
    thumbnails.attach_local(recovered, cache, remote=str(bare))
    rec_red = _inspect_jpeg(Path(recovered["posts"][0]["thumb_path"]))
    rec_blue = _inspect_jpeg(Path(recovered["posts"][1]["thumb_path"]))
    _assert_th1_jpeg(rec_red)
    _assert_th1_jpeg(rec_blue)
    assert rec_red["sha16"] == red_h and rec_red["rgb_mean"][0] > rec_red["rgb_mean"][2] + 50
    assert rec_blue["sha16"] == blue_h and rec_blue["rgb_mean"][2] > rec_blue["rgb_mean"][0] + 50


def test_th4_saved_cache_old_name_not_served_when_clip_has_new_name(tmp_path: Path) -> None:
    """A saved picture under an old advertised name is never shown once the clip has a new name;
    the user sees the new picture as soon as the source is reachable."""
    bare, _ = _init_git_pair(tmp_path)
    old_red = _make_jpeg_bytes(TH_SIZE, top_rgb=(245, 70, 70), bottom_rgb=(85, 10, 10))
    new_blue = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 120, 245), bottom_rgb=(10, 20, 90))
    old_h = hashlib.sha256(old_red).hexdigest()[:16]
    new_h = hashlib.sha256(new_blue).hexdigest()[:16]
    old_name = f"clip_evolve.{old_h}.jpg"
    new_name = f"clip_evolve.{new_h}.jpg"

    # Initial publish and good read of old red picture.
    _commit_custom_pc_thumbs(bare, root_entries=[("100644", old_name, old_red)])
    cache = tmp_path / "reader_cache"
    read_old: dict[str, Any] = {
        "posts": [{"clip_id": "clip_evolve", "thumb_file": old_name}],
        "stored_clips": [],
    }
    thumbnails.attach_local(read_old, cache, remote=str(bare))
    old_saved = Path(read_old["posts"][0]["thumb_path"])
    assert old_saved.is_file()
    assert _inspect_jpeg(old_saved)["sha16"] == old_h

    # Branch updates to new blue picture and status now advertises new_name.
    _commit_custom_pc_thumbs(bare, root_entries=[("100644", new_name, new_blue)])

    # Offline: user must see no picture, never the old red picture saved under old_name.
    offline_new: dict[str, Any] = {
        "posts": [{"clip_id": "clip_evolve", "thumb_file": new_name}],
        "stored_clips": [],
    }
    thumbnails.attach_local(offline_new, cache, remote=str(tmp_path / "gone.git"))
    assert not offline_new["posts"][0].get("thumb_path"), (
        "reader must not fall back to a saved picture under an old name"
    )

    # Online: user sees the new blue picture, not the old red picture.
    online_new: dict[str, Any] = {
        "posts": [{"clip_id": "clip_evolve", "thumb_file": new_name}],
        "stored_clips": [],
    }
    thumbnails.attach_local(online_new, cache, remote=str(bare))
    new_path = Path(online_new["posts"][0]["thumb_path"])
    assert new_path.name == new_name
    info = _inspect_jpeg(new_path)
    _assert_th1_jpeg(info)
    assert info["sha16"] == new_h
    assert info["rgb_mean"][2] > info["rgb_mean"][0] + 50


def test_th4_saved_cache_symlinks_refused_and_recover_without_touching_targets(tmp_path: Path) -> None:
    """Symlinks placed in the local cache under advertised names (pointing to another clip's JPEG,
    pointing to an external file with matching bytes, or dangling) must never be trusted as cached
    files; when remote is reachable, the reader serves real cached files without modifying targets."""
    bare, _ = _init_git_pair(tmp_path)
    red_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(245, 70, 70), bottom_rgb=(85, 10, 10))
    green_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 240, 70), bottom_rgb=(10, 80, 10))
    blue_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 120, 245), bottom_rgb=(10, 20, 90))
    red_h = hashlib.sha256(red_bytes).hexdigest()[:16]
    green_h = hashlib.sha256(green_bytes).hexdigest()[:16]
    blue_h = hashlib.sha256(blue_bytes).hexdigest()[:16]

    name_other = f"sym_other.{red_h}.jpg"
    name_match = f"sym_match.{green_h}.jpg"
    name_dangle = f"sym_dangle.{blue_h}.jpg"

    _commit_custom_pc_thumbs(
        bare,
        root_entries=[
            ("100644", name_other, red_bytes),
            ("100644", name_match, green_bytes),
            ("100644", name_dangle, blue_bytes),
        ],
    )

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_blue = outside / "other_clip.jpg"
    outside_blue.write_bytes(blue_bytes)
    outside_green = outside / "matching_external.jpg"
    outside_green.write_bytes(green_bytes)
    outside_missing = outside / "does_not_exist.jpg"

    cache = tmp_path / "reader_cache"
    cache.mkdir()
    (cache / name_other).symlink_to(outside_blue)
    (cache / name_match).symlink_to(outside_green)
    (cache / name_dangle).symlink_to(outside_missing)

    template: dict[str, Any] = {
        "posts": [
            {"clip_id": "sym_other", "thumb_file": name_other},
            {"clip_id": "sym_match", "thumb_file": name_match},
            {"clip_id": "sym_dangle", "thumb_file": name_dangle},
        ],
        "stored_clips": [],
    }

    # Offline: reader must refuse every symlink in the cache (even sym_match with matching bytes).
    offline = copy.deepcopy(template)
    thumbnails.attach_local(offline, cache, remote=str(tmp_path / "gone.git"))
    for row in offline["posts"]:
        assert not row.get("thumb_path"), f"reader must refuse cache symlink for {row['clip_id']}"

    # Online: reader recovers regular files in cache for all three without following/clobbering targets.
    online = copy.deepcopy(template)
    thumbnails.attach_local(online, cache, remote=str(bare))
    by_id = {r["clip_id"]: r for r in online["posts"]}

    for cid, expected_h, channel_idx in (
        ("sym_other", red_h, 0),
        ("sym_match", green_h, 1),
        ("sym_dangle", blue_h, 2),
    ):
        tpath = Path(by_id[cid]["thumb_path"])
        assert tpath.is_file() and not tpath.is_symlink(), f"recovered cache entry must be a regular file: {cid}"
        assert cache.resolve() in tpath.resolve().parents
        info = _inspect_jpeg(tpath)
        _assert_th1_jpeg(info)
        assert info["sha16"] == expected_h
        rgb = info["rgb_mean"]
        other_channels = [rgb[j] for j in range(3) if j != channel_idx]
        assert rgb[channel_idx] > max(other_channels) + 30

    # External symlink targets must remain untouched.
    assert outside_blue.read_bytes() == blue_bytes
    assert outside_green.read_bytes() == green_bytes
    assert not outside_missing.exists()


def test_th4_branch_blobs_wrong_clip_damaged_cutoff_and_symlink_refused_and_recover(
    tmp_path: Path,
) -> None:
    """From the pc-thumbs branch itself, refuse: another clip's valid 270x480 JPEG under this clip's
    name, a damaged file even with matching digest, a cut-off (truncated) 270x480 JPEG even with
    matching digest, and a symlink blob; still serve a good neighbor and recover once branch is fixed."""
    bare, _ = _init_git_pair(tmp_path)
    red_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(245, 70, 70), bottom_rgb=(85, 10, 10))
    green_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 240, 70), bottom_rgb=(10, 80, 10))
    blue_bytes = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 120, 245), bottom_rgb=(10, 20, 90))

    red_h = hashlib.sha256(red_bytes).hexdigest()[:16]
    green_h = hashlib.sha256(green_bytes).hexdigest()[:16]
    blue_h = hashlib.sha256(blue_bytes).hexdigest()[:16]

    damaged_bytes = _make_damaged_jpeg_bytes()
    damaged_h = hashlib.sha256(damaged_bytes).hexdigest()[:16]
    cutoff_bytes = _make_cutoff_jpeg_bytes(TH_SIZE, seed_val=202)
    cutoff_h = hashlib.sha256(cutoff_bytes).hexdigest()[:16]

    good_name = f"br_good.{green_h}.jpg"
    wrong_clip_name = f"br_wrong.{red_h}.jpg"
    damaged_name = f"br_damaged.{damaged_h}.jpg"
    cutoff_name = f"br_cutoff.{cutoff_h}.jpg"
    sym_name = f"br_sym.{blue_h}.jpg"

    _commit_custom_pc_thumbs(
        bare,
        root_entries=[
            ("100644", good_name, green_bytes),
            # Another clip's valid 270x480 blue JPEG stored under br_wrong's red-hash name.
            ("100644", wrong_clip_name, blue_bytes),
            # Damaged file whose digest matches its advertised name.
            ("100644", damaged_name, damaged_bytes),
            # Cut-off (truncated) 270x480 JPEG whose digest matches its advertised name.
            ("100644", cutoff_name, cutoff_bytes),
            # Symlink blob in the branch pointing to good_name.
            ("120000", sym_name, good_name.encode("utf-8")),
        ],
    )

    cache = tmp_path / "reader_cache"
    status_bad: dict[str, Any] = {
        "posts": [
            {"clip_id": "br_good", "thumb_file": good_name},
            {"clip_id": "br_wrong", "thumb_file": wrong_clip_name},
            {"clip_id": "br_damaged", "thumb_file": damaged_name},
            {"clip_id": "br_cutoff", "thumb_file": cutoff_name},
            {"clip_id": "br_sym", "thumb_file": sym_name},
        ],
        "stored_clips": [],
    }
    thumbnails.attach_local(status_bad, cache, remote=str(bare))
    by_id = {r["clip_id"]: r for r in status_bad["posts"]}

    # Good neighbor arrives with its green picture.
    good_info = _inspect_jpeg(Path(by_id["br_good"]["thumb_path"]))
    _assert_th1_jpeg(good_info)
    assert good_info["rgb_mean"][1] > good_info["rgb_mean"][0] + 50

    # Every bad branch blob is refused; user never sees another clip's picture or broken bytes.
    for cid in ("br_wrong", "br_damaged", "br_cutoff", "br_sym"):
        assert not by_id[cid].get("thumb_path"), f"branch reader must refuse {cid}"

    # Once the branch is repaired with the genuine blobs, user sees the right pictures again.
    _commit_custom_pc_thumbs(
        bare,
        root_entries=[
            ("100644", good_name, green_bytes),
            ("100644", wrong_clip_name, red_bytes),
            ("100644", sym_name, blue_bytes),
        ],
    )
    status_fixed: dict[str, Any] = {
        "posts": [
            {"clip_id": "br_wrong", "thumb_file": wrong_clip_name},
            {"clip_id": "br_sym", "thumb_file": sym_name},
        ],
        "stored_clips": [],
    }
    thumbnails.attach_local(status_fixed, cache, remote=str(bare))
    fixed_red = _inspect_jpeg(Path(status_fixed["posts"][0]["thumb_path"]))
    fixed_blue = _inspect_jpeg(Path(status_fixed["posts"][1]["thumb_path"]))
    _assert_th1_jpeg(fixed_red)
    _assert_th1_jpeg(fixed_blue)
    assert fixed_red["sha16"] == red_h and fixed_red["rgb_mean"][0] > fixed_red["rgb_mean"][2] + 50
    assert fixed_blue["sha16"] == blue_h and fixed_blue["rgb_mean"][2] > fixed_blue["rgb_mean"][0] + 50


# ---------------------------------------------------------------------------
# Fixed-seed Hypothesis property tests (TH1, TH3, TH4).
# ---------------------------------------------------------------------------

_VALID_CLIP_ID = st.from_regex(r"[A-Za-z0-9_-]{1,32}", fullmatch=True)
_INVALID_CLIP_ID = st.sampled_from(
    ["", "bad/id", "../escape", "has space", "dot.name", "a" * 81, "semi;colon"]
)


@seed(2026122901)
@HYP_VIDEO
@given(
    valid_ids=st.lists(_VALID_CLIP_ID, min_size=1, max_size=2, unique=True),
    bad_id=st.one_of(st.none(), _INVALID_CLIP_ID),
)
def test_property_TH1_clip_identity_and_retention(
    tmp_path: Path,
    video_bank: dict[str, Path],
    valid_ids: list[str],
    bad_id: str | None,
) -> None:
    case_dir = tmp_path / f"th1_{abs(hash((tuple(valid_ids), bad_id))) % 10_000_000}"
    if case_dir.exists():
        _rmtree(case_dir)
    case_dir.mkdir(parents=True)

    bare, repo = _init_git_pair(case_dir)
    home = case_dir / "home"
    vids_dir = case_dir / "vids"
    vids_dir.mkdir()

    db_rows: list[tuple[str, str]] = []
    posts: list[dict[str, Any]] = []
    src_keys = ("red", "blue")
    copied_paths: list[Path] = []
    for idx, cid in enumerate(valid_ids):
        dst = vids_dir / f"v_{idx}.mp4"
        shutil.copy2(video_bank[src_keys[idx % len(src_keys)]], dst)
        copied_paths.append(dst)
        db_rows.append((cid, str(dst)))
        posts.append({"clip_id": cid, "posted_at": f"2026-12-29T12:{idx:02d}:00Z"})

    if bad_id is not None:
        db_rows.append((bad_id, str(video_bank["green"])))
        posts.append({"clip_id": bad_id, "posted_at": "2026-12-29T11:00:00Z"})

    db = _make_db(case_dir / "bot.db", db_rows)
    status: dict[str, Any] = {"posts": posts, "stored_clips": []}

    assert thumbnail_publish.publish(home, db, repo, status) is True

    # Delete source videos; every valid clip picture must survive and satisfy TH1.
    for p in copied_paths:
        p.unlink()

    for cid in valid_ids:
        jpg = home / "thumbs" / f"{cid}.jpg"
        assert jpg.is_file()
        _assert_th1_jpeg(_inspect_jpeg(jpg))

    thumbnails.attach_published(status, home, byte_budget=8192)
    for row in status["posts"]:
        if row["clip_id"] in valid_ids:
            m = TH_NAME_RE.match(row.get("thumb_file", ""))
            assert m is not None and m.group(1) == row["clip_id"]
        else:
            assert "thumb_file" not in row


@pytest.fixture(scope="module")
def published_th3_home(
    tmp_path_factory: pytest.TempPathFactory, video_bank: dict[str, Path]
) -> tuple[Path, dict[str, str]]:
    """Publish a small pool of real clips once so TH3 property tests run quickly."""
    root = tmp_path_factory.mktemp("th3_prop_home")
    bare, repo = _init_git_pair(root)
    home = root / "home"
    pool = [
        ("p_alpha", video_bank["red"]),
        ("p_beta-2", video_bank["green"]),
        ("p_gamma_3", video_bank["blue"]),
        ("p_delta", video_bank["red"]),
    ]
    db = _make_db(root / "bot.db", [(cid, str(v)) for cid, v in pool])
    status: dict[str, Any] = {
        "posts": [
            {"clip_id": cid, "posted_at": f"2026-12-29T12:{i:02d}:00Z"}
            for i, (cid, _) in enumerate(pool)
        ],
        "stored_clips": [],
    }
    assert thumbnail_publish.publish(home, db, repo, status) is True
    expected_names: dict[str, str] = {}
    for cid, _ in pool:
        info = _inspect_jpeg(home / "thumbs" / f"{cid}.jpg")
        expected_names[cid] = f"{cid}.{info['sha16']}.jpg"
    return home, expected_names


@seed(2026122903)
@HYP_FAST
@given(
    post_ids=st.lists(
        st.one_of(
            st.sampled_from(["p_alpha", "p_beta-2", "p_gamma_3", "p_delta", "unlisted_clip"]),
            _INVALID_CLIP_ID,
        ),
        max_size=6,
    ),
    stored_ids=st.lists(
        st.one_of(
            st.sampled_from(["p_alpha", "p_beta-2", "p_gamma_3", "p_delta", "other_missing"]),
            _INVALID_CLIP_ID,
        ),
        max_size=4,
    ),
    byte_budget=st.one_of(
        st.integers(min_value=-10, max_value=120),
        st.integers(min_value=121, max_value=600),
    ),
)
def test_property_TH3_status_names_and_byte_budget(
    published_th3_home: tuple[Path, dict[str, str]],
    post_ids: list[str],
    stored_ids: list[str],
    byte_budget: int,
) -> None:
    home, expected_names = published_th3_home
    status: dict[str, Any] = {
        "posts": [
            {"clip_id": cid, "posted_at": f"2026-12-29T12:{i:02d}:00Z"}
            for i, cid in enumerate(post_ids)
        ],
        "stored_clips": [
            {"clip_id": cid, "made_at": f"2026-12-29T11:{i:02d}:00Z"}
            for i, cid in enumerate(stored_ids)
        ],
    }
    before_bytes = _status_json_bytes(status)
    thumbnails.attach_published(status, home, byte_budget=byte_budget)
    after_bytes = _status_json_bytes(status)

    assert after_bytes - before_bytes <= max(0, byte_budget)
    encoded = appdata.encode(status)
    assert str(home) not in encoded
    assert "thumb_path" not in encoded

    for row in [*status["posts"], *status["stored_clips"]]:
        cid = row["clip_id"]
        if "thumb_file" in row:
            assert cid in expected_names, f"unexpected thumb_file on unpublished/invalid clip {cid!r}"
            assert row["thumb_file"] == expected_names[cid]
            assert TH_NAME_RE.match(row["thumb_file"])


@pytest.fixture(scope="module")
def th4_adversarial_remote(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, dict[str, str], dict[str, str]]:
    """Build one local bare remote with both valid and adversarial entries for TH4 property tests."""
    root = tmp_path_factory.mktemp("th4_prop_remote")
    bare, _ = _init_git_pair(root)

    valid_a = _make_jpeg_bytes(TH_SIZE, top_rgb=(240, 70, 70), bottom_rgb=(80, 10, 10))
    valid_a_h = hashlib.sha256(valid_a).hexdigest()[:16]
    valid_b = _make_jpeg_bytes(TH_SIZE, top_rgb=(70, 110, 240), bottom_rgb=(10, 20, 85))
    valid_b_h = hashlib.sha256(valid_b).hexdigest()[:16]
    bad_size = _make_jpeg_bytes((200, 300))
    bad_size_h = hashlib.sha256(bad_size).hexdigest()[:16]
    bad_big = _make_jpeg_bytes(TH_SIZE, exact_bytes=40_001)
    bad_big_h = hashlib.sha256(bad_big).hexdigest()[:16]
    bad_hash_name = f"bad_digest.{('0' if valid_a_h[0] != '0' else '1') + valid_a_h[1:]}.jpg"

    valid_names = {
        "valid_a": f"valid_a.{valid_a_h}.jpg",
        "valid_b": f"valid_b.{valid_b_h}.jpg",
    }
    bad_names = {
        "bad_size": f"bad_size.{bad_size_h}.jpg",
        "bad_big": f"bad_big.{bad_big_h}.jpg",
        "bad_digest": bad_hash_name,
        "bad_sym": f"bad_sym.{valid_a_h}.jpg",
        "bad_nested_slash": f"sub/bad_nested.{valid_b_h}.jpg",
        "bad_nested_bare": f"bad_nested.{valid_b_h}.jpg",
    }

    _commit_custom_pc_thumbs(
        bare,
        root_entries=[
            ("100644", valid_names["valid_a"], valid_a),
            ("100644", valid_names["valid_b"], valid_b),
            ("100644", bad_names["bad_size"], bad_size),
            ("100644", bad_names["bad_big"], bad_big),
            ("100644", bad_names["bad_digest"], valid_a),
            ("120000", bad_names["bad_sym"], valid_names["valid_a"].encode("utf-8")),
        ],
        subtrees={
            "sub": [("100644", f"bad_nested.{valid_b_h}.jpg", valid_b)],
        },
    )
    return bare, valid_names, bad_names


@seed(2026122904)
@HYP_FAST
@given(
    bad_rows=st.lists(
        st.tuples(
            st.sampled_from(
                ["valid_a", "valid_b", "bad_size", "bad_big", "bad_digest", "bad_sym", "bad_nested", "other"]
            ),
            st.one_of(
                st.none(),
                st.sampled_from(
                    [
                        "wrong_owner",
                        "bad_size",
                        "bad_big",
                        "bad_digest",
                        "bad_sym",
                        "bad_nested_slash",
                        "bad_nested_bare",
                        "../valid_a",
                        "UPPER_HEX",
                        "not_a_string",
                    ]
                ),
            ),
            st.booleans(),
        ),
        max_size=6,
    ),
    include_good=st.sampled_from(["valid_a", "valid_b"]),
)
def test_property_TH4_reader_trust_rejects_bad_and_keeps_good(
    tmp_path: Path,
    th4_adversarial_remote: tuple[Path, dict[str, str], dict[str, str]],
    bad_rows: list[tuple[str, str | None, bool]],
    include_good: str,
) -> None:
    bare, valid_names, bad_names = th4_adversarial_remote
    cache = tmp_path / "th4_prop_cache"
    decoy = tmp_path / "injected_decoy.jpg"
    if not decoy.exists():
        decoy.write_bytes(b"not-trusted")

    posts: list[dict[str, Any]] = [
        {"clip_id": include_good, "thumb_file": valid_names[include_good], "thumb_path": str(decoy)},
    ]
    for cid, kind, inject_path in bad_rows:
        row: dict[str, Any] = {"clip_id": cid}
        if kind == "wrong_owner":
            other = "valid_b" if cid != "valid_b" else "valid_a"
            row["thumb_file"] = valid_names[other]
        elif kind in bad_names:
            row["thumb_file"] = bad_names[kind]
        elif kind == "../valid_a":
            row["thumb_file"] = f"../{valid_names['valid_a']}"
        elif kind == "UPPER_HEX":
            row["thumb_file"] = f"{cid}.0123456789ABCDEF.jpg"
        elif kind == "not_a_string":
            row["thumb_file"] = 12345
        if inject_path:
            row["thumb_path"] = str(decoy)
        posts.append(row)

    status: dict[str, Any] = {"posts": posts, "stored_clips": []}
    thumbnails.attach_local(status, cache, remote=str(bare))

    # The genuine good row must always succeed and never keep the injected decoy path.
    good_row = status["posts"][0]
    good_p = Path(good_row["thumb_path"])
    assert good_p.resolve() != decoy.resolve()
    assert cache.resolve() in good_p.resolve().parents
    good_info = _inspect_jpeg(good_p)
    assert good_info["size"] == TH_SIZE
    assert 0 < good_info["bytes"] <= TH_MAX_BYTES
    assert good_row["thumb_file"] == f"{include_good}.{good_info['sha16']}.jpg"

    # Every adversarial row must be refused and never retain an injected thumb_path.
    for row in status["posts"][1:]:
        assert not row.get("thumb_path"), f"TH4 violation: served thumb_path for adversarial row {row!r}"
