"""`autoclip reclip <campaign_id> [--dry-run]` (spec only).

The owner changed the clip profile and wants a campaign clipped again from the footage already on disk,
without touching anything that was posted. The command, entry `autoclip.cli.main(argv)`:

  * refuses with exit 2 and a message while the loop runs (the loop holds `loop.lock` under AUTOCLIP_HOME);
  * for the campaign deletes clip rows with status 'ready' or 'excluded' and their mp4 plus
    <stem>.evidence.json files; never touches status 'posted' or 'posting', never a clip that has a posts
    row, never another campaign;
  * for each source of the campaign whose footage file still exists and which then has NO clip rows, clears
    kv clipped:<sha>, noclip:<sha>, nospeech:<sha> and fail:clip:<sha>. A source with a posted clip still has
    a clip row, so it is NOT requeued (its kv markers stay). A source whose file is gone is left alone and
    reported with "footage gone, cannot reclip";
  * prints "reclip <campaign_id>: removed N clips, requeued M sources", exit 0; --dry-run prints but changes
    nothing (database and files identical);
  * afterwards the loop's own picker (loop.pick_heavy_job) picks the requeued source for clipping again.

Real sqlite through autoclip.db, real files in tmp_path, the loop lock taken the way `autoclip loop` takes it
(loop.LoopLock on $AUTOCLIP_HOME/loop.lock). No stage runs: only the command and the picker.
"""
from __future__ import annotations

import hashlib
import importlib
import json
from pathlib import Path

import pytest

from conftest import make_campaign
from loopkit import loop_accounts, neutralize_stages, utcnow

CID = "cr-1"
FOOTAGE_GONE = "footage gone, cannot reclip"


# ----------------------------------------------------------------------------------------------------------
# world builder
# ----------------------------------------------------------------------------------------------------------
@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def env(make_env, monkeypatch, public):
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    return e


class World:
    """Campaigns, sources (footage on disk), clips (mp4 + evidence on disk) written with plain SQL."""

    def __init__(self, env, root: Path) -> None:
        self.env = env
        self.root = root
        (root / "footage").mkdir(parents=True, exist_ok=True)
        (root / "clips").mkdir(parents=True, exist_ok=True)

    def campaign(self, cid: str, score: float = 60.0, status: str = "joined") -> str:
        self.env.seed.campaign(make_campaign(id=cid, url=f"https://www.contentrewards.example/c/{cid}"))
        self.env.conn.execute("UPDATE campaigns SET status=?, score=? WHERE id=?", (status, score, cid))
        self.env.conn.commit()
        return cid

    def source(self, cid: str, name: str, *, footage: bool = True) -> tuple[str, Path]:
        sha = hashlib.sha256(f"{cid}/{name}".encode()).hexdigest()
        path = self.root / "footage" / f"{cid}-{name}.mp4"
        if footage:
            path.write_bytes(b"FOOTAGE-" + name.encode() * 50)
        self.env.conn.execute("INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                              (sha, cid, str(path), "2026-12-01T00:00:00+00:00"))
        self.env.conn.commit()
        return sha, path

    def clip(self, cid: str, sha: str, name: str, *, status: str = "ready", mp4: bool = True,
             evidence: bool = True) -> tuple[str, Path, Path]:
        clip_id = f"{cid}-{name}"
        path = self.root / "clips" / f"{clip_id}.mp4"
        ev = path.with_suffix(".evidence.json")
        if mp4:
            path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + name.encode() * 64)
        if evidence:
            ev.write_text(json.dumps({"layers": [{"name": "context_card", "adds_info": True}]}))
        payload = {"id": clip_id, "campaign_id": cid, "source_sha256": sha, "path": str(path),
                   "duration_s": 31.0, "score": 80.0}
        self.env.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (clip_id, cid, sha, str(path), json.dumps(payload), 80.0, status, "2026-12-01T00:00:00+00:00"))
        self.env.conn.commit()
        return clip_id, path, ev

    def post_for(self, clip_id: str, status: str = "published", account: str = "ig1") -> int:
        pid = self.env.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, "
            "verified_public, short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (clip_id, account, "instagram", f"key-{clip_id}-{status}", status,
             f"https://www.instagram.com/reel/{clip_id}/" if status == "published" else None,
             clip_id if status == "published" else None, 1 if status == "published" else 0,
             1 if status == "published" else 0, "2026-12-01T10:00:00+00:00")).lastrowid
        self.env.conn.commit()
        return pid

    def kv(self, key: str, value="1") -> None:
        from autoclip import db

        db.kv_set(self.env.conn, key, value)


