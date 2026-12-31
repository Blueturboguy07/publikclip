"""Scout unseen counters and not-live campaigns (ROUND-SPEC.md section C).

Written strictly from ROUND-SPEC.md section C and existing test helpers (test_audience_warning.py,
test_selfheal_loop.py, test_refused_campaigns_free_slots.py), without reading anything under autoclip/src.

Covers:
  - Completed scout runs of a source increment kv `unseen:<campaign_id>` for each stored campaign of that
    source absent from the listing, and remove the counter when the campaign is seen again.
  - Counter >= 3 marks the campaign not live (0, 1, 2 remain live).
  - A scout run that fails (raises) or returns no campaigns at all (`[]`) does not change any counter.
  - Per-source isolation: a completed run of source A never alters `unseen:` counters of source B.
  - A `paused:<id>` entry younger than 24 hours marks the campaign not live; >= 24 hours is live again.
  - Not-live campaigns are never joined, fetched or clipped and hold no work order slot (logging debug
    `work order skip` with `campaign_id` and `why="not_live"`).
  - A joined campaign that is merely unseen keeps posting its ready clips when existing posting rules allow it;
    a joined campaign with the paused flag is now held (ROUND-SPEC R4 of the paused campaign round).
"""
from __future__ import annotations

import dataclasses
import importlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from conftest import iso, make_campaign
from loopkit import neutralize_stages, pick_campaign, utcnow
from nichekit import fleet, ready_clip
from test_join_gate_nospeech import add_sources, job_cid, kv, kv_set, use_settings
from test_refused_campaigns_free_slots import BASE_BRIEF, FAR_END, IG, add, ids, order, report_ids

USES_MEMBER_RULES = True

SCOUT_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


class FakeSource:
    """Scout source adapter returning fresh copies of the given campaigns, or raising `error`."""

    def __init__(self, name: str, campaigns=(), *, error: BaseException | None = None) -> None:
        self.name = name
        self.campaigns = list(campaigns)
        self.error = error

    def fetch(self, ctx):
        if self.error is not None:
            raise self.error
        return [dataclasses.replace(c) for c in self.campaigns]


def run_scout(env, *adapters, now: datetime = SCOUT_NOW):
    from autoclip import scout

    client = SimpleNamespace(request_count=0, close=lambda: None, tripped=None)
    return scout.run(env.conn, env.cfg, adapters=list(adapters), client=client, now=now)


def scout_camp(cid: str, *, source: str = "contentrewards", score: float = 80.0, platforms=IG):
    from autoclip import clipsterbrief

    over = {}
    if source == "clipster":
        over["score_factors"] = {"clipster_brief": clipsterbrief.snapshot([], complete=True)}
    return make_campaign(
        id=cid,
        source=source,
        url=f"https://www.{source}.example/c/{cid}",
        title=f"Podcast Show {cid}",
        brief_text=BASE_BRIEF,
        platforms=list(platforms),
        cpm_by_platform={p: 3.0 for p in platforms},
        score=score,
        ends_at=FAR_END,
        **over,
    )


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


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def now():
    return utcnow()


@pytest.fixture
def env(make_env, monkeypatch, public):
    from autoclip import scout

    public.result = False
    e = make_env(fleet())
    real_scout_run = scout.run
    neutralize_stages(monkeypatch)
    monkeypatch.setattr(scout, "run", real_scout_run)
    use_settings(e, top_n_campaigns=5)
    return e


