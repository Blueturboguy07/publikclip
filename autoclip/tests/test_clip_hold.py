"""`autoclip clip-hold` and `autoclip clip-release` (spec only: ROUND-SPEC.md).

Written from ROUND-SPEC.md and the public contract used by existing CLI, loop,
janitor, reclip, and remote visibility tests. Nothing here reads autoclip/src.

Commands under test (via `autoclip.cli.main(argv)`):
  * `autoclip clip-hold <clip_id> [--reason TEXT]`
  * `autoclip clip-release <clip_id>`

Effects under test:
  * post planner (`loop.post_stage(..., dry_run=True)`, `remote.tick()["post_plan"]`,
    and a real `loop.run(..., once=True)` pass with `install_post_spy`);
  * ready clip counts: per-lane clip buffer (`loop.clip_allowed`) and status report
    `ready` numbers (`clips.ready`, `campaigns[*].ready`, `sources[*].ready_clips`);
  * remote status report `clips.held` count (clips with `clip_hold:<id>` kv and
    status `excluded`);
  * `autoclip reclip` treats held clips like any other excluded clip, and
    `autoclip.janitor.sweep` keeps held clip files for 72 hours before deleting them.

Assumptions where the spec leaves details open (marked ASSUMPTION):
  * `clip-release` accepts a full clip id or a unique prefix of at least 6 characters,
    matching `clip-hold`, and refuses unknown / short / ambiguous ids with exit 1
    and a `not released:` message.
  * The loop log is `$AUTOCLIP_HOME/logs/loop.jsonl` (JSONL records with `level`,
    `msg`, and extra fields at top level, as in other suites).
  * For `clip-release`, the `clip released` info event identifies the released clip
    id somewhere in its JSON record.
  * `clip_hold:<id>` kv `ts` is a timezone-aware ISO 8601 timestamp parseable by
    `datetime.fromisoformat`.
"""
from __future__ import annotations

import hashlib
import importlib
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from conftest import iso, make_campaign
from loopkit import (
    HOOK,
    install_post_spy,
    neutralize_stages,
    pick_campaign,
    run_loop_once,
    utcnow,
)
from test_join_gate_nospeech import use_settings
from test_remote import NOW, Desk

CID_A = "cr-hold-a"
CID_B = "cr-hold-b"
TITLE_A = "Podcast Alpha"
TITLE_B = "Podcast Beta"
BOTH = ["instagram", "youtube"]


# ----------------------------------------------------------------------------------------------------------
# helpers and world builder
# ----------------------------------------------------------------------------------------------------------
def run_cli(capsys, *argv: str) -> tuple[int, str, str]:
    """Run `autoclip.cli.main(list(argv))` and return (exit_code, stdout, combined_output)."""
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


def loop_log_records(env) -> list[dict]:
    """Records from the loop log (`logs/loop.jsonl`)."""
    path = env.cfg.logs_dir / "loop.jsonl"
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def events_with_msg(env, msg: str) -> list[dict]:
    return [r for r in loop_log_records(env) if r.get("msg") == msg]


def db_dump(env) -> str:
    return chr(10).join(env.conn.iterdump())


def clip_status(env, clip_id: str) -> str | None:
    rows = env.rows("SELECT status FROM clips WHERE id=?", (clip_id,))
    return rows[0][0] if rows else None


def parse_iso_ts(text: str) -> datetime:
    assert isinstance(text, str) and text.strip(), f"expected ISO timestamp string, got {text!r}"
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    assert dt.tzinfo is not None and dt.utcoffset() is not None, f"timestamp {text!r} has no timezone offset"
    return dt


