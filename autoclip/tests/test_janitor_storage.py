"""Storage: data dir on the big drive, cleanup of used files, disk guard in the loop (spec only).

Written from the spec (janitor-spec.md) and the public contract, never from the implementation:

  1. Config.data_dir: env AUTOCLIP_DATA beats settings.data_dir beats home. sources_dir, clips_dir and the new
     clip_jobs_dir follow it. state.db, logs, profiles, evidence and PAUSE stay under home.
  2. autoclip.janitor.sweep(conn, cfg, now=None, dry_run=False) -> {deleted, freed_bytes, errors}, rules a to f,
     safety roots, dry run, idempotence, locked files retried on the next sweep.
  3. free_gb(cfg) and disk_ok(conn, cfg) with hysteresis (kv disk:low).
  4. The loop: a low disk pauses fetch and clip (posting continues), one owner notification per low episode, a
     sweep on a schedule and after a clip run or a post, and a source whose file the janitor removed is never
     fetched or clipped again.
  5. CLI: `autoclip clean [--dry-run]`.

Real files in tmp dirs, a real sqlite db (autoclip.db), a real config loaded from accounts.yaml. Only the outside
world is faked: shutil.disk_usage, the fetch and clip stages, the post() boundary (loopkit spies).
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import shutil
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import make_campaign
from loopkit import (install_post_spy, loop_accounts, neutralize_stages, pick_campaign, run_loop_once,
                     seed_ready_clip, utcnow)  # utcnow also installs the fixed midday clock

# The loop suites run on conftest's fixed midday clock (2026-12-01 12:00 UTC). Unit tests pass the same instant
# to sweep(), so file ages are exact and nothing depends on the wall clock of the machine running the suite.
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
GB = 10**9


# ----------------------------------------------------------------------------------------------------------
# fixtures and helpers
# ----------------------------------------------------------------------------------------------------------
@pytest.fixture
def janitor():
    return importlib.import_module("autoclip.janitor")


_Usage = namedtuple("usage", "total used free")


class Disk:
    """Stands in for shutil.disk_usage: the machine running the suite must never decide what is "low"."""

    def __init__(self) -> None:
        self.free_gb = 500.0
        self.paths: list[str] = []

    def set(self, free_gb: float) -> None:
        self.free_gb = free_gb

    def __call__(self, path):
        self.paths.append(str(path))
        free = int(round(self.free_gb * GB))
        total = 2000 * GB
        return _Usage(total, total - free, free)


@pytest.fixture(autouse=True)
def disk(monkeypatch):
    d = Disk()
    monkeypatch.setattr(shutil, "disk_usage", d)
    return d


@pytest.fixture(autouse=True)
def _clean_storage_env(monkeypatch):
    monkeypatch.delenv("AUTOCLIP_DATA", raising=False)
    monkeypatch.delenv("PUBLIKCLIP_HOME", raising=False)


@pytest.fixture
def env(make_env, monkeypatch, public):
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    return e


def reload(env, **settings):
    """Write a `settings:` block into accounts.yaml (the real way a setting is set) and reload the config."""
    from autoclip import config

    path = env.home / "accounts.yaml"
    data = json.loads(path.read_text())
    assert "accounts" in data, "make_env layout changed"
    data["settings"] = {k: (str(v) if isinstance(v, Path) else v) for k, v in settings.items()}
    path.write_text(json.dumps(data, indent=2))
    env.cfg = config.load()
    return env.cfg


def sha_of(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


def set_age(path: Path, hours: float, now: datetime = NOW) -> None:
    t = (now - timedelta(hours=hours)).timestamp()
    os.utime(path, (t, t))


def age_tree(root: Path, hours: float, now: datetime = NOW) -> None:
    """Make every file, then every directory, under root `hours` old (directories last so their own mtime is old)."""
    files = [p for p in root.rglob("*") if p.is_file()]
    dirs = sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True)
    for p in files:
        set_age(p, hours, now)
    for p in [*dirs, root]:
        set_age(p, hours, now)


def tree(*roots: Path) -> frozenset[str]:
    out: set[str] = set()
    for r in roots:
        if r.exists():
            out.add(str(r))
            out.update(str(p) for p in r.rglob("*"))
    return frozenset(out)


def files_under(*roots: Path) -> set[str]:
    return {str(p) for r in roots if r.exists() for p in r.rglob("*") if p.is_file()}


class World:
    """Rows and files for one scenario: every row has a real file behind it unless said otherwise."""

    def __init__(self, env) -> None:
        self.env = env
        self.n = 0

    @property
    def cfg(self):
        return self.env.cfg

    def campaign(self, cid: str, status: str = "open") -> str:
        self.env.seed.campaign(make_campaign(id=cid, url=f"https://www.contentrewards.example/c/{cid}"))
        self.env.conn.execute("UPDATE campaigns SET status=? WHERE id=?", (status, cid))
        self.env.conn.commit()
        return cid

    def write(self, path: Path, size: int = 64) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x01" * size)
        return path

    def source(self, cid: str, name: str, *, size: int = 3000, root: Path | None = None, with_file: bool = True,
               path: Path | None = None) -> tuple[str, Path]:
        sha = sha_of(f"{cid}/{name}")
        p = path or (root or self.cfg.sources_dir) / cid / f"{name}.mp4"
        if with_file:
            self.write(p, size)
        self.env.conn.execute("INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                              (sha, cid, str(p), NOW.isoformat()))
        self.env.conn.commit()
        return sha, p

    def clip(self, cid: str, sha: str, status: str, name: str, *, size: int = 1000, sidecar: bool = True,
             root: Path | None = None, path: Path | None = None) -> tuple[str, Path, Path]:
        p = path or (root or self.cfg.clips_dir) / cid / f"{name}.mp4"
        side = p.with_name(p.stem + ".evidence.json")
        if path is None or path.exists() is False:
            self.write(p, size)
        if sidecar:
            self.write(side, 50)
        clip_id = f"clip-{name}"
        self.env.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)", (clip_id, cid, sha, str(p), "{}", 80.0, status, NOW.isoformat()))
        self.env.conn.commit()
        return clip_id, p, side

    def post(self, clip_id: str, status: str, posted_at: datetime | None, platform: str = "instagram") -> None:
        self.n += 1
        self.env.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) VALUES (?,?,?,?,?,?)",
            (clip_id, "ig1", platform, f"{clip_id}:{self.n}", status, posted_at.isoformat() if posted_at else None))
        self.env.conn.commit()

    def kv(self, key: str, value) -> None:
        from autoclip import db

        db.kv_set(self.env.conn, key, value)

    def workdir(self, sha: str, root: Path | None = None) -> Path:
        d = (root or self.cfg.clip_jobs_dir) / sha[:16]
        self.write(d / "audio.wav", 200)
        self.write(d / "frames" / "0001.jpg", 300)
        self.write(d / "frames" / "deep" / "0002.jpg", 300)
        return d

    def sweep(self, janitor, **kw) -> dict:
        return janitor.sweep(self.env.conn, self.cfg, now=NOW, **kw)

    def source_rows(self) -> list[str]:
        return [r[0] for r in self.env.rows("SELECT sha256 FROM sources ORDER BY sha256")]


@pytest.fixture
def world(env):
    return World(env)


def resolved(paths) -> set[Path]:
    return {Path(p).resolve() for p in paths}


def touched(res: dict, path: Path) -> bool:
    """The sweep reports `path` as deleted: either itself, something inside it, or a folder that contains it."""
    target = Path(path).resolve()
    for p in resolved(res["deleted"]):
        if p == target or target in p.parents or p in target.parents:
            return True
    return False


def assert_shape(res: dict) -> None:
    assert set(res) >= {"deleted", "freed_bytes", "errors"}, res
    assert isinstance(res["deleted"], list) and all(isinstance(p, str) for p in res["deleted"])
    assert isinstance(res["freed_bytes"], int) and res["freed_bytes"] >= 0
    assert isinstance(res["errors"], list)


# ----------------------------------------------------------------------------------------------------------
# 1. data_dir resolution
# ----------------------------------------------------------------------------------------------------------
def test_data_dir_defaults_to_home_and_nothing_moves(env):
    cfg = env.cfg
    assert cfg.data_dir.resolve() == env.home.resolve()
    assert cfg.sources_dir.resolve() == (env.home / "sources").resolve()
    assert cfg.clips_dir.resolve() == (env.home / "clips").resolve()
    assert cfg.clip_jobs_dir.resolve() == (env.home / "clip_jobs").resolve()


def test_settings_data_dir_moves_the_heavy_folders(env, tmp_path):
    big = tmp_path / "bigdrive" / "autoclip-data"
    cfg = reload(env, data_dir=big)
    assert cfg.data_dir.resolve() == big.resolve()
    assert cfg.sources_dir.resolve() == (big / "sources").resolve()
    assert cfg.clips_dir.resolve() == (big / "clips").resolve()
    assert cfg.clip_jobs_dir.resolve() == (big / "clip_jobs").resolve()


def test_env_autoclip_data_beats_settings_data_dir(env, tmp_path, monkeypatch):
    from_env = tmp_path / "from-env"
    from_settings = tmp_path / "from-settings"
    monkeypatch.setenv("AUTOCLIP_DATA", str(from_env))
    cfg = reload(env, data_dir=from_settings)
    assert cfg.data_dir.resolve() == from_env.resolve()
    assert cfg.sources_dir.resolve() == (from_env / "sources").resolve()
    assert cfg.clip_jobs_dir.resolve() == (from_env / "clip_jobs").resolve()


def test_env_autoclip_data_beats_home_when_no_setting(env, tmp_path, monkeypatch):
    from_env = tmp_path / "only-env"
    monkeypatch.setenv("AUTOCLIP_DATA", str(from_env))
    cfg = reload(env)
    assert cfg.data_dir.resolve() == from_env.resolve()


def test_settings_data_dir_expands_variables_and_tilde(env, tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOCLIP_TEST_DRIVE", str(tmp_path / "drive-d"))
    cfg = reload(env, data_dir="${AUTOCLIP_TEST_DRIVE}/autoclip-data")
    assert cfg.data_dir.resolve() == (tmp_path / "drive-d" / "autoclip-data").resolve()
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    cfg = reload(env, data_dir="~/autoclip-data")
    assert cfg.data_dir.resolve() == (fake_home / "autoclip-data").resolve()


def test_state_logs_profiles_evidence_and_pause_stay_under_home(env, tmp_path):
    cfg = reload(env, data_dir=tmp_path / "bigdrive")
    home = env.home.resolve()
    for p in (cfg.db_path, cfg.logs_dir, cfg.profiles_dir, cfg.evidence_dir, cfg.pause_file, cfg.accounts_file):
        assert home in p.resolve().parents, f"{p} must stay under home {home}"
    assert cfg.db_path.name == "state.db" and cfg.pause_file.name == "PAUSE"


def test_ensure_dirs_creates_the_data_dir_and_its_three_folders(env, tmp_path):
    big = tmp_path / "bigdrive" / "autoclip-data"
    cfg = reload(env, data_dir=big)
    assert not big.exists()
    cfg.ensure_dirs()
    for d in (big, big / "sources", big / "clips", big / "clip_jobs"):
        assert d.is_dir(), f"{d} must exist after ensure_dirs"
    assert cfg.logs_dir.is_dir() and cfg.profiles_dir.is_dir()


def test_database_stays_in_home_when_data_lives_elsewhere(env, tmp_path):
    from autoclip import db

    big = tmp_path / "bigdrive"
    cfg = reload(env, data_dir=big)
    cfg.ensure_dirs()
    conn = db.connect(cfg)
    conn.close()
    assert (env.home / "state.db").exists()
    assert not (big / "state.db").exists()
    assert not (big / "logs").exists()


# ----------------------------------------------------------------------------------------------------------
# 2a. source footage
# ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("clip_status", ["ready", "excluded", "posted", "failed"])
def test_source_with_any_clip_row_is_deleted_and_its_row_stays(janitor, world, clip_status):
    cid = world.campaign("cr-open", "open")
    sha, src = world.source(cid, "episode")
    world.clip(cid, sha, clip_status, "c1")
    res = world.sweep(janitor)
    assert_shape(res)
    assert not src.exists()
    assert str(src) in res["deleted"] or src.resolve() in resolved(res["deleted"])
    assert world.source_rows() == [sha], "the sources row must stay so the sha is never fetched or clipped again"


def test_source_flagged_no_speech_is_deleted(janitor, world):
    cid = world.campaign("cr-open", "open")
    sha, src = world.source(cid, "chatless")
    world.kv(f"nospeech:{sha}", "1")
    res = world.sweep(janitor)
    assert not src.exists()
    assert world.source_rows() == [sha]
    assert res["errors"] == []


def test_source_of_a_done_campaign_is_deleted_even_without_clips(janitor, world):
    cid = world.campaign("cr-over", "done")
    sha, src = world.source(cid, "leftover")
    world.sweep(janitor)
    assert not src.exists()
    assert world.source_rows() == [sha]


@pytest.mark.parametrize("status", ["open", "picked", "joined"])
def test_source_without_clips_in_an_open_campaign_is_kept(janitor, world, status):
    cid = world.campaign("cr-live", status)
    sha, src = world.source(cid, "to-clip")
    res = world.sweep(janitor)
    assert src.exists(), "footage that still has to be clipped must survive"
    assert str(src) not in res["deleted"]


def test_source_waiting_for_a_clip_retry_is_kept(janitor, world):
    cid = world.campaign("cr-live", "joined")
    sha, src = world.source(cid, "flaky")
    world.kv(f"fail:clip:{sha}", 2)
    world.sweep(janitor)
    assert src.exists(), "a source that failed to clip is retried later, so its footage stays"


def test_source_clipped_with_zero_clips_in_an_open_campaign_is_kept(janitor, world):
    """Only the three conditions of rule a delete footage; a clipped marker alone is not one of them."""
    cid = world.campaign("cr-live", "joined")
    sha, src = world.source(cid, "nothing-good")
    world.kv(f"clipped:{sha}", 0)
    world.sweep(janitor)
    assert src.exists()


def test_a_source_file_that_is_already_gone_is_not_an_error(janitor, world):
    cid = world.campaign("cr-over", "done")
    sha, src = world.source(cid, "vanished", with_file=False)
    res = world.sweep(janitor)
    assert res["errors"] == []
    assert world.source_rows() == [sha]


def test_sources_of_other_campaigns_are_judged_on_their_own_rows(janitor, world):
    open_c = world.campaign("cr-open", "open")
    done_c = world.campaign("cr-over", "done")
    _sha1, keep = world.source(open_c, "keep-me")
    _sha2, drop = world.source(done_c, "drop-me")
    world.sweep(janitor)
    assert keep.exists() and not drop.exists()


# ----------------------------------------------------------------------------------------------------------
# 2b. clip files and sidecars
# ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("status", ["excluded", "failed"])
def test_excluded_and_failed_clips_are_deleted_with_their_sidecar(janitor, world, status):
    cid = world.campaign("cr-open", "open")
    sha, _src = world.source(cid, "ep")
    _id, clip, side = world.clip(cid, sha, status, "bad")
    res = world.sweep(janitor)
    assert not clip.exists() and not side.exists()
    assert clip.resolve() in resolved(res["deleted"])


def test_posted_clip_older_than_the_retention_is_deleted(janitor, world):
    cid = world.campaign("cr-open", "open")
    sha, _src = world.source(cid, "ep")
    clip_id, clip, side = world.clip(cid, sha, "posted", "old-post")
    world.post(clip_id, "published", NOW - timedelta(hours=7))
    world.sweep(janitor)
    assert not clip.exists() and not side.exists()


def test_posted_clip_newer_than_the_retention_is_kept(janitor, world):
    cid = world.campaign("cr-open", "open")
    sha, _src = world.source(cid, "ep")
    clip_id, clip, side = world.clip(cid, sha, "posted", "fresh-post")
    world.post(clip_id, "published", NOW - timedelta(hours=5))
    res = world.sweep(janitor)
    assert clip.exists() and side.exists(), "the marketplace link and evidence may still need the file"
    assert clip.resolve() not in resolved(res["deleted"])


def test_posted_clip_without_a_published_post_row_is_kept(janitor, world):
    cid = world.campaign("cr-open", "open")
    sha, _src = world.source(cid, "ep")
    clip_id, clip, side = world.clip(cid, sha, "posted", "unsure")
    world.post(clip_id, "unknown", NOW - timedelta(hours=30))
    world.sweep(janitor)
    assert clip.exists(), "only a published post row starts the retention clock"


def test_posted_clip_in_a_done_campaign_still_waits_for_its_retention(janitor, world):
    cid = world.campaign("cr-over", "done")
    sha, _src = world.source(cid, "ep")
    clip_id, clip, _side = world.clip(cid, sha, "posted", "just-posted")
    world.post(clip_id, "published", NOW - timedelta(hours=1))
    world.sweep(janitor)
    assert clip.exists()


def test_the_retention_follows_clip_retention_h(janitor, world, env):
    cid = world.campaign("cr-open", "open")
    sha, _src = world.source(cid, "ep")
    short_id, short_clip, _ = world.clip(cid, sha, "posted", "short")
    long_id, long_clip, _ = world.clip(cid, sha, "posted", "long")
    world.post(short_id, "published", NOW - timedelta(hours=2))
    world.post(long_id, "published", NOW - timedelta(hours=2))
    reload(env, clip_retention_h=1)
    world.sweep(janitor)
    assert not short_clip.exists() and not long_clip.exists(), "2 hours is past a 1 hour retention"
    reload(env, clip_retention_h=24)
    cid2 = world.campaign("cr-two", "open")
    sha2, _ = world.source(cid2, "ep2")
    keep_id, keep_clip, _ = world.clip(cid2, sha2, "posted", "kept")
    world.post(keep_id, "published", NOW - timedelta(hours=7))
    world.sweep(janitor)
    assert keep_clip.exists(), "7 hours is inside a 24 hour retention"


def test_ready_clip_of_a_done_campaign_is_deleted(janitor, world):
    cid = world.campaign("cr-over", "done")
    sha, _src = world.source(cid, "ep")
    _id, clip, side = world.clip(cid, sha, "ready", "never-posted")
    world.sweep(janitor)
    assert not clip.exists() and not side.exists()


@pytest.mark.parametrize("status", ["open", "picked", "joined"])
def test_ready_clip_in_an_open_campaign_is_kept(janitor, world, status):
    cid = world.campaign("cr-live", status)
    sha, _src = world.source(cid, "ep")
    _id, clip, side = world.clip(cid, sha, "ready", "waiting")
    res = world.sweep(janitor)
    assert clip.exists() and side.exists(), "a clip that can still be posted must never be deleted"
    assert clip.resolve() not in resolved(res["deleted"])


@pytest.mark.parametrize("campaign_status", ["open", "done"])
def test_a_clip_being_posted_is_never_deleted(janitor, world, campaign_status):
    cid = world.campaign("cr-x", campaign_status)
    sha, _src = world.source(cid, "ep")
    clip_id, clip, side = world.clip(cid, sha, "posting", "in-flight")
    world.post(clip_id, "unknown", NOW - timedelta(hours=40))
    world.sweep(janitor)
    assert clip.exists() and side.exists()


def test_clip_without_a_sidecar_is_deleted_without_error(janitor, world):
    cid = world.campaign("cr-open", "open")
    sha, _src = world.source(cid, "ep")
    _id, clip, side = world.clip(cid, sha, "excluded", "nosidecar", sidecar=False)
    res = world.sweep(janitor)
    assert not clip.exists() and not side.exists()
    assert res["errors"] == []


def test_sidecar_of_a_kept_clip_is_not_touched_and_neighbours_survive(janitor, world):
    cid = world.campaign("cr-open", "open")
    sha, _src = world.source(cid, "ep")
    _id1, gone, gone_side = world.clip(cid, sha, "excluded", "gone")
    _id2, keep, keep_side = world.clip(cid, sha, "ready", "keep")
    other = world.write(world.cfg.clips_dir / cid / "gone.notes.txt", 10)  # same prefix, not the sidecar
    world.sweep(janitor)
    assert not gone.exists() and not gone_side.exists()
    assert keep.exists() and keep_side.exists()
    assert other.exists(), "only <stem>.evidence.json is the sidecar"


# ----------------------------------------------------------------------------------------------------------
# 2c. clip work dirs
# ----------------------------------------------------------------------------------------------------------
def test_work_dir_goes_with_the_source_file(janitor, world):
    cid = world.campaign("cr-over", "done")
    sha, src = world.source(cid, "ep")
    work = world.workdir(sha)
    other_sha, other_src = world.source(world.campaign("cr-live", "open"), "still-to-clip")
    other_work = world.workdir(other_sha)
    res = world.sweep(janitor)
    assert not src.exists() and not work.exists()
    assert touched(res, work)
    assert other_src.exists() and other_work.exists() and (other_work / "frames" / "deep" / "0002.jpg").exists()


def test_work_dir_is_named_after_the_first_16_characters_of_the_sha(janitor, world):
    cid = world.campaign("cr-over", "done")
    sha, _src = world.source(cid, "ep")
    right = world.workdir(sha)
    wrong = world.workdir(sha[:15] + ("0" if sha[15] != "0" else "1"))  # same 15 characters, different 16th
    assert right.name == sha[:16] and right != wrong
    world.sweep(janitor)
    assert not right.exists()
    assert wrong.exists(), "only the dir that carries this source's sha prefix is its work dir"


def test_legacy_work_dir_under_home_clip_jobs_is_deleted_too(janitor, world, env, tmp_path):
    reload(env, data_dir=tmp_path / "bigdrive")
    cid = world.campaign("cr-over", "done")
    sha, _src = world.source(cid, "ep")
    legacy = world.workdir(sha, root=env.home / "clip_jobs")
    current = world.workdir(sha)
    world.sweep(janitor)
    assert not legacy.exists() and not current.exists()


def test_work_dir_stays_while_the_source_is_still_to_be_clipped(janitor, world):
    cid = world.campaign("cr-live", "joined")
    sha, src = world.source(cid, "ep")
    work = world.workdir(sha)
    world.sweep(janitor)
    assert src.exists() and work.exists()


def test_work_dir_is_removed_when_the_source_file_is_already_gone(janitor, world):
    cid = world.campaign("cr-over", "done")
    sha, src = world.source(cid, "ep", with_file=False)
    work = world.workdir(sha)
    world.sweep(janitor)
    assert not work.exists()


# ----------------------------------------------------------------------------------------------------------
# 2d. publikclip job dirs
# ----------------------------------------------------------------------------------------------------------
def make_publikclip(tmp_path: Path) -> Path:
    home = tmp_path / "publikclip-home"
    (home / "models").mkdir(parents=True)
    (home / "bin").mkdir()
    (home / "jobs").mkdir()
    (home / "models" / "whisper-large.bin").write_bytes(b"\x02" * 500)
    (home / "bin" / "ffmpeg").write_bytes(b"\x03" * 500)
    (home / "publikclip.db").write_bytes(b"\x04" * 100)
    return home


def make_job(home: Path, name: str, age_h: float, newest_deep_h: float | None = None) -> Path:
    job = home / "jobs" / name
    (job / "render" / "pass1" / "frames").mkdir(parents=True)
    (job / "job.json").write_bytes(b"{}")
    (job / "render" / "out-1.mp4").write_bytes(b"\x05" * 400)
    deep = job / "render" / "pass1" / "frames" / "f0001.png"
    deep.write_bytes(b"\x06" * 100)
    age_tree(job, age_h)
    if newest_deep_h is not None:
        set_age(deep, newest_deep_h)
    return job


def test_old_publikclip_job_dirs_are_deleted_recent_ones_kept(janitor, world, env, tmp_path):
    from autoclip import db

    pk = make_publikclip(tmp_path)
    reload(env, publikclip_home=pk)
    old = make_job(pk, "job-old", 25)
    recent = make_job(pk, "job-recent", 2)
    just_inside = make_job(pk, "job-23h", 23)
    unowned = make_job(pk, "user-studio-old", 200)
    for jid in ("job-old", "job-recent", "job-23h"):
        db.record_bot_job(env.conn, jid)
    res = world.sweep(janitor)
    assert not old.exists() and touched(res, old)
    assert recent.exists() and just_inside.exists()
    assert unowned.exists(), "AB20: unrecorded folder must survive sweep"
    assert (pk / "jobs").is_dir(), "the jobs root itself survives"


def test_a_job_with_a_recent_file_deep_in_its_tree_is_kept(janitor, world, env, tmp_path):
    from autoclip import db

    pk = make_publikclip(tmp_path)
    reload(env, publikclip_home=pk)
    busy = make_job(pk, "job-busy", 80, newest_deep_h=1)  # directories and most files are old, one nested file is new
    idle = make_job(pk, "job-idle", 80)
    unowned = make_job(pk, "user-studio-idle", 200)
    for jid in ("job-busy", "job-idle"):
        db.record_bot_job(env.conn, jid)
    world.sweep(janitor)
    assert busy.exists(), "a render still writing frames must not lose its folder"
    assert not idle.exists()
    assert unowned.exists(), "AB20: unrecorded folder must survive sweep"


def test_models_bin_and_db_under_publikclip_home_are_never_touched(janitor, world, env, tmp_path):
    pk = make_publikclip(tmp_path)
    age_tree(pk / "models", 500)
    age_tree(pk / "bin", 500)
    set_age(pk / "publikclip.db", 500)
    reload(env, publikclip_home=pk)
    make_job(pk, "job-old", 100)
    world.sweep(janitor)
    assert (pk / "models" / "whisper-large.bin").exists()
    assert (pk / "bin" / "ffmpeg").exists()
    assert (pk / "publikclip.db").exists()
    assert (pk / "models").is_dir() and (pk / "bin").is_dir()


def test_a_loose_file_directly_in_jobs_is_left_alone(janitor, world, env, tmp_path):
    pk = make_publikclip(tmp_path)
    reload(env, publikclip_home=pk)
    note = pk / "jobs" / "README.txt"
    note.write_bytes(b"keep")
    set_age(note, 500)
    make_job(pk, "job-old", 100)
    world.sweep(janitor)
    assert note.exists(), "rule d deletes direct child directories only"


def test_job_retention_follows_job_retention_h(janitor, world, env, tmp_path):
    from autoclip import db

    pk = make_publikclip(tmp_path)
    reload(env, publikclip_home=pk, job_retention_h=2)
    three_h = make_job(pk, "job-3h", 3)
    one_h = make_job(pk, "job-1h", 1)
    unowned = make_job(pk, "user-studio-3h", 200)
    for jid in ("job-3h", "job-1h"):
        db.record_bot_job(env.conn, jid)
    world.sweep(janitor)
    assert not three_h.exists() and one_h.exists()
    assert unowned.exists(), "AB20: unrecorded folder must survive sweep"


def test_publikclip_jobs_are_not_touched_when_the_home_is_unknown(janitor, world, env, tmp_path):
    pk = make_publikclip(tmp_path)  # exists on disk, but no setting and no env points to it
    old = make_job(pk, "job-old", 200)
    res = world.sweep(janitor)
    assert old.exists()
    assert res["errors"] == []


def test_publikclip_home_falls_back_to_the_environment(janitor, world, env, tmp_path, monkeypatch):
    from autoclip import db

    pk = make_publikclip(tmp_path)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(pk))
    reload(env)
    old = make_job(pk, "job-old", 100)
    unowned = make_job(pk, "user-studio-env", 200)
    db.record_bot_job(env.conn, "job-old")
    world.sweep(janitor)
    assert not old.exists()
    assert unowned.exists(), "AB20: unrecorded folder must survive sweep"


def test_the_setting_beats_the_environment_for_publikclip_home(janitor, world, env, tmp_path, monkeypatch):
    from autoclip import db

    from_setting = make_publikclip(tmp_path / "a")
    from_env = make_publikclip(tmp_path / "b")
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(from_env))
    reload(env, publikclip_home=from_setting)
    in_setting = make_job(from_setting, "job-old", 100)
    unowned_setting = make_job(from_setting, "user-studio-setting", 200)
    in_env = make_job(from_env, "job-old", 100)
    db.record_bot_job(env.conn, "job-old")
    world.sweep(janitor)
    assert not in_setting.exists()
    assert unowned_setting.exists(), "AB20: unrecorded folder in setting home must survive sweep"
    assert in_env.exists(), "the environment value is only the fallback"


# ----------------------------------------------------------------------------------------------------------
# 2e. log rotation
# ----------------------------------------------------------------------------------------------------------
def test_big_jsonl_logs_are_rotated_to_dot_one_and_not_counted_as_deleted(janitor, world, env):
    reload(env, log_max_mb=0.01)  # about 10 KB
    logs = env.cfg.logs_dir
    logs.mkdir(parents=True, exist_ok=True)
    big = logs / "loop.jsonl"
    payload = b'{"msg":"x"}\n' * 5000  # 60 KB
    big.write_bytes(payload)
    small = logs / "post.jsonl"
    small.write_bytes(b'{"msg":"y"}\n' * 3)
    older = logs / "loop.jsonl.1"
    older.write_bytes(b"OLD ROTATION\n")
    notes = logs / "needs-you.md"
    notes.write_bytes(b"x" * 60000)
    res = world.sweep(janitor)
    assert not big.exists()
    assert (logs / "loop.jsonl.1").read_bytes() == payload, "the rotated file is the old log, replacing the older .1"
    assert small.exists() and small.read_bytes().startswith(b'{"msg":"y"}')
    assert notes.exists(), "only *.jsonl logs rotate"
    assert not any(p.endswith("loop.jsonl") or p.endswith("loop.jsonl.1") for p in res["deleted"])


def test_logs_under_the_default_limit_are_not_rotated(janitor, world, env):
    logs = env.cfg.logs_dir
    logs.mkdir(parents=True, exist_ok=True)
    mid = logs / "loop.jsonl"
    mid.write_bytes(b"z" * 1_000_000)  # 1 MB, the default limit is 50 MB
    world.sweep(janitor)
    assert mid.exists() and not (logs / "loop.jsonl.1").exists()


# ----------------------------------------------------------------------------------------------------------
# 2f. empty campaign folders
# ----------------------------------------------------------------------------------------------------------
def test_empty_campaign_folders_are_removed_roots_and_busy_folders_stay(janitor, world, env):
    cfg = env.cfg
    cid = world.campaign("cr-over", "done")
    sha, src = world.source(cid, "ep")
    (cfg.sources_dir / "old-empty-campaign").mkdir(parents=True)
    (cfg.clips_dir / "another-empty").mkdir(parents=True)
    busy = world.write(cfg.sources_dir / "cr-busy" / "unrelated-note.txt", 5)
    world.sweep(janitor)
    assert not src.exists()
    assert not (cfg.sources_dir / cid).exists(), "the campaign folder emptied by this sweep goes too"
    assert not (cfg.sources_dir / "old-empty-campaign").exists()
    assert not (cfg.clips_dir / "another-empty").exists()
    assert busy.exists() and busy.parent.exists()
    for root in (cfg.sources_dir, cfg.clips_dir):
        assert root.is_dir(), "the roots themselves are never deleted"


def test_files_that_no_row_knows_about_are_left_alone(janitor, world, env):
    cid = world.campaign("cr-over", "done")
    world.source(cid, "ep")
    stray = world.write(env.cfg.sources_dir / cid / "hand-copied-by-the-owner.mp4", 70)
    world.sweep(janitor)
    assert stray.exists(), "the janitor deletes what the database says is used, never what it does not know"


# ----------------------------------------------------------------------------------------------------------
# 2g. one busy day, end to end
# ----------------------------------------------------------------------------------------------------------
def test_a_busy_day_deletes_exactly_what_is_used_and_nothing_else(janitor, world, env):
    cfg = env.cfg
    a = world.campaign("cr-a", "open")
    b = world.campaign("cr-b", "done")
    c = world.campaign("cr-c", "joined")
    a1, a1_file = world.source(a, "a1")
    a2, a2_file = world.source(a, "a2")
    _r, a_ready, a_ready_side = world.clip(a, a1, "ready", "a-ready")
    _x, a_excl, a_excl_side = world.clip(a, a1, "excluded", "a-excluded")
    b1, b1_file = world.source(b, "b1")
    _br, b_ready, b_ready_side = world.clip(b, b1, "ready", "b-ready")
    bp_id, b_posting, b_posting_side = world.clip(b, b1, "posting", "b-posting")
    world.post(bp_id, "unknown", NOW - timedelta(hours=1))
    c1, c1_file = world.source(c, "c1")
    world.kv(f"nospeech:{c1}", "1")
    old_id, c_old, c_old_side = world.clip(c, c1, "posted", "c-old")
    world.post(old_id, "published", NOW - timedelta(hours=9))
    new_id, c_new, c_new_side = world.clip(c, c1, "posted", "c-new")
    world.post(new_id, "published", NOW - timedelta(hours=2))
    work = {s: world.workdir(s) for s in (a1, a2, b1, c1)}
    orphan = world.write(cfg.sources_dir / a / "orphan.txt", 9)

    expected_survivors = {
        a2_file, a_ready, a_ready_side, b_posting, b_posting_side, c_new, c_new_side, orphan,
        *[p for p in work[a2].rglob("*") if p.is_file()],
    }
    res = world.sweep(janitor)
    assert_shape(res)
    assert res["errors"] == []
    assert files_under(cfg.sources_dir, cfg.clips_dir, cfg.clip_jobs_dir) == {str(p) for p in expected_survivors}
    for gone in (a1_file, b1_file, c1_file, a_excl, a_excl_side, b_ready, b_ready_side, c_old, c_old_side):
        assert gone.resolve() in resolved(res["deleted"]) or gone.name.endswith(".evidence.json"), gone
    assert world.source_rows() == sorted([a1, a2, b1, c1])


def test_freed_bytes_counts_the_bytes_of_the_files_deleted(janitor, world):
    cid = world.campaign("cr-over", "done")
    sha, _src = world.source(cid, "ep", size=3000)
    world.clip(cid, sha, "excluded", "bad", size=1000)  # plus the 50 byte sidecar
    res = world.sweep(janitor)
    assert res["freed_bytes"] == 3000 + 1000 + 50


# ----------------------------------------------------------------------------------------------------------
# 2h. safety
# ----------------------------------------------------------------------------------------------------------
def test_a_database_path_outside_every_root_is_not_deleted_and_is_reported(janitor, world, tmp_path):
    cid = world.campaign("cr-over", "done")
    precious = world.write(tmp_path / "Documents" / "thesis.mp4", 500)
    _sha, _ = world.source(cid, "bad-row", with_file=False, path=precious)
    res = world.sweep(janitor)
    assert precious.exists()
    assert any("thesis.mp4" in e for e in res["errors"]), res["errors"]
    assert precious.resolve() not in resolved(res["deleted"])


def test_a_clip_path_outside_every_root_is_not_deleted_and_is_reported(janitor, world, tmp_path):
    cid = world.campaign("cr-over", "done")
    sha, _src = world.source(cid, "ep")
    precious = world.write(tmp_path / "Desktop" / "my-own-video.mp4", 500)
    side = world.write(tmp_path / "Desktop" / "my-own-video.evidence.json", 20)
    world.clip(cid, sha, "excluded", "outsider", path=precious)
    res = world.sweep(janitor)
    assert precious.exists() and side.exists()
    assert any("my-own-video" in e for e in res["errors"]), res["errors"]


def test_a_sibling_folder_that_shares_the_root_name_prefix_is_outside(janitor, world, env):
    cid = world.campaign("cr-over", "done")
    lookalike = world.write(env.home / "sources-backup" / "ep.mp4", 500)
    world.source(cid, "evil", with_file=False, path=lookalike)
    res = world.sweep(janitor)
    assert lookalike.exists(), "sources-backup is not inside sources"
    assert any("sources-backup" in e for e in res["errors"]), res["errors"]


def test_a_path_that_climbs_out_of_the_root_with_dotdot_is_not_deleted(janitor, world, env, tmp_path):
    cid = world.campaign("cr-over", "done")
    victim = world.write(tmp_path / "outside" / "escape.mp4", 500)
    (env.cfg.sources_dir / cid).mkdir(parents=True, exist_ok=True)  # the ".." must really walk out of an existing folder
    sneaky = Path(str(env.cfg.sources_dir / cid) + "/../../../outside/escape.mp4")
    world.source(cid, "sneaky", with_file=False, path=sneaky)
    res = world.sweep(janitor)
    assert victim.exists()
    assert any("escape.mp4" in e for e in res["errors"]), res["errors"]


def test_a_symlink_that_points_outside_is_not_followed_or_deleted(janitor, world, env, tmp_path):
    cid = world.campaign("cr-over", "done")
    target = world.write(tmp_path / "outside" / "family-video.mp4", 500)
    link = env.cfg.sources_dir / cid / "ep.mp4"
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    world.source(cid, "ep", with_file=False, path=link)
    res = world.sweep(janitor)
    assert target.exists(), "the file the link points at must survive"
    assert link.is_symlink(), "a link to the outside is skipped, not removed"
    assert res["errors"], "the skipped link is reported"


def test_roots_survive_when_everything_inside_them_is_deleted(janitor, world, env, tmp_path):
    pk = make_publikclip(tmp_path)
    reload(env, publikclip_home=pk)
    cid = world.campaign("cr-over", "done")
    sha, _src = world.source(cid, "ep")
    world.clip(cid, sha, "ready", "c")
    world.workdir(sha)
    make_job(pk, "job-old", 100)
    res = world.sweep(janitor)
    assert res["deleted"]
    for root in (env.cfg.sources_dir, env.cfg.clips_dir, env.cfg.clip_jobs_dir, pk / "jobs"):
        assert root.is_dir(), f"{root} is a root and must survive"


def test_a_row_that_points_at_a_root_itself_deletes_nothing(janitor, world, env):
    cid = world.campaign("cr-over", "done")
    inside = world.write(env.cfg.sources_dir / "cr-keep" / "precious.mp4", 100)
    world.source(cid, "root-row", with_file=False, path=env.cfg.sources_dir)
    world.sweep(janitor)
    assert env.cfg.sources_dir.is_dir() and inside.exists()


# ----------------------------------------------------------------------------------------------------------
# 2i. dry run, idempotence, locked files
# ----------------------------------------------------------------------------------------------------------
def busy_scene(world, env, tmp_path):
    pk = make_publikclip(tmp_path)
    reload(env, publikclip_home=pk)
    a = world.campaign("cr-a", "open")
    b = world.campaign("cr-b", "done")
    a1, _ = world.source(a, "a1")
    world.clip(a, a1, "excluded", "bad")
    world.clip(a, a1, "ready", "good")
    b1, _ = world.source(b, "b1")
    world.workdir(b1)
    make_job(pk, "job-old", 90)
    (env.cfg.clips_dir / "leftover-empty").mkdir(parents=True, exist_ok=True)
    return pk


def test_dry_run_deletes_nothing_and_lists_what_a_real_sweep_then_deletes(janitor, world, env, tmp_path):
    pk = busy_scene(world, env, tmp_path)
    roots = (env.cfg.sources_dir, env.cfg.clips_dir, env.cfg.clip_jobs_dir, pk / "jobs")
    before = tree(*roots)
    dry = world.sweep(janitor, dry_run=True)
    assert_shape(dry)
    assert dry["deleted"], "a dry run lists what it would delete"
    assert tree(*roots) == before, "a dry run changes nothing on disk"
    real = world.sweep(janitor)
    assert resolved(real["deleted"]) == resolved(dry["deleted"])
    assert tree(*roots) != before


def test_dry_run_does_not_change_the_database(janitor, world, env, tmp_path):
    busy_scene(world, env, tmp_path)
    snap = lambda: (env.rows("SELECT * FROM sources ORDER BY sha256"), env.rows("SELECT * FROM clips ORDER BY id"),
                    env.rows("SELECT key, value FROM kv WHERE key NOT LIKE 'janitor%' ORDER BY key"))  # noqa: E731
    before = snap()
    world.sweep(janitor, dry_run=True)
    assert snap() == before


def test_the_second_sweep_has_nothing_left_to_do(janitor, world, env, tmp_path):
    pk = busy_scene(world, env, tmp_path)
    roots = (env.cfg.sources_dir, env.cfg.clips_dir, env.cfg.clip_jobs_dir, pk / "jobs")
    first = world.sweep(janitor)
    assert first["deleted"] and first["errors"] == []
    after_first = tree(*roots)
    second = world.sweep(janitor)
    assert_shape(second)
    assert second["deleted"] == [] and second["errors"] == [] and second["freed_bytes"] == 0
    assert tree(*roots) == after_first


class Locker:
    """Makes unlink raise PermissionError (a Windows file in use) for chosen paths until they are released."""

    def __init__(self, monkeypatch) -> None:
        self.locked: set[Path] = set()
        self.hits: list[Path] = []
        real_unlink, real_remove, real_path_unlink = os.unlink, os.remove, Path.unlink

        def check(p) -> None:
            try:
                key = Path(os.fspath(p)).resolve()
            except TypeError:
                return
            if key in self.locked:
                self.hits.append(key)
                raise PermissionError(13, "The process cannot access the file because it is being used by another process",
                                      str(p))

        def unlink(p, *a, **k):
            check(p)
            return real_unlink(p, *a, **k)

        def remove(p, *a, **k):
            check(p)
            return real_remove(p, *a, **k)

        def path_unlink(self_path, *a, **k):
            check(self_path)
            return real_path_unlink(self_path, *a, **k)

        monkeypatch.setattr(os, "unlink", unlink)
        monkeypatch.setattr(os, "remove", remove)
        monkeypatch.setattr(Path, "unlink", path_unlink)

    def lock(self, p: Path) -> None:
        self.locked.add(p.resolve())

    def release(self) -> None:
        self.locked.clear()


def test_a_file_in_use_is_reported_not_raised_and_deleted_on_the_next_sweep(janitor, world, monkeypatch):
    cid = world.campaign("cr-over", "done")
    locked_sha, locked = world.source(cid, "in-use")
    other_sha, free_file = world.source(cid, "free")
    work = world.workdir(locked_sha)
    lock = Locker(monkeypatch)
    lock.lock(locked)
    res = world.sweep(janitor)  # must not raise
    assert_shape(res)
    assert lock.hits, "the sweep must have tried to delete the locked file"
    assert locked.exists()
    assert any("in-use.mp4" in e for e in res["errors"]), res["errors"]
    assert locked.resolve() not in resolved(res["deleted"])
    assert not free_file.exists(), "one stuck file must not stop the others"
    assert work.exists(), "the work dir goes only once the source file is gone"
    lock.release()
    again = world.sweep(janitor)
    assert not locked.exists() and not work.exists()
    assert again["errors"] == []
    assert locked.resolve() in resolved(again["deleted"])
    assert world.source_rows() == sorted([locked_sha, other_sha])


def test_a_clip_file_in_use_is_retried_too(janitor, world, monkeypatch):
    cid = world.campaign("cr-over", "done")
    sha, _src = world.source(cid, "ep")
    _id, clip, _side = world.clip(cid, sha, "excluded", "stuck")
    lock = Locker(monkeypatch)
    lock.lock(clip)
    res = world.sweep(janitor)
    assert clip.exists() and any("stuck.mp4" in e for e in res["errors"]), res["errors"]
    lock.release()
    world.sweep(janitor)
    assert not clip.exists()


# ----------------------------------------------------------------------------------------------------------
# 2j. legacy locations when the data dir moves
# ----------------------------------------------------------------------------------------------------------
def test_files_left_under_home_are_still_cleaned_when_data_dir_points_elsewhere(janitor, world, env, tmp_path):
    big = tmp_path / "bigdrive" / "autoclip-data"
    reload(env, data_dir=big)
    env.cfg.ensure_dirs()
    cid = world.campaign("cr-over", "done")
    sha_new, new_src = world.source(cid, "new-layout")  # lands under the data dir
    sha_old, old_src = world.source(cid, "old-layout", root=env.home / "sources")
    _i, old_clip, old_side = world.clip(cid, sha_old, "ready", "old-clip", root=env.home / "clips")
    old_work = world.workdir(sha_old, root=env.home / "clip_jobs")
    assert str(new_src).startswith(str(big)) and str(old_src).startswith(str(env.home))
    res = world.sweep(janitor)
    assert res["errors"] == []
    for gone in (new_src, old_src, old_clip, old_side, old_work):
        assert not gone.exists(), gone
    for root in (big / "sources", env.home / "sources", env.home / "clips"):
        assert root.is_dir()


def test_sweep_never_creates_or_deletes_state_files_in_home(janitor, world, env, tmp_path):
    reload(env, data_dir=tmp_path / "bigdrive")
    env.cfg.ensure_dirs()
    env.touch_pause()
    cid = world.campaign("cr-over", "done")
    world.source(cid, "ep")
    world.sweep(janitor)
    assert env.cfg.db_path.exists() and env.cfg.pause_file.exists() and env.cfg.accounts_file.exists()
    assert env.cfg.profiles_dir.is_dir()


# ----------------------------------------------------------------------------------------------------------
# 3. free_gb and disk_ok
# ----------------------------------------------------------------------------------------------------------
def test_free_gb_reads_the_drive_that_holds_the_data_dir(janitor, env, tmp_path, disk):
    big = tmp_path / "bigdrive" / "autoclip-data"
    cfg = reload(env, data_dir=big)
    disk.set(42.5)
    assert janitor.free_gb(cfg) == pytest.approx(42.5)
    asked = Path(disk.paths[-1]).resolve()
    assert asked == big.resolve() or asked in big.resolve().parents, \
        f"disk_usage must be asked about the data dir's drive, it was asked about {asked}"


def test_free_gb_uses_decimal_gigabytes(janitor, env, disk):
    disk.set(15.0)
    assert janitor.free_gb(env.cfg) == pytest.approx(15.0)  # 15 * 10**9 bytes, not 15 * 2**30


def test_disk_ok_is_true_with_plenty_of_space_and_false_below_the_default_minimum(janitor, env, disk):
    disk.set(15.0)
    assert janitor.disk_ok(env.conn, env.cfg) is True, "15.0 is not below the default minimum of 15"
    disk.set(14.9)
    assert janitor.disk_ok(env.conn, env.cfg) is False


def test_disk_ok_uses_min_free_gb_from_settings(janitor, env, disk):
    cfg = reload(env, min_free_gb=50)
    disk.set(49)
    assert janitor.disk_ok(env.conn, cfg) is False
    disk.set(70)
    assert janitor.disk_ok(env.conn, cfg) is True


def test_disk_ok_hysteresis_low_stays_low_until_two_gb_above_the_minimum(janitor, env, disk):
    from autoclip import db

    for free, expected in [(20.0, True), (14.9, False), (15.0, False), (16.0, False), (16.9, False),
                           (17.1, True)]:
        disk.set(free)
        assert janitor.disk_ok(env.conn, env.cfg) is expected, f"free={free}"
        if free == 14.9:
            assert db.kv_get(env.conn, "disk:low") == "1"
    assert db.kv_get(env.conn, "disk:low") in (None, "", "0"), "recovery clears the kv"
    disk.set(16.0)
    assert janitor.disk_ok(env.conn, env.cfg) is True, "after recovery 16 GB is simply fine again"
    disk.set(14.0)
    assert janitor.disk_ok(env.conn, env.cfg) is False, "a new low episode starts"


def test_disk_ok_clears_exactly_at_minimum_plus_two(janitor, env, disk):
    disk.set(10)
    assert janitor.disk_ok(env.conn, env.cfg) is False
    disk.set(17.0)
    assert janitor.disk_ok(env.conn, env.cfg) is True


def test_disk_low_marker_survives_a_restart(janitor, env, disk):
    from autoclip import db

    db.kv_set(env.conn, "disk:low", "1")  # the previous process saw a low disk
    disk.set(16.0)
    assert janitor.disk_ok(env.conn, env.cfg) is False
    disk.set(18.0)
    assert janitor.disk_ok(env.conn, env.cfg) is True


# ----------------------------------------------------------------------------------------------------------
# 4. the loop
# ----------------------------------------------------------------------------------------------------------
def add_campaign(env, cid, score, status="joined"):
    c = make_campaign(id=cid, source="contentrewards", url=f"https://www.contentrewards.example/c/{cid}")
    env.seed.campaign(c)
    env.conn.execute("UPDATE campaigns SET status=?, score=? WHERE id=?", (status, score, cid))
    env.conn.commit()
    return c


class FetchSpy:
    """fetch.run stand-in: writes real footage into the configured sources_dir and returns Source records."""

    def __init__(self, env) -> None:
        self.env = env
        self.ids: list[str] = []

    def __call__(self, conn, cfg, campaign_id, *a, **k):
        from autoclip.types import Source

        self.ids.append(campaign_id)
        sha = sha_of(f"{campaign_id}-fetched-{len(self.ids)}")
        p = cfg.sources_dir / campaign_id / f"{sha[:12]}.mp4"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\x00" * 128)
        return [Source(campaign_id=campaign_id, path=str(p), sha256=sha)]


class ClipSpy:
    def __init__(self) -> None:
        self.shas: list[str] = []

    def __call__(self, conn, cfg, source, campaign):
        self.shas.append(source.sha256)
        return []


def install_stages(monkeypatch, env):
    import autoclip.clip as clipmod
    import autoclip.fetch as fetchmod

    fetch, clip = FetchSpy(env), ClipSpy()
    monkeypatch.setattr(fetchmod, "run", fetch)
    monkeypatch.setattr(clipmod, "run", clip)
    return fetch, clip


def log_records(env) -> list[dict]:
    out: list[dict] = []
    logs = env.cfg.logs_dir
    for p in sorted(logs.glob("*.jsonl")) if logs.exists() else []:
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def owner_notes(env, needle: str) -> int:
    """How many times the owner was told about `needle`: the larger of the notify_owner log events and the
    needs-you.md lines that carry it (the file is the record, the log event is the trigger)."""
    logged = sum(1 for r in log_records(env) if r.get("notify_owner") and needle in str(r.get("msg", "")).lower())
    path = env.cfg.logs_dir / "needs-you.md"
    lines = [ln for ln in (path.read_text(encoding="utf-8").splitlines() if path.exists() else [])
             if needle in ln.lower()]
    return max(logged, len(lines))


def log_count(env, needle: str) -> int:
    return sum(1 for r in log_records(env) if needle in str(r.get("msg", "")).lower())


def ready_clip_world(env, tmp_path, name="ready-clip.mp4"):
    pick_campaign(env, make_campaign(id="cr-1"))
    video = tmp_path / name
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    seed_ready_clip(env, campaign_id="cr-1", path=video)
    return video


def set_last_sweep(env, minutes_ago: float | None) -> None:
    from autoclip import db

    if minutes_ago is None:
        env.conn.execute("DELETE FROM kv WHERE key='janitor:last'")
        env.conn.commit()
    else:
        db.kv_set(env.conn, "janitor:last", (utcnow() - timedelta(minutes=minutes_ago)).isoformat())


def test_a_low_disk_pauses_fetch_and_clip_but_posting_continues(env, monkeypatch, tmp_path, disk):
    video = ready_clip_world(env, tmp_path)
    add_campaign(env, "cr-2", 80, "joined")
    fetch, clip = install_stages(monkeypatch, env)
    spy = install_post_spy(monkeypatch)
    disk.set(5.0)
    run_loop_once(env)
    assert fetch.ids == [] and clip.shas == [], "no downloads and no clipping while the disk is low"
    assert len(spy.calls) == 1 and str(spy.calls[0]["video_path"]) == str(video), "posting must go on"
    assert env.rows("SELECT sha256 FROM sources WHERE campaign_id='cr-2'") == []
    run_loop_once(env)
    assert fetch.ids == [] and clip.shas == []
    assert len(spy.calls) == 1


def test_the_same_tick_fetches_and_clips_once_space_is_back(env, monkeypatch, tmp_path, disk):
    """Control for the test above: nothing else in the setup stops the fetch and the clip."""
    add_campaign(env, "cr-2", 80, "joined")
    fetch, clip = install_stages(monkeypatch, env)
    disk.set(5.0)
    run_loop_once(env)
    assert fetch.ids == []
    disk.set(100.0)
    run_loop_once(env)
    assert fetch.ids == ["cr-2"]
    run_loop_once(env)
    assert len(clip.shas) == 1, "the freshly fetched source is clipped on the next tick"


def test_a_low_disk_tick_runs_a_sweep_even_when_one_just_ran(env, monkeypatch, tmp_path, disk, world):
    install_stages(monkeypatch, env)
    cid = world.campaign("cr-9", "open")
    sha, _src = world.source(cid, "ep")
    _id, bad_clip, _side = world.clip(cid, sha, "excluded", "bad")
    set_last_sweep(env, 1)  # a sweep ran a minute ago: only the disk guard can ask for another
    disk.set(5.0)
    run_loop_once(env)
    assert not bad_clip.exists(), "space is short, so the loop frees what it can right away"


def test_one_owner_notification_and_one_log_line_per_low_episode(env, monkeypatch, disk):
    install_stages(monkeypatch, env)
    for free in (5.0, 6.0, 12.0, 16.0):  # 16 is above the minimum but not above minimum + 2: still the same episode
        disk.set(free)
        run_loop_once(env)
    assert log_count(env, "disk low") >= 1
    assert owner_notes(env, "disk low") == 1, "one notification for the whole episode"
    assert log_count(env, "disk ok") == 0
    notes = (env.cfg.logs_dir / "needs-you.md").read_text(encoding="utf-8")
    line = next(ln for ln in notes.splitlines() if "disk low" in ln.lower())
    assert re.search(r"disk low: \d+(\.\d+)? GB free on .+; downloads and clipping paused until space frees", line), line
    disk.set(100.0)
    run_loop_once(env)
    run_loop_once(env)
    assert log_count(env, "disk ok") == 1, "recovery is logged once"
    assert owner_notes(env, "disk low") == 1
    disk.set(4.0)
    run_loop_once(env)
    run_loop_once(env)
    assert owner_notes(env, "disk low") == 2, "a new low episode tells the owner again"


def test_a_healthy_disk_never_notifies_or_logs_disk_events(env, monkeypatch, disk):
    install_stages(monkeypatch, env)
    disk.set(300.0)
    run_loop_once(env)
    run_loop_once(env)
    assert owner_notes(env, "disk low") == 0
    assert log_count(env, "disk low") == 0 and log_count(env, "disk ok") == 0


def test_a_source_the_janitor_deleted_is_never_fetched_or_clipped_again(env, monkeypatch, janitor, world):
    """The crash window: clips are saved but the `clipped:` marker never was. Without a rule the loop would
    take the source for unclipped work. Its footage is gone, the row stays, and the loop must leave it alone."""
    fetch, clip = install_stages(monkeypatch, env)
    add_campaign(env, "cr-3", 70, "joined")
    sha, src = world.source("cr-3", "episode")
    world.clip("cr-3", sha, "excluded", "weak")
    work = world.workdir(sha)
    res = janitor.sweep(env.conn, env.cfg, now=NOW)
    assert not src.exists() and not work.exists() and res["errors"] == []
    for _ in range(3):
        run_loop_once(env)
    assert fetch.ids == [], "the campaign still has a sources row, so there is nothing to download again"
    assert clip.shas == [], "a source with no footage left must not be handed to the clip stage"
    assert world.source_rows() == [sha]
    assert not src.exists()


def test_a_source_deleted_for_no_speech_is_not_clipped_again(env, monkeypatch, janitor, world):
    fetch, clip = install_stages(monkeypatch, env)
    add_campaign(env, "cr-4", 70, "joined")
    sha, src = world.source("cr-4", "silent")
    world.kv(f"nospeech:{sha}", "1")
    janitor.sweep(env.conn, env.cfg, now=NOW)
    assert not src.exists()
    run_loop_once(env)
    run_loop_once(env)
    assert fetch.ids == [] and clip.shas == []


def test_a_source_that_still_has_its_footage_is_clipped(env, monkeypatch, world):
    """Control for the two tests above: the same campaign with footage and no clips yet does get clipped."""
    fetch, clip = install_stages(monkeypatch, env)
    add_campaign(env, "cr-5", 70, "joined")
    sha, src = world.source("cr-5", "fresh")
    run_loop_once(env)
    assert clip.shas == [sha]
    assert src.exists(), "a clipped source with no clip rows yet is not deleted"


def test_the_sweep_is_rate_limited_to_janitor_every_min(env, monkeypatch, world):
    from autoclip import db

    install_stages(monkeypatch, env)
    cid = world.campaign("cr-9", "open")
    sha, _src = world.source(cid, "ep")
    _id, bad, _side = world.clip(cid, sha, "excluded", "bad")
    set_last_sweep(env, 10)  # default every 30 minutes: not due yet
    run_loop_once(env)
    assert bad.exists(), "a sweep 10 minutes ago means no new sweep now"
    set_last_sweep(env, 31)
    run_loop_once(env)
    assert not bad.exists(), "31 minutes later the sweep is due"
    last = db.kv_get(env.conn, "janitor:last")
    assert last and datetime.fromisoformat(last), "janitor:last records the time of the sweep"


def test_the_first_tick_ever_sweeps(env, monkeypatch, world):
    from autoclip import db

    install_stages(monkeypatch, env)
    cid = world.campaign("cr-9", "done")
    _sha, src = world.source(cid, "ep")
    assert db.kv_get(env.conn, "janitor:last") is None
    run_loop_once(env)
    assert not src.exists()
    assert db.kv_get(env.conn, "janitor:last")


def test_janitor_every_min_setting_changes_the_interval(env, monkeypatch, world):
    install_stages(monkeypatch, env)
    reload(env, janitor_every_min=5)
    cid = world.campaign("cr-9", "open")
    sha, _src = world.source(cid, "ep")
    _id, bad, _side = world.clip(cid, sha, "excluded", "bad")
    set_last_sweep(env, 10)
    run_loop_once(env)
    assert not bad.exists(), "10 minutes is past a 5 minute interval"


def test_a_sweep_runs_right_after_a_clip_run_even_when_one_just_ran(env, monkeypatch, world):
    fetch, clip = install_stages(monkeypatch, env)
    add_campaign(env, "cr-5", 70, "joined")
    world.source("cr-5", "fresh")
    other = world.campaign("cr-9", "open")
    sha, _ = world.source(other, "ep")
    _id, bad, _side = world.clip(other, sha, "excluded", "bad")
    set_last_sweep(env, 1)
    run_loop_once(env)
    assert len(clip.shas) == 1
    assert not bad.exists(), "finishing a clip run frees the space it just made reclaimable"


def test_a_sweep_runs_right_after_a_post_publishes(env, monkeypatch, tmp_path, world):
    install_stages(monkeypatch, env)
    ready_clip_world(env, tmp_path)
    other = world.campaign("cr-9", "open")
    sha, _ = world.source(other, "ep")
    _id, bad, _side = world.clip(other, sha, "excluded", "bad")
    spy = install_post_spy(monkeypatch)
    set_last_sweep(env, 1)
    run_loop_once(env)
    assert len(spy.calls) == 1
    assert not bad.exists(), "a published post triggers a sweep"


def test_the_loop_never_deletes_the_ready_clip_it_is_about_to_post(env, monkeypatch, tmp_path, disk):
    install_stages(monkeypatch, env)
    video = ready_clip_world(env, tmp_path)
    spy = install_post_spy(monkeypatch)
    disk.set(2.0)  # low disk means an immediate sweep: the clip is still ready in an open campaign
    set_last_sweep(env, None)
    run_loop_once(env)
    assert len(spy.calls) == 1 and video.exists()


def test_a_janitor_event_is_logged_when_something_was_deleted(env, monkeypatch, world):
    install_stages(monkeypatch, env)
    cid = world.campaign("cr-9", "done")
    world.source(cid, "ep")
    run_loop_once(env)
    events = [r for r in log_records(env) if r.get("stage") == "janitor" or str(r.get("msg", "")).lower() == "janitor"
              or str(r.get("msg", "")).lower().startswith("janitor")]
    assert events, "one janitor event with the counts when anything was deleted"


def test_no_janitor_event_when_nothing_was_deleted(env, monkeypatch):
    install_stages(monkeypatch, env)
    run_loop_once(env)
    events = [r for r in log_records(env) if r.get("stage") == "janitor" or str(r.get("msg", "")).lower() == "janitor"]
    assert events == []


# ----------------------------------------------------------------------------------------------------------
# 5. CLI
# ----------------------------------------------------------------------------------------------------------
def cli_scene(world):
    cid = world.campaign("cr-over", "done")
    sha, src = world.source(cid, "ep", size=2048)
    _i, clip, _s = world.clip(cid, sha, "ready", "c", size=4096)
    return src, clip


def test_cli_clean_dry_run_says_would_delete_exits_zero_and_deletes_nothing(env, world, capsys):
    from autoclip import cli

    src, clip = cli_scene(world)
    code = cli.main(["--home", str(env.home), "clean", "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0
    assert "would delete" in out.lower()
    assert re.search(r"would delete\s+(\d+)\s+files?", out, re.I) and \
        int(re.search(r"would delete\s+(\d+)\s+files?", out, re.I).group(1)) >= 3
    assert src.exists() and clip.exists()


def test_cli_clean_deletes_and_prints_the_count_and_gigabytes(env, world, capsys):
    from autoclip import cli

    src, clip = cli_scene(world)
    code = cli.main(["--home", str(env.home), "clean"])
    out = capsys.readouterr().out
    assert code == 0
    m = re.search(r"deleted\s+(\d+)\s+files?,\s+freed\s+(\d+\.\d+)\s+GB", out, re.I)
    assert m, out
    assert int(m.group(1)) >= 3
    assert not src.exists() and not clip.exists()
    assert "would delete" not in out.lower()


def test_cli_clean_prints_errors_and_still_exits_zero(env, world, capsys, tmp_path):
    from autoclip import cli

    cid = world.campaign("cr-over", "done")
    precious = world.write(tmp_path / "Documents" / "thesis.mp4", 100)
    world.source(cid, "bad-row", with_file=False, path=precious)
    code = cli.main(["--home", str(env.home), "clean"])
    out = capsys.readouterr()
    assert code == 0
    assert precious.exists()
    assert "thesis.mp4" in out.out + out.err, "the skipped path is shown to the operator"
