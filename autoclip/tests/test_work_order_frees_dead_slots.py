"""Dead campaigns free their work order slots, and unpostable ready clips are excluded from the buffer and ready count.

Written strictly from ROUND-SPEC.md (sections A, D, and Expected on the live state) and existing test helpers,
without reading anything under autoclip/src.

Covers:
  A. Work order slots:
     1. Idle joined campaign (joined, >=1 source, every source finished via clipped / noclip / nospeech /
        clip failure limit, no fetch due) leaves the work order and frees its slot; recovers when a new
        source appears or when a noclip source becomes eligible for its one retry on a new engine HEAD.
     2. Fetch exhausted (max fetch failures and retry window not open) leaves the work order; recovers when
        the retry window opens or when ops repo HEAD changes.
     3. Join exhausted (max join failures and no retry due) leaves the work order.
     4. Not live (paused:<id> < 24h or unseen:<id> >= 3) leaves the work order.
     - Ready clips of campaigns that left the work order are still posted and submitted as today.
     - Debug log event `work order skip` with fields `campaign_id` and `why` (`idle`, `fetch_exhausted`,
       `join_exhausted`, `not_live`), emitted once per state change.
  D. Ready clips of permanently refused campaigns (block text starting `requirements:` or equal to
     `required sound`):
     - Do not count as ready for the clip buffer or per lane buffer.
     - Remote status `clips` gains `unpostable` and its `ready` excludes them; per campaign `ready` is
       unchanged.
  Live state (2026-12-14):
     - Both 5-slot lanes held by idle, fetch exhausted, join exhausted, and not live campaigns, with lower
       ranked workable campaigns behind them and 6 ready clips belonging to permanently refused campaigns.
"""
from __future__ import annotations

import importlib
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import iso, make_campaign
from loopkit import neutralize_stages, pick_campaign, utcnow
from nichekit import BOTH, CAMPAIGNS, GAMING_NICHE, MUSIC_NICHE, fleet, ready_clip
from test_join_gate_nospeech import (
    MAX_FAILS,
    add_sources,
    install_clip,
    install_fetch,
    install_join,
    job_cid,
    kv,
    kv_set,
    seed_joins,
    use_settings,
)
from test_noclip_reasons import EngineRepo, SPEC_COUNTS, SPEC_REASON, install_subprocess_router
from test_noclip_retry import add_real_source, seed_noclip
from test_refused_campaigns_free_slots import (
    BASE_BRIEF,
    FAR_END,
    IG,
    MEMBER_CLEAN,
    PERMANENT_IDS,
    TEMPORARY,
    YT,
    add,
    ids,
    lanes,
    order,
    report_ids,
)
from test_remote_visibility import NOW as REMOTE_NOW, world  # noqa: F401  (pytest fixture)

USES_MEMBER_RULES = True

OPS_HEAD_1 = "11111111" + "0" * 32
OPS_HEAD_2 = "22222222" + "0" * 32


# ----------------------------------------------------------------------------------------------------------------
# Fixtures and helpers
# ----------------------------------------------------------------------------------------------------------------
@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def now():
    return utcnow()


@pytest.fixture
def heads(monkeypatch):
    """Controllable ops repo HEAD via selfupdate.default_git (same seam as test_buffer_lanes / test_fetch_fixes)."""
    from autoclip import selfupdate

    state = {"now": OPS_HEAD_1}
    monkeypatch.setattr(selfupdate, "default_git", lambda args, cwd=None, *a, **k: (0, state["now"] + "\n", ""))
    return state


@pytest.fixture
def env(make_env, monkeypatch, public, heads):
    """Two-lane fleet (instagram + youtube in music and gaming), default top_n_campaigns = 5."""
    public.result = False
    e = make_env(fleet())
    neutralize_stages(monkeypatch)
    return e


def log_records(env) -> list[dict]:
    out: list[dict] = []
    if env.cfg.logs_dir.exists():
        for p in sorted(env.cfg.logs_dir.glob("*.jsonl")):
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


def skip_events(env, cid: str | None = None) -> list[dict]:
    events = [r for r in log_records(env) if r.get("msg") == "work order skip"]
    if cid is not None:
        events = [r for r in events if r.get("campaign_id") == cid]
    return events


def make_idle_clipped(env, loop, cid: str, score: float, *, lane: str = "music", platforms=IG, n: int = 1) -> list[str]:
    add(env, loop, cid, score, status="joined", lane=lane, platforms=platforms)
    shas = add_sources(env, cid, n)
    for sha in shas:
        kv_set(env, f"clipped:{sha}", 2)
    return shas


def make_idle_nospeech(env, loop, cid: str, score: float, *, lane: str = "music", platforms=IG, n: int = 1) -> list[str]:
    add(env, loop, cid, score, status="joined", lane=lane, platforms=platforms)
    shas = add_sources(env, cid, n)
    for sha in shas:
        kv_set(env, f"nospeech:{sha}", "1")
    return shas


def make_idle_spent_noclip(env, loop, cid: str, score: float, now, *, lane: str = "music", platforms=IG, n: int = 1) -> list[str]:
    add(env, loop, cid, score, status="joined", lane=lane, platforms=platforms)
    shas = add_sources(env, cid, n)
    for sha in shas:
        seed_noclip(env, sha, reason=SPEC_REASON, engine_head="a" * 40, ts=now, counts=SPEC_COUNTS, retries=1)
    return shas