class World:
    """Real temporary SQLite database, real campaign/source/clip rows, and real files under cfg dirs."""

    def __init__(self, env, desk: Desk) -> None:
        self.env = env
        self.desk = desk
        self._post_n = 0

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
        source: str = "contentrewards",
        platforms: list[str] | None = None,
    ) -> str:
        from autoclip import clipsterbrief

        plats = list(platforms or BOTH)
        sf = {"clipster_brief": clipsterbrief.snapshot([], complete=True)} if source == "clipster" else {}
        c = make_campaign(
            id=cid,
            source=source,
            url=f"https://www.{source}.example/c/{cid}",
            title=title,
            platforms=plats,
            cpm_by_platform={p: 3.0 for p in plats},
            score=float(score),
            score_factors=sf,
        )
        pick_campaign(self.env, c, status=status)
        self.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), cid))
        self.conn.commit()
        return cid

    def source(self, cid: str, name: str, *, footage: bool = True) -> tuple[str, Path]:
        sha = hashlib.sha256(f"{cid}/{name}".encode()).hexdigest()
        path = self.cfg.sources_dir / cid / f"{name}.mp4"
        if footage:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"FOOTAGE-" + name.encode() * 64)
        self.conn.execute(
            "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
            (sha, cid, str(path), NOW.isoformat()),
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
        mp4: bool = True,
        sidecar: bool = True,
    ) -> tuple[str, Path, Path]:
        if sha is None:
            sha, _ = self.source(cid, f"src-{clip_id}", footage=True)
        path = self.cfg.clips_dir / cid / f"{clip_id}.mp4"
        ev = path.with_name(path.stem + ".evidence.json")
        if mp4:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + clip_id.encode() * 64)
        if sidecar:
            from autoclip import clipsterbrief, db

            ev_data = {"layers": [{"name": "context_card", "adds_info": True}]}
            camp = db.get_campaign(self.conn, cid)
            if camp is not None and clipsterbrief.applies(camp) and mp4:
                ev_data["clipster_brief_revision"] = clipsterbrief.revision(camp)
                ev_data["clip_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
            ev.parent.mkdir(parents=True, exist_ok=True)
            ev.write_text(json.dumps(ev_data), encoding="utf-8")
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
            (clip_id, cid, sha, str(path), json.dumps(payload), float(score), status, NOW.isoformat()),
        )
        self.conn.commit()
        return clip_id, path, ev

    def post_row(
        self,
        clip_id: str,
        status: str = "published",
        *,
        account: str = "ig1",
        platform: str = "instagram",
        posted_at: datetime | None = None,
    ) -> int:
        self._post_n += 1
        when = posted_at if posted_at is not None else (NOW - timedelta(hours=1))
        pid = self.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, "
            "verified_public, short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                clip_id,
                account,
                platform,
                f"hold-post-{self._post_n}-{clip_id}",
                status,
                f"https://www.instagram.com/reel/{clip_id}/" if status == "published" else None,
                clip_id if status == "published" else None,
                1 if status == "published" else 0,
                1 if status == "published" else 0,
                when.isoformat(),
            ),
        ).lastrowid
        self.conn.commit()
        return pid

    def hold_row(
        self,
        cid: str,
        clip_id: str,
        *,
        reason: str = "weak opening",
        mp4: bool = True,
        sidecar: bool = True,
    ) -> tuple[str, Path, Path]:
        """Seed a clip already in the held state (status='excluded' + clip_hold:<id> kv)."""
        clip_id, path, ev = self.clip(cid, clip_id, status="excluded", mp4=mp4, sidecar=sidecar)
        kv_set(
            self.env,
            f"clip_hold:{clip_id}",
            json.dumps({"reason": reason, "ts": NOW.isoformat(), "by": "cli"}),
        )
        return clip_id, path, ev

    def stage(self, account: str = "ig1", now: datetime = NOW) -> dict:
        from autoclip import loop

        out = loop.post_stage(self.conn, self.cfg, now=now, account_id=account, dry_run=True)
        assert out, f"post_stage returned nothing for {account}"
        return out[0]

    def tick(self, now: datetime = NOW) -> dict:
        return self.desk.tick(now=now)


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def janitor():
    return importlib.import_module("autoclip.janitor")


@pytest.fixture
def world(make_env, tmp_path, monkeypatch, public):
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
# Controls: existing ready / excluded behaviour (must pass before implementation)
# ==========================================================================================================
def test_control_ready_clip_is_planned_counted_and_kept_by_janitor(world, janitor):
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.clip(CID_A, "ctrl0001aabb")

    stage_out = world.stage("ig1")
    assert stage_out["action"] == "would_post" and str(stage_out["clip"]) == cid

    st = world.tick()
    assert st["clips"]["ready"] == 1
    assert {c["id"]: c["ready"] for c in st["campaigns"]}[CID_A] == 1
    assert st["sources"]["contentrewards"]["ready_clips"] == 1
    plan_ig1 = next(e for e in st["post_plan"] if e["account"] == "ig1")
    assert plan_ig1["action"] == "would_post" and str(plan_ig1["clip"]) == cid

    janitor.sweep(world.conn, world.cfg, now=NOW)
    assert mp4.exists() and ev.exists(), "janitor keeps ready clip files"


def test_control_engine_excluded_clip_is_not_planned_not_counted_and_swept(world, janitor, capsys):
    world.campaign(CID_A, TITLE_A)
    sha, foot = world.source(CID_A, "ep1")
    cid, mp4, ev = world.clip(CID_A, "ctrl0002ccdd", sha=sha, status="excluded")

    assert world.stage("ig1")["action"] == "skip"
    st = world.tick()
    assert st["clips"]["ready"] == 0
    assert {c["id"]: c["ready"] for c in st["campaigns"]}[CID_A] == 0

    res = janitor.sweep(world.conn, world.cfg, now=NOW)
    assert not mp4.exists() and not ev.exists()
    assert mp4.resolve() in {Path(p).resolve() for p in res["deleted"]}

    # Restore footage and clip file to verify reclip removes an excluded clip row too.
    foot.parent.mkdir(parents=True, exist_ok=True)
    foot.write_bytes(b"FOOTAGE-AGAIN" * 20)
    code, out, text = run_cli(capsys, "reclip", CID_A)
    assert code == 0, text
    assert f"reclip {CID_A}: removed 1 clip" in out
    assert clip_status(world.env, cid) is None


