"""Short video files do not use up a Google Drive folder walk (ROUND-SPEC.md section 3).

Written strictly from ROUND-SPEC.md (section 3 and live case) and existing fetch test helpers,
without reading anything under autoclip/src. No real network: sockets are blocked, every HTTP
request goes through fetch.HTTP_CLIENT_FACTORY with httpx.MockTransport, and every subprocess
other than ffprobe/ffmpeg is blocked. Test videos are real tiny MP4 files generated once per
module by ffmpeg with exact durations, given unique SHA-256 digests via a trailing ISO BMFF
`free` box so each file is distinct without repeated ffmpeg runs.
"""
from __future__ import annotations

import shutil
import struct
from pathlib import Path

import httpx
import pytest

from autoclip import fetch
from conftest import make_campaign
from test_fetch_drive_subfolders import (
    DriveWorld, EMPTY_FOLDER_PAGE, ROOT_ID, ROOT_URL, cd_for, folder_response,
)
from test_fetch_short_sources import (  # noqa: F401  (re-exported autouse guards fixture is intentional)
    _REAL_RUN, guards, short_events,
)


def unique_mp4(base: bytes, tag: str) -> bytes:
    """Append a valid trailing ISO BMFF 'free' box so every file has a distinct SHA-256 and exact duration."""
    payload = tag.encode("utf-8")
    return base + struct.pack(">I4s", 8 + len(payload), b"free") + payload


def mp4_response(name: str, data: bytes) -> httpx.Response:
    return httpx.Response(
        200,
        content=data,
        headers={"Content-Type": "video/mp4", "Content-Disposition": cd_for(name)},
    )


@pytest.fixture(scope="module")
def samples(tmp_path_factory) -> dict[str, bytes]:
    """Generate tiny valid MP4 files with exact durations using ffmpeg once per module."""
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg must be installed to generate exact-duration MP4 fixtures"
    d = tmp_path_factory.mktemp("walk_on_samples")
    specs = [
        ("4.0s", "v_4s.mp4", "4", "2"),
        ("5.4s", "v_5_4s.mp4", "5.4", "5"),
        ("7.9s", "v_7_9s.mp4", "7.9", "10"),
        ("8.0s", "v_8s.mp4", "8", "10"),
        ("12.0s", "v_12s.mp4", "12", "2"),
        ("60.0s", "v_60s.mp4", "60", "1"),
    ]
    out: dict[str, bytes] = {}
    for key, fname, dur, fps in specs:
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
                f"color=c=black:s=16x16:r={fps}:d={dur}",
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


@pytest.fixture
def world(monkeypatch):
    return DriveWorld(monkeypatch)


@pytest.fixture
def dest(tmp_path):
    d = tmp_path / "dest"
    d.mkdir()
    return d


def populate_folder(
    world: DriveWorld,
    folder_id: str,
    file_specs: list[tuple[str, str, bytes]],
    *,
    subfolders: list[tuple[str, str]] | None = None,
) -> None:
    entries: list[tuple[str, str, str]] = [("file", fid, name) for fid, name, _ in file_specs]
    if subfolders:
        entries.extend(("folder", sid, sname) for sid, sname in subfolders)
    world.folders[folder_id] = folder_response(entries)
    for fid, name, data in file_specs:
        world.files[fid] = mp4_response(name, unique_mp4(data, f"{folder_id}:{fid}"))


# ==========================================================================================================
# Constants
# ==========================================================================================================
def test_control_existing_folder_walk_constants_unchanged():
    assert fetch.MAX_FOLDER_ITEMS == 10
    assert fetch.MIN_SOURCE_SECONDS == 8


def test_short_skip_max_constant_is_30():
    assert getattr(fetch, "SHORT_SKIP_MAX", None) == 30