def make_idle_clip_failed(env, loop, cid: str, score: float, *, lane: str = "music", platforms=IG, n: int = 1) -> list[str]:
    add(env, loop, cid, score, status="joined", lane=lane, platforms=platforms)
    shas = add_sources(env, cid, n)
    for sha in shas:
        kv_set(env, f"fail:clip:{sha}", MAX_FAILS)
    return shas


def make_fetch_exhausted(env, loop, cid: str, score: float, now, head: str, *, lane: str = "music", platforms=IG) -> None:
    add(env, loop, cid, score, status="joined", lane=lane, platforms=platforms)
    kv_set(env, f"fail:fetch:{cid}", MAX_FAILS)
    kv_set(env, f"fail:fetch_at:{cid}", iso(now))
    kv_set(env, f"fail:fetch_head:{cid}", head)


_JOIN_FAIL_SEQ = {"n": 0}


def exhaust_join(env, loop, monkeypatch, cid: str, attempts: int = MAX_FAILS) -> None:
    """Produce join failures through the real loop.join_stage with distinct details so self-heal does not mute the lane."""
    import autoclip.submit.contentrewards as cr

    # Distinct words per call and per campaign (digits are normalized away by the bot), process-wide counter.
    syl = ("ka", "mo", "ri", "tu", "ne", "so", "la", "pi", "vo", "de", "zu", "ha")

    def word(n: int) -> str:
        return "".join(syl[(n // 12 ** i) % 12] for i in range(4))

    def failing_join(*a, **k):
        _JOIN_FAIL_SEQ["n"] += 1
        n = _JOIN_FAIL_SEQ["n"]
        return SimpleNamespace(status="failed_safe", footage_urls=[], detail=f"join refused because {word(n)} {word(n * 7 + 3)}")

    monkeypatch.setattr(cr, "join_campaign", failing_join)
    for _ in range(attempts):
        loop.join_stage(env.conn, env.cfg, cid)


def mark_paused(env, cid: str, when, text: str = "Paused by the brand since Dec 7") -> None:
    kv_set(env, f"paused:{cid}", json.dumps({"text": text, "ts": iso(when)}))


def mark_unseen(env, cid: str, count: int = 3) -> None:
    kv_set(env, f"unseen:{cid}", str(count))


# ================================================================================================================
# A1. Idle joined campaigns leave the work order
# ================================================================================================================
def test_a1_idle_joined_campaigns_with_clipped_sources_free_their_slots(env, loop, now):
    dead = [f"cr-idle-{i}" for i in range(5)]
    for i, cid in enumerate(dead):
        make_idle_clipped(env, loop, cid, 95.0 - i)
    fine = [add(env, loop, f"cr-fine-{i}", 50.0 - i).id for i in range(3)]

    got = order(env, loop, now)
    assert ids(got) == fine, f"idle clipped campaigns must not hold slots; got {ids(got)}"
    assert [r for _l, r, _c in got] == [0, 1, 2]
    assert report_ids(env, loop, now) == fine

    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == fine[0], job


def test_a1_idle_joined_campaigns_with_nospeech_sources_free_their_slots(env, loop, now):
    for i in range(5):
        make_idle_nospeech(env, loop, f"cr-ns-{i}", 95.0 - i)
    add(env, loop, "cr-fine", 40.0)

    got = order(env, loop, now)
    assert ids(got) == ["cr-fine"]
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-fine", job


def test_a1_idle_joined_campaigns_with_spent_noclip_sources_free_their_slots(env, loop, now):
    for i in range(5):
        make_idle_spent_noclip(env, loop, f"cr-nc-{i}", 95.0 - i, now)
    add(env, loop, "cr-fine", 40.0)

    got = order(env, loop, now)
    assert ids(got) == ["cr-fine"]
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-fine", job


def test_a1_idle_joined_campaigns_with_clip_failures_used_up_free_their_slots(env, loop, now):
    for i in range(5):
        make_idle_clip_failed(env, loop, f"cr-cf-{i}", 95.0 - i)
    add(env, loop, "cr-fine", 40.0)

    got = order(env, loop, now)
    assert ids(got) == ["cr-fine"]
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-fine", job


def test_a1_idle_joined_campaign_with_mixed_finished_sources_frees_its_slot(env, loop, now):
    add(env, loop, "cr-mixed", 95.0, status="joined")
    s_clip, s_ns, s_nc, s_fail = add_sources(env, "cr-mixed", 4)
    kv_set(env, f"clipped:{s_clip}", 1)
    kv_set(env, f"nospeech:{s_ns}", "1")
    seed_noclip(env, s_nc, reason=SPEC_REASON, engine_head="a" * 40, ts=now, counts=SPEC_COUNTS, retries=1)
    kv_set(env, f"fail:clip:{s_fail}", MAX_FAILS)
    fine = [add(env, loop, f"cr-fine-{i}", 60.0 - i).id for i in range(5)]

    got = order(env, loop, now)
    assert ids(got) == fine
    assert "cr-mixed" not in ids(got)


def test_a1_control_joined_campaign_with_no_sources_keeps_its_slot(env, loop, now):
    add(env, loop, "cr-need-fetch", 95.0, status="joined")
    fine = [add(env, loop, f"cr-fine-{i}", 60.0 - i).id for i in range(5)]

    got = order(env, loop, now)
    assert ids(got) == ["cr-need-fetch", *fine[:4]], "a joined campaign with no sources still needs fetch"


def test_a1_control_joined_campaign_with_one_unfinished_source_keeps_its_slot(env, loop, now):
    add(env, loop, "cr-partial", 95.0, status="joined")
    done_sha, _todo_sha = add_sources(env, "cr-partial", 2)
    kv_set(env, f"clipped:{done_sha}", 2)
    fine = [add(env, loop, f"cr-fine-{i}", 60.0 - i).id for i in range(5)]

    got = order(env, loop, now)
    assert ids(got) == ["cr-partial", *fine[:4]], "one unfinished source means the campaign still has clip work"


def test_a1_control_joined_campaign_with_clip_failures_below_limit_keeps_its_slot(env, loop, now):
    add(env, loop, "cr-retryable", 95.0, status="joined")
    (sha,) = add_sources(env, "cr-retryable", 1)
    kv_set(env, f"fail:clip:{sha}", MAX_FAILS - 1)
    fine = [add(env, loop, f"cr-fine-{i}", 60.0 - i).id for i in range(5)]

    got = order(env, loop, now)
    assert ids(got) == ["cr-retryable", *fine[:4]]


def test_a1_new_source_brings_an_idle_joined_campaign_back_into_the_work_order(env, loop, now):
    make_idle_clipped(env, loop, "cr-idle", 95.0)
    fine = [add(env, loop, f"cr-fine-{i}", 60.0 - i).id for i in range(5)]
    assert "cr-idle" not in ids(order(env, loop, now)), "precondition: idle campaign left the work order"

    # A new source arrives on cr-idle
    new_sha = "cr-idle-new-src"
    env.conn.execute(
        "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
        (new_sha, "cr-idle", f"/tmp/{new_sha}.mp4", iso(now)),
    )
    env.conn.commit()

    got = order(env, loop, now)
    assert ids(got) == ["cr-idle", *fine[:4]], "with a new source it competes for rank 0 again"


def test_a1_noclip_source_given_back_for_retry_on_new_engine_head_reenters_work_order(
    make_env, monkeypatch, public, loop, now, tmp_path
):
    public.result = False
    e = make_env(fleet())
    neutralize_stages(monkeypatch)
    repo = EngineRepo(Path(e.cfg.publikclip_repo), ceiling=tmp_path)
    monkeypatch.setenv("PUBLIKCLIP_WORKTREE", str(repo.path))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve()))
    install_subprocess_router(monkeypatch, tmp_path, fake_pk=None)

    head1 = repo.head()
    add(e, loop, "cr-nc", 95.0, status="joined")
    sha, _path = add_real_source(e, "cr-nc", "ep1")
    seed_noclip(e, sha, reason=SPEC_REASON, engine_head=head1, ts=now, counts=SPEC_COUNTS, retries=0)
    fine = [add(e, loop, f"cr-fine-{i}", 60.0 - i).id for i in range(5)]

    assert ids(order(e, loop, now)) == fine, "at the same engine HEAD no retry is due so the campaign is idle"

    repo.advance("engine-v2")
    got = order(e, loop, now)
    assert ids(got) == ["cr-nc", *fine[:4]], "new engine HEAD gives the noclip source back for its one retry"


# ================================================================================================================
# A2. Fetch-exhausted campaigns leave the work order
# ================================================================================================================
def test_a2_fetch_exhausted_campaigns_free_their_slots(env, loop, now, heads):
    for i in range(5):
        make_fetch_exhausted(env, loop, f"cr-fe-{i}", 95.0 - i, now, heads["now"])
    fine = [add(env, loop, f"cr-fine-{i}", 50.0 - i).id for i in range(3)]

    got = order(env, loop, now)
    assert ids(got) == fine, f"fetch exhausted campaigns must not hold slots; got {ids(got)}"
    assert report_ids(env, loop, now) == fine

    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == fine[0], job


def test_a2_control_joined_campaign_with_two_fetch_failures_keeps_its_slot(env, loop, now, heads):
    add(env, loop, "cr-f2", 95.0, status="joined")
    kv_set(env, "fail:fetch:cr-f2", MAX_FAILS - 1)
    kv_set(env, "fail:fetch_at:cr-f2", iso(now))
    kv_set(env, "fail:fetch_head:cr-f2", heads["now"])
    fine = [add(env, loop, f"cr-fine-{i}", 60.0 - i).id for i in range(5)]

    assert ids(order(env, loop, now)) == ["cr-f2", *fine[:4]]


def test_a2_fetch_exhausted_campaign_reenters_work_order_when_retry_window_opens(env, loop, now, heads):
    make_fetch_exhausted(env, loop, "cr-fe", 95.0, now, heads["now"])
    fine = [add(env, loop, f"cr-fine-{i}", 60.0 - i).id for i in range(5)]
    assert ids(order(env, loop, now)) == fine, "precondition: fetch exhausted campaign is skipped"

    later = now + timedelta(hours=12, minutes=1)
    assert ids(order(env, loop, later)) == ["cr-fe", *fine[:4]], "after 12h the retry window opens and it competes again"


def test_a2_fetch_exhausted_campaign_reenters_work_order_when_ops_code_changes(env, loop, now, heads):
    make_fetch_exhausted(env, loop, "cr-fe", 95.0, now, heads["now"])
    fine = [add(env, loop, f"cr-fine-{i}", 60.0 - i).id for i in range(5)]
    assert ids(order(env, loop, now)) == fine, "precondition: fetch exhausted on current head"

    heads["now"] = OPS_HEAD_2
    assert ids(order(env, loop, now)) == ["cr-fe", *fine[:4]], "new ops code opens fetch retry and restores the slot"


# ================================================================================================================
# A3. Join-exhausted campaigns leave the work order
# ================================================================================================================
def test_a3_join_exhausted_campaigns_free_their_slots(env, loop, now, monkeypatch):
    dead = [f"cr-je-{i}" for i in range(5)]
    for i, cid in enumerate(dead):
        add(env, loop, cid, 95.0 - i, status="open")
        exhaust_join(env, loop, monkeypatch, cid, attempts=MAX_FAILS)
    fine = [add(env, loop, f"cr-fine-{i}", 50.0 - i).id for i in range(3)]

    got = order(env, loop, now)
    assert ids(got) == fine, f"join exhausted campaigns must not hold slots; got {ids(got)}"
    assert report_ids(env, loop, now) == fine

    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == fine[0], job


def test_a3_control_campaign_with_two_join_failures_keeps_its_slot(env, loop, now, monkeypatch):
    add(env, loop, "cr-j2", 95.0, status="open")
    exhaust_join(env, loop, monkeypatch, "cr-j2", attempts=MAX_FAILS - 1)
    fine = [add(env, loop, f"cr-fine-{i}", 60.0 - i).id for i in range(5)]

    assert ids(order(env, loop, now)) == ["cr-j2", *fine[:4]]


# ================================================================================================================
# A4. Not-live campaigns leave the work order
# ================================================================================================================
def test_a4_not_live_campaigns_free_their_slots(env, loop, now):
    for i in range(3):
        cid = f"cr-paused-{i}"
        add(env, loop, cid, 95.0 - i, status="open")
        mark_paused(env, cid, now - timedelta(hours=1))
    for i in range(2):
        cid = f"cr-unseen-{i}"
        add(env, loop, cid, 90.0 - i, status="open")
        mark_unseen(env, cid, 3)
    fine = [add(env, loop, f"cr-fine-{i}", 40.0 - i).id for i in range(3)]

    got = order(env, loop, now)
    assert ids(got) == fine
    assert report_ids(env, loop, now) == fine
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == fine[0], job


# ================================================================================================================
# A5. Leaving the work order never stops posting or submitting ready clips
# ================================================================================================================
def test_a5_idle_campaign_ready_clips_are_still_posted_and_submitted(env, loop, now, tmp_path, monkeypatch):
    import autoclip.submit as submod

    make_idle_clipped(env, loop, "cr-idle", 95.0, lane="music", platforms=IG)
    assert "cr-idle" not in ids(order(env, loop, now)), "precondition: cr-idle left the work order"

    clip_path = ready_clip(env, tmp_path, "idle0", "cr-idle", "instagram", 85.0)
    clip_id = env.seed.clip_ids[str(clip_path)]
    plan = loop.post_stage(env.conn, env.cfg, now=now, account_id="ig_music", dry_run=True)
    assert plan and plan[0]["action"] == "would_post" and int(plan[0]["clip"]) == clip_id, plan

    pid = env.seed.post(
        "ig_music",
        now - timedelta(minutes=5),
        platform="instagram",
        campaign_id="cr-idle",
        post_url="https://www.instagram.com/reel/IDLE1/",
    )
    submitted: list[tuple[int, str]] = []

    def fake_submit(conn, cfg, post_id, campaign_id):
        submitted.append((post_id, campaign_id))
        return SimpleNamespace(status="submitted", marketplace_ref="ref-idle-1")

    monkeypatch.setattr(submod, "submit", fake_submit)
    loop.submit_stage(env.conn, env.cfg, now=now)
    assert submitted == [(pid, "cr-idle")], submitted


def test_a5_fetch_exhausted_campaign_ready_clips_are_still_posted(env, loop, now, heads, tmp_path):
    make_fetch_exhausted(env, loop, "cr-fe", 95.0, now, heads["now"], lane="music", platforms=IG)
    assert "cr-fe" not in ids(order(env, loop, now)), "precondition: cr-fe left the work order"

    clip_path = ready_clip(env, tmp_path, "fe0", "cr-fe", "instagram", 85.0)
    clip_id = env.seed.clip_ids[str(clip_path)]
    plan = loop.post_stage(env.conn, env.cfg, now=now, account_id="ig_music", dry_run=True)
    assert plan and plan[0]["action"] == "would_post" and int(plan[0]["clip"]) == clip_id, plan


# ================================================================================================================
# A6. Debug logging: `work order skip` with `campaign_id` and `why`, once per state change
# ================================================================================================================
def test_a6_work_order_skip_logs_debug_event_with_exact_fields_for_all_four_reasons(env, loop, now, heads, monkeypatch):
    make_idle_clipped(env, loop, "cr-idle", 95.0)
    make_fetch_exhausted(env, loop, "cr-fe", 94.0, now, heads["now"])
    add(env, loop, "cr-je", 93.0, status="open")
    exhaust_join(env, loop, monkeypatch, "cr-je", attempts=MAX_FAILS)
    add(env, loop, "cr-nl", 92.0, status="open")
    mark_paused(env, "cr-nl", now - timedelta(minutes=30))
    add(env, loop, "cr-fine", 50.0)

    assert ids(order(env, loop, now)) == ["cr-fine"]

    expected = {
        "cr-idle": "idle",
        "cr-fe": "fetch_exhausted",
        "cr-je": "join_exhausted",
        "cr-nl": "not_live",
    }
    for cid, why in expected.items():
        evs = skip_events(env, cid)
        assert len(evs) == 1, f"{cid}: expected one 'work order skip' event, got {evs}"
        assert evs[0].get("level") == "debug", evs[0]
        assert evs[0].get("campaign_id") == cid, evs[0]
        assert evs[0].get("why") == why, evs[0]
    assert skip_events(env, "cr-fine") == []


def test_a6_work_order_skip_logs_once_per_state_change_and_again_after_recovery(env, loop, now, heads):
    make_fetch_exhausted(env, loop, "cr-fe", 95.0, now, heads["now"])
    add(env, loop, "cr-fine", 50.0)

    for _ in range(4):
        order(env, loop, now)
        loop.pick_heavy_job(env.conn, env.cfg, now)
    assert len(skip_events(env, "cr-fe")) == 1, "unchanged state must not repeat the debug event"

    # State changes: retry window opens -> campaign re-enters work order
    later = now + timedelta(hours=12, minutes=1)
    assert "cr-fe" in ids(order(env, loop, later))

    # State changes back to fetch_exhausted (new failure at `later`) -> logs once more
    kv_set(env, "fail:fetch_at:cr-fe", iso(later))
    assert "cr-fe" not in ids(order(env, loop, later))
    assert "cr-fe" not in ids(order(env, loop, later))
    evs = skip_events(env, "cr-fe")
    assert len(evs) == 2 and all(e.get("why") == "fetch_exhausted" for e in evs), evs


# ================================================================================================================
# D. Ready clips of permanently refused campaigns
# ================================================================================================================
def test_d_remote_status_splits_unpostable_from_ready_and_keeps_per_campaign_ready(world):
    world.podcast(
        "cr-refused",
        "Podcast Refused",
        brief=BASE_BRIEF + " Official sound at 100% volume.",
        kind="music",
        ends_at=FAR_END,
    )
    world.podcast("cr-ok", "Podcast OK", ends_at=FAR_END)
    for i in range(6):
        world.clip("cr-refused", f"ref{i}", 80.0 - i)
    for i in range(2):
        world.clip("cr-ok", f"ok{i}", 70.0 - i)

    st = world.tick()
    assert "unpostable" in st["clips"], f"status['clips'] missing 'unpostable': {st['clips']}"
    assert isinstance(st["clips"]["unpostable"], int) and not isinstance(st["clips"]["unpostable"], bool)
    assert st["clips"]["unpostable"] == 6, st["clips"]
    assert st["clips"]["ready"] == 2, st["clips"]

    by_cid = {c["id"]: c for c in st["campaigns"]}
    assert by_cid["cr-refused"]["ready"] == 6, "per-campaign ready count must stay unchanged"
    assert by_cid["cr-ok"]["ready"] == 2


@pytest.mark.parametrize("refuse", PERMANENT_IDS)
def test_d_every_permanent_refusal_kind_moves_its_ready_clips_to_unpostable(world, loop, refuse):
    from test_refused_campaigns_free_slots import PERMANENT

    extra, kind, prefix = PERMANENT[refuse]
    world.podcast("cr-bad", "Podcast Bad", brief=(BASE_BRIEF + extra).strip(), kind=kind, ends_at=FAR_END)
    if refuse == "flag":
        kv_set(world.env, "requires_sound:cr-bad", iso(REMOTE_NOW - timedelta(hours=2)))
    world.podcast("cr-good", "Podcast Good", ends_at=FAR_END)
    for i in range(3):
        world.clip("cr-bad", f"b{i}", 70.0 - i)
    world.clip("cr-good", "g0", 60.0)

    from autoclip import db

    reason = loop.campaign_block(world.env.conn, db.get_campaign(world.env.conn, "cr-bad"), REMOTE_NOW)
    assert reason is not None and reason.startswith(prefix), (refuse, reason)

    st = world.tick()
    assert st["clips"].get("unpostable") == 3, (refuse, st["clips"])
    assert st["clips"]["ready"] == 1, (refuse, st["clips"])


def test_d_follower_minimum_keeps_ready_clips_postable_for_eligible_accounts(world, loop):
    """CR12 + AD15: with an eligible active account at the floor, ready clips stay postable and campaign_block is None."""
    from autoclip import compliance, db, requirements

    world.podcast("cr-foll", "Podcast Floor", brief=BASE_BRIEF + " Minimum 1,000 followers.", ends_at=FAR_END)
    cid = world.clip("cr-foll", "f0", 75.0)
    acct = world.env.cfg.accounts[0]
    db.kv_set(world.env.conn, f"account_followers:{acct.id}", "1000")
    c = db.get_campaign(world.env.conn, "cr-foll")
    assert requirements.follower_floor(c.brief_text) == 1000
    assert loop.campaign_block(world.env.conn, c, REMOTE_NOW) is None
    st = world.tick()
    assert st["clips"].get("unpostable", 0) == 0, st["clips"]
    assert st["clips"]["ready"] == 1, st["clips"]
    rows = {str(r["clip_id"]): r for r in st["stored_clips"]}
    assert rows[str(cid)]["state"] == "ready"
    assert rows[str(cid)]["why"] is None
    assert "min_followers_unmet:999<1000" in compliance.check_campaign_for_account(c, acct, follower_count=999)
    assert not any(
        r.startswith("min_followers_unmet:")
        for r in compliance.check_campaign_for_account(c, acct, follower_count=1000)
    )


def test_d_follower_minimum_all_accounts_below_marks_ready_clip_unpostable_while_campaign_unblocked(world, loop):
    """CR12 + AD15: when every active account on the campaign's platforms is below the floor, the clip is unpostable while campaign_block stays None."""
    from autoclip import db, requirements

    world.podcast("cr-foll-low", "Podcast Floor Low", brief=BASE_BRIEF + " Minimum 1,000 followers.", ends_at=FAR_END)
    cid = world.clip("cr-foll-low", "f0", 75.0)
    for a in world.env.cfg.accounts:
        db.kv_set(world.env.conn, f"account_followers:{a.id}", "999")
    c = db.get_campaign(world.env.conn, "cr-foll-low")
    assert requirements.follower_floor(c.brief_text) == 1000
    assert loop.campaign_block(world.env.conn, c, REMOTE_NOW) is None
    st = world.tick()
    assert st["clips"].get("unpostable") == 1, st["clips"]
    assert st["clips"]["ready"] == 0, st["clips"]
    rows = {str(r["clip_id"]): r for r in st["stored_clips"]}
    assert rows[str(cid)]["state"] == "blocked"
    assert rows[str(cid)]["why"] == "None of our accounts has the 1,000 followers this campaign asks for."


def test_ad15_follower_minimum_all_accounts_below_blocks_clip_with_floor_reason(world, loop):
    """AD15: all active accounts on the campaign's platforms below the floor -> blocked with exact floor reason."""
    from autoclip import db

    world.podcast(
        "cr-ad15-below",
        "Podcast AD15 5k",
        brief=BASE_BRIEF + " Minimum 5,000 followers.",
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
        ends_at=FAR_END,
    )
    cid = world.clip("cr-ad15-below", "c0", 75.0)
    for aid, cnt in (("ig1", "4999"), ("yt1", "1200"), ("ig_g", "0"), ("ig_off", "50000")):
        db.kv_set(world.env.conn, f"account_followers:{aid}", cnt)
    assert loop.campaign_block(world.env.conn, db.get_campaign(world.env.conn, "cr-ad15-below"), REMOTE_NOW) is None
    st = world.tick()
    row = next(r for r in st["stored_clips"] if str(r["clip_id"]) == str(cid))
    assert row["state"] == "blocked"
    assert row["why"] == "None of our accounts has the 5,000 followers this campaign asks for."
    assert st["clips"]["ready"] == 0
    assert st["clips"]["unpostable"] == 1


def test_ad15_follower_minimum_one_account_at_floor_keeps_clip_ready(world, loop):
    """AD15: one active account on the campaign's platforms at the exact floor keeps the clip ready."""
    from autoclip import db

    world.podcast(
        "cr-ad15-at",
        "Podcast AD15 At",
        brief=BASE_BRIEF + " Minimum 5,000 followers.",
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
        ends_at=FAR_END,
    )
    cid = world.clip("cr-ad15-at", "c0", 75.0)
    for aid, cnt in (("ig1", "4999"), ("yt1", "5000"), ("ig_g", "100")):
        db.kv_set(world.env.conn, f"account_followers:{aid}", cnt)
    st = world.tick()
    row = next(r for r in st["stored_clips"] if str(r["clip_id"]) == str(cid))
    assert row["state"] == "ready"
    assert row["why"] is None
    assert st["clips"]["ready"] == 1
    assert st["clips"].get("unpostable", 0) == 0


def test_ad15_follower_minimum_one_account_over_floor_keeps_clip_ready(world, loop):
    """AD15: one active account on the campaign's platforms over the floor keeps the clip ready."""
    from autoclip import db

    world.podcast(
        "cr-ad15-over",
        "Podcast AD15 Over",
        brief=BASE_BRIEF + " Minimum 5,000 followers.",
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
        ends_at=FAR_END,
    )
    cid = world.clip("cr-ad15-over", "c0", 75.0)
    for aid, cnt in (("ig1", "12500"), ("yt1", "200"), ("ig_g", "50")):
        db.kv_set(world.env.conn, f"account_followers:{aid}", cnt)
    st = world.tick()
    row = next(r for r in st["stored_clips"] if str(r["clip_id"]) == str(cid))
    assert row["state"] == "ready"
    assert row["why"] is None
    assert st["clips"]["ready"] == 1
    assert st["clips"].get("unpostable", 0) == 0


def test_ad15_follower_minimum_account_on_another_platform_does_not_count(world, loop):
    """AD15: an account on another platform (or switched off) above the floor does not make an Instagram-only clip ready."""
    from autoclip import db

    world.podcast(
        "cr-ad15-other-plat",
        "Podcast AD15 IG Only",
        brief=BASE_BRIEF + " Minimum 5,000 followers.",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 3.0},
        ends_at=FAR_END,
    )
    cid = world.clip("cr-ad15-other-plat", "c0", 75.0, platform="instagram")
    # yt1 is active on YouTube with 50,000 followers; ig_off is inactive on Instagram with 50,000.
    # Every active Instagram account (ig1, ig_g) is below 5,000.
    for aid, cnt in (("ig1", "4999"), ("ig_g", "200"), ("yt1", "50000"), ("ig_off", "50000")):
        db.kv_set(world.env.conn, f"account_followers:{aid}", cnt)
    st = world.tick()
    row = next(r for r in st["stored_clips"] if str(r["clip_id"]) == str(cid))
    assert row["state"] == "blocked"
    assert row["why"] == "None of our accounts has the 5,000 followers this campaign asks for."
    assert st["clips"]["ready"] == 0
    assert st["clips"]["unpostable"] == 1


