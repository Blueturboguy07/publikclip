"""Held clip file retention in the janitor and clip-hold / clip-release CLI (spec: ROUND-SPEC.md).

Written strictly from ROUND-SPEC.md and the public contract used by existing janitor,
clip-hold, loop, and remote visibility tests. Nothing here reads autoclip/src.

Rules covered:
  1. Janitor keeps the file (and sidecar) of a clip with a `clip_hold:<id>` kv row for
     `HOLD_KEEP_H = 72` hours counted from that row's `ts`. Clip stays excluded (never posted)
     and `clip-release` works during that window.
  2. After 72 hours the held clip is treated like any other excluded clip and its file is
     deleted by the janitor's normal rule (the kv row may stay).
  3. `clip-release` removes the `clip_hold:<id>` kv row when putting the clip back to ready.
  4. Excluded clips without a hold row, and failed clips, are deleted exactly as today.
  5. `clip-hold` help text and its printed line say the file is kept for 72 hours and then deleted.
  6. A hold row whose `ts` is missing or unreadable never crashes the janitor pass and keeps the
     file until 72 hours have elapsed (either from first sight or from the clip's own row).
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import shutil
from collections import namedtuple
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from conftest import MIDDAY, iso, make_campaign
from loopclock import FakeClock
from loopkit import (
    HOOK,
    install_post_spy,
    neutralize_stages,
    pick_campaign,
    run_loop_once,
    utcnow,
)
from test_remote import Desk

NOW = MIDDAY
GB = 10**9
CID_A = "cr-keep-a"
TITLE_A = "Podcast Keep Alpha"
BOTH = ["instagram", "youtube"]

_Usage = namedtuple("usage", "total used free")


# ----------------------------------------------------------------------------------------------------------
# helpers and fixtures
# ----------------------------------------------------------------------------------------------------------
class FakeDisk:
    """Deterministic disk_usage stand-in so host free space never alters loop sweeps."""

    def __init__(self, free_gb: float = 500.0) -> None:
        self.free_gb = free_gb

    def __call__(self, _path):
        free = int(round(self.free_gb * GB))
        total = 2000 * GB
        return _Usage(total, total - free, free)


@pytest.fixture(autouse=True)
def fake_disk(monkeypatch):
    disk = FakeDisk()
    monkeypatch.setattr(shutil, "disk_usage", disk)
    return disk


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    return FakeClock(NOW).install(monkeypatch)


@pytest.fixture
def janitor():
    return importlib.import_module("autoclip.janitor")


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


def run_cli(capsys, *argv: str) -> tuple[int, str, str]:
    """Run `autoclip.cli.main(list(argv))` and return (exit_code, stdout, stdout + stderr)."""
    from autoclip import cli

    capsys.readouterr()
    try:
        code = cli.main(list(argv))
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    if code is None:
        code = 0
    captured = capsys.readouterr()
    return code, captured.out, captured.out + captured.err


def kv_get(env, key: str):
    from autoclip import db

    return db.kv_get(env.conn, key)


def kv_set(env, key: str, value) -> None:
    from autoclip import db

    db.kv_set(env.conn, key, value)


def kv_row_exists(env, key: str) -> bool:
    return bool(env.rows("SELECT key FROM kv WHERE key=?", (key,)))


def clip_status(env, clip_id: str) -> str | None:
    rows = env.rows("SELECT status FROM clips WHERE id=?", (clip_id,))
    return rows[0][0] if rows else None


def resolved(paths) -> set[Path]:
    return {Path(p).resolve() for p in paths}


def set_file_mtime(path: Path, when: datetime) -> None:
    ts = when.timestamp()
    os.utime(path, (ts, ts))


def assert_mentions_72h_kept_and_deleted(text: str, *, where: str) -> None:
    assert re.search(r"\b72\s*(?:h|hr|hrs|hour|hours)\b", text, re.I), (
        f"{where} must mention 72 hours, got: {text!r}"
    )
    assert re.search(r"\b(?:keep\w*|kept|retain\w*)\b", text, re.I), (
        f"{where} must say the file is kept, got: {text!r}"
    )
    assert re.search(r"\bdelet\w*\b", text, re.I), (
        f"{where} must say the file is deleted afterwards, got: {text!r}"
    )


def extract_subcommand_help_block(top_help: str, subcommand: str) -> str:
    """Pull the `subcommand` entry (and any wrapped continuation lines) from `autoclip --help`."""
    lines = top_help.splitlines()
    pattern = re.compile(rf"^(\s+){re.escape(subcommand)}(?:\s+|$)")
    collected: list[str] = []
    for idx, line in enumerate(lines):
        m = pattern.match(line)
        if not m:
            continue
        indent = len(m.group(1))
        collected.append(line)
        for cont in lines[idx + 1 :]:
            if not cont.strip():
                break
            cont_indent = len(cont) - len(cont.lstrip())
            if cont_indent > indent:
                collected.append(cont)
            else:
                break
        break
    return chr(10).join(collected)


class World:
    """Real SQLite DB, real campaign/source/clip rows, and real clip files on temp disk."""

    def __init__(self, env, desk: Desk) -> None:
        self.env = env
        self.desk = desk

    @property
    def cfg(self):
        return self.env.cfg

    @property
    def conn(self):
        return self.env.conn

    def campaign(
        self,
        cid: str = CID_A,
        title: str = TITLE_A,
        *,
        status: str = "joined",
        score: float = 60.0,
        platforms: list[str] | None = None,
    ) -> str:
        plats = list(platforms or BOTH)
        c = make_campaign(
            id=cid,
            source="contentrewards",
            url=f"https://www.contentrewards.example/c/{cid}",
            title=title,
            platforms=plats,
            cpm_by_platform={p: 3.0 for p in plats},
            score=float(score),
        )
        pick_campaign(self.env, c, status=status)
        self.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), cid))
        self.conn.commit()
        return cid

    def source(self, cid: str, name: str, *, created_at: datetime = NOW) -> tuple[str, Path]:
        sha = hashlib.sha256(f"{cid}/{name}".encode()).hexdigest()
        path = self.cfg.sources_dir / cid / f"{name}.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"FOOTAGE-" + name.encode() * 64)
        self.conn.execute(
            "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
            (sha, cid, str(path), created_at.isoformat()),
        )
        self.conn.commit()
        return sha, path

    def clip(
        self,
        cid: str,
        clip_id: str,
        *,
        sha: str | None = None,
        status: str = "ready",
        score: float = 80.0,
        platform: str = "instagram",
        created_at: datetime = NOW,
        mp4: bool = True,
        sidecar: bool = True,
    ) -> tuple[str, Path, Path]:
        if sha is None:
            sha, _ = self.source(cid, f"src-{clip_id}", created_at=created_at)
        path = self.cfg.clips_dir / cid / f"{clip_id}.mp4"
        ev = path.with_name(path.stem + ".evidence.json")
        if mp4:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + clip_id.encode() * 128)
        if sidecar:
            ev.parent.mkdir(parents=True, exist_ok=True)
            ev.write_text(
                json.dumps({"layers": [{"name": "context_card", "adds_info": True}]}),
                encoding="utf-8",
            )
        payload = {
            "id": clip_id,
            "campaign_id": cid,
            "source_sha256": sha,
            "path": str(path),
            "duration_s": 32.0,
            "score": float(score),
            "best_platform": platform,
            "originality": ["context_card"],
            "caption_preset": "bold",
            "card_style": "a",
            "phash": f"ph-{clip_id}",
            "caption_text": HOOK,
            "hashtags": ["#podcast", "#startup", "#founder", "#entrepreneur", "#mindset"],
            "title": "He quit a six figure job",
        }
        self.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (clip_id, cid, sha, str(path), json.dumps(payload), float(score), status, created_at.isoformat()),
        )
        self.conn.commit()
        return clip_id, path, ev

    def seed_hold(
        self,
        cid: str,
        clip_id: str,
        *,
        ts: datetime | str | None = NOW,
        raw_kv: str | None = None,
        reason: str = "weak opening",
        created_at: datetime = NOW,
        score: float = 80.0,
        sha: str | None = None,
    ) -> tuple[str, Path, Path]:
        """Seed a clip already in excluded state with a `clip_hold:<id>` kv row."""
        clip_id, path, ev = self.clip(
            cid,
            clip_id,
            sha=sha,
            status="excluded",
            score=score,
            created_at=created_at,
        )
        if raw_kv is not None:
            val = raw_kv
        else:
            ts_str = ts.isoformat() if isinstance(ts, datetime) else ts
            val = json.dumps({"reason": reason, "ts": ts_str, "by": "cli"})
        kv_set(self.env, f"clip_hold:{clip_id}", val)
        return clip_id, path, ev

    def stage(self, account: str = "ig1", now: datetime | None = None) -> dict:
        from autoclip import loop

        out = loop.post_stage(
            self.conn,
            self.cfg,
            now=now if now is not None else utcnow(),
            account_id=account,
            dry_run=True,
        )
        assert out, f"post_stage returned nothing for {account}"
        return out[0]

    def tick(self, now: datetime | None = None) -> dict:
        return self.desk.tick(now=now if now is not None else utcnow())


@pytest.fixture
def world(make_env, tmp_path, monkeypatch, public, clock):
    public.result = False
    created = iso((NOW - timedelta(days=12)).replace(hour=0, minute=0, second=0, microsecond=0))
    accounts = [
        {"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": created},
        {"id": "yt1", "platform": "youtube", "niche": "podcasts", "created_at": created},
    ]
    env = make_env(accounts)
    neutralize_stages(monkeypatch)
    return World(env, Desk(env, tmp_path, monkeypatch))


# ==========================================================================================================
# 0. Unchanged behaviour (must pass on the current code and after implementation)
# ==========================================================================================================
def test_unchanged_excluded_clip_without_hold_row_is_deleted_immediately(world, janitor):
    """Rule 4 & Expected 3: an excluded clip with no clip_hold:<id> row is deleted at the next pass."""
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.clip(CID_A, "unheld000001", status="excluded")

    res = janitor.sweep(world.conn, world.cfg, now=NOW)
    assert res["errors"] == []
    assert not mp4.exists() and not ev.exists()
    assert mp4.resolve() in resolved(res["deleted"])
    assert clip_status(world.env, cid) == "excluded"


def test_unchanged_failed_clip_is_deleted_immediately(world, janitor):
    """Rule 4: a failed clip is deleted at the next pass exactly as today."""
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.clip(CID_A, "failed000001", status="failed")

    res = janitor.sweep(world.conn, world.cfg, now=NOW)
    assert res["errors"] == []
    assert not mp4.exists() and not ev.exists()
    assert mp4.resolve() in resolved(res["deleted"])
    assert clip_status(world.env, cid) == "failed"


def test_unchanged_ready_clip_is_kept_by_janitor(world, janitor):
    """Control: a ready clip in an active campaign keeps its file across janitor passes."""
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.clip(CID_A, "ready0000001", status="ready")

    res = janitor.sweep(world.conn, world.cfg, now=NOW)
    assert res["errors"] == []
    assert mp4.exists() and ev.exists()
    assert mp4.resolve() not in resolved(res["deleted"])
    assert clip_status(world.env, cid) == "ready"


def test_unchanged_held_state_clip_is_never_picked_for_posting(world, monkeypatch):
    """Expected 4 (unchanged posting gate): an excluded clip with a hold row is never picked or posted."""
    world.campaign(CID_A, TITLE_A)
    held_id, held_mp4, _ = world.seed_hold(CID_A, "nopost000001", ts=NOW, score=99.0)
    # Mark a sweep as just completed so the loop's post stage runs while the file is still on disk.
    kv_set(world.env, "janitor:last", NOW.isoformat())
    spy = install_post_spy(monkeypatch)

    stage = world.stage("ig1", now=NOW)
    assert stage["action"] == "skip"

    plan_ig1 = next(e for e in world.tick(now=NOW)["post_plan"] if e["account"] == "ig1")
    assert plan_ig1["action"] == "skip"

    run_loop_once(world.env, how="api")
    assert spy.calls == [], f"held clip must never be posted, got {spy.calls}"
    assert held_mp4.exists(), "control check: file was on disk when posting ran"

    # Even with a lower-scored ready backup clip, only the backup is picked and posted.
    backup_id, backup_mp4, _ = world.clip(CID_A, "backup000002", status="ready", score=50.0)
    stage_with_backup = world.stage("ig1", now=NOW)
    assert stage_with_backup["action"] == "would_post"
    assert str(stage_with_backup["clip"]) == backup_id

    run_loop_once(world.env, how="api")
    assert len(spy.calls) == 1
    assert Path(spy.calls[0]["video_path"]).resolve() == backup_mp4.resolve()
    assert str(held_id) != str(backup_id)


# ==========================================================================================================
# 1. Rules 1 & 2: janitor keeps held clip files for HOLD_KEEP_H = 72 hours from hold ts, then deletes
# ==========================================================================================================
def test_janitor_exposes_hold_keep_h_constant_of_72(janitor):
    """Rule 1: HOLD_KEEP_H is 72 hours."""
    assert hasattr(janitor, "HOLD_KEEP_H"), "autoclip.janitor must define HOLD_KEEP_H"
    assert janitor.HOLD_KEEP_H == 72


def test_janitor_keeps_held_clip_and_sidecar_within_72_hours(world, janitor):
    """Rule 1: held clip mp4 and sidecar survive janitor passes throughout the 72-hour hold window."""
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.seed_hold(CID_A, "keep72h00001", ts=NOW)

    for offset in (timedelta(0), timedelta(hours=24), timedelta(hours=71, minutes=59)):
        res = janitor.sweep(world.conn, world.cfg, now=NOW + offset)
        assert res["errors"] == []
        assert mp4.exists() and ev.exists(), f"held clip must survive at +{offset}"
        deleted = resolved(res["deleted"])
        assert mp4.resolve() not in deleted and ev.resolve() not in deleted
        assert clip_status(world.env, cid) == "excluded"


@pytest.mark.parametrize(
    "after_expiry",
    [timedelta(hours=72, seconds=1), timedelta(hours=73)],
    ids=["72h+1s", "73h"],
)
def test_janitor_deletes_held_clip_after_72_hours_and_is_idempotent(world, janitor, after_expiry):
    """Rule 1 & Rule 2: kept just before 72 hours, deleted once past 72 hours, and later sweeps are clean."""
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.seed_hold(CID_A, "expire000001", ts=NOW)

    # Just before expiry: file must still be kept.
    before_res = janitor.sweep(world.conn, world.cfg, now=NOW + timedelta(hours=71, minutes=59))
    assert before_res["errors"] == []
    assert mp4.exists() and ev.exists(), "held clip must still be kept before 72 hours"

    # Past 72 hours: file and sidecar are deleted by the janitor's normal excluded rule.
    res = janitor.sweep(world.conn, world.cfg, now=NOW + after_expiry)
    assert res["errors"] == []
    assert not mp4.exists() and not ev.exists(), f"held clip must be deleted at +{after_expiry}"
    assert mp4.resolve() in resolved(res["deleted"])
    assert res["freed_bytes"] > 0
    assert clip_status(world.env, cid) == "excluded"

    # Rule 2 notes the kv row may stay; either way, a subsequent sweep must not error.
    again = janitor.sweep(world.conn, world.cfg, now=NOW + after_expiry + timedelta(hours=1))
    assert again["errors"] == []
    assert mp4.resolve() not in resolved(again["deleted"])


def test_janitor_counts_72_hours_from_hold_ts_not_clip_created_at_or_mtime(world, janitor):
    """Rule 1 & Rule 2: the 72-hour clock starts from the clip_hold:<id> ts, not created_at or mtime."""
    world.campaign(CID_A, TITLE_A)
    ten_days_ago = NOW - timedelta(days=10)

    # Case A: old clip (created & mtime 10 days ago), held freshly at NOW.
    old_cid, old_mp4, old_ev = world.seed_hold(
        CID_A, "oldclip00001", ts=NOW, created_at=ten_days_ago
    )
    set_file_mtime(old_mp4, ten_days_ago)
    set_file_mtime(old_ev, ten_days_ago)

    # Case B: fresh clip (created & mtime at NOW), hold ts already 73 hours old.
    fresh_cid, fresh_mp4, fresh_ev = world.seed_hold(
        CID_A, "freshcl00002", ts=NOW - timedelta(hours=73), created_at=NOW
    )

    res0 = janitor.sweep(world.conn, world.cfg, now=NOW + timedelta(hours=1))
    assert res0["errors"] == []
    assert old_mp4.exists() and old_ev.exists(), "fresh hold ts must protect even a 10-day-old clip"
    assert not fresh_mp4.exists() and not fresh_ev.exists(), "expired hold ts must delete even a freshly created clip"
    assert clip_status(world.env, old_cid) == "excluded"
    assert clip_status(world.env, fresh_cid) == "excluded"

    res71 = janitor.sweep(world.conn, world.cfg, now=NOW + timedelta(hours=71))
    assert old_mp4.exists() and old_ev.exists()

    res73 = janitor.sweep(world.conn, world.cfg, now=NOW + timedelta(hours=73))
    assert res73["errors"] == []
    assert not old_mp4.exists() and not old_ev.exists()


def test_janitor_parses_hold_ts_with_utc_z_suffix(world, janitor):
    """Rule 1 & Rule 2: ISO 8601 timestamps ending with Z are parsed properly."""
    world.campaign(CID_A, TITLE_A)
    z_ts = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    _cid, mp4, ev = world.seed_hold(CID_A, "zformat00001", ts=z_ts)

    res71 = janitor.sweep(world.conn, world.cfg, now=NOW + timedelta(hours=71))
    assert res71["errors"] == []
    assert mp4.exists() and ev.exists()

    res73 = janitor.sweep(world.conn, world.cfg, now=NOW + timedelta(hours=73))
    assert res73["errors"] == []
    assert not mp4.exists() and not ev.exists()


def test_janitor_sweep_mixed_clips_judges_each_clip_independently(world, janitor):
    """Rules 1, 2 & 4: in a mixed sweep, only fresh held clips and ready clips survive."""
    world.campaign(CID_A, TITLE_A)
    sha, _ = world.source(CID_A, "ep-mixed")

    _, fresh_mp4, fresh_ev = world.seed_hold(CID_A, "mixhold00001", sha=sha, ts=NOW - timedelta(hours=1))
    _, edge_mp4, edge_ev = world.seed_hold(
        CID_A, "mixhold00002", sha=sha, ts=NOW - timedelta(hours=71, minutes=59)
    )
    _, exp_mp4, exp_ev = world.seed_hold(CID_A, "mixhold00003", sha=sha, ts=NOW - timedelta(hours=73))
    _, excl_mp4, excl_ev = world.clip(CID_A, "mixexcl00004", sha=sha, status="excluded")
    # Prefix neighbour of a held id must not inherit protection from clip_hold:mixhold00001.
    _, pref_mp4, pref_ev = world.clip(CID_A, "mixhold00001extra", sha=sha, status="excluded")
    _, fail_mp4, fail_ev = world.clip(CID_A, "mixfail00005", sha=sha, status="failed")
    _, ready_mp4, ready_ev = world.clip(CID_A, "mixrdy000006", sha=sha, status="ready")

    res = janitor.sweep(world.conn, world.cfg, now=NOW)
    assert res["errors"] == []
    deleted = resolved(res["deleted"])

    for p, side in ((fresh_mp4, fresh_ev), (edge_mp4, edge_ev), (ready_mp4, ready_ev)):
        assert p.exists() and side.exists(), f"expected {p.name} and sidecar to survive"
        assert p.resolve() not in deleted

    for p, side in ((exp_mp4, exp_ev), (excl_mp4, excl_ev), (pref_mp4, pref_ev), (fail_mp4, fail_ev)):
        assert not p.exists() and not side.exists(), f"expected {p.name} and sidecar to be deleted"
        assert p.resolve() in deleted


def test_janitor_dry_run_respects_hold_window(world, janitor):
    """Rules 1 & 2: dry_run reports expired held clips as deletable and omits fresh held clips."""
    world.campaign(CID_A, TITLE_A)
    _, fresh_mp4, fresh_ev = world.seed_hold(CID_A, "dryfresh0001", ts=NOW)
    _, exp_mp4, exp_ev = world.seed_hold(CID_A, "dryexpir0002", ts=NOW - timedelta(hours=73))

    res = janitor.sweep(world.conn, world.cfg, now=NOW, dry_run=True)
    assert res["errors"] == []
    deleted = resolved(res["deleted"])
    assert fresh_mp4.resolve() not in deleted
    assert exp_mp4.resolve() in deleted
    # dry_run must not actually remove any file on disk.
    assert fresh_mp4.exists() and fresh_ev.exists()
    assert exp_mp4.exists() and exp_ev.exists()


# ==========================================================================================================
# 2. Rule 6: missing or unreadable hold ts never crashes janitor
# ==========================================================================================================
BAD_HOLD_VALUES = [
    pytest.param(json.dumps({"reason": "x", "by": "cli"}), id="missing-ts-key"),
    pytest.param(json.dumps({"reason": "x", "ts": None, "by": "cli"}), id="ts-null"),
    pytest.param(json.dumps({"reason": "x", "ts": "", "by": "cli"}), id="ts-empty"),
    pytest.param(json.dumps({"reason": "x", "ts": "not-a-timestamp", "by": "cli"}), id="ts-garbage"),
    pytest.param(json.dumps({"reason": "x", "ts": 1234567890, "by": "cli"}), id="ts-int"),
    pytest.param("{not valid json", id="invalid-json"),
    pytest.param("", id="empty-kv"),
    pytest.param(json.dumps(["not", "a", "dict"]), id="json-list"),
    pytest.param(
        json.dumps({"reason": "x", "ts": NOW.replace(tzinfo=None).isoformat(), "by": "cli"}),
        id="ts-naive-iso",
    ),
]


@pytest.mark.parametrize("raw_kv", BAD_HOLD_VALUES)
def test_janitor_unreadable_or_missing_hold_ts_keeps_until_72h_then_deletes_without_crash(
    world, janitor, raw_kv
):
    """Rule 6: bad/missing ts keeps a freshly created clip for 72h, deletes at 73h, and never crashes."""
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.seed_hold(CID_A, "badts0000001", raw_kv=raw_kv, created_at=NOW)
    _, unheld_mp4, unheld_ev = world.clip(CID_A, "unheldnbr001", status="excluded", created_at=NOW)

    # Pass 1 at NOW: must not crash, keeps held clip, still deletes unheld excluded neighbour.
    res0 = janitor.sweep(world.conn, world.cfg, now=NOW)
    assert res0["errors"] == []
    assert mp4.exists() and ev.exists(), f"bad hold row ({raw_kv!r}) must keep clip at t=0"
    assert not unheld_mp4.exists() and not unheld_ev.exists()

    # Pass 2 at +71h: still within 72 hours (both from first sight and from created_at).
    res71 = janitor.sweep(world.conn, world.cfg, now=NOW + timedelta(hours=71))
    assert res71["errors"] == []
    assert mp4.exists() and ev.exists(), f"bad hold row ({raw_kv!r}) must still keep clip at +71h"

    # Pass 3 at +73h: expired under both first-seen and clip-row-age rules.
    res73 = janitor.sweep(world.conn, world.cfg, now=NOW + timedelta(hours=73))
    assert res73["errors"] == []
    assert not mp4.exists() and not ev.exists(), f"bad hold row ({raw_kv!r}) must expire by +73h"
    assert clip_status(world.env, cid) == "excluded"


def test_janitor_unreadable_hold_ts_on_old_clip_never_crashes_and_expires_within_73h(world, janitor):
    """Rule 6: corrupt hold row on an old clip (>72h) never crashes and is gone by first-seen + 73h."""
    world.campaign(CID_A, TITLE_A)
    old_created = NOW - timedelta(hours=100)
    _, old_mp4, old_ev = world.seed_hold(CID_A, "oldbadts0001", raw_kv="{corrupt", created_at=old_created)
    _, fresh_mp4, fresh_ev = world.seed_hold(CID_A, "newbadts0002", raw_kv="{corrupt", created_at=NOW)
    _, unheld_mp4, unheld_ev = world.clip(CID_A, "unheldold003", status="excluded")

    # First sweep at NOW: never crashes; fresh corrupt hold stays; unheld excluded is deleted.
    # (Rule 6 allows old_mp4 to be either deleted now via clip row age or kept until NOW + 72h.)
    res0 = janitor.sweep(world.conn, world.cfg, now=NOW)
    assert res0["errors"] == []
    assert fresh_mp4.exists() and fresh_ev.exists()
    assert not unheld_mp4.exists() and not unheld_ev.exists()

    # By NOW + 73h both corrupt holds are past 72h under either Rule 6 strategy.
    res73 = janitor.sweep(world.conn, world.cfg, now=NOW + timedelta(hours=73))
    assert res73["errors"] == []
    assert not old_mp4.exists() and not old_ev.exists()
    assert not fresh_mp4.exists() and not fresh_ev.exists()


# ==========================================================================================================
# 3. Rule 5: clip-hold help text and printed line mention 72 hours kept and then deleted
# ==========================================================================================================
def test_clip_hold_help_mentions_72_hour_retention_and_deletion(world, capsys):
    """Rule 5: clip-hold help text says the file is kept for 72 hours and then deleted."""
    code_sub, _out_sub, text_sub = run_cli(capsys, "clip-hold", "--help")
    assert "invalid choice" not in text_sub, "clip-hold subcommand must exist"
    assert code_sub == 0, text_sub

    code_top, _out_top, text_top = run_cli(capsys, "--help")
    assert code_top == 0, text_top
    top_block = extract_subcommand_help_block(text_top, "clip-hold")

    combined_help = text_sub + chr(10) + top_block
    assert_mentions_72h_kept_and_deleted(combined_help, where="clip-hold help text")


@pytest.mark.parametrize(
    "extra_args",
    [("--reason", "weak opening"), ()],
    ids=["with-reason", "without-reason"],
)
def test_clip_hold_printed_line_mentions_72_hour_retention_and_deletion(world, capsys, extra_args):
    """Rule 5: clip-hold printed line says the file is kept for 72 hours and then deleted."""
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.clip(CID_A, "print72h0001")

    code, stdout, text = run_cli(capsys, "clip-hold", cid, *extra_args)
    assert "invalid choice" not in text, "clip-hold subcommand must exist"
    assert code == 0, text

    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    assert len(lines) == 1, f"expected a single printed line, got {lines!r}"
    line = lines[0]
    assert f"held {cid}" in line and TITLE_A in line, f"unexpected printed line: {line!r}"
    assert_mentions_72h_kept_and_deleted(line, where="clip-hold printed line")


# ==========================================================================================================
# 4. End-to-end Expected flows with CLI, FakeClock, janitor, and loop
# ==========================================================================================================
def test_expected_hold_sweep_release_sweep_lifecycle(world, janitor, clock, capsys):
    """Expected 1 & Rule 3: hold -> sweep keeps file -> release clears kv -> later sweeps leave file alone."""
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.clip(CID_A, "life00000001", status="ready")
    other, other_mp4, other_ev = world.clip(CID_A, "life00000002", status="ready")

    # Hold both clips at NOW.
    code1, _out1, text1 = run_cli(capsys, "clip-hold", cid, "--reason", "check hook")
    assert "invalid choice" not in text1 and code1 == 0, text1
    code2, _out2, text2 = run_cli(capsys, "clip-hold", other, "--reason", "stay held")
    assert code2 == 0, text2

    assert clip_status(world.env, cid) == "excluded"
    assert kv_row_exists(world.env, f"clip_hold:{cid}")

    # Janitor pass right after hold: file still there, status excluded.
    res1 = janitor.sweep(world.conn, world.cfg)
    assert res1["errors"] == []
    assert mp4.exists() and ev.exists()
    assert clip_status(world.env, cid) == "excluded"
    assert kv_row_exists(world.env, f"clip_hold:{cid}")

    # Another janitor pass 24 hours later: still kept.
    clock.advance(timedelta(hours=24))
    res2 = janitor.sweep(world.conn, world.cfg)
    assert res2["errors"] == []
    assert mp4.exists() and ev.exists()
    assert clip_status(world.env, cid) == "excluded"

    # Release: status back to ready, clip_hold:<id> kv row removed, other clip's hold row intact.
    rel_code, _rel_out, rel_text = run_cli(capsys, "clip-release", cid)
    assert "invalid choice" not in rel_text and rel_code == 0, rel_text
    assert clip_status(world.env, cid) == "ready"
    assert kv_get(world.env, f"clip_hold:{cid}") is None
    assert not kv_row_exists(world.env, f"clip_hold:{cid}"), "clip-release must delete the kv row"
    assert kv_row_exists(world.env, f"clip_hold:{other}"), "other held clip's kv row must stay"

    # Later janitor passes (immediately and well past 72 hours) leave the released clip alone.
    res3 = janitor.sweep(world.conn, world.cfg)
    assert res3["errors"] == []
    assert mp4.exists() and ev.exists()
    assert clip_status(world.env, cid) == "ready"

    clock.advance(timedelta(hours=60))  # 84 hours since original hold
    res4 = janitor.sweep(world.conn, world.cfg)
    assert res4["errors"] == []
    assert mp4.exists() and ev.exists(), "released ready clip must survive past 72h"
    assert not other_mp4.exists() and not other_ev.exists(), "unreleased clip expires after 72h"


def test_expected_hold_advance_clock_73h_janitor_deletes_file_and_release_refuses(
    world, janitor, clock, capsys
):
    """Expected 2 & Rule 2: hold clip, advance FakeClock 73 hours, run janitor -> file deleted, release refuses."""
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.clip(CID_A, "clk73h000001", status="ready")

    code, _out, text = run_cli(capsys, "clip-hold", cid, "--reason", "weak opening")
    assert "invalid choice" not in text and code == 0, text
    assert mp4.exists() and ev.exists()

    # At 71h 59m the file is still protected.
    clock.set(NOW + timedelta(hours=71, minutes=59))
    res_before = janitor.sweep(world.conn, world.cfg)
    assert res_before["errors"] == []
    assert mp4.exists() and ev.exists()

    # Move the clock to 73 hours: janitor deletes file and sidecar.
    clock.set(NOW + timedelta(hours=73))
    res_after = janitor.sweep(world.conn, world.cfg)
    assert res_after["errors"] == []
    assert not mp4.exists() and not ev.exists()
    assert mp4.resolve() in resolved(res_after["deleted"])
    assert clip_status(world.env, cid) == "excluded"

    # Release now refuses because the mp4 is gone.
    rel_code, _rel_out, rel_text = run_cli(capsys, "clip-release", cid)
    assert "invalid choice" not in rel_text
    assert rel_code == 1
    assert "not released: file gone" in rel_text
    assert clip_status(world.env, cid) == "excluded"


def test_expected_cli_clean_keeps_held_clip_within_72h_and_deletes_at_73h(world, clock, capsys):
    """Rules 1 & 2 via `autoclip clean` CLI with controllable clock."""
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.clip(CID_A, "clean72h0001", status="ready")

    code, _out, text = run_cli(capsys, "clip-hold", cid, "--reason", "hold for review")
    assert "invalid choice" not in text and code == 0, text

    clock.advance(timedelta(hours=1))
    c1, _o1, t1 = run_cli(capsys, "--home", str(world.env.home), "clean")
    assert c1 == 0, t1
    assert mp4.exists() and ev.exists(), "`autoclip clean` must keep held clip within 72 hours"

    clock.set(NOW + timedelta(hours=73))
    c2, _o2, t2 = run_cli(capsys, "--home", str(world.env.home), "clean")
    assert c2 == 0, t2
    assert not mp4.exists() and not ev.exists(), "`autoclip clean` must delete held clip after 72 hours"


def test_expected_held_clip_survives_loop_janitor_and_is_never_posted_until_released(
    world, clock, monkeypatch, capsys
):
    """Expected 1, 3 & 4 inside the real loop: loop janitor keeps held clip, deletes unheld excluded, never posts held."""
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.clip(CID_A, "loophld00001", status="ready", score=95.0, platform="instagram")
    _, unheld_mp4, unheld_ev = world.clip(CID_A, "loopexc00002", status="excluded", platform="instagram")
    spy = install_post_spy(monkeypatch)

    code, _out, text = run_cli(capsys, "clip-hold", cid, "--reason", "check audio")
    assert "invalid choice" not in text and code == 0, text

    # Ensure the loop runs a janitor sweep on this tick (janitor:last unset).
    world.conn.execute("DELETE FROM kv WHERE key='janitor:last'")
    world.conn.commit()

    run_loop_once(world.env, how="api")
    assert spy.calls == [], "held clip must never be picked for posting by the loop"
    assert world.stage("ig1")["action"] == "skip"
    assert mp4.exists() and ev.exists(), "loop's janitor pass must keep the held clip's file"
    assert not unheld_mp4.exists() and not unheld_ev.exists(), "loop's janitor pass still deletes unheld excluded clips"

    # Advance 24 hours (same midday posting window) and run the loop again: still kept and still not posted.
    clock.advance(timedelta(hours=24))
    run_loop_once(world.env, how="api")
    assert spy.calls == []
    assert mp4.exists() and ev.exists()

    # Release the clip: it is now picked and posted by the loop.
    rel_code, _rel_out, rel_text = run_cli(capsys, "clip-release", cid)
    assert "invalid choice" not in rel_text and rel_code == 0, rel_text
    assert world.stage("ig1")["action"] == "would_post"
    assert str(world.stage("ig1")["clip"]) == cid

    run_loop_once(world.env, how="api")
    assert len(spy.calls) == 1
    assert Path(spy.calls[0]["video_path"]).resolve() == mp4.resolve()


def test_reholding_released_clip_starts_fresh_72h_window(world, janitor, clock, capsys):
    """Rules 1 & 3: releasing clears the hold row; holding again later starts a fresh 72-hour window."""
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.clip(CID_A, "rehold000001", status="ready")

    code1, _o1, t1 = run_cli(capsys, "clip-hold", cid, "--reason", "first hold")
    assert "invalid choice" not in t1 and code1 == 0, t1

    clock.set(NOW + timedelta(hours=10))
    rel_code, _ro, rt = run_cli(capsys, "clip-release", cid)
    assert "invalid choice" not in rt and rel_code == 0, rt
    assert not kv_row_exists(world.env, f"clip_hold:{cid}")

    # Hold again at +50h: new 72h window runs until +122h.
    clock.set(NOW + timedelta(hours=50))
    code2, _o2, t2 = run_cli(capsys, "clip-hold", cid, "--reason", "second hold")
    assert code2 == 0, t2

    # At +80h (80h after first hold, 30h after second hold): must still be kept.
    clock.set(NOW + timedelta(hours=80))
    res_keep = janitor.sweep(world.conn, world.cfg)
    assert res_keep["errors"] == []
    assert mp4.exists() and ev.exists()

    # At +123h (73h after second hold): now deleted.
    clock.set(NOW + timedelta(hours=123))
    res_del = janitor.sweep(world.conn, world.cfg)
    assert res_del["errors"] == []
    assert not mp4.exists() and not ev.exists()