# ==========================================================================================================
# Short files do not count toward MAX_FOLDER_ITEMS and walk continues
# ==========================================================================================================
def test_short_files_in_same_folder_do_not_consume_max_folder_items(make_env, world, samples):
    env = make_env()
    env.seed.campaign(make_campaign(id="cr-flat-mix", source_footage_urls=[ROOT_URL]))

    short_files = [(f"sh_{i:02d}", f"a_short_{i:02d}.mp4", samples["4.0s"]) for i in range(10)]
    long_files = [(f"lg_{i:02d}", f"b_long_{i:02d}.mp4", samples["12.0s"]) for i in range(12)]
    populate_folder(world, ROOT_ID, short_files + long_files)

    sources = fetch.run(env.conn, env.cfg, "cr-flat-mix")

    names = [Path(s.path).name for s in sources]
    assert len(sources) == fetch.MAX_FOLDER_ITEMS == 10
    assert names == [f"b_long_{i:02d}.mp4" for i in range(10)]
    assert "lg_10" not in world.downloaded_files() and "lg_11" not in world.downloaded_files()

    dest_dir = Path(sources[0].path).parent
    for i in range(10):
        assert not (dest_dir / f"a_short_{i:02d}.mp4").exists(), "short file must be deleted right away"
    ev = short_events(env)
    assert len(ev) == 10, f"expected 10 'source too short' events, got {len(ev)}"
    assert {r["name"] for r in ev} == {f"a_short_{i:02d}.mp4" for i in range(10)}
    assert all(float(r["seconds"]) == pytest.approx(4.0, abs=0.35) for r in ev)


def test_short_files_in_first_subfolder_do_not_stop_walk_into_later_subfolders(make_env, world, samples):
    env = make_env()
    env.seed.campaign(make_campaign(id="cr-sub-walk", title="Creator Footage", source_footage_urls=[ROOT_URL]))

    world.folders[ROOT_ID] = folder_response([
        ("folder", "sub_promos", "Folder A"),
        ("folder", "sub_real", "Folder B"),
    ])
    populate_folder(
        world,
        "sub_promos",
        [(f"p_{i:02d}", f"promo_{i:02d}.mp4", samples["5.4s"]) for i in range(10)],
    )
    populate_folder(
        world,
        "sub_real",
        [(f"g_{i:02d}", f"game_{i:02d}.mp4", samples["12.0s"]) for i in range(10)],
    )

    sources = fetch.run(env.conn, env.cfg, "cr-sub-walk")

    assert world.listed_folders() == [ROOT_ID, "sub_promos", "sub_real"]
    assert sorted(Path(s.path).name for s in sources) == [f"game_{i:02d}.mp4" for i in range(10)]
    dest_dir = Path(sources[0].path).parent
    for i in range(10):
        assert not (dest_dir / f"promo_{i:02d}.mp4").exists()
    ev = short_events(env)
    assert len(ev) == 10
    assert all(float(r["seconds"]) == pytest.approx(5.4, abs=0.35) for r in ev)


# ==========================================================================================================
# Expected live case (ROUND-SPEC.md section 3)
# ==========================================================================================================
def test_live_case_1_3_short_promos_dropped_then_1_4_and_october_gameplay_kept(make_env, world, samples):
    """Live case: '1.3 (Graphics Update)' has 10 files of 4 s, '1.4 Update' has 6 files of 60 s,
    'New Gameplay (October 2026)' has 19 files of 60 s, campaign title contains '1.3'."""
    env = make_env()
    env.seed.campaign(make_campaign(
        id="cr-live-13",
        title="OneState 1.3 Release",
        source_footage_urls=[ROOT_URL],
    ))

    # Listing order puts 1.4 and October first; title-token ordering must still enter 1.3 first
    world.folders[ROOT_ID] = folder_response([
        ("folder", "f_14", "1.4 Update"),
        ("folder", "f_oct", "New Gameplay (October 2026)"),
        ("folder", "f_13", "1.3 (Graphics Update)"),
    ])
    populate_folder(
        world,
        "f_13",
        [(f"s13_{i:02d}", f"promo_13_{i:02d}.mp4", samples["4.0s"]) for i in range(10)],
    )
    populate_folder(
        world,
        "f_14",
        [(f"g14_{i:02d}", f"update14_{i:02d}.mp4", samples["60.0s"]) for i in range(6)],
    )
    populate_folder(
        world,
        "f_oct",
        [(f"goct_{i:02d}", f"oct_game_{i:02d}.mp4", samples["60.0s"]) for i in range(19)],
    )

    sources = fetch.run(env.conn, env.cfg, "cr-live-13")

    assert world.listed_folders() == [ROOT_ID, "f_13", "f_14", "f_oct"]
    assert len(sources) == fetch.MAX_FOLDER_ITEMS == 10

    kept_names = [Path(s.path).name for s in sources]
    expected_14 = [f"update14_{i:02d}.mp4" for i in range(6)]
    expected_oct = [f"oct_game_{i:02d}.mp4" for i in range(4)]
    assert kept_names == expected_14 + expected_oct

    # Walk stops at 10 kept usable files and does not download the remaining 15 October files
    downloaded = world.downloaded_files()
    assert len(downloaded) == 20  # 10 dropped from 1.3 + 6 from 1.4 + 4 from October
    assert "goct_04" not in downloaded

    # Short files deleted on disk and logged once each; campaign has 10 DB sources
    dest_dir = Path(sources[0].path).parent
    for i in range(10):
        assert not (dest_dir / f"promo_13_{i:02d}.mp4").exists()
    db_rows = env.rows("SELECT path FROM sources WHERE campaign_id='cr-live-13'")
    assert len(db_rows) == 10
    assert all(Path(r[0]).exists() for r in db_rows)

    ev = short_events(env)
    assert len(ev) == 10
    assert {r["name"] for r in ev} == {f"promo_13_{i:02d}.mp4" for i in range(10)}
    assert all(float(r["seconds"]) == pytest.approx(4.0, abs=0.35) for r in ev)