def test_ad15_no_follower_floor_keeps_clip_ready_even_at_zero_followers(world, loop):
    """AD15: a campaign with no follower floor stays ready even when every active account has 0 followers."""
    from autoclip import db

    world.podcast(
        "cr-ad15-nofloor",
        "Podcast AD15 Open",
        brief=BASE_BRIEF + " No minimum followers required.",
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
        ends_at=FAR_END,
    )
    cid = world.clip("cr-ad15-nofloor", "c0", 75.0)
    for a in world.env.cfg.accounts:
        db.kv_set(world.env.conn, f"account_followers:{a.id}", "0")
    st = world.tick()
    row = next(r for r in st["stored_clips"] if str(r["clip_id"]) == str(cid))
    assert row["state"] == "ready"
    assert row["why"] is None
    assert st["clips"]["ready"] == 1
    assert st["clips"].get("unpostable", 0) == 0


@pytest.mark.parametrize("kind", list(TEMPORARY))
def test_d_temporary_blocks_stay_in_ready_not_unpostable(world, kind):
    """AD15 + AD17: any campaign with loop.campaign_block != None marks its stored clips blocked,
    so status.clips.ready counts 0 and status.clips.unpostable counts the 2 blocked ready clips
    while clips.by_status.ready and per-campaign ready stay 2."""
    extra, camp_kind, _prefix = TEMPORARY[kind]
    world.podcast(
        "cr-temp",
        "Podcast Temp",
        status="joined" if kind == "member" else "picked",
        brief=(BASE_BRIEF + extra).strip(),
        kind=camp_kind,
        ends_at=FAR_END,
    )
    world.clip("cr-temp", "t0", 75.0)
    world.clip("cr-temp", "t1", 70.0)

    st = world.tick()
    assert st["clips"]["ready"] == 0, (kind, st["clips"])
    assert st["clips"]["unpostable"] == 2, (kind, st["clips"])
    assert st["clips"]["by_status"]["ready"] == 2, (kind, st["clips"])
    by_cid = {c["id"]: c for c in st["campaigns"]}
    assert by_cid["cr-temp"]["ready"] == 2