@pytest.fixture
def world(env, tmp_path):
    return World(env, tmp_path / "work")


def kv_get(env, key):
    from autoclip import db

    return db.kv_get(env.conn, key)


def clip_ids(env, cid: str) -> set[str]:
    return {r[0] for r in env.rows("SELECT id FROM clips WHERE campaign_id=?", (cid,))}


def snapshot(env, root: Path):
    """Everything a dry run must not change: every table row (logical dump) and every file (path and bytes) under root."""
    db_dump = "\n".join(env.conn.iterdump())
    files = {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}
    return db_dump, files


def reclip(capsys, *args: str) -> tuple[int, str]:
    from autoclip import cli

    capsys.readouterr()
    try:
        code = cli.main(["reclip", *args])
    except SystemExit as e:  # argparse errors
        code = e.code if isinstance(e.code, int) else 1
    out = capsys.readouterr()
    return code, out.out + out.err


def summary(text: str, cid: str = CID) -> tuple[int, int]:
    import re

    m = re.search(rf"reclip {re.escape(cid)}: removed (\d+) clips?, requeued (\d+) sources?", text)
    assert m, f"summary line missing or malformed in output: {text!r}"
    return int(m.group(1)), int(m.group(2))


# ----------------------------------------------------------------------------------------------------------
# the loop is running
# ----------------------------------------------------------------------------------------------------------
def test_refuses_with_exit_2_and_changes_nothing_while_the_loop_holds_its_lock(env, world, loop, capsys):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    _c1, mp4, ev = world.clip(CID, sha, "a")
    world.kv(f"clipped:{sha}", 1)

    lock = loop.LoopLock(env.home / "loop.lock")
    assert lock.acquire(), "test setup: the lock must be free to take"
    before = snapshot(env, world.root)
    try:
        code, text = reclip(capsys, CID)
    finally:
        lock.release()

    assert "invalid choice" not in text, "the command must exist"
    assert code == 2
    assert text.strip(), "a refusal must say why"
    assert "loop" in text.lower()
    assert snapshot(env, world.root) == before, "a refused reclip must change nothing"
    assert mp4.exists() and ev.exists()


def test_refuses_a_dry_run_too_while_the_loop_runs_or_at_least_changes_nothing(env, world, loop, capsys):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.clip(CID, sha, "a")
    lock = loop.LoopLock(env.home / "loop.lock")
    assert lock.acquire()
    before = snapshot(env, world.root)
    try:
        code, text = reclip(capsys, CID, "--dry-run")
    finally:
        lock.release()
    assert "invalid choice" not in text, "the command must exist"
    assert code in (0, 2)
    assert snapshot(env, world.root) == before


def test_works_once_the_loop_has_stopped_and_does_not_keep_the_lock(env, world, loop, capsys):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.clip(CID, sha, "a")
    lock = loop.LoopLock(env.home / "loop.lock")
    assert lock.acquire()
    lock.release()  # the loop ran and stopped: the lock file is left behind, free

    code, text = reclip(capsys, CID)
    assert code == 0, text
    assert summary(text) == (1, 1)

    again = loop.LoopLock(env.home / "loop.lock")
    assert again.acquire(), "reclip must not leave loop.lock held after it exits"
    again.release()


# ----------------------------------------------------------------------------------------------------------
# what is deleted
# ----------------------------------------------------------------------------------------------------------
def test_ready_and_excluded_clips_go_with_their_mp4_and_evidence_files(env, world, capsys):
    world.campaign(CID)
    sha, foot = world.source(CID, "ep1")
    made = [world.clip(CID, sha, n, status=s) for n, s in (("a", "ready"), ("b", "ready"), ("c", "excluded"))]
    world.kv(f"clipped:{sha}", 3)

    code, text = reclip(capsys, CID)

    assert code == 0, text
    assert summary(text) == (3, 1)
    assert text.count("reclip " + CID + ":") == 1
    assert clip_ids(env, CID) == set()
    for _cid, mp4, ev in made:
        assert not mp4.exists(), "the clip mp4 must be deleted"
        assert not ev.exists(), "the <stem>.evidence.json next to it must be deleted"
    assert foot.exists(), "reclip never deletes the source footage"
    assert env.rows("SELECT sha256 FROM sources WHERE campaign_id=?", (CID,)) == [(sha,)], "the source row stays"