# ==========================================================================================================
# SHORT_SKIP_MAX (30) cap
# ==========================================================================================================
def test_walk_stops_after_30_short_files_and_raises_shorter_than_when_none_kept(world, dest, samples):
    short_files = [(f"sh_{i:02d}", f"a_short_{i:02d}.mp4", samples["4.0s"]) for i in range(38)]
    long_files = [(f"lg_{i:02d}", f"z_long_{i:02d}.mp4", samples["12.0s"]) for i in range(4)]
    populate_folder(world, ROOT_ID, short_files + long_files)

    with pytest.raises(RuntimeError) as info:
        fetch.default_downloader(ROOT_URL, dest)

    assert "shorter than" in str(info.value).lower(), f"unexpected error: {info.value!s}"
    assert len(world.downloaded_files()) == fetch.SHORT_SKIP_MAX == 30
    assert "sh_30" not in world.downloaded_files()
    assert "lg_00" not in world.downloaded_files()
    assert list(dest.iterdir()) == [], "all dropped short files must be deleted from disk"


def test_walk_stops_after_30_short_files_and_returns_previously_kept_files(make_env, world, samples):
    env = make_env()
    env.seed.campaign(make_campaign(id="cr-cap-partial", source_footage_urls=[ROOT_URL]))

    early_long = [(f"early_{i:02d}", f"a_keep_{i:02d}.mp4", samples["12.0s"]) for i in range(2)]
    many_short = [(f"sh_{i:02d}", f"b_short_{i:02d}.mp4", samples["4.0s"]) for i in range(35)]
    late_long = [(f"late_{i:02d}", f"c_late_{i:02d}.mp4", samples["12.0s"]) for i in range(4)]
    populate_folder(world, ROOT_ID, early_long + many_short + late_long)

    sources = fetch.run(env.conn, env.cfg, "cr-cap-partial")

    assert [Path(s.path).name for s in sources] == ["a_keep_00.mp4", "a_keep_01.mp4"]
    assert len(world.downloaded_files()) == 2 + 30
    assert "sh_30" not in world.downloaded_files()
    assert "late_00" not in world.downloaded_files()
    assert len(short_events(env)) == 30


def test_29_short_files_still_allow_the_walk_to_keep_following_long_files(world, dest, samples):
    short_files = [(f"sh_{i:02d}", f"a_short_{i:02d}.mp4", samples["4.0s"]) for i in range(29)]
    long_files = [(f"lg_{i:02d}", f"z_long_{i:02d}.mp4", samples["12.0s"]) for i in range(3)]
    populate_folder(world, ROOT_ID, short_files + long_files)

    out = fetch.default_downloader(ROOT_URL, dest)

    assert [Path(p).name for p in out] == ["z_long_00.mp4", "z_long_01.mp4", "z_long_02.mp4"]
    assert len(world.downloaded_files()) == 29 + 3