def test_d_non_ready_clips_of_refused_campaign_do_not_count_as_unpostable(world):
    world.podcast(
        "cr-bad",
        "Podcast Bad",
        brief=BASE_BRIEF + " Official sound at 100% volume.",
        kind="music",
        ends_at=FAR_END,
    )
    world.clip("cr-bad", "r0", 80.0)
    c_excl = world.clip("cr-bad", "e0", 75.0)
    c_held = world.clip("cr-bad", "h0", 70.0)
    c_post = world.clip("cr-bad", "p0", 65.0)
    world.env.conn.execute("UPDATE clips SET status='excluded' WHERE id IN (?, ?)", (c_excl, c_held))
    world.env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (c_post,))
    world.env.conn.commit()
    kv_set(world.env, f"clip_hold:{c_held}", json.dumps({"reason": "hold", "ts": iso(REMOTE_NOW), "by": "cli"}))

    st = world.tick()
    assert st["clips"].get("unpostable") == 1, st["clips"]
    assert st["clips"]["ready"] == 0, st["clips"]
    assert st["clips"]["held"] == 1, st["clips"]


def test_d_report_unpostable_is_zero_when_all_campaigns_are_workable(world):
    world.podcast("cr-ok", "Podcast OK", ends_at=FAR_END)
    world.clip("cr-ok", "a", 80.0)
    st = world.tick()
    assert st["clips"].get("unpostable") == 0 and st["clips"]["ready"] == 1, st["clips"]