def test_summary_line_uses_the_exact_wording(env, world, capsys):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    sha2, _foot2 = world.source(CID, "ep2")
    for n in "abc":
        world.clip(CID, sha, n)
    world.clip(CID, sha2, "d")
    code, text = reclip(capsys, CID)
    assert code == 0
    assert f"reclip {CID}: removed 4 clips, requeued 2 sources" in text


def test_a_clip_whose_files_are_already_gone_is_still_removed_without_a_crash(env, world, capsys):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.clip(CID, sha, "a", mp4=False, evidence=False)  # the janitor or the owner already removed the files
    world.clip(CID, sha, "b", mp4=True, evidence=False)  # only the mp4
    world.clip(CID, sha, "c", mp4=False, evidence=True)  # only the evidence file
    code, text = reclip(capsys, CID)
    assert code == 0, text
    assert summary(text) == (3, 1)
    assert clip_ids(env, CID) == set()
    assert not list((world.root / "clips").iterdir()), "no leftover mp4 or evidence file"


def test_files_of_other_clips_in_the_same_folder_are_not_swept_up(env, world, capsys):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.clip(CID, sha, "a")
    stray = world.root / "clips" / "notes-from-the-owner.txt"
    stray.write_text("keep me")
    code, _text = reclip(capsys, CID)
    assert code == 0
    assert stray.read_text() == "keep me"


# ----------------------------------------------------------------------------------------------------------
# what is never deleted
# ----------------------------------------------------------------------------------------------------------
def test_three_ready_clips_and_one_posted_clip_from_the_same_source(env, world, loop, capsys):
    """The posted clip keeps its row, so the source still has a clip row: it is NOT requeued, and its markers stay."""
    world.campaign(CID)
    sha, foot = world.source(CID, "ep1")
    ready = [world.clip(CID, sha, n) for n in "abc"]
    posted_id, posted_mp4, posted_ev = world.clip(CID, sha, "p", status="posted")
    post_id = world.post_for(posted_id)
    world.kv(f"clipped:{sha}", 4)
    posted_bytes, ev_bytes = posted_mp4.read_bytes(), posted_ev.read_bytes()

    code, text = reclip(capsys, CID)

    assert code == 0, text
    assert summary(text) == (3, 0), "3 ready clips removed, the source still has a clip row so 0 requeued"
    assert clip_ids(env, CID) == {posted_id}
    for _cid, mp4, ev in ready:
        assert not mp4.exists() and not ev.exists()
    assert posted_mp4.read_bytes() == posted_bytes and posted_ev.read_bytes() == ev_bytes
    assert env.rows("SELECT id, clip_id, status FROM posts") == [(post_id, posted_id, "published")]
    assert kv_get(env, f"clipped:{sha}") == "4", "a source that still has a clip row keeps its clipped marker"
    assert foot.exists()
    job = loop.pick_heavy_job(env.conn, env.cfg, utcnow())
    assert job is None or job[0] != "clip", "the picker must not hand the source to the clip stage again"


@pytest.mark.parametrize("with_post_row", [False, True])
def test_a_clip_in_status_posting_is_never_touched(env, world, capsys, with_post_row):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.clip(CID, sha, "r")
    pid, mp4, ev = world.clip(CID, sha, "mid", status="posting")
    if with_post_row:
        world.post_for(pid, status="unknown")
    code, text = reclip(capsys, CID)
    assert code == 0, text
    assert summary(text) == (1, 0)
    assert clip_ids(env, CID) == {pid}
    assert mp4.exists() and ev.exists()


@pytest.mark.parametrize("post_status", ["published", "unknown", "failed", "posting"])
def test_a_ready_clip_that_has_a_posts_row_is_never_touched(env, world, capsys, post_status):
    """Status says ready, but a post was started or made for it: the posts row protects it."""
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.clip(CID, sha, "plain")
    kept, mp4, ev = world.clip(CID, sha, "withpost")
    world.post_for(kept, status=post_status)
    code, text = reclip(capsys, CID)
    assert code == 0, text
    assert summary(text) == (1, 0)
    assert clip_ids(env, CID) == {kept}
    assert mp4.exists() and ev.exists()
    assert len(env.rows("SELECT id FROM posts WHERE clip_id=?", (kept,))) == 1


def test_an_excluded_clip_with_a_posts_row_is_never_touched_either(env, world, capsys):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    kept, mp4, _ev = world.clip(CID, sha, "x", status="excluded")
    world.post_for(kept, status="failed")
    code, text = reclip(capsys, CID)
    assert code == 0, text
    assert summary(text) == (0, 0)
    assert clip_ids(env, CID) == {kept} and mp4.exists()