# ================================================================================================================
# 1. Unseen counter progression and reset across completed scout runs
# ================================================================================================================
def test_c_unseen_counter_increments_across_three_completed_runs_and_marks_not_live_at_three(env, loop, now):
    c1 = scout_camp("cr-stay", score=80.0)
    c2 = scout_camp("cr-gone", score=95.0)

    # Run 1: both seen
    run_scout(env, FakeSource("contentrewards", [c1, c2]), now=now)
    assert kv(env, "unseen:cr-stay") is None
    assert kv(env, "unseen:cr-gone") is None
    assert "cr-gone" in ids(order(env, loop, now))

    # Run 2: cr-gone absent (1st miss -> still live)
    run_scout(env, FakeSource("contentrewards", [c1]), now=now + timedelta(hours=1))
    assert kv(env, "unseen:cr-stay") is None
    assert int(kv(env, "unseen:cr-gone") or 0) == 1
    assert "cr-gone" in ids(order(env, loop, now + timedelta(hours=1)))

    # Run 3: cr-gone absent (2nd miss -> still live)
    run_scout(env, FakeSource("contentrewards", [c1]), now=now + timedelta(hours=2))
    assert int(kv(env, "unseen:cr-gone") or 0) == 2
    assert "cr-gone" in ids(order(env, loop, now + timedelta(hours=2)))

    # Run 4: cr-gone absent (3rd miss -> not live)
    t3 = now + timedelta(hours=3)
    run_scout(env, FakeSource("contentrewards", [c1]), now=t3)
    assert int(kv(env, "unseen:cr-gone") or 0) == 3
    assert kv(env, "unseen:cr-stay") is None
    assert "cr-gone" not in ids(order(env, loop, t3))
    assert "cr-gone" not in report_ids(env, loop, t3)
    assert "cr-stay" in ids(order(env, loop, t3))

    skip_evs = [r for r in log_records(env) if r.get("msg") == "work order skip" and r.get("campaign_id") == "cr-gone"]
    assert len(skip_evs) == 1 and skip_evs[0].get("why") == "not_live" and skip_evs[0].get("level") == "debug", skip_evs


def test_c_campaign_seen_again_removes_unseen_counter_and_restores_live_status(env, loop, now):
    c1 = scout_camp("cr-stay", score=70.0)
    c2 = scout_camp("cr-back", score=90.0)

    run_scout(env, FakeSource("contentrewards", [c1, c2]), now=now)
    for step in range(1, 4):
        run_scout(env, FakeSource("contentrewards", [c1]), now=now + timedelta(hours=step))
    assert int(kv(env, "unseen:cr-back") or 0) == 3
    assert "cr-back" not in ids(order(env, loop, now + timedelta(hours=3)))

    # Seen again on the next run: counter is removed and campaign is live again
    t_back = now + timedelta(hours=4)
    run_scout(env, FakeSource("contentrewards", [c1, c2]), now=t_back)
    assert kv(env, "unseen:cr-back") is None, "seeing a campaign again must remove kv unseen:<id>"
    assert "cr-back" in ids(order(env, loop, t_back))


def test_c_campaign_seen_again_before_three_misses_resets_counter_to_absent(env, loop, now):
    c1 = scout_camp("cr-stay", score=70.0)
    c2 = scout_camp("cr-flaky", score=90.0)

    run_scout(env, FakeSource("contentrewards", [c1, c2]), now=now)
    run_scout(env, FakeSource("contentrewards", [c1]), now=now + timedelta(hours=1))
    run_scout(env, FakeSource("contentrewards", [c1]), now=now + timedelta(hours=2))
    assert int(kv(env, "unseen:cr-flaky") or 0) == 2

    # Seen again -> removed
    run_scout(env, FakeSource("contentrewards", [c1, c2]), now=now + timedelta(hours=3))
    assert kv(env, "unseen:cr-flaky") is None

    # Two more misses start from 1 again, so it is still live
    run_scout(env, FakeSource("contentrewards", [c1]), now=now + timedelta(hours=4))
    run_scout(env, FakeSource("contentrewards", [c1]), now=now + timedelta(hours=5))
    assert int(kv(env, "unseen:cr-flaky") or 0) == 2
    assert "cr-flaky" in ids(order(env, loop, now + timedelta(hours=5)))


def test_c_unseen_counter_applies_to_open_picked_and_joined_campaigns(env, loop, now, monkeypatch):
    """The counter runs for all of them. Owner decision: a joined campaign whose own page still accepts clips stays live
    although no listing shows it; without that evidence, or when the page says no, it stops being live like the others."""
    from autoclip import campaignstatus

    stay = scout_camp("cr-stay", score=60.0)
    add(env, loop, "cr-open", 95.0, status="open", source="contentrewards")
    add(env, loop, "cr-picked", 90.0, status="picked", source="contentrewards")
    add(env, loop, "cr-joined", 85.0, status="joined", source="contentrewards")
    add(env, loop, "cr-joined-open", 84.0, status="joined", source="contentrewards")
    add(env, loop, "cr-joined-closed", 83.0, status="joined", source="contentrewards")
    pages = {"cr-joined-open": True, "cr-joined-closed": False, "cr-open": True}  # cr-joined and cr-picked: never read

    def page_of(campaign, *_a, **_k):
        if campaign.id not in pages:
            raise OSError("the page could not be read")
        accepting = pages[campaign.id]
        return campaignstatus.Reading(accepting, "Accepting clips" if accepting else "Not accepting clips", now)

    monkeypatch.setattr(campaignstatus, "read_public", page_of)
    for cid in pages:
        campaignstatus.record(env.conn, cid, page_of(SimpleNamespace(id=cid)))

    for step in range(3):
        run_scout(env, FakeSource("contentrewards", [stay]), now=now + timedelta(hours=step + 1))

    gone = {"cr-open", "cr-picked", "cr-joined", "cr-joined-closed"}
    for cid in (*gone, "cr-joined-open"):
        assert int(kv(env, f"unseen:{cid}") or 0) == 3, cid
    got = ids(order(env, loop, now + timedelta(hours=3)))
    assert set(got).isdisjoint(gone), got
    assert "cr-stay" in got
    assert "cr-joined-open" in got, "joined, and its own page accepts clips: still live"