def test_d_expiring_live_sound_flag_moves_clips_back_from_unpostable_to_ready(world):
    world.podcast("cr-flag", "Podcast Flag", ends_at=FAR_END)
    for i in range(3):
        world.clip("cr-flag", f"f{i}", 70.0 - i)
    kv_set(world.env, "requires_sound:cr-flag", iso(REMOTE_NOW - timedelta(hours=2)))

    st1 = world.tick()
    assert st1["clips"].get("unpostable") == 3 and st1["clips"]["ready"] == 0, st1["clips"]

    kv_set(world.env, "requires_sound:cr-flag", iso(REMOTE_NOW - timedelta(days=8)))
    st2 = world.tick(now=REMOTE_NOW + timedelta(minutes=5))
    assert st2["clips"].get("unpostable") == 0 and st2["clips"]["ready"] == 3, st2["clips"]


def test_d_six_unpostable_ready_clips_do_not_fill_the_clip_buffer(env, loop, now, tmp_path):
    from autoclip import db

    use_settings(env, top_n_campaigns=5, clip_buffer=6)
    add(env, loop, "cr-refused", 95.0, status="joined", refuse="music", platforms=IG, lane="music")
    for i in range(6):
        ready_clip(env, tmp_path, f"u{i}", "cr-refused", "instagram", 80.0 - i)

    add(env, loop, "cr-good", 60.0, status="joined", platforms=IG, lane="music")
    add_sources(env, "cr-good", 1)

    good = db.get_campaign(env.conn, "cr-good")
    assert loop.clip_allowed(env.conn, env.cfg, good, now) is True, "unpostable clips must not fill the buffer"
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip" and job_cid(job) == "cr-good", job