def test_another_campaign_is_untouched_even_when_it_looks_the_same(env, world, capsys):
    world.campaign(CID)
    world.campaign("cr-2", score=70.0)
    sha1, _f1 = world.source(CID, "ep1")
    sha2, foot2 = world.source("cr-2", "ep1")
    mine = world.clip(CID, sha1, "a")
    other = [world.clip("cr-2", sha2, n) for n in "ab"]
    world.kv(f"clipped:{sha1}", 1)
    world.kv(f"clipped:{sha2}", 2)
    world.kv(f"nospeech:{sha2}", "1")
    world.kv(f"fail:clip:{sha2}", 2)
    world.kv("nospeech_notified:cr-2", "2026-12-01")
    before_other = {
        "clips": env.rows("SELECT * FROM clips WHERE campaign_id='cr-2' ORDER BY id"),
        "sources": env.rows("SELECT * FROM sources WHERE campaign_id='cr-2'"),
        "kv": env.rows("SELECT * FROM kv WHERE key LIKE '%'||?||'%' OR key LIKE '%cr-2%' ORDER BY key", (sha2,)),
        "campaign": env.rows("SELECT * FROM campaigns WHERE id='cr-2'"),
    }

    code, text = reclip(capsys, CID)

    assert code == 0, text
    assert summary(text) == (1, 1)
    assert not mine[1].exists() and not mine[2].exists()
    for _cid, mp4, ev in other:
        assert mp4.exists() and ev.exists(), "another campaign's clip files must stay"
    assert foot2.exists()
    assert before_other["clips"] == env.rows("SELECT * FROM clips WHERE campaign_id='cr-2' ORDER BY id")
    assert before_other["sources"] == env.rows("SELECT * FROM sources WHERE campaign_id='cr-2'")
    assert before_other["kv"] == env.rows(
        "SELECT * FROM kv WHERE key LIKE '%'||?||'%' OR key LIKE '%cr-2%' ORDER BY key", (sha2,))
    assert before_other["campaign"] == env.rows("SELECT * FROM campaigns WHERE id='cr-2'")


def test_unrelated_kv_keys_survive(env, world, capsys):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.clip(CID, sha, "a")
    world.kv(f"clipped:{sha}", 1)
    world.kv("joins:2026-12-01", 2)
    world.kv("last:digest_date", "2026-12-01")
    world.kv("fail:join:cr-1", 1)
    world.kv("fail:fetch:cr-1", 1)
    code, _text = reclip(capsys, CID)
    assert code == 0
    assert kv_get(env, "joins:2026-12-01") == "2"
    assert kv_get(env, "last:digest_date") == "2026-12-01"
    assert kv_get(env, "fail:join:cr-1") == "1"
    assert kv_get(env, "fail:fetch:cr-1") == "1"


# ----------------------------------------------------------------------------------------------------------
# requeue: kv markers
# ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("marker", ["clipped", "noclip", "nospeech", "fail:clip"])
def test_each_marker_is_cleared_for_a_requeued_source(env, world, capsys, marker):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.clip(CID, sha, "a")
    world.kv(f"{marker}:{sha}", "2")
    code, text = reclip(capsys, CID)
    assert code == 0, text
    assert summary(text) == (1, 1)
    assert kv_get(env, f"{marker}:{sha}") is None


def test_all_four_markers_are_cleared_together(env, world, capsys):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.clip(CID, sha, "a")
    world.kv(f"clipped:{sha}", 1)
    world.kv(f"noclip:{sha}", "all clips failed the profile rules")
    world.kv(f"nospeech:{sha}", "1")
    world.kv(f"fail:clip:{sha}", 3)
    code, _text = reclip(capsys, CID)
    assert code == 0
    assert env.rows("SELECT key FROM kv WHERE key LIKE ?", (f"%{sha}%",)) == []


def test_a_source_that_never_produced_a_clip_row_is_requeued_too(env, world, capsys, loop):
    """The common case after a profile change: the footage had 'no usable clip' (noclip marker, no clip rows)."""
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.kv(f"noclip:{sha}", "no clip passed the profile rules")
    assert loop.pick_heavy_job(env.conn, env.cfg, utcnow()) is None  # sanity: dead before
    code, text = reclip(capsys, CID)
    assert code == 0, text
    assert summary(text) == (0, 1)
    assert kv_get(env, f"noclip:{sha}") is None
    job = loop.pick_heavy_job(env.conn, env.cfg, utcnow())
    assert job is not None and job[0] == "clip" and job[1][0].sha256 == sha