def test_short_skip_cap_is_per_linked_folder(make_env, world, samples):
    second_id = "1SeCoNdFoLdEr_SubTest002"
    second_url = f"https://drive.google.com/drive/folders/{second_id}"

    env = make_env()
    env.seed.campaign(make_campaign(
        id="cr-two-links",
        source_footage_urls=[ROOT_URL, second_url],
    ))

    # First linked folder burns all 30 short skips
    populate_folder(
        world,
        ROOT_ID,
        [(f"f1_sh_{i:02d}", f"s1_{i:02d}.mp4", samples["4.0s"]) for i in range(35)],
    )
    # Second linked folder has its own fresh 30-skip budget
    populate_folder(
        world,
        second_id,
        [
            ("f2_sh_00", "a_s2_00.mp4", samples["4.0s"]),
            ("f2_sh_01", "a_s2_01.mp4", samples["4.0s"]),
            ("f2_lg_00", "b_keep_00.mp4", samples["12.0s"]),
            ("f2_lg_01", "b_keep_01.mp4", samples["12.0s"]),
        ],
    )

    sources = fetch.run(env.conn, env.cfg, "cr-two-links")

    assert [Path(s.path).name for s in sources] == ["b_keep_00.mp4", "b_keep_01.mp4"]
    assert len(short_events(env)) == 32


# ==========================================================================================================
# All-short folder error
# ==========================================================================================================
def test_all_files_too_short_across_subfolders_raises_runtime_error_mentioning_shorter_than(
    world, dest, samples
):
    world.folders[ROOT_ID] = folder_response([
        ("folder", "sub1", "Part 1"),
        ("folder", "sub2", "Part 2"),
    ])
    populate_folder(
        world,
        "sub1",
        [("s1", "card_1.mp4", samples["4.0s"]), ("s2", "card_2.mp4", samples["5.4s"])],
    )
    populate_folder(
        world,
        "sub2",
        [("s3", "card_3.mp4", samples["7.9s"])],
    )

    with pytest.raises(RuntimeError) as info:
        fetch.default_downloader(ROOT_URL, dest)

    assert "shorter than" in str(info.value).lower(), f"expected 'shorter than' in error: {info.value!s}"
    assert world.listed_folders() == [ROOT_ID, "sub1", "sub2"]
    assert list(dest.iterdir()) == []


# ==========================================================================================================
# Existing limits and controls stay unchanged
# ==========================================================================================================
def test_exact_8_second_videos_are_kept_and_count_toward_max_folder_items(make_env, world, samples):
    env = make_env()
    env.seed.campaign(make_campaign(id="cr-boundary-8s", source_footage_urls=[ROOT_URL]))

    short_files = [(f"sh_{i:02d}", f"a_under_{i:02d}.mp4", samples["7.9s"]) for i in range(4)]
    exact_files = [(f"ex_{i:02d}", f"b_exact_{i:02d}.mp4", samples["8.0s"]) for i in range(12)]
    populate_folder(world, ROOT_ID, short_files + exact_files)

    sources = fetch.run(env.conn, env.cfg, "cr-boundary-8s")

    assert [Path(s.path).name for s in sources] == [f"b_exact_{i:02d}.mp4" for i in range(10)]
    assert "ex_10" not in world.downloaded_files()
    assert len(short_events(env)) == 4


def test_unreadable_duration_files_are_still_kept_and_count_toward_max_folder_items(world, dest, samples):
    short_files = [(f"sh_{i:02d}", f"a_short_{i:02d}.mp4", samples["4.0s"]) for i in range(4)]
    unreadable_files = [
        (f"ur_{i:02d}", f"b_raw_{i:02d}.mp4", samples["unreadable"] + f"-{i}".encode())
        for i in range(12)
    ]
    entries = [("file", fid, name) for fid, name, _ in short_files + unreadable_files]
    world.folders[ROOT_ID] = folder_response(entries)
    for fid, name, data in short_files:
        world.files[fid] = mp4_response(name, unique_mp4(data, fid))
    for fid, name, data in unreadable_files:
        world.files[fid] = mp4_response(name, data)

    out = fetch.default_downloader(ROOT_URL, dest)

    assert [Path(p).name for p in out] == [f"b_raw_{i:02d}.mp4" for i in range(10)]
    assert "ur_10" not in world.downloaded_files()