def test_d_control_six_workable_ready_clips_do_fill_the_clip_buffer(env, loop, now, tmp_path):
    from autoclip import db

    use_settings(env, top_n_campaigns=5, clip_buffer=6)
    add(env, loop, "cr-other", 95.0, status="joined", platforms=IG, lane="music")
    for i in range(6):
        ready_clip(env, tmp_path, f"w{i}", "cr-other", "instagram", 80.0 - i)

    add(env, loop, "cr-good", 60.0, status="joined", platforms=IG, lane="music")
    add_sources(env, "cr-good", 1)

    good = db.get_campaign(env.conn, "cr-good")
    assert loop.clip_allowed(env.conn, env.cfg, good, now) is False, "control: 6 postable ready clips fill clip_buffer=6"


# ================================================================================================================
# Expected on the live state (2026-12-14)
# ================================================================================================================
def test_live_state_ten_dead_slots_free_lanes_join_best_gaming_campaign_and_ignore_six_unpostable_clips(
    world, loop, heads, monkeypatch
):
    """Simulate the exact 2026-12-14 live state described in ROUND-SPEC.md."""
    from autoclip import db

    env = world.env
    # Replace accounts with two full lanes (music + gaming) on instagram and youtube
    use_settings(env, top_n_campaigns=5, clip_buffer=6, max_joins_per_day=3)
    now = REMOTE_NOW

    # Gaming lane: 5 dead top-ranked campaigns (2 idle, 1 fetch exhausted, 2 join exhausted)
    make_idle_clipped(env, loop, "cr-g-idle-clip", 99.0, lane="gaming", platforms=BOTH)
    make_idle_spent_noclip(env, loop, "cr-g-idle-nc", 98.0, now, lane="gaming", platforms=BOTH)
    make_fetch_exhausted(env, loop, "cr-g-fe", 97.0, now, heads["now"], lane="gaming", platforms=BOTH)
    add(env, loop, "cr-g-je1", 96.0, status="open", lane="gaming", platforms=BOTH)
    exhaust_join(env, loop, monkeypatch, "cr-g-je1", attempts=MAX_FAILS)
    add(env, loop, "cr-g-je2", 95.0, status="open", lane="gaming", platforms=BOTH)
    exhaust_join(env, loop, monkeypatch, "cr-g-je2", attempts=MAX_FAILS)

    # Lower-ranked workable gaming campaigns behind them (previously "lane full")
    gaming_workable = [
        add(env, loop, "cr-g-next-1", 60.0, status="open", lane="gaming", platforms=BOTH).id,
        add(env, loop, "cr-g-next-2", 55.0, status="open", lane="gaming", platforms=BOTH).id,
        add(env, loop, "cr-g-next-3", 50.0, status="open", lane="gaming", platforms=BOTH).id,
    ]

    # Music lane: 5 dead top-ranked campaigns (1 idle clipped, 1 idle nospeech, 1 fetch exhausted, 1 join exhausted, 1 paused)
    make_idle_clipped(env, loop, "cr-m-idle-1", 99.0, lane="music", platforms=IG)
    make_idle_nospeech(env, loop, "cr-m-idle-2", 98.0, lane="music", platforms=IG)
    make_fetch_exhausted(env, loop, "cr-m-fe", 97.0, now, heads["now"], lane="music", platforms=IG)
    add(env, loop, "cr-m-je", 96.0, status="open", lane="music", platforms=IG)
    exhaust_join(env, loop, monkeypatch, "cr-m-je", attempts=MAX_FAILS)
    add(env, loop, "cr-m-paused", 95.0, status="open", lane="music", platforms=IG)
    mark_paused(env, "cr-m-paused", now - timedelta(hours=2))

    # Lower-ranked workable music campaign with unclipped footage to verify buffer is not blocked
    add(env, loop, "cr-m-workable", 45.0, status="joined", lane="music", platforms=IG)
    add_sources(env, "cr-m-workable", 1)

    # Six ready clips belonging to permanently refused campaigns ("requirements: required_sound, music_campaign")
    world.podcast(
        "cr-m-refused",
        "Podcast Refused Music",
        brief=BASE_BRIEF + " Official sound at 100% volume.",
        kind="music",
        ends_at=FAR_END,
    )
    for i in range(6):
        world.clip("cr-m-refused", f"live-unpost-{i}", 80.0 - i)

    # 1. Work order drops all 10 dead slots and promotes the workable gaming and music campaigns
    got = order(env, loop, now)
    by_lane = lanes(got)
    gaming_ids = [cid for _r, cid in by_lane.get("'gaming'", [])]
    music_ids = [cid for _r, cid in by_lane.get("'music'", [])]
    assert gaming_ids == gaming_workable, f"gaming lane must hold the next workable campaigns; got {gaming_ids}"
    assert music_ids == ["cr-m-workable"], f"music lane must drop all 5 dead campaigns; got {music_ids}"

    # 2. Buffer does not count the 6 unpostable clips
    m_camp = db.get_campaign(env.conn, "cr-m-workable")
    assert loop.clip_allowed(env.conn, env.cfg, m_camp, now) is True

    # 3. Remote status shows clips.unpostable == 6 and clips.ready == 0 while per-campaign ready stays 6
    st = world.tick(now=now)
    assert st["clips"]["unpostable"] == 6 and st["clips"]["ready"] == 0, st["clips"]
    ref_entry = next(c for c in st["campaigns"] if c["id"] == "cr-m-refused")
    assert ref_entry["ready"] == 6

    # 4. A join is attempted for the best workable gaming campaign within the daily join limit
    # (Mark cr-m-workable's source clipped so the picker goes straight to joining gaming)
    kv_set(env, "clipped:cr-m-workable-src0", 1)
    joins = install_join(monkeypatch)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-g-next-1", job
    loop.heavy_job(env.cfg)
    assert joins["ids"] == ["cr-g-next-1"]

    # When the daily join limit is reached, no further join is picked
    seed_joins(env, now, 3)
    job_after = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job_after is None or job_after[0] != "join", job_after
