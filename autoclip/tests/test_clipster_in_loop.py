"""Clipster in the loop up to (not including) posting (spec-cl2.md, Parts 1 to 4).

Written from the spec and the existing test helpers only (no source under autoclip/src was read).

Covers:
  Part 1: no owner join for Clipster (OWNER_JOIN_SOURCES, owner_join_source, join_stage, pick_heavy_job,
          progress from open -> join -> fetch -> clip, stopped marketplace:contentrewards does not block Clipster;
          Vyro and Content Rewards neighbours unchanged).
  Part 2: hold posting until a submitter exists (submit.can_submit, scan_clips counter submit_unavailable,
          no_clip_reason wording for one and several sources, pick_clip / post_stage / real loop pass never post,
          campaign_block and heavy jobs unaffected, clip_buffer still counts held clips).
  Part 3: per-source submit window (HW1: submit.window.window_minutes is None for Clipster, 30 for Content Rewards
          and unknown sources, 1440 for Vyro; expire_if_stale / submit.submit never expire Clipster posts while
          Content Rewards and Vyro still expire past their window; loop.submit_stage skips unsubmittable sources Clipster
          and Vyro with no row, no self-heal failure, and no submitter call).
  Part 4: marketplace:clipster key in loop.MARKETPLACE_KEYS, scan_clips, remote status blocks, remote action
          resume_account, and CLI `autoclip resume-account`.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import re
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import iso, make_campaign
from loopclock import FakeClock
from loopkit import (install_post_spy, loop_accounts, neutralize_stages, pick_campaign, run_loop_once,
                     seed_ready_clip, utcnow)
from test_join_gate_nospeech import use_settings
from test_member_rules import JoinStub, MEMBER_CLEAN, install_join
from test_remote_resume_account import one, result_of, resumed_rows, stop as stop_key, tick_real
from test_remote_visibility import NOW, fmt, lines_of, plan_of, world  # noqa: F401
from test_report_blocks import section as blocks_section
from test_selfheal_loop import install_submit, signatures
from test_skipped_clip_reasons import ACTIVE, acct

USES_MEMBER_RULES = True  # conftest: run the real memberrules.needed in this module

FAR = "2030-06-30T00:00:00+00:00"
BOTH = ["instagram", "youtube"]
MKT_CR = "marketplace:contentrewards"
MKT_CLIPSTER = "marketplace:clipster"
EM_DASH = chr(0x2014)
BLOCK_KINDS = ["challenge", "captcha", "login_required", "action_block"]
FOOTAGE = ["https://drive.google.com/file/d/clipster-demo-123"]
POST_URL_IG = "https://www.instagram.com/reel/CL2TEST001/"
POST_URL_CR = "https://www.instagram.com/reel/CR2TEST001/"


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def env(make_env):
    e = make_env(loop_accounts())
    return e


def _store_member_rules_if_cr(conn, cid: str, source: str, status: str) -> None:
    if source == "contentrewards" and status == "joined":
        from autoclip import memberrules

        memberrules.store(conn, cid, MEMBER_CLEAN, NOW)


def _write_clipster_proof(conn, clip_id) -> None:
    from autoclip import clipsterbrief, db

    row = conn.execute("SELECT campaign_id, path FROM clips WHERE id=?", (clip_id,)).fetchone()
    if not row:
        return
    camp = db.get_campaign(conn, row[0])
    if camp is None or not clipsterbrief.applies(camp):
        return
    p = Path(row[1])
    if not p.is_file():
        return
    ev_path = p.with_suffix(".evidence.json")
    ev = json.loads(ev_path.read_text(encoding="utf-8")) if ev_path.is_file() else {}
    ev["clipster_brief_revision"] = clipsterbrief.revision(camp)
    ev["clip_sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
    ev_path.write_text(json.dumps(ev), encoding="utf-8")


def world_clip(world, cid: str, name: str, **kw):
    clip_id = world.clip(cid, name, **kw)
    _write_clipster_proof(world.env.conn, clip_id)
    return clip_id


def seed_camp(conn, cid: str, *, source: str = "clipster", status: str = "open", title: str | None = None,
              score: float = 80.0, platforms=None, footage=None, brief: str | None = None, **over):
    from autoclip import clipsterbrief, db

    plats = list(platforms or BOTH)
    sf = {"inputs": {"fee": 0.05 if source == "clipster" else (0.0 if source == "vyro" else 0.10)}}
    if source == "clipster":
        sf["clipster_brief"] = clipsterbrief.snapshot([], complete=True)
    kw = dict(
        id=cid,
        source=source,
        title=title or f"Podcast {cid}",
        url=f"https://www.{source}.example/c/{cid}",
        kind="clipping",
        platforms=plats,
        cpm_by_platform={p: 2.0 for p in plats},
        min_views=0,
        max_payout_per_clip=500.0,
        ends_at=FAR,
        brief_text=brief or "Clip the best podcast conversation moments and add captions.",
        source_footage_urls=list(FOOTAGE if footage is None else footage),
        score=score,
        score_factors=sf,
    )
    kw.update(over)
    c = make_campaign(**kw)
    db.save_campaign(conn, c, status=status)
    _store_member_rules_if_cr(conn, cid, source, status)
    return db.get_campaign(conn, cid)


def world_camp(world, cid: str, *, source: str = "clipster", status: str = "joined", title: str | None = None,
               score: float = 80.0, platforms=None, **over):
    return seed_camp(world.env.conn, cid, source=source, status=status, title=title, score=score,
                     platforms=platforms, **over)


def scan_at(world, loop, account_id: str = "ig1", now=NOW, active=ACTIVE, mark: bool = False, **extra):
    return loop.scan_clips(world.env.conn, acct(world, account_id), now, None, set(active), mark=mark, **extra)


def put_clip(env, tmp_path, cid: str, name: str, *, source: str = "clipster", status: str = "joined",
             score: float = 80.0, platform: str = "instagram"):
    seed_camp(env.conn, cid, source=source, status=status, score=score, platforms=BOTH)
    path = tmp_path / f"{cid}-{name}-{platform}.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    clip_id = seed_ready_clip(env, campaign_id=cid, path=path, platform=platform)
    payload = json.loads(env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
    payload.update(score=float(score), phash=f"ph-{cid}-{name}-{platform}")
    env.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), float(score), clip_id))
    env.conn.commit()
    _write_clipster_proof(env.conn, clip_id)
    return path, clip_id


def run_cli(*argv):
    from autoclip import cli

    try:
        return cli.main(list(argv))
    except SystemExit as exc:
        return exc.code


def _insert_source(env, cid: str, tmp_path: Path, idx: int = 0) -> tuple[str, Path]:
    sha = f"sha-{cid}-{idx}"
    src_path = tmp_path / f"{sha}.mp4"
    src_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
    env.conn.execute(
        "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
        (sha, cid, str(src_path), iso(NOW)),
    )
    env.conn.commit()
    return sha, src_path


def _install_fetch_and_clip_stubs(monkeypatch, env, tmp_path):
    """Stub fetch.run and clip.run so heavy_job runs join -> fetch -> clip cleanly without network or ffmpeg."""
    from autoclip import clip as clipmod, fetch as fetchmod
    from autoclip.types import ClipRecord, Source

    seen = {"fetch": [], "clip": []}

    def fake_fetch(conn, cfg, campaign_id, *a, **k):
        seen["fetch"].append(campaign_id)
        sha, src_path = _insert_source(env, campaign_id, tmp_path)
        return [Source(campaign_id=campaign_id, path=str(src_path), sha256=sha)]

    def fake_clip(conn, cfg, source, campaign, *a, **k):
        seen["clip"].append(campaign.id)
        out_path = tmp_path / f"clip-{campaign.id}.mp4"
        out_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
        cid = seed_ready_clip(env, campaign_id=campaign.id, path=out_path, platform="instagram")
        return [ClipRecord(
            id=str(cid),
            campaign_id=campaign.id,
            source_sha256=source.sha256,
            path=str(out_path),
            duration_s=32.0,
            score=80.0,
            best_platform="instagram",
        )]

    monkeypatch.setattr(fetchmod, "run", fake_fetch)
    monkeypatch.setattr(clipmod, "run", fake_clip)
    return seen


# ================================================================================================================
# Part 1: no owner join for Clipster
# ================================================================================================================
def test_1_1_owner_join_sources_excludes_clipster_and_vyro(loop):
    assert "clipster" not in loop.OWNER_JOIN_SOURCES
    assert "vyro" not in loop.OWNER_JOIN_SOURCES
    assert tuple(loop.OWNER_JOIN_SOURCES) == ()
    clipster_c = make_campaign(id="clipster-1", source="clipster", ends_at=FAR)
    vyro_c = make_campaign(id="vyro-1", source="vyro", ends_at=FAR)
    cr_c = make_campaign(id="cr-1", source="contentrewards", ends_at=FAR)
    assert loop.owner_join_source(clipster_c) is False
    assert loop.owner_join_source(vyro_c) is False
    assert loop.owner_join_source(cr_c) is False


def test_1_1_owner_join_source_handles_mixed_case(loop):
    assert loop.owner_join_source(make_campaign(id="clipster-u", source="Clipster", ends_at=FAR)) is False
    assert loop.owner_join_source(make_campaign(id="vyro-u", source="Vyro", ends_at=FAR)) is False


def test_1_2_join_stage_marks_open_clipster_joined_without_browser_or_owner_flag(env, loop, browser, guards, monkeypatch):
    from autoclip import db, memberrules

    join_spy = install_join(monkeypatch, JoinStub())
    seed_camp(env.conn, "clipster-auto", source="clipster", status="open")
    browser.reset()

    loop.join_stage(env.conn, env.cfg, "clipster-auto")
    stored = db.get_campaign(env.conn, "clipster-auto")
    assert stored is not None and stored.status == "joined"
    assert not browser.touched, "joining Clipster must not open a browser"
    assert guards.net == [] and guards.proc == []
    assert join_spy.ids == [], "Clipster join must not call the Content Rewards joiner"
    assert db.kv_get(env.conn, "needs_owner_join:clipster-auto") is None
    assert memberrules.needed(env.conn, stored) is False


def test_1_2_vyro_waits_for_linked_account_then_auto_joins_without_owner_flag(make_env, loop, browser):
    from autoclip import db
    from autoclip.submit import vyro as submit_vyro

    accts = [{**a, "handle": f"{a['id']}_h"} for a in loop_accounts()]
    env = make_env(accts)
    seed_camp(env.conn, "vyro-open", source="vyro", status="open")
    browser.reset()

    # Before linked accounts have been checked (LK5), blocked as unchecked; after empty read, "link account on Vyro"
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "vyro-open"), NOW) == "vyro: linked accounts not checked yet"
    submit_vyro.note_linked(env.conn, {"data": []})
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "vyro-open"), NOW) == "link account on Vyro"
    out = loop.join_stage(env.conn, env.cfg, "vyro-open")
    assert out.get("status") != "needs_owner_join"
    assert db.get_campaign(env.conn, "vyro-open").status != "joined"
    assert not browser.touched

    # Once an active local handle is linked on Vyro (CR8): without site_joined=True, join_stage returns at_hand_in and keeps status=picked
    submit_vyro.note_linked(
        env.conn,
        {"data": [{"platform": "youtube", "handle": "yt1_h", "status": {"id": "active"}}]},
    )
    out2 = loop.join_stage(env.conn, env.cfg, "vyro-open")
    assert out2.get("status") == "at_hand_in"
    assert db.get_campaign(env.conn, "vyro-open").status == "picked"
    assert not browser.touched

    # Once the signed Vyro catalog says site_joined=True, join_stage marks status=joined without browser or owner_joined flag
    stored_v = db.get_campaign(env.conn, "vyro-open")
    stored_v.score_factors = {**(stored_v.score_factors or {}), "site_joined": True}
    db.save_campaign(env.conn, stored_v, status="picked")
    out3 = loop.join_stage(env.conn, env.cfg, "vyro-open")
    assert out3.get("status") in ("joined", "not_needed")
    assert db.get_campaign(env.conn, "vyro-open").status == "joined"
    assert not browser.touched


def test_1_2_contentrewards_join_stage_still_uses_contentrewards_joiner(env, loop, monkeypatch):
    from autoclip import db

    join_spy = install_join(monkeypatch, JoinStub())
    seed_camp(env.conn, "cr-open", source="contentrewards", status="open")

    out = loop.join_stage(env.conn, env.cfg, "cr-open")
    assert out["status"] == "joined"
    assert join_spy.ids == ["cr-open"]
    assert db.get_campaign(env.conn, "cr-open").status == "joined"


def test_1_3_pick_heavy_job_picks_open_clipster_for_join_then_fetch_then_clip(env, loop, browser, tmp_path, monkeypatch):
    from autoclip import db

    seed_camp(env.conn, "clipster-flow", source="clipster", status="open", footage=FOOTAGE)
    seen = _install_fetch_and_clip_stubs(monkeypatch, env, tmp_path)
    browser.reset()

    # Step 1: open Clipster with footage links is picked for join, not skipped with needs_owner_join
    job1 = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert job1 is not None and job1[0] == "join" and job1[1].id == "clipster-flow"
    assert db.kv_get(env.conn, "needs_owner_join:clipster-flow") is None

    # Step 2: heavy_job executes the join without opening a browser
    loop.heavy_job(env.cfg)
    assert db.get_campaign(env.conn, "clipster-flow").status == "joined"
    assert not browser.touched

    # Step 3: next heavy job is fetch
    job2 = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert job2 is not None and job2[0] == "fetch" and job2[1].id == "clipster-flow"
    loop.heavy_job(env.cfg)
    assert seen["fetch"] == ["clipster-flow"]

    # Step 4: next heavy job is clip
    job3 = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert job3 is not None and job3[0] == "clip"
    loop.heavy_job(env.cfg)
    assert seen["clip"] == ["clipster-flow"]
    assert not browser.touched
    assert env.rows("SELECT status FROM clips WHERE campaign_id=?", ("clipster-flow",)) == [("ready",)]


def test_1_3_stopped_contentrewards_session_holds_cr_join_but_not_clipster(env, loop):
    seed_camp(env.conn, "cr-high", source="contentrewards", status="open", score=95.0, footage=FOOTAGE)
    seed_camp(env.conn, "clipster-low", source="clipster", status="open", score=60.0, footage=FOOTAGE)

    # Control: without a stop on marketplace:contentrewards, the higher-scored CR campaign goes first
    ctrl = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert ctrl is not None and ctrl[0] == "join" and ctrl[1].id == "cr-high"

    # With marketplace:contentrewards stopped, CR is held back while Clipster is still picked for join
    env.seed.event(MKT_CR, NOW - timedelta(hours=1), "login_required", "sign in links")
    job = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert job is not None and job[0] == "join" and job[1].id == "clipster-low"


def test_1_3_vyro_open_campaign_is_gated_when_unlinked_and_picked_for_join_when_linked(make_env, loop):
    from autoclip import db
    from autoclip.submit import vyro as submit_vyro

    accts = [{**a, "handle": f"{a['id']}_h"} for a in loop_accounts()]
    env = make_env(accts)
    seed_camp(env.conn, "vyro-skip", source="vyro", status="open", score=90.0, footage=FOOTAGE)

    # Unlinked: not picked and never writes needs_owner_join
    assert loop.pick_heavy_job(env.conn, env.cfg, NOW) is None
    assert db.kv_get(env.conn, "needs_owner_join:vyro-skip") is None

    # Linked: picked for auto-join
    submit_vyro.note_linked(
        env.conn,
        {"data": [{"platform": "youtube", "handle": "yt1_h", "status": {"id": "active"}}]},
    )
    job = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert job is not None and job[0] == "join" and job[1].id == "vyro-skip"


# ================================================================================================================
# Part 2: hold posting until a submitter exists
# ================================================================================================================
@pytest.mark.parametrize("source", [
    "contentrewards", "ContentRewards", "CONTENT_REWARDS", "content-rewards", "Content Rewards", "content.rewards",
])
def test_2_1_can_submit_is_true_for_normalised_contentrewards(source):
    from autoclip import submit

    assert submit.can_submit(source) is True


@pytest.mark.parametrize("source", ["clipster", "Clipster", "CLIP_STER", "vyro", "VYRO"])
def test_2_1_can_submit_is_true_for_clipster_and_vyro(source):
    from autoclip import submit

    assert submit.can_submit(source) is True


@pytest.mark.parametrize("source", ["whop", "elev8or", "unknown", "", "   ", "contentrewards2"])
def test_2_1_can_submit_is_false_for_clipster_vyro_and_unknown_sources(source):
    from autoclip import submit

    assert submit.can_submit(source) is False


def test_2_2_submit_unavailable_counter_is_zero_when_empty_or_only_contentrewards(world, loop):
    _c0, stats0 = scan_at(world, loop)
    assert isinstance(stats0["submit_unavailable"], int) and not isinstance(stats0["submit_unavailable"], bool)
    assert stats0["submit_unavailable"] == 0

    world_camp(world, "cr-ready", source="contentrewards", status="picked")
    world.clip("cr-ready", "a")
    cands, stats = scan_at(world, loop)
    assert len(cands) == 1 and stats["ready"] == 1 and stats["submit_unavailable"] == 0


@pytest.mark.parametrize("source", ["whop", "elev8or"])
def test_2_2_scan_clips_holds_unsubmittable_sources_for_every_account_and_keeps_clips_ready(world, loop, source):
    cid = f"{source}-hold"
    world_camp(world, cid, source=source, status="joined", platforms=BOTH)
    clips = world.clips_for_both(cid, "a")

    for account in ("ig1", "yt1"):
        cands, stats = scan_at(world, loop, account)
        assert cands == [] and stats["ready"] == 0
        assert stats["submit_unavailable"] == 2, f"{source} clips must be held for {account}"
        stage = world.stage(account)
        assert stage["action"] == "skip"
        assert f"2 held: no submitter for {source}" in stage["reason"]
        assert EM_DASH not in stage["reason"]

    # Clips remain status='ready' in the database
    for clip_id in clips.values():
        assert world.env.rows("SELECT status FROM clips WHERE id=?", (clip_id,)) == [("ready",)]


def test_2_2_pick_clip_never_returns_clipster_clip_and_prefers_submittable_contentrewards(world, loop):
    world_camp(world, "whop-top", source="whop", status="joined", score=99.0)
    world.clip("whop-top", "a", score=99.0)
    # Only Clipster clip: pick_clip and post_stage return nothing
    picked = loop.pick_clip(world.env.conn, acct(world, "ig1"), NOW, None, set(ACTIVE))
    assert picked is None or (isinstance(picked, tuple) and picked[0] is None)
    assert world.stage("ig1")["action"] == "skip"

    # Add a lower-scored Content Rewards clip: ONLY the Content Rewards clip is offered and picked
    world_camp(world, "cr-low", source="contentrewards", status="picked", score=40.0)
    cr_clip = world.clip("cr-low", "a", score=40.0)
    cands, stats = scan_at(world, loop, "ig1")
    assert len(cands) == 1 and stats["ready"] == 1 and stats["submit_unavailable"] == 1
    res = world.stage("ig1")
    assert res["action"] == "would_post" and str(res["clip"]) == str(cr_clip)


def test_2_2_real_loop_pass_never_posts_clipster_and_still_posts_contentrewards(make_env, tmp_path, monkeypatch, public):
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    clip_path, clip_id = put_clip(e, tmp_path, "whop-1", "a", source="whop", status="joined", score=99.0)
    spy = install_post_spy(monkeypatch)

    run_loop_once(e)
    assert spy.calls == [], "Clipster clip must never reach the poster"
    assert e.rows("SELECT * FROM posts") == []
    assert e.rows("SELECT status FROM clips WHERE id=?", (clip_id,)) == [("ready",)]

    # Adding a Content Rewards clip lets CR post while Clipster stays untouched and ready
    cr_path, _cr_id = put_clip(e, tmp_path, "cr-1", "a", source="contentrewards", status="picked", score=50.0)
    run_loop_once(e)
    uploaded = [str(c["video_path"]) for c in spy.calls]
    assert uploaded == [str(cr_path)]
    assert str(clip_path) not in uploaded
    assert e.rows("SELECT status FROM clips WHERE id=?", (clip_id,)) == [("ready",)]


def test_2_2_no_clip_reason_when_several_sources_are_held_at_once(world, loop):
    world_camp(world, "whop-a", source="whop", status="joined")
    world.clip("whop-a", "a")
    world.clip("whop-a", "b")
    world_camp(world, "elev8or-a", source="elev8or", status="joined")
    world.clip("elev8or-a", "a")

    cands, stats = scan_at(world, loop, "ig1")
    assert cands == [] and stats["ready"] == 0 and stats["submit_unavailable"] == 3
    reason = loop.no_clip_reason(acct(world, "ig1"), stats)
    assert re.search(r"3 held: no submitter for (whop|elev8or)", reason), reason
    assert EM_DASH not in reason

    # Same reason appears in post_plan without mutating the database
    before = world.snapshot()
    st = world.tick()
    assert re.search(r"3 held: no submitter for (whop|elev8or)", plan_of(st)["ig1"]["reason"])
    assert world.snapshot() == before


def test_2_2_no_clip_reason_tolerates_missing_submit_unavailable_key(world, loop):
    legacy_stats = {"ready": 0, "wrong_platform": 0, "other_platform": 0, "missing_file": 0, "attempts_used": 0}
    reason = loop.no_clip_reason(acct(world, "ig1"), legacy_stats)
    assert "no submitter" not in reason


def test_2_3_hold_is_posting_only_not_in_campaign_block_and_does_not_stop_heavy_jobs(make_env, loop, tmp_path):
    from autoclip import db
    from autoclip.submit import vyro as submit_vyro

    accts = [{**a, "handle": f"{a['id']}_h"} for a in loop_accounts()]
    env = make_env(accts)
    clip_c = seed_camp(env.conn, "clipster-work", source="clipster", status="joined", footage=FOOTAGE)
    vyro_c = seed_camp(env.conn, "vyro-work", source="vyro", status="joined", footage=FOOTAGE)
    assert loop.campaign_block(env.conn, clip_c, NOW) is None
    # Unlinked Vyro is blocked by VY6/LK5 (unchecked first, then "link account on Vyro" after empty read)
    assert loop.campaign_block(env.conn, vyro_c, NOW) == "vyro: linked accounts not checked yet"
    submit_vyro.note_linked(env.conn, {"data": []})
    assert loop.campaign_block(env.conn, vyro_c, NOW) == "link account on Vyro"
    submit_vyro.note_linked(
        env.conn,
        {"data": [{"platform": "youtube", "handle": "yt1_h", "status": {"id": "active"}}]},
    )
    assert loop.campaign_block(env.conn, vyro_c, NOW) is None

    # Fetch is still picked for a joined Clipster campaign
    job_fetch = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert job_fetch is not None and job_fetch[0] == "fetch" and job_fetch[1].id == "clipster-work"

    # Once a source exists, clip is still picked
    _insert_source(env, "clipster-work", tmp_path)
    job_clip = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert job_clip is not None and job_clip[0] == "clip"


def test_2_4_clip_buffer_still_counts_ready_clips_held_for_no_submitter(world, loop):
    from autoclip import db

    use_settings(world.env, clip_buffer=2)
    world_camp(world, "clipster-buf", source="clipster", status="joined", platforms=["instagram"])
    c = db.get_campaign(world.env.conn, "clipster-buf")

    assert loop.clip_allowed(world.env.conn, world.env.cfg, c) is True
    c1 = world_clip(world, "clipster-buf", "c1", platform="instagram")
    assert loop.clip_allowed(world.env.conn, world.env.cfg, c) is True
    world_clip(world, "clipster-buf", "c2", platform="instagram")
    assert loop.clip_allowed(world.env.conn, world.env.cfg, c) is False, "held Clipster clips fill the lane buffer"

    # Also fills the shared lane buffer for another campaign serving the same account
    world_camp(world, "cr-same-lane", source="contentrewards", status="joined", platforms=["instagram"])
    cr_c = db.get_campaign(world.env.conn, "cr-same-lane")
    assert loop.clip_allowed(world.env.conn, world.env.cfg, cr_c) is False

    # Removing one ready Clipster clip opens room again
    world.env.conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (c1,))
    world.env.conn.commit()
    assert loop.clip_allowed(world.env.conn, world.env.cfg, c) is True


# ================================================================================================================
# Part 3: per-source submit window (Clipster has no deadline; Content Rewards 30 min, Vyro 24 h, HW1);
#         submit_stage skips unsubmittable sources (Clipster and Vyro)
# ================================================================================================================
def test_3_1_window_minutes_is_none_for_clipster_30_for_contentrewards_and_unknown_and_1440_for_vyro():
    from autoclip.submit import window

    assert window.window_minutes("clipster") is None
    assert window.window_minutes("contentrewards") == 30
    assert window.window_minutes("vyro") == 1440
    assert window.window_minutes("whop") == 30


@pytest.mark.parametrize("age_days", [10, 365])
def test_3_1_very_old_clipster_posts_are_not_expired(env, public, browser, monkeypatch, age_days):
    from autoclip import submit

    FakeClock(NOW).install(monkeypatch)
    public.result = True
    cid = f"clipster-old-{age_days}"
    seed_camp(env.conn, cid, source="clipster", status="joined")
    pid = env.seed.post("ig1", NOW - timedelta(days=age_days), campaign_id=cid, key=f"k-clipster-{age_days}",
                        status="published", post_url=POST_URL_IG, post_id="CL2TEST001",
                        verified_public=1, short_confirmed=1)

    res = submit.submit(env.conn, env.cfg, pid, cid)
    assert str(res.status).lower() != "expired", f"old clipster post must not expire: {res!r}"
    rows = env.rows("SELECT status FROM submissions WHERE post_id=?", (pid,))
    assert not any(r[0] == "expired" for r in rows), f"must not write an expired row for clipster: {rows}"
    assert not browser.touched


@pytest.mark.parametrize("source, age_minutes", [
    ("contentrewards", 35),
    ("vyro", 24 * 60 + 5),
    ("vyro", 10 * 24 * 60),
])
def test_3_1_old_contentrewards_and_vyro_posts_still_expire_past_their_window(
        env, public, browser, monkeypatch, source, age_minutes):
    from autoclip import submit

    FakeClock(NOW).install(monkeypatch)
    public.result = True
    from autoclip import db

    if source == "vyro":
        db.kv_set(env.conn, "approval_mode:vyro", "automatic")
    cid = f"{source}-old-{age_minutes}"
    seed_camp(env.conn, cid, source=source, status="joined")
    pid = env.seed.post("ig1", NOW - timedelta(minutes=age_minutes), campaign_id=cid,
                        key=f"k-{source}-old-{age_minutes}",
                        status="published", post_url=POST_URL_CR, post_id="CR2TEST001",
                        verified_public=1, short_confirmed=1)

    res = submit.submit(env.conn, env.cfg, pid, cid)
    assert str(res.status).lower() == "expired", f"old {source} post must expire: {res!r}"
    rows = env.rows("SELECT status FROM submissions WHERE post_id=?", (pid,))
    assert rows == [("expired",)]
    assert not browser.touched


def test_3_2_submit_stage_skips_clipster_and_vyro_without_calling_submitter_or_recording_errors(
        env, loop, browser, monkeypatch):
    seed_camp(env.conn, "whop-s", source="whop", status="joined")
    seed_camp(env.conn, "elev8or-s", source="elev8or", status="joined")
    p_fresh = env.seed.post("ig1", NOW - timedelta(minutes=5), campaign_id="whop-s", key="k-c-fresh",
                            status="published", post_url="https://www.instagram.com/reel/CF1/")
    p_old = env.seed.post("ig1", NOW - timedelta(days=30), campaign_id="whop-s", key="k-c-old",
                          status="published", post_url="https://www.instagram.com/reel/CO1/")
    p_vyro = env.seed.post("ig1", NOW - timedelta(minutes=4), campaign_id="elev8or-s", key="k-v-fresh",
                           status="published", post_url="https://www.instagram.com/reel/VF1/")

    stub = install_submit(monkeypatch, ("submitted", "mk-should-not-run"))
    browser.reset()
    loop.submit_stage(env.conn, env.cfg, now=NOW)

    assert stub.calls == [], f"submitter must not be called for unsubmittable sources: {stub.calls}"
    assert env.rows("SELECT * FROM submissions WHERE post_id IN (?, ?, ?)", (p_fresh, p_old, p_vyro)) == []
    assert signatures(env) == [], "skipping unsubmittable sources must not log self-heal failures"
    assert not browser.touched


def test_3_2_submit_stage_submits_contentrewards_while_skipping_clipster_and_vyro(env, loop, monkeypatch):
    from autoclip import db

    db.kv_set(env.conn, "approval_mode:vyro", "automatic")
    seed_camp(env.conn, "whop-mix", source="whop", status="joined")
    seed_camp(env.conn, "clipster-mix", source="clipster", status="joined")
    seed_camp(env.conn, "vyro-mix", source="vyro", status="joined")
    seed_camp(env.conn, "cr-mix", source="contentrewards", status="joined")
    p_whop = env.seed.post("ig1", NOW - timedelta(minutes=9), campaign_id="whop-mix", key="k-wh-mix",
                           status="published", post_url="https://www.instagram.com/reel/WHMIX1/")
    p_cl = env.seed.post("ig1", NOW - timedelta(minutes=8), campaign_id="clipster-mix", key="k-cl-mix",
                         status="published", post_url="https://www.instagram.com/reel/CLMIX1/")
    p_vy = env.seed.post("ig1", NOW - timedelta(minutes=6), campaign_id="vyro-mix", key="k-vy-mix",
                         status="published", post_url="https://www.instagram.com/reel/VYMIX1/")
    p_cr = env.seed.post("ig1", NOW - timedelta(minutes=4), campaign_id="cr-mix", key="k-cr-mix",
                         status="published", post_url="https://www.instagram.com/reel/CRMIX1/")

    stub = install_submit(monkeypatch, ("submitted", "mk-all-three"))
    for pid in (p_whop, p_cl, p_vy, p_cr):
        loop.submit_stage(env.conn, env.cfg, post_id=pid, now=NOW)

    assert [c[0] for c in stub.calls] == [p_cl, p_vy, p_cr]
    assert env.rows("SELECT * FROM submissions WHERE post_id=?", (p_whop,)) == []
    assert signatures(env) == []


def test_3_2_submit_stage_with_real_submit_expires_old_cr_and_clipster_and_leaves_old_vyro_alone(
        env, loop, public, browser, monkeypatch):
    from autoclip import db

    FakeClock(NOW).install(monkeypatch)
    db.kv_set(env.conn, "approval_mode:vyro", "automatic")
    public.result = True
    seed_camp(env.conn, "cr-exp", source="contentrewards", status="joined")
    seed_camp(env.conn, "clipster-exp", source="clipster", status="joined")
    seed_camp(env.conn, "vyro-exp", source="vyro", status="joined")
    p_cr = env.seed.post("ig1", NOW - timedelta(hours=2), campaign_id="cr-exp", key="k-cr-exp",
                         status="published", post_url="https://www.instagram.com/reel/CREXP1/",
                         verified_public=1, short_confirmed=1)
    p_cl = env.seed.post("ig1", NOW - timedelta(days=60), campaign_id="clipster-exp", key="k-cl-exp",
                         status="published", post_url="https://www.instagram.com/reel/CLEXP1/",
                         verified_public=1, short_confirmed=1)
    p_vy = env.seed.post("ig1", NOW - timedelta(days=10), campaign_id="vyro-exp", key="k-vy-exp",
                         status="published", post_url="https://www.instagram.com/reel/VYEXP1/",
                         verified_public=1, short_confirmed=1)

    loop.submit_stage(env.conn, env.cfg, now=NOW)
    loop.submit_stage(env.conn, env.cfg, now=NOW + timedelta(minutes=10))
    assert env.rows("SELECT status FROM submissions WHERE post_id=?", (p_cr,)) == [("expired",)]
    assert env.rows("SELECT status FROM submissions WHERE post_id=?", (p_cl,)) == [("expired",)]
    assert env.rows("SELECT status FROM submissions WHERE post_id=?", (p_vy,)) == [("expired",)]
    assert signatures(env) == []
    assert not browser.touched


# ================================================================================================================
# Part 4: Clipster marketplace key
# ================================================================================================================
def test_4_1_marketplace_keys_contains_both_contentrewards_and_clipster(loop):
    keys = loop.MARKETPLACE_KEYS
    if isinstance(keys, dict):
        assert keys.get("contentrewards") == MKT_CR
        assert keys.get("clipster") == MKT_CLIPSTER
    else:
        assert MKT_CR in keys and MKT_CLIPSTER in keys


@pytest.mark.parametrize("kind", BLOCK_KINDS)
def test_4_1_clipster_marketplace_stop_holds_clipster_clips_under_marketplace_stopped_not_cr(world, loop, kind):
    world_camp(world, "clipster-m", source="clipster", status="joined")
    world_clip(world, "clipster-m", "a")
    world_camp(world, "cr-m", source="contentrewards", status="picked")
    cr_clip = world.clip("cr-m", "a")

    # Control before stop: both CR and Clipster are ready, marketplace_stopped is 0
    cands0, stats0 = scan_at(world, loop, "ig1")
    assert len(cands0) == 2 and stats0["ready"] == 2
    assert stats0["marketplace_stopped"] == 0 and stats0["submit_unavailable"] == 0

    # Record a stop event for marketplace:clipster
    world.env.seed.event(MKT_CLIPSTER, NOW - timedelta(hours=1), kind, "clipster session expired")
    cands, stats = scan_at(world, loop, "ig1")
    assert len(cands) == 1 and stats["ready"] == 1, "CR clip must not be held by marketplace:clipster stop"
    assert stats["marketplace_stopped"] == 1, "Clipster clip is held under marketplace_stopped"
    assert stats["submit_unavailable"] == 0
    assert world.stage("ig1")["action"] == "would_post" and str(world.stage("ig1")["clip"]) == str(cr_clip)


def test_4_1_clipster_marketplace_stop_respects_block_hours_and_resumed_event(world, loop):
    use_settings(world.env, block_hours=6)
    world_camp(world, "clipster-t", source="clipster", status="joined")
    world_clip(world, "clipster-t", "a")

    at = NOW - timedelta(hours=1)
    world.env.seed.event(MKT_CLIPSTER, at, "login_required", "sign in required")
    until = at + timedelta(hours=6)

    # 1 second before end: still marketplace_stopped
    _c1, s1 = scan_at(world, loop, "ig1", now=until - timedelta(seconds=1), block_hours=6)
    assert s1["marketplace_stopped"] == 1 and s1["submit_unavailable"] == 0

    # At expiry: no longer marketplace_stopped (ready again)
    _c2, s2 = scan_at(world, loop, "ig1", now=until, block_hours=6)
    assert s2["marketplace_stopped"] == 0 and s2["ready"] == 1

    # Early resume before expiry clears marketplace_stopped immediately
    world.env.seed.event(MKT_CLIPSTER, NOW - timedelta(minutes=5), "resumed", "owner signed back in")
    _c3, s3 = scan_at(world, loop, "ig1", now=NOW, block_hours=6)
    assert s3["marketplace_stopped"] == 0 and s3["ready"] == 1


def test_4_1_remote_status_blocks_lists_marketplace_clipster_and_formats_it(world):
    at_cl = NOW - timedelta(hours=2)
    at_cr = NOW - timedelta(hours=3)
    world.env.seed.event(MKT_CR, at_cr, "login_required", "cr sign in")
    world.env.seed.event(MKT_CLIPSTER, at_cl, "challenge", "clipster verify")
    world.env.seed.event("ig1", NOW - timedelta(hours=1), "action_block", "slow down")

    st = world.tick()
    accounts = [b["account"] for b in st["blocks"]]
    assert MKT_CLIPSTER in accounts and MKT_CR in accounts and "ig1" in accounts
    assert accounts.index(MKT_CLIPSTER) < accounts.index("ig1"), "marketplace keys precede accounts in blocks"

    cl_entry = next(b for b in st["blocks"] if b["account"] == MKT_CLIPSTER)
    assert cl_entry["kind"] == "challenge" and cl_entry["detail"] == "clipster verify"

    rows = blocks_section(fmt(st))
    assert any(MKT_CLIPSTER in r and "challenge" in r for r in rows), rows


def test_4_1_contentrewards_stop_does_not_count_clipster_under_marketplace_stopped(world, loop):
    world_camp(world, "cr-s", source="contentrewards", status="picked")
    world.clip("cr-s", "a")
    world_camp(world, "clipster-s", source="clipster", status="joined")
    cl_clip = world_clip(world, "clipster-s", "a")
    world.env.seed.event(MKT_CR, NOW - timedelta(hours=1), "login_required", "cr sign in")
    cands, stats = scan_at(world, loop, "ig1")
    assert len(cands) == 1 and stats["ready"] == 1 and str(cands[0][1].id) == str(cl_clip)
    assert stats["marketplace_stopped"] == 1
    assert stats["submit_unavailable"] == 0


def test_4_1_remote_resume_account_validates_and_clears_marketplace_clipster(world, loop):
    from autoclip import remote

    cmd_idle = {"id": "r-idle", "action": "resume_account", "args": [MKT_CLIPSTER]}
    cmd_clear = {"id": "r-clear", "action": "resume_account", "args": [MKT_CLIPSTER]}
    assert remote.validate(cmd_idle) is None

    # Not stopped yet -> ok, "not stopped", no resumed event
    st0 = tick_real(world.desk, cmd_idle)
    r0 = result_of(st0, "r-idle")
    assert r0["ok"] is True and "not stopped" in r0["text"].lower()
    assert resumed_rows(world.env, MKT_CLIPSTER) == []

    # Stop both marketplace keys; resume only marketplace:clipster
    world_camp(world, "clipster-r", source="clipster", status="joined")
    world_clip(world, "clipster-r", "a")
    stop_key(world.env, MKT_CLIPSTER, timedelta(hours=2), "login_required", "sign in")
    stop_key(world.env, MKT_CR, timedelta(hours=2), "login_required", "cr sign in")

    st1 = tick_real(world.desk, cmd_clear, now=NOW + timedelta(minutes=1))
    assert result_of(st1, "r-clear")["ok"] is True
    assert len(resumed_rows(world.env, MKT_CLIPSTER)) == 1
    assert resumed_rows(world.env, MKT_CR) == [], "resuming clipster must not touch contentrewards"

    after = world.tick(now=NOW + timedelta(minutes=2))
    blocked_accounts = [b["account"] for b in after["blocks"]]
    assert MKT_CLIPSTER not in blocked_accounts and MKT_CR in blocked_accounts
    _c, stats = scan_at(world, loop, "ig1", now=NOW + timedelta(minutes=2))
    assert stats["marketplace_stopped"] == 0 and stats["ready"] == 1


def test_4_1_cli_resume_account_recognises_marketplace_clipster(world, loop, monkeypatch):
    FakeClock(NOW).install(monkeypatch)
    world_camp(world, "clipster-cli", source="clipster", status="joined")
    world_clip(world, "clipster-cli", "a")
    world.env.seed.event(MKT_CLIPSTER, NOW - timedelta(hours=2), "login_required", "sign in")
    world.env.seed.event(MKT_CR, NOW - timedelta(hours=2), "login_required", "cr sign in")

    before = world.tick(now=NOW)
    assert MKT_CLIPSTER in [b["account"] for b in before["blocks"]]

    code = run_cli("resume-account", MKT_CLIPSTER)
    assert code in (0, None), f"resume-account exited with {code!r}"
    assert len(resumed_rows(world.env, MKT_CLIPSTER)) == 1
    assert resumed_rows(world.env, MKT_CR) == []

    after = world.tick(now=NOW + timedelta(minutes=1))
    blocked_accounts = [b["account"] for b in after["blocks"]]
    assert MKT_CLIPSTER not in blocked_accounts and MKT_CR in blocked_accounts
    _c, stats = scan_at(world, loop, "ig1", now=NOW + timedelta(minutes=1))
    assert stats["marketplace_stopped"] == 0 and stats["ready"] == 1