def test_control_buffer_full_at_clip_buffer_and_freed_when_excluded(world, loop):
    from autoclip import db

    use_settings(world.env, clip_buffer=3)
    world.campaign(CID_A, TITLE_A, platforms=["instagram"])
    ids = [world.clip(CID_A, f"bufctrl0000{i}", platform="instagram")[0] for i in range(3)]
    camp = db.get_campaign(world.conn, CID_A)

    assert loop.clip_allowed(world.conn, world.cfg, camp, NOW) is False
    world.conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (ids[0],))
    world.conn.commit()
    assert loop.clip_allowed(world.conn, world.cfg, camp, NOW) is True


# ==========================================================================================================
# 1. `autoclip clip-hold <clip_id> [--reason TEXT]`
# ==========================================================================================================
def test_clip_hold_full_id_with_reason_updates_status_kv_log_and_prints_one_line(world, capsys):
    world.campaign(CID_A, TITLE_A)
    cid, mp4, ev = world.clip(CID_A, "a1b2c3d4e5f6")
    other, _, _ = world.clip(CID_A, "998877665544")

    code, stdout, text = run_cli(capsys, "clip-hold", cid, "--reason", "weak opening")

    assert "invalid choice" not in text, "clip-hold subcommand must exist"
    assert code == 0, text
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    assert len(lines) == 1 and lines[0].startswith(f"held {cid} ({TITLE_A})"), lines

    assert clip_status(world.env, cid) == "excluded"
    assert clip_status(world.env, other) == "ready", "other clips must remain untouched"
    assert mp4.exists() and ev.exists(), "clip-hold must not delete clip files on disk"

    raw_kv = kv_get(world.env, f"clip_hold:{cid}")
    assert raw_kv is not None, "clip_hold:<full id> kv entry must be written"
    meta = json.loads(raw_kv)
    assert set(meta) == {"reason", "ts", "by"}
    assert meta["reason"] == "weak opening"
    assert meta["by"] == "cli"
    parse_iso_ts(meta["ts"])

    evts = events_with_msg(world.env, "clip held")
    assert len(evts) == 1, f"expected one 'clip held' info event in loop.jsonl, got {evts}"
    ev0 = evts[0]
    assert str(ev0.get("level", "")).lower() == "info"
    assert ev0.get("clip") == cid
    assert ev0.get("campaign_id") == CID_A
    assert ev0.get("reason") == "weak opening"


def test_clip_hold_without_reason_writes_empty_reason_in_kv_and_log(world, capsys):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.clip(CID_A, "b2c3d4e5f601")

    code, stdout, text = run_cli(capsys, "clip-hold", cid)

    assert "invalid choice" not in text
    assert code == 0, text
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    assert len(lines) == 1 and lines[0].startswith(f"held {cid} ({TITLE_A})"), lines
    assert clip_status(world.env, cid) == "excluded"

    meta = json.loads(kv_get(world.env, f"clip_hold:{cid}"))
    assert set(meta) == {"reason", "ts", "by"}
    assert meta["reason"] == ""
    assert meta["by"] == "cli"
    parse_iso_ts(meta["ts"])

    evts = events_with_msg(world.env, "clip held")
    assert len(evts) == 1
    assert str(evts[0].get("level", "")).lower() == "info"
    assert evts[0].get("clip") == cid
    assert evts[0].get("campaign_id") == CID_A
    assert evts[0].get("reason") == ""


def test_clip_hold_falls_back_to_campaign_id_when_campaign_has_no_title(world, capsys):
    world.campaign("cr-blank-title", "")
    cid, _, _ = world.clip("cr-blank-title", "c3d4e5f60102")

    code, stdout, text = run_cli(capsys, "clip-hold", cid)

    assert "invalid choice" not in text
    assert code == 0, text
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    assert len(lines) == 1 and lines[0].startswith(f"held {cid} (cr-blank-title)"), lines