# ================================================================================================================
# 2. Failed or empty scout runs do NOT change any counter
# ================================================================================================================
def test_c_failed_scout_run_does_not_change_any_unseen_counter(env, loop, now):
    c1 = scout_camp("cr-a", score=90.0)
    c2 = scout_camp("cr-b", score=80.0)
    run_scout(env, FakeSource("contentrewards", [c1, c2]), now=now)
    kv_set(env, "unseen:cr-b", "2")

    for step in range(4):
        run_scout(
            env,
            FakeSource("contentrewards", error=RuntimeError("marketplace 503")),
            now=now + timedelta(hours=step + 1),
        )

    assert kv(env, "unseen:cr-a") is None
    assert kv(env, "unseen:cr-b") == "2"
    got = ids(order(env, loop, now + timedelta(hours=4)))
    assert "cr-a" in got and "cr-b" in got


def test_c_empty_scout_run_does_not_change_any_unseen_counter(env, loop, now):
    c1 = scout_camp("cr-a", score=90.0)
    c2 = scout_camp("cr-b", score=80.0)
    run_scout(env, FakeSource("contentrewards", [c1, c2]), now=now)
    kv_set(env, "unseen:cr-b", "2")

    for step in range(4):
        run_scout(env, FakeSource("contentrewards", []), now=now + timedelta(hours=step + 1))

    assert kv(env, "unseen:cr-a") is None
    assert kv(env, "unseen:cr-b") == "2"
    got = ids(order(env, loop, now + timedelta(hours=4)))
    assert "cr-a" in got and "cr-b" in got


# ================================================================================================================
# 3. Per-source isolation
# ================================================================================================================
def test_c_completed_run_of_one_source_never_changes_counters_of_another_source(env, loop, now):
    cr1 = scout_camp("cr-1", source="contentrewards", score=80.0)
    cr2 = scout_camp("cr-2", source="contentrewards", score=90.0)
    cl1 = scout_camp("cl-1", source="clipster", score=85.0)
    run_scout(
        env,
        FakeSource("contentrewards", [cr1, cr2]),
        FakeSource("clipster", [cl1]),
        now=now,
    )

    # Three completed runs of contentrewards only (clipster is not run)
    for step in range(3):
        run_scout(env, FakeSource("contentrewards", [cr1]), now=now + timedelta(hours=step + 1))

    assert int(kv(env, "unseen:cr-2") or 0) == 3
    assert kv(env, "unseen:cl-1") is None, "other source must not be touched"
    got = ids(order(env, loop, now + timedelta(hours=3)))
    assert "cr-2" not in got and "cl-1" in got and "cr-1" in got


def test_c_failing_or_empty_second_source_leaves_its_counters_untouched_while_first_updates(env, loop, now):
    cr1 = scout_camp("cr-1", source="contentrewards", score=80.0)
    cr2 = scout_camp("cr-2", source="contentrewards", score=90.0)
    cl1 = scout_camp("cl-1", source="clipster", score=85.0)
    run_scout(
        env,
        FakeSource("contentrewards", [cr1, cr2]),
        FakeSource("clipster", [cl1]),
        now=now,
    )

    run_scout(
        env,
        FakeSource("contentrewards", [cr1]),
        FakeSource("clipster", error=RuntimeError("render crashed")),
        now=now + timedelta(hours=1),
    )
    run_scout(
        env,
        FakeSource("contentrewards", [cr1]),
        FakeSource("clipster", []),
        now=now + timedelta(hours=2),
    )

    assert int(kv(env, "unseen:cr-2") or 0) == 2
    assert kv(env, "unseen:cl-1") is None