def test_depth_3_limit_still_enforced_while_skipping_short_files(world, dest, samples):
    world.folders[ROOT_ID] = folder_response([("folder", "d1", "Level 1")])
    populate_folder(
        world,
        "d1",
        [("sh_d1", "promo_d1.mp4", samples["4.0s"])],
        subfolders=[("d2", "Level 2")],
    )
    world.folders["d2"] = folder_response([("folder", "d3", "Level 3")])
    populate_folder(
        world,
        "d3",
        [("lg_d3", "keep_d3.mp4", samples["12.0s"])],
        subfolders=[("d4", "Level 4")],
    )
    populate_folder(world, "d4", [("lg_d4", "too_deep.mp4", samples["12.0s"])])

    out = fetch.default_downloader(ROOT_URL, dest)

    assert world.listed_folders() == [ROOT_ID, "d1", "d2", "d3"]
    assert "d4" not in world.listed_folders()
    assert [Path(p).name for p in out] == ["keep_d3.mp4"]


def test_control_long_files_only_stop_at_max_folder_items_and_skip_non_footage(make_env, world, samples):
    env = make_env()
    env.seed.campaign(make_campaign(id="cr-ctrl-long", title="Release Pack", source_footage_urls=[ROOT_URL]))

    world.folders[ROOT_ID] = folder_response([
        ("folder", "skip_logos", "Logos"),
        ("folder", "sub_main", "Main Footage"),
    ])
    populate_folder(world, "skip_logos", [("v_logo", "logo.mp4", samples["12.0s"])])
    populate_folder(
        world,
        "sub_main",
        [(f"lg_{i:02d}", f"clip_{i:02d}.mp4", samples["12.0s"]) for i in range(14)],
    )

    sources = fetch.run(env.conn, env.cfg, "cr-ctrl-long")

    assert world.listed_folders() == [ROOT_ID, "sub_main"]
    assert len(sources) == fetch.MAX_FOLDER_ITEMS == 10
    assert [Path(s.path).name for s in sources] == [f"clip_{i:02d}.mp4" for i in range(10)]
    assert short_events(env) == []


def test_max_40_folders_limit_still_enforced_while_skipping_short_files(world, dest, samples):
    subs = [("folder", f"sub_{i:02d}", f"Episode {i:02d}") for i in range(50)]
    world.folders[ROOT_ID] = folder_response(subs)
    for i in range(15):
        populate_folder(world, f"sub_{i:02d}", [(f"sh_{i:02d}", f"promo_{i:02d}.mp4", samples["4.0s"])])
    for i in range(15, 45):
        world.folders[f"sub_{i:02d}"] = httpx.Response(
            200, content=EMPTY_FOLDER_PAGE, headers={"Content-Type": "text/html"}
        )
    for i in range(45, 50):
        populate_folder(world, f"sub_{i:02d}", [(f"lg_{i:02d}", f"late_{i:02d}.mp4", samples["12.0s"])])

    with pytest.raises(RuntimeError) as info:
        fetch.default_downloader(ROOT_URL, dest)

    assert "shorter than" in str(info.value).lower()
    listed = world.listed_folders()
    assert 2 <= len(listed) <= 40, f"expected at most 40 folders listed, got {len(listed)}"
    assert "sub_45" not in listed


def test_non_footage_subfolders_still_skipped_even_when_footage_subfolder_has_only_short_files(
    world, dest, samples
):
    world.folders[ROOT_ID] = folder_response([
        ("folder", "skip_logos", "Logos"),
        ("folder", "keep_ep1", "Episode 1"),
    ])
    populate_folder(world, "skip_logos", [("v_logo", "logo_long.mp4", samples["12.0s"])])
    populate_folder(world, "keep_ep1", [("v_sh", "ep1_card.mp4", samples["4.0s"])])

    with pytest.raises(RuntimeError) as info:
        fetch.default_downloader(ROOT_URL, dest)

    assert "shorter than" in str(info.value).lower()
    assert world.listed_folders() == [ROOT_ID, "keep_ep1"]
    assert "skip_logos" not in world.listed_folders()