@pytest.mark.parametrize("prefix_len", [6, 8])
def test_clip_hold_accepts_unique_prefix_of_at_least_six_characters(world, capsys, prefix_len):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.clip(CID_A, "deadbeef1234")
    world.clip(CID_A, "deadbe999999" if prefix_len == 8 else "cafe00001234")
    prefix = cid[:prefix_len]

    code, stdout, text = run_cli(capsys, "clip-hold", prefix, "--reason", "prefix test")

    assert "invalid choice" not in text
    assert code == 0, text
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    assert len(lines) == 1 and lines[0].startswith(f"held {cid} ({TITLE_A})"), lines
    assert clip_status(world.env, cid) == "excluded"
    assert kv_get(world.env, f"clip_hold:{cid}") is not None, "kv key must use the full clip id"
    assert kv_get(world.env, f"clip_hold:{prefix}") is None, "kv key must not use the short prefix"
    evts = events_with_msg(world.env, "clip held")
    assert len(evts) == 1 and evts[0].get("clip") == cid


def test_clip_hold_accepts_exact_full_id_shorter_than_six_characters(world, capsys):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.clip(CID_A, "c1234")

    code, stdout, text = run_cli(capsys, "clip-hold", cid)

    assert "invalid choice" not in text
    assert code == 0, text
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    assert len(lines) == 1 and lines[0].startswith(f"held {cid} ({TITLE_A})"), lines
    assert clip_status(world.env, cid) == "excluded"
    assert kv_get(world.env, f"clip_hold:{cid}") is not None


def test_clip_hold_rejects_prefix_shorter_than_six_characters_even_when_unique(world, capsys):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.clip(CID_A, "abcdef123456")
    before = db_dump(world.env)

    code, _stdout, text = run_cli(capsys, "clip-hold", cid[:5])

    assert "invalid choice" not in text
    assert code == 1
    assert "not held: no such clip" in text
    assert db_dump(world.env) == before
    assert events_with_msg(world.env, "clip held") == []


def test_clip_hold_rejects_unknown_clip_id(world, capsys):
    world.campaign(CID_A, TITLE_A)
    world.clip(CID_A, "abcdef123456")
    before = db_dump(world.env)

    code, _stdout, text = run_cli(capsys, "clip-hold", "ffffff999999")

    assert "invalid choice" not in text
    assert code == 1
    assert "not held: no such clip" in text
    assert db_dump(world.env) == before
    assert events_with_msg(world.env, "clip held") == []


def test_clip_hold_prefix_matching_treats_sql_wildcards_literally(world, capsys):
    world.campaign(CID_A, TITLE_A)
    world.clip(CID_A, "abcdef123456")
    before = db_dump(world.env)

    for probe in ("abcde%", "______"):
        code, _stdout, text = run_cli(capsys, "clip-hold", probe)
        assert "invalid choice" not in text
        assert code == 1
        assert "not held: no such clip" in text
    assert db_dump(world.env) == before


@pytest.mark.parametrize("count", [2, 3])
def test_clip_hold_rejects_ambiguous_prefix_with_match_count(world, capsys, count):
    world.campaign(CID_A, TITLE_A)
    for i in range(count):
        world.clip(CID_A, f"shared00000{i}")
    before = db_dump(world.env)

    code, _stdout, text = run_cli(capsys, "clip-hold", "shared")

    assert "invalid choice" not in text
    assert code == 1
    assert f"not held: {count} clips match" in text
    assert db_dump(world.env) == before
    assert events_with_msg(world.env, "clip held") == []


def test_clip_hold_works_while_the_loop_holds_loop_lock(world, loop, capsys):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.clip(CID_A, "lockhold1234")

    lock = loop.LoopLock(world.env.home / "loop.lock")
    assert lock.acquire(), "test setup: loop.lock must be free to take"
    try:
        code, stdout, text = run_cli(capsys, "clip-hold", cid, "--reason", "live hold")
        assert "invalid choice" not in text
        assert code == 0, text
        lines = [ln for ln in stdout.splitlines() if ln.strip()]
        assert len(lines) == 1 and lines[0].startswith(f"held {cid} ({TITLE_A})"), lines
        assert clip_status(world.env, cid) == "excluded"
        assert kv_get(world.env, f"clip_hold:{cid}") is not None
        # Verify the loop still owns its lock (a second LoopLock cannot acquire it).
        second = loop.LoopLock(world.env.home / "loop.lock")
        assert not second.acquire(), "clip-hold must not release or replace the running loop's lock"
    finally:
        lock.release()


@pytest.mark.parametrize("post_status", ["posting", "pending", "unknown", "pending_verify", "published"])
def test_clip_hold_refuses_ready_clip_with_in_flight_or_published_post_row(world, capsys, post_status):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.clip(CID_A, f"inflight_{post_status}", status="ready")
    world.post_row(cid, status=post_status)
    before = db_dump(world.env)

    code, _stdout, text = run_cli(capsys, "clip-hold", cid, "--reason", "too late")

    assert "invalid choice" not in text
    assert code == 1
    assert "not held:" in text
    why = text.split("not held:", 1)[1].strip()
    assert why, f"expected a reason after 'not held:', got {text!r}"
    assert db_dump(world.env) == before
    assert kv_get(world.env, f"clip_hold:{cid}") is None
    assert events_with_msg(world.env, "clip held") == []