# ================================================================================================================
# 4. Not-live campaigns are never joined, fetched, or clipped and hold no work order slot
# ================================================================================================================
@pytest.mark.parametrize("how", ["unseen", "paused"])
def test_c_not_live_campaigns_are_never_joined_fetched_or_clipped_and_free_slots(env, loop, now, how):
    def mark_not_live(cid: str) -> None:
        if how == "unseen":
            kv_set(env, f"unseen:{cid}", "3")
        else:
            kv_set(env, f"paused:{cid}", json.dumps({"text": "Out of budget since Dec 7", "ts": iso(now - timedelta(hours=1))}))

    # 5 top-ranked campaigns covering join (open/picked), fetch (joined without sources), clip (joined with source)
    add(env, loop, "cr-nl-open", 99.0, status="open")
    add(env, loop, "cr-nl-picked", 98.0, status="picked")
    add(env, loop, "cr-nl-fetch", 97.0, status="joined")
    add(env, loop, "cr-nl-clip1", 96.0, status="joined")
    add_sources(env, "cr-nl-clip1", 1)
    add(env, loop, "cr-nl-clip2", 95.0, status="joined")
    add_sources(env, "cr-nl-clip2", 1)
    for cid in ("cr-nl-open", "cr-nl-picked", "cr-nl-fetch", "cr-nl-clip1", "cr-nl-clip2"):
        mark_not_live(cid)

    assert order(env, loop, now) == []
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None, "no not-live campaign may be joined, fetched or clipped"

    # A 6th workable campaign behind them moves into rank 0 and is picked
    add(env, loop, "cr-fine", 40.0, status="open")
    got = order(env, loop, now)
    assert ids(got) == ["cr-fine"] and got[0][1] == 0
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-fine", job


# ================================================================================================================
# 5. Paused 24-hour boundary
# ================================================================================================================
def test_c_paused_entry_boundary_at_24_hours(env, loop, now):
    add(env, loop, "cr-p", 95.0, status="open")
    add(env, loop, "cr-other", 50.0, status="open")
    kv_set(env, "paused:cr-p", json.dumps({"text": "Paused by the brand since Dec 7", "ts": iso(now)}))

    almost = now + timedelta(hours=23, minutes=59)
    assert ids(order(env, loop, almost)) == ["cr-other"]
    job1 = loop.pick_heavy_job(env.conn, env.cfg, almost)
    assert job1 is not None and job_cid(job1) == "cr-other"

    after = now + timedelta(hours=24, minutes=1)
    assert ids(order(env, loop, after)) == ["cr-p", "cr-other"]
    job2 = loop.pick_heavy_job(env.conn, env.cfg, after)
    assert job2 is not None and job2[0] == "join" and job_cid(job2) == "cr-p"


# ================================================================================================================
# 6. Posting rules are unchanged for joined not-live campaigns
# ================================================================================================================
@pytest.mark.parametrize("how", ["unseen", "paused"])
def test_c_joined_not_live_campaign_still_posts_ready_clips_under_existing_rules(env, loop, now, tmp_path, how):
    add(env, loop, "cr-nl-post", 95.0, status="joined", platforms=IG, lane="music")
    if how == "unseen":
        kv_set(env, "unseen:cr-nl-post", "3")
    else:
        kv_set(env, "paused:cr-nl-post", json.dumps({"text": "Paused", "ts": iso(now - timedelta(hours=1))}))

    assert "cr-nl-post" not in ids(order(env, loop, now)), "precondition: not live leaves the work order"

    clip_path = ready_clip(env, tmp_path, f"nl-{how}", "cr-nl-post", "instagram", 85.0)
    clip_id = env.seed.clip_ids[str(clip_path)]
    plan = loop.post_stage(env.conn, env.cfg, now=now, account_id="ig_music", dry_run=True)
    if how == "paused":
        # ROUND-SPEC (paused campaigns) R4 supersedes the older rule for the paused flag only: a joined campaign
        # whose join-time paused flag is set is held, its clip stays ready and is counted as "campaign paused".
        assert plan and plan[0]["action"] == "skip", plan
        assert "campaign paused" in str(plan[0]["reason"]).lower(), plan
        assert env.rows("SELECT status FROM clips WHERE id=?", (clip_id,)) == [("ready",)]
        return
    assert plan and plan[0]["action"] == "would_post" and int(plan[0]["clip"]) == clip_id, plan