def test_only_the_sources_without_clip_rows_are_requeued_in_a_mixed_campaign(env, world, capsys):
    world.campaign(CID)
    sha_a, _fa = world.source(CID, "ep1")  # only ready clips: requeued
    sha_b, _fb = world.source(CID, "ep2")  # a posted clip too: kept
    sha_c, _fc = world.source(CID, "ep3")  # no speech, no clips: requeued
    world.clip(CID, sha_a, "a1")
    world.clip(CID, sha_a, "a2")
    world.clip(CID, sha_b, "b1")
    posted, _mp4, _ev = world.clip(CID, sha_b, "b2", status="posted")
    world.post_for(posted)
    for sha in (sha_a, sha_b):
        world.kv(f"clipped:{sha}", 2)
    world.kv(f"nospeech:{sha_c}", "1")
    world.kv(f"fail:clip:{sha_c}", 3)

    code, text = reclip(capsys, CID)

    assert code == 0, text
    assert summary(text) == (3, 2)
    assert kv_get(env, f"clipped:{sha_a}") is None
    assert kv_get(env, f"clipped:{sha_b}") == "2"
    assert kv_get(env, f"nospeech:{sha_c}") is None and kv_get(env, f"fail:clip:{sha_c}") is None


# ----------------------------------------------------------------------------------------------------------
# footage gone
# ----------------------------------------------------------------------------------------------------------
def test_a_source_whose_footage_is_gone_is_reported_and_left_alone(env, world, capsys):
    world.campaign(CID)
    sha, foot = world.source(CID, "ep1", footage=False)  # the janitor deleted the footage after clipping
    _cid, mp4, ev = world.clip(CID, sha, "a")
    world.kv(f"clipped:{sha}", 1)
    world.kv(f"nospeech:{sha}", "1")
    world.kv(f"fail:clip:{sha}", 1)
    assert not foot.exists()

    code, text = reclip(capsys, CID)

    assert code == 0, text
    assert FOOTAGE_GONE in text
    assert summary(text) == (1, 0)
    assert clip_ids(env, CID) == set(), "its ready clip is still removed, only the requeue is impossible"
    assert not mp4.exists() and not ev.exists()
    assert kv_get(env, f"clipped:{sha}") == "1"
    assert kv_get(env, f"nospeech:{sha}") == "1"
    assert kv_get(env, f"fail:clip:{sha}") == "1"
    assert env.rows("SELECT sha256 FROM sources WHERE campaign_id=?", (CID,)) == [(sha,)]


def test_one_source_gone_and_one_present_in_the_same_campaign(env, world, capsys, loop):
    world.campaign(CID)
    gone, _g = world.source(CID, "ep1", footage=False)
    here, _h = world.source(CID, "ep2")
    world.clip(CID, gone, "g")
    world.clip(CID, here, "h")
    world.kv(f"clipped:{gone}", 1)
    world.kv(f"clipped:{here}", 1)

    code, text = reclip(capsys, CID)

    assert code == 0, text
    assert FOOTAGE_GONE in text
    assert summary(text) == (2, 1)
    assert kv_get(env, f"clipped:{gone}") == "1"
    assert kv_get(env, f"clipped:{here}") is None
    job = loop.pick_heavy_job(env.conn, env.cfg, utcnow())
    assert job is not None and job[0] == "clip" and job[1][0].sha256 == here


def test_footage_gone_is_not_said_when_every_source_is_requeued(env, world, capsys):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.clip(CID, sha, "a")
    code, text = reclip(capsys, CID)
    assert code == 0
    assert FOOTAGE_GONE not in text


# ----------------------------------------------------------------------------------------------------------
# dry run
# ----------------------------------------------------------------------------------------------------------
def test_dry_run_prints_the_summary_and_changes_nothing(env, world, capsys):
    world.campaign(CID)
    world.campaign("cr-2")
    sha1, _f1 = world.source(CID, "ep1")
    sha2, _f2 = world.source(CID, "ep2", footage=False)
    sha3, _f3 = world.source("cr-2", "ep1")
    for n in "ab":
        world.clip(CID, sha1, n)
    world.clip(CID, sha2, "c", status="excluded")
    posted, _m, _e = world.clip(CID, sha1, "p", status="posted")
    world.post_for(posted)
    world.clip("cr-2", sha3, "z")
    world.kv(f"clipped:{sha1}", 3)
    world.kv(f"nospeech:{sha1}", "1")
    world.kv(f"fail:clip:{sha2}", 2)
    before = snapshot(env, world.root)

    code, text = reclip(capsys, CID, "--dry-run")

    assert code == 0, text
    assert summary(text) == (3, 0), "dry run reports what a real run would do"
    assert FOOTAGE_GONE in text
    assert snapshot(env, world.root) == before, "--dry-run must leave the database and every file identical"