@pytest.mark.parametrize("status", ["excluded", "posted", "posting", "failed"])
def test_clip_hold_refuses_clip_whose_status_is_not_ready(world, capsys, status):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.clip(CID_A, f"stat_{status}_001", status=status)
    before = db_dump(world.env)

    code, _stdout, text = run_cli(capsys, "clip-hold", cid, "--reason", "nope")

    assert "invalid choice" not in text
    assert code == 1
    assert f"not held: clip is {status}" in text
    assert db_dump(world.env) == before
    assert events_with_msg(world.env, "clip held") == []


def test_clip_hold_twice_refuses_second_hold_and_keeps_original_reason(world, capsys):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.clip(CID_A, "doublehold01")

    code1, _, text1 = run_cli(capsys, "clip-hold", cid, "--reason", "first reason")
    assert "invalid choice" not in text1 and code1 == 0, text1
    before = db_dump(world.env)

    code2, _, text2 = run_cli(capsys, "clip-hold", cid, "--reason", "second reason")
    assert code2 == 1
    assert "not held: clip is excluded" in text2
    assert db_dump(world.env) == before
    assert json.loads(kv_get(world.env, f"clip_hold:{cid}"))["reason"] == "first reason"
    assert len(events_with_msg(world.env, "clip held")) == 1


# ==========================================================================================================
# 2. `autoclip clip-release <clip_id>`
# ==========================================================================================================
def test_clip_release_full_id_restores_ready_clears_kv_logs_event_and_prints_line(world, capsys):
    world.campaign(CID_A, TITLE_A)
    cid1, _, _ = world.clip(CID_A, "rel000111222")
    cid2, _, _ = world.clip(CID_A, "rel000333444")

    assert run_cli(capsys, "clip-hold", cid1, "--reason", "check hook")[0] == 0
    assert run_cli(capsys, "clip-hold", cid2, "--reason", "keep held")[0] == 0

    code, stdout, text = run_cli(capsys, "clip-release", cid1)

    assert "invalid choice" not in text, "clip-release subcommand must exist"
    assert code == 0, text
    assert [ln for ln in stdout.splitlines() if ln.strip()] == [f"released {cid1}"]
    assert clip_status(world.env, cid1) == "ready"
    assert kv_get(world.env, f"clip_hold:{cid1}") is None

    # Another held clip stays held.
    assert clip_status(world.env, cid2) == "excluded"
    assert kv_get(world.env, f"clip_hold:{cid2}") is not None

    evts = events_with_msg(world.env, "clip released")
    assert len(evts) == 1, f"expected one 'clip released' info event in loop.jsonl, got {evts}"
    assert str(evts[0].get("level", "")).lower() == "info"
    # ASSUMPTION: the `clip released` log record identifies the released clip id.
    assert cid1 in json.dumps(evts[0])


def test_clip_release_accepts_unique_six_char_prefix(world, capsys):
    """ASSUMPTION: clip-release resolves unique >=6 char prefixes like clip-hold."""
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.hold_row(CID_A, "fe0123456789")

    code, stdout, text = run_cli(capsys, "clip-release", cid[:6])

    assert "invalid choice" not in text
    assert code == 0, text
    assert [ln for ln in stdout.splitlines() if ln.strip()] == [f"released {cid}"]
    assert clip_status(world.env, cid) == "ready"
    assert kv_get(world.env, f"clip_hold:{cid}") is None


def test_clip_release_works_while_the_loop_holds_loop_lock(world, loop, capsys):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.hold_row(CID_A, "lockrel12345")

    lock = loop.LoopLock(world.env.home / "loop.lock")
    assert lock.acquire(), "test setup: loop.lock must be free to take"
    try:
        code, stdout, text = run_cli(capsys, "clip-release", cid)
        assert "invalid choice" not in text
        assert code == 0, text
        assert [ln for ln in stdout.splitlines() if ln.strip()] == [f"released {cid}"]
        assert clip_status(world.env, cid) == "ready"
        assert kv_get(world.env, f"clip_hold:{cid}") is None
        second = loop.LoopLock(world.env.home / "loop.lock")
        assert not second.acquire(), "clip-release must not release or replace the running loop's lock"
    finally:
        lock.release()


def test_clip_release_twice_refuses_second_release(world, capsys):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.hold_row(CID_A, "doublerel001")

    code1, _, text1 = run_cli(capsys, "clip-release", cid)
    assert "invalid choice" not in text1 and code1 == 0, text1
    before = db_dump(world.env)

    code2, _, text2 = run_cli(capsys, "clip-release", cid)
    assert code2 == 1
    assert "not released:" in text2
    assert db_dump(world.env) == before
    assert len(events_with_msg(world.env, "clip released")) == 1


