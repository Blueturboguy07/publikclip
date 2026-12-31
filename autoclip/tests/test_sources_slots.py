"""SF6: campaigns that cannot advance leave slots for the next earners."""
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import mkdtemp
from unittest.mock import patch

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import db, loop
from loopkit import loop_accounts
from test_join_gate_nospeech import seed_joins, use_settings
from test_refused_campaigns_free_slots import add, ids, order
from test_remote_visibility import NOW
from test_work_order_frees_dead_slots import heads, make_idle_clipped, mark_paused, skip_events

USES_MEMBER_RULES = True
HEAD = "1" * 40


def add_candidate(env, cid, score, problem):
    if problem == "idle":
        make_idle_clipped(env, loop, cid, score)
        return
    kwargs = {}
    if problem == "owner_join":
        kwargs["source"] = "owneronly"
    if problem == "not_live":
        kwargs["ends_at"] = (NOW - timedelta(seconds=1)).isoformat()
    if problem == "permanent":
        kwargs["refuse"] = "account_age"
    if problem == "fetch":
        kwargs["status"] = "joined"
    campaign = add(env, loop, cid, score, **kwargs)
    if problem == "compliance":
        db.save_campaign(env.conn, replace(campaign, platforms=["instagram", "youtube"],
                                           platform_rates_usd={"instagram": 0.0, "youtube": 0.0},
                                           cpm_by_platform={"instagram": 0.0, "youtube": 0.0}), status="open")
    if problem == "fetch":
        db.kv_set(env.conn, f"fail:fetch:{cid}", 3)
        db.kv_set(env.conn, f"fail:fetch_at:{cid}", NOW.isoformat())
    elif problem == "join":
        db.kv_set(env.conn, f"fail:join:{cid}", 3)
    elif problem == "paused":
        mark_paused(env, cid, NOW)


@pytest.mark.parametrize("problem", ["idle", "fetch", "join", "not_live", "paused", "permanent", "owner_join", "compliance"])
def test_sf6_each_high_score_unworkable_campaign_frees_a_slot(make_env, problem):
    env = make_env(loop_accounts())
    add_candidate(env, "high", 99, problem)
    viable = [add(env, loop, f"earner-{i}", 70 - i).id for i in range(6)]
    with patch.object(loop, "OWNER_JOIN_SOURCES", ("owneronly",)):
        assert ids(order(env, loop, NOW)) == viable[:5], f"SF6: {problem} uses zero of the default five slots"
    if problem in {"owner_join", "compliance"}:
        assert [event["why"] for event in skip_events(env, "high")] == [problem], (
            f"SF6: report why the campaign could not use a slot for {problem}"
        )


@pytest.mark.parametrize("failures", [2, 3, 4])
@pytest.mark.parametrize("age", [43199, 43200, 43201])
@pytest.mark.parametrize("head_state", ["missing", "empty", "same", "changed"])
def test_sf6_fetch_retry_borders(make_env, heads, failures, age, head_state):
    env = make_env(loop_accounts())
    add_candidate(env, "high", 99, "fetch")
    db.kv_set(env.conn, "fail:fetch:high", failures)
    db.kv_set(env.conn, "fail:fetch_at:high", (NOW - timedelta(seconds=age)).isoformat())
    if head_state != "missing":
        old = {"empty": "", "same": heads["now"], "changed": HEAD}[head_state]
        db.kv_set(env.conn, "fail:fetch_head:high", old)
    viable = [add(env, loop, f"earner-{i}", 70 - i).id for i in range(5)]
    eligible = failures < 3 or age >= 43200 or head_state == "changed"  # SF6: "within" excludes equality.
    expected = (["high"] + viable if eligible else viable)[:5]
    assert ids(order(env, loop, NOW)) == expected, f"SF6: {failures=}, {age=}, {head_state=}"


@pytest.mark.parametrize("failures", [2, 3, 4])
def test_sf6_join_retry_border(make_env, failures):
    env = make_env(loop_accounts())
    add_candidate(env, "high", 99, "join")
    db.kv_set(env.conn, "fail:join:high", failures)
    viable = [add(env, loop, f"earner-{i}", 70 - i).id for i in range(5)]
    expected = (["high"] + viable if failures < 3 else viable)[:5]  # SF6
    assert ids(order(env, loop, NOW)) == expected


@pytest.mark.parametrize("joined_today", [2, 3, 4])
def test_sf6_daily_budget_still_governs_join_selection(make_env, joined_today):
    env = make_env(loop_accounts())
    use_settings(env, max_joins_per_day=3)
    add_candidate(env, "high", 99, "join")
    add(env, loop, "earner", 60)
    seed_joins(env, NOW, joined_today)
    job = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    if joined_today < 3:
        assert job is not None and job[0] == "join" and job[1].id == "earner", "SF6: earners advance below the cap"
    else:
        assert job is None or job[0] != "join", "SF6: no extra join at or beyond the daily cap"


@seed(4106)
@settings(max_examples=18, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(st.sampled_from(["open", "fetch", "join", "not_live", "paused", "owner_join"]), min_size=4, max_size=8),
       st.booleans())
def test_sf6_slot_order_property(make_env, tmp_path, problems, reverse):
    env = make_env(loop_accounts(), home_name=Path(mkdtemp(prefix="sf6-", dir=tmp_path)).name)
    try:
        problems = problems + ["open"] * 6
        indices = range(len(problems))
        for i in reversed(indices) if reverse else indices:
            add_candidate(env, f"rank-{i}", 99 - i, problems[i])
        expected = [f"rank-{i}" for i in indices if problems[i] == "open"][:5]  # SF6
        with patch.object(loop, "OWNER_JOIN_SOURCES", ("owneronly",)):
            assert ids(order(env, loop, NOW)) == expected, f"SF6: viable lower ranks keep their order for {problems}"
    finally:
        env.conn.close()


@pytest.mark.parametrize("earnable_per_lane", [4, 5, 6])
def test_sf6_default_five_slots_are_independent_per_lane(make_env, earnable_per_lane):
    from test_refused_campaigns_free_slots import fleet, lanes

    env = make_env(fleet())
    expected = set()
    for lane in ("music", "gaming"):
        mark_paused(env, add(env, loop, f"{lane}-paused", 99, lane=lane).id, NOW)
        earners = [add(env, loop, f"{lane}-earner-{i}", 80 - i, lane=lane).id
                   for i in range(earnable_per_lane)]
        expected.add(tuple(enumerate(earners[:5])))  # SF6
    got = lanes(order(env, loop, NOW))
    assert {tuple(ranked) for ranked in got.values()} == expected, f"SF6: independent lane ranks, got {got}"