def test_dry_run_numbers_match_the_real_run(env, world, capsys):
    world.campaign(CID)
    sha1, _f1 = world.source(CID, "ep1")
    sha2, _f2 = world.source(CID, "ep2")
    for n in "ab":
        world.clip(CID, sha1, n)
    world.clip(CID, sha2, "c")
    world.kv(f"clipped:{sha1}", 2)
    world.kv(f"clipped:{sha2}", 1)

    code, dry = reclip(capsys, CID, "--dry-run")
    assert code == 0
    code, real = reclip(capsys, CID)
    assert code == 0
    assert summary(dry) == summary(real) == (3, 2)


def test_dry_run_leaves_the_source_unpickable_until_a_real_reclip(env, world, capsys, loop):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.clip(CID, sha, "a")
    world.kv(f"clipped:{sha}", 1)
    code, _text = reclip(capsys, CID, "--dry-run")
    assert code == 0
    assert kv_get(env, f"clipped:{sha}") == "1"
    assert clip_ids(env, CID) == {f"{CID}-a"}
    job = loop.pick_heavy_job(env.conn, env.cfg, utcnow())
    assert job is None or job[0] != "clip"


# ----------------------------------------------------------------------------------------------------------
# the loop's own picker, after a real reclip
# ----------------------------------------------------------------------------------------------------------
def test_the_picker_hands_the_requeued_source_to_the_clip_stage_again(env, world, capsys, loop):
    world.campaign(CID)
    sha, foot = world.source(CID, "ep1")
    for n in "abc":
        world.clip(CID, sha, n)
    world.kv(f"clipped:{sha}", 3)
    before = loop.pick_heavy_job(env.conn, env.cfg, utcnow())
    assert before is None or before[0] != "clip", "setup: a clipped source is not picked"

    code, text = reclip(capsys, CID)
    assert code == 0, text

    job = loop.pick_heavy_job(env.conn, env.cfg, utcnow())
    assert job is not None and job[0] == "clip"
    source, campaign = job[1]
    assert source.sha256 == sha and source.path == str(foot) and source.campaign_id == CID
    assert campaign.id == CID


def test_a_source_that_failed_clipping_three_times_is_picked_again_after_reclip(env, world, capsys, loop):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.kv(f"fail:clip:{sha}", 3)
    assert loop.pick_heavy_job(env.conn, env.cfg, utcnow()) is None
    code, text = reclip(capsys, CID)
    assert code == 0, text
    assert summary(text) == (0, 1)
    job = loop.pick_heavy_job(env.conn, env.cfg, utcnow())
    assert job is not None and job[0] == "clip" and job[1][0].sha256 == sha


def test_the_picker_does_not_resurrect_the_deleted_clips_as_a_clipped_marker(env, world, capsys, loop):
    """The picker re-marks a source clipped when clip rows exist. After reclip none exist, so it must not."""
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    world.clip(CID, sha, "a")
    world.kv(f"clipped:{sha}", 1)
    reclip(capsys, CID)
    loop.pick_heavy_job(env.conn, env.cfg, utcnow())
    assert kv_get(env, f"clipped:{sha}") is None


# ----------------------------------------------------------------------------------------------------------
# repeat and edges
# ----------------------------------------------------------------------------------------------------------
def test_running_it_twice_is_harmless(env, world, capsys):
    world.campaign(CID)
    sha, _foot = world.source(CID, "ep1")
    posted, _m, _e = world.clip(CID, sha, "p", status="posted")
    world.post_for(posted)
    world.clip(CID, sha, "a")
    code, first = reclip(capsys, CID)
    assert code == 0 and summary(first)[0] == 1
    after_first = snapshot(env, world.root)
    code, second = reclip(capsys, CID)
    assert code == 0
    assert summary(second)[0] == 0
    assert snapshot(env, world.root) == after_first


def test_a_campaign_with_no_clips_and_no_sources_reports_zero_and_exits_0(env, world, capsys):
    world.campaign(CID)
    code, text = reclip(capsys, CID)
    assert code == 0, text
    assert summary(text) == (0, 0)