def test_clip_release_refuses_when_clip_file_is_gone_and_changes_nothing(world, capsys):
    world.campaign(CID_A, TITLE_A)
    cid, mp4, _ = world.hold_row(CID_A, "gonefile1234")
    mp4.unlink()
    before = db_dump(world.env)

    code, _stdout, text = run_cli(capsys, "clip-release", cid)

    assert "invalid choice" not in text
    assert code == 1
    assert "not released: file gone" in text
    assert db_dump(world.env) == before
    assert clip_status(world.env, cid) == "excluded"
    assert kv_get(world.env, f"clip_hold:{cid}") is not None
    assert events_with_msg(world.env, "clip released") == []


def test_clip_release_refuses_engine_excluded_clip_without_hold_kv(world, capsys):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.clip(CID_A, "engexcl12345", status="excluded")
    before = db_dump(world.env)

    code, _stdout, text = run_cli(capsys, "clip-release", cid)

    assert "invalid choice" not in text
    assert code == 1
    assert "not released: not a held clip" in text
    assert db_dump(world.env) == before
    assert clip_status(world.env, cid) == "excluded"
    assert events_with_msg(world.env, "clip released") == []


@pytest.mark.parametrize("status,with_kv", [("ready", False), ("ready", True), ("posted", False), ("posted", True)])
def test_clip_release_refuses_clip_that_is_not_excluded(world, capsys, status, with_kv):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.clip(CID_A, f"notexcl_{status}_{int(with_kv)}", status=status)
    if with_kv:
        kv_set(world.env, f"clip_hold:{cid}", json.dumps({"reason": "stale", "ts": NOW.isoformat(), "by": "cli"}))
    before = db_dump(world.env)

    code, _stdout, text = run_cli(capsys, "clip-release", cid)

    assert "invalid choice" not in text
    assert code == 1
    assert "not released:" in text
    assert db_dump(world.env) == before
    assert events_with_msg(world.env, "clip released") == []


def test_clip_release_refuses_unknown_and_ambiguous_ids(world, capsys):
    """ASSUMPTION: clip-release rejects unknown/short/ambiguous ids with exit 1 and 'not released:'."""
    world.campaign(CID_A, TITLE_A)
    c1, _, _ = world.hold_row(CID_A, "ambrel000001")
    world.hold_row(CID_A, "ambrel000002")
    before = db_dump(world.env)

    code_unk, _, text_unk = run_cli(capsys, "clip-release", "nosuchclip99")
    assert "invalid choice" not in text_unk and code_unk == 1 and "not released:" in text_unk

    code_short, _, text_short = run_cli(capsys, "clip-release", c1[:5])
    assert "invalid choice" not in text_short and code_short == 1 and "not released:" in text_short

    code_amb, _, text_amb = run_cli(capsys, "clip-release", "ambrel")
    assert "invalid choice" not in text_amb and code_amb == 1 and "not released:" in text_amb
    assert "2 clips match" in text_amb

    assert db_dump(world.env) == before
    assert events_with_msg(world.env, "clip released") == []


# ==========================================================================================================
# 3. Effects: post planner, buffer, remote status report, reclip, janitor
# ==========================================================================================================
def test_effect_held_clip_is_never_picked_by_post_planner_or_posted_by_loop(world, monkeypatch, capsys):
    world.campaign(CID_A, TITLE_A)
    cid, _, _ = world.clip(CID_A, "planonly1234", score=95.0, platform="instagram")
    spy = install_post_spy(monkeypatch)

    # Control: before hold, the planner would post it.
    assert world.stage("ig1")["action"] == "would_post"
    assert str(world.stage("ig1")["clip"]) == cid

    assert run_cli(capsys, "clip-hold", cid, "--reason", "weak opening")[0] == 0

    stage_out = world.stage("ig1")
    assert stage_out["action"] == "skip"
    assert "no eligible clip" in stage_out["reason"].lower()

    plan_ig1 = next(e for e in world.tick()["post_plan"] if e["account"] == "ig1")
    assert plan_ig1["action"] == "skip"
    assert "no eligible clip" in plan_ig1["reason"].lower()

    run_loop_once(world.env, how="api")
    assert spy.calls == [], f"held clip must never be posted by the loop, got {spy.calls}"


def test_effect_holding_top_clip_lets_planner_pick_next_and_release_restores_top_clip(world, capsys):
    world.campaign(CID_A, TITLE_A)
    top, _, _ = world.clip(CID_A, "topclip12345", score=95.0, platform="instagram")
    backup, _, _ = world.clip(CID_A, "bakclip12345", score=60.0, platform="instagram")

    assert str(world.stage("ig1")["clip"]) == top

    assert run_cli(capsys, "clip-hold", top, "--reason", "weak opening")[0] == 0
    assert str(world.stage("ig1")["clip"]) == backup
    plan_ig1 = next(e for e in world.tick()["post_plan"] if e["account"] == "ig1")
    assert plan_ig1["action"] == "would_post" and str(plan_ig1["clip"]) == backup

    assert run_cli(capsys, "clip-release", top)[0] == 0
    assert str(world.stage("ig1")["clip"]) == top
    plan_ig1_after = next(e for e in world.tick()["post_plan"] if e["account"] == "ig1")
    assert plan_ig1_after["action"] == "would_post" and str(plan_ig1_after["clip"]) == top


def test_effect_held_clip_does_not_count_toward_clip_buffer_until_released(world, loop, capsys):
    from autoclip import db

    use_settings(world.env, clip_buffer=3)
    world.campaign(CID_A, TITLE_A, platforms=["instagram"])
    ids = [world.clip(CID_A, f"bufhold0000{i}", platform="instagram")[0] for i in range(3)]
    camp = db.get_campaign(world.conn, CID_A)

    assert loop.clip_allowed(world.conn, world.cfg, camp, NOW) is False

    assert run_cli(capsys, "clip-hold", ids[0], "--reason", "weak opening")[0] == 0
    assert loop.clip_allowed(world.conn, world.cfg, camp, NOW) is True, "2 ready clips remain: buffer has room"

    assert run_cli(capsys, "clip-release", ids[0])[0] == 0
    assert loop.clip_allowed(world.conn, world.cfg, camp, NOW) is False, "3 ready clips again: buffer is full"


def test_effect_status_report_ready_counts_and_clips_held_track_holds_and_releases(world, capsys):
    world.campaign(CID_A, TITLE_A, source="contentrewards")
    world.campaign(CID_B, TITLE_B, source="clipster")
    c_a1, _, _ = world.clip(CID_A, "stclip000001")
    c_a2, _, _ = world.clip(CID_A, "stclip000002")
    world.clip(CID_B, "stclip000003")
    world.clip(CID_A, "stclip000004", status="excluded")  # engine-excluded: never counts as held

    st0 = world.tick()
    assert "held" in st0["clips"], f"status['clips'] must contain 'held', got {st0['clips']}"
    assert isinstance(st0["clips"]["held"], int) and not isinstance(st0["clips"]["held"], bool)
    assert st0["clips"]["held"] == 0
    assert st0["clips"]["ready"] == 3
    assert {c["id"]: c["ready"] for c in st0["campaigns"]} == {CID_A: 2, CID_B: 1}
    assert st0["sources"]["contentrewards"]["ready_clips"] == 2
    assert st0["sources"]["clipster"]["ready_clips"] == 1

    assert run_cli(capsys, "clip-hold", c_a1, "--reason", "weak opening")[0] == 0
    st1 = world.tick(now=NOW + timedelta(minutes=1))
    assert st1["clips"]["held"] == 1
    assert st1["clips"]["ready"] == 2
    assert {c["id"]: c["ready"] for c in st1["campaigns"]} == {CID_A: 1, CID_B: 1}
    assert st1["sources"]["contentrewards"]["ready_clips"] == 1
    assert st1["sources"]["clipster"]["ready_clips"] == 1

    # Also persisted to remote-status.json on disk.
    on_disk = json.loads(world.desk.status_file.read_text(encoding="utf-8"))
    assert on_disk["clips"]["held"] == 1 and on_disk["clips"]["ready"] == 2

    assert run_cli(capsys, "clip-hold", c_a2, "--reason", "bad audio")[0] == 0
    st2 = world.tick(now=NOW + timedelta(minutes=2))
    assert st2["clips"]["held"] == 2
    assert st2["clips"]["ready"] == 1
    assert {c["id"]: c["ready"] for c in st2["campaigns"]}[CID_A] == 0
    assert st2["sources"]["contentrewards"]["ready_clips"] == 0

    assert run_cli(capsys, "clip-release", c_a1)[0] == 0
    st3 = world.tick(now=NOW + timedelta(minutes=3))
    assert st3["clips"]["held"] == 1
    assert st3["clips"]["ready"] == 2
    assert {c["id"]: c["ready"] for c in st3["campaigns"]}[CID_A] == 1
    assert st3["sources"]["contentrewards"]["ready_clips"] == 1


def test_effect_status_clips_held_counts_only_excluded_clips_with_clip_hold_kv(world):
    """Status clips.held must ignore engine-excluded clips and clip_hold: kv rows whose clip is missing or not excluded."""
    world.campaign(CID_A, TITLE_A)
    c_held, _, _ = world.clip(CID_A, "countheld001", status="excluded")
    kv_set(world.env, f"clip_hold:{c_held}", json.dumps({"reason": "ok", "ts": NOW.isoformat(), "by": "cli"}))

    # Engine-excluded (no kv).
    world.clip(CID_A, "counteng0002", status="excluded")

    # Ready clip with stray clip_hold: kv.
    c_ready, _, _ = world.clip(CID_A, "countrdy0003", status="ready")
    kv_set(world.env, f"clip_hold:{c_ready}", json.dumps({"reason": "stale", "ts": NOW.isoformat(), "by": "cli"}))

    # Posted clip with stray clip_hold: kv.
    c_posted, _, _ = world.clip(CID_A, "countpst0004", status="posted")
    kv_set(world.env, f"clip_hold:{c_posted}", json.dumps({"reason": "stale", "ts": NOW.isoformat(), "by": "cli"}))

    # Orphan clip_hold: kv pointing at a clip id that does not exist.
    kv_set(world.env, "clip_hold:ghostclip999", json.dumps({"reason": "gone", "ts": NOW.isoformat(), "by": "cli"}))

    st = world.tick()
    assert "held" in st["clips"], f"status['clips'] missing 'held': {st['clips']}"
    assert st["clips"]["held"] == 1
    assert st["clips"]["ready"] == 1


def test_effect_reclip_removes_held_clip_files_and_requeues_source(world, loop, capsys):
    world.campaign(CID_A, TITLE_A)
    sha, foot = world.source(CID_A, "ep-reclip")
    c_ready, r_mp4, r_ev = world.clip(CID_A, "recrdy000001", sha=sha, status="ready")
    c_hold, h_mp4, h_ev = world.clip(CID_A, "rechld000002", sha=sha, status="ready")
    c_excl, e_mp4, e_ev = world.clip(CID_A, "recexc000003", sha=sha, status="excluded")
    kv_set(world.env, f"clipped:{sha}", 3)

    assert run_cli(capsys, "clip-hold", c_hold, "--reason", "weak opening")[0] == 0

    code, stdout, text = run_cli(capsys, "reclip", CID_A)
    assert code == 0, text
    assert f"reclip {CID_A}: removed 3 clips, requeued 1 source" in stdout

    for cid_item, mp4, ev in ((c_ready, r_mp4, r_ev), (c_hold, h_mp4, h_ev), (c_excl, e_mp4, e_ev)):
        assert clip_status(world.env, cid_item) is None
        assert not mp4.exists() and not ev.exists()
    assert foot.exists(), "reclip keeps source footage"
    assert kv_get(world.env, f"clipped:{sha}") is None

    job = loop.pick_heavy_job(world.conn, world.cfg, utcnow())
    assert job is not None and job[0] == "clip" and job[1][0].sha256 == sha

    # Removed held clip is no longer counted as held in status.
    st = world.tick()
    assert st["clips"]["held"] == 0


def test_effect_janitor_deletes_held_clip_files_and_release_then_reports_file_gone(world, janitor, capsys):
    world.campaign(CID_A, TITLE_A)
    sha, _ = world.source(CID_A, "ep-janitor")
    c_hold, h_mp4, h_ev = world.clip(CID_A, "janhld000001", sha=sha, status="ready")
    c_keep, k_mp4, k_ev = world.clip(CID_A, "jankep000002", sha=sha, status="ready")

    assert run_cli(capsys, "clip-hold", c_hold, "--reason", "weak opening")[0] == 0

    # Within the 72-hour hold window, the janitor keeps the held clip's files.
    res_early = janitor.sweep(world.conn, world.cfg, now=NOW)
    assert h_mp4.exists() and h_ev.exists(), "janitor keeps held clip and sidecar for 72 hours"
    assert h_mp4.resolve() not in {Path(p).resolve() for p in res_early["deleted"]}
    assert k_mp4.exists() and k_ev.exists(), "ready clip must survive janitor sweep"

    # After 72 hours, the janitor deletes the held clip like any excluded clip.
    res = janitor.sweep(world.conn, world.cfg, now=NOW + timedelta(hours=73))
    deleted = {Path(p).resolve() for p in res["deleted"]}
    assert not h_mp4.exists() and not h_ev.exists(), "janitor deletes expired held clip and sidecar after 72 hours"
    assert h_mp4.resolve() in deleted
    assert k_mp4.exists() and k_ev.exists(), "ready clip must survive janitor sweep"

    code, _stdout, text = run_cli(capsys, "clip-release", c_hold)
    assert "invalid choice" not in text
    assert code == 1
    assert "not released: file gone" in text
    assert clip_status(world.env, c_hold) == "excluded"
